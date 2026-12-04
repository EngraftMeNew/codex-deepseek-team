"""Read-only Linux review process and its run-scoped MCP connection."""

import asyncio
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
import os
from pathlib import Path
import shutil
import socket
import stat
import sys
from tempfile import TemporaryDirectory


PROJECT = "/workspace"
SOCKET = "/run/wsl-team/deputy.sock"


class MountSources(ExitStack):
    """Keep validated Linux objects alive until bubblewrap takes ownership of the bind fds."""

    def __init__(self):
        super().__init__()
        self.bind_fds = []

    def pin(self, path, flags=0, *, parent=None):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC | flags, dir_fd=parent)
        self.callback(os.close, fd)
        return fd

    def bind(self, args, fd, dest):
        self.bind_fds.append(fd)
        args.extend(["--ro-bind-fd", str(fd), str(dest)])


def pinned_path(fd):
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


@contextmanager
def review_namespace(workspace, state, deepseek, endpoint, env, codex_home=None):
    with MountSources() as sources:
        command = build_namespace(workspace, state, deepseek, endpoint, env, codex_home, sources)
        yield command, tuple(sources.bind_fds)


def build_namespace(workspace, state, deepseek, endpoint, env, codex_home, sources):
    if workspace == Path("/") or any(workspace.is_relative_to(p) for p in ("/proc", "/sys", "/dev", "/run")):
        raise ValueError("Select a project directory for a read-only review.")
    bwrap = shutil.which("bwrap", path=os.defpath)
    if not bwrap:
        raise RuntimeError("DeepSeek review requires bubblewrap for a read-only project.")
    if not Path("/usr/bin/nc").is_file():
        raise RuntimeError("DeepSeek review requires OpenBSD netcat for its local task connection.")
    node, entry = map(Path, deepseek)
    modules = next((p for p in entry.parents if p.name == "node_modules"), None)
    if not node.is_absolute() or modules is None or not modules.is_absolute():
        raise ValueError("Expected an absolute Node executable and a DeepSeek entry in node_modules.")
    args = [bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
            "--cap-drop", "ALL"]
    bindings = []

    def read_only(source, target=None, *, fd=None):
        target = Path(source if target is None else target)
        if fd is None:
            fd = sources.pin(source)
        bindings.append((fd, target))
        sources.bind(args, fd, target)

    read_only("/usr")
    read_only("/etc")
    for name in ("bin", "sbin", "lib", "lib64"):
        path = Path("/") / name
        if path.is_symlink():
            args.extend(["--symlink", os.readlink(path), str(path)])
        elif path.is_dir():
            read_only(path)
    args.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run"])
    # WSL's /etc/resolv.conf commonly points into /mnt/wsl.
    resolver = Path("/etc/resolv.conf").resolve()
    if resolver.is_file() and not resolver.is_relative_to("/etc"):
        read_only(resolver)
    for key in ("SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"):
        if env.get(key):
            path = Path(env[key])
            if not path.is_absolute():
                raise ValueError(f"{key} must be an absolute certificate path.")
            if not path.is_relative_to("/etc") and not path.is_relative_to("/usr"):
                read_only(path)
    read_only(node)
    read_only(modules)

    home = Path(env["HOME"])
    dsh = Path(env["DSH_HOME"])
    private = [state, home / ".codex", home / ".ssh", home / ".aws", home / ".gnupg",
               Path(codex_home or os.environ.get("CODEX_HOME") or home / ".codex"), dsh]
    hidden = {workspace / ".env", workspace / ".credentials.yaml"}
    for directory in (p.resolve() for p in private):
        if workspace.is_relative_to(directory):
            raise ValueError("The review workspace is inside a private agent or credentials directory.")
        if directory.is_relative_to(workspace):
            hidden.add(directory)
    inputs = (dsh / ".credentials.yaml", dsh / ".env", workspace / ".env")
    credential_fds = []
    for path in inputs:
        # Reserve a dangling dotenv link's target too, so a later creation
        # cannot enter a live subdirectory mount.
        hidden.add(path.resolve())
        try:
            fd = sources.pin(path)
        except FileNotFoundError:
            continue
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Credential inputs must be regular files with a single hard link.")
        credential_fds.append(fd)
        hidden.add(pinned_path(fd))

    def project_entries(directory, parent_fd):
        # Resolve each name against its already-open directory. For a symlink,
        # read the link itself; never substitute its host target for a project entry.
        for name in sorted(os.listdir(f"/proc/self/fd/{parent_fd}")):
            child = directory / name
            if child in hidden:
                continue
            fd = sources.pin(name, os.O_NOFOLLOW, parent=parent_fd)
            if pinned_path(fd) != child:
                raise ValueError("A project entry moved during review preparation.")
            mode = os.fstat(fd).st_mode
            dest = Path(PROJECT) / child.relative_to(workspace)
            if stat.S_ISLNK(mode):
                args.extend(["--symlink", os.readlink("", dir_fd=fd), str(dest)])
            elif stat.S_ISDIR(mode) and any(p.is_relative_to(child) for p in hidden):
                args.extend(["--dir", str(dest)])
                project_entries(child, fd)
            elif stat.S_ISDIR(mode) or stat.S_ISREG(mode):
                read_only(child, dest, fd=fd)

    args.extend(["--tmpfs", PROJECT])
    project_fd = sources.pin(workspace, os.O_DIRECTORY | os.O_NOFOLLOW)
    if pinned_path(project_fd) != workspace:
        raise ValueError("The project directory moved during review preparation.")
    project_entries(workspace, project_fd)
    args.extend(["--remount-ro", PROJECT])

    # The harness writes profiles and sessions. Give it private RAM at the configured
    # DSH_HOME path; only the ACP profile configuration comes from the host.
    if not dsh.is_absolute() or dsh == Path("/") or dsh.is_relative_to(PROJECT):
        raise ValueError("Expected a dedicated, absolute DSH_HOME directory.")
    args.extend(["--tmpfs", str(dsh), "--dir", str(dsh / "profiles/acp")])
    for name in ("cordis.patch.yml", "profiles/acp/cordis.patch.yml",
                 "profiles/acp/package.json", "profiles/acp/node_modules"):
        path = dsh / name
        if path.exists():
            read_only(path)

    # A user's DSH home, a dotenv symlink target, or a CA directory can be inside
    # another read-only bind. Cover every visible route to each known input.
    covers = set()
    for credential in credential_fds:
        target = pinned_path(credential)
        for fd, mount in bindings:
            source = pinned_path(fd)
            if os.path.samestat(os.fstat(credential), os.fstat(fd)):
                raise ValueError("A mounted runtime or profile input aliases a credential file.")
            if target.is_relative_to(source):
                visible = mount / target.relative_to(source)
                if not (dsh.is_relative_to(mount) and visible.is_relative_to(dsh)):
                    covers.add(visible)
    for visible in sorted(covers):
        sources.bind(args, sources.pin("/dev/null"), visible)
    sources.bind(args, sources.pin(endpoint), SOCKET)
    args.extend(["--chdir", PROJECT, "--remount-ro", "/", "--"])
    return args


@asynccontextmanager
async def deputy_connection(mcp_args, env, job_dir):
    # Only a socket to this one deputy is visible to the model. Its MCP server and
    # the database live outside the reviewer's mount and PID namespaces.
    with TemporaryDirectory(prefix="mcp-", dir=job_dir) as directory:
        endpoint = Path(directory) / "mcp.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            # The real socket stays under the masked state directory. Use a short
            # equivalent pathname to bind even when the job path exceeds sun_path.
            fd = os.open(directory, os.O_DIRECTORY)
            try:
                listener.bind(f"/proc/self/fd/{fd}/mcp.sock")
            finally:
                os.close(fd)
            listener.listen()
            listener.setblocking(False)

            async def serve():
                while True:
                    conn, _ = await asyncio.get_running_loop().sock_accept(listener)
                    with conn:
                        conn.setblocking(True)
                        process = await asyncio.create_subprocess_exec(
                            sys.executable, *mcp_args, stdin=conn, stdout=conn, env=env,
                        )
                    try:
                        await process.wait()
                    finally:
                        if process.returncode is None:
                            with suppress(ProcessLookupError):
                                process.kill()
                            await process.wait()

            task = asyncio.create_task(serve())
            try:
                yield endpoint
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

def launch():
    workspace, state, endpoint, node, entry, codex_home = sys.argv[1:]
    diagnostic_log = os.environ.pop("WSL_TEAM_SETUP_LOG", None)
    try:
        with review_namespace(Path(workspace), Path(state), (node, entry), Path(endpoint),
                              os.environ, codex_home) as (args, fds):
            # Only the bind sources cross exec. Credential handles remain CLOEXEC.
            for fd in fds:
                os.set_inheritable(fd, True)
            os.execv(args[0], [*args, node, entry, "--profile", "acp"])
    except (OSError, RuntimeError, ValueError) as error:
        # No raw host paths, service responses or exception arguments in the log.
        reason = f"system error {error.errno}" if isinstance(error, OSError) else "mount validation failed"
        message = f"Could not prepare the read-only DeepSeek workspace ({reason})."
        if diagnostic_log:
            with open(diagnostic_log, "a", encoding="utf-8") as log:
                print(message, file=log)
        sys.exit(message)


if __name__ == "__main__":
    launch()
