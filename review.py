"""Read-only Linux review process and its run-scoped MCP connection."""

import asyncio
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
import errno
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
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
        command, validate = build_namespace(workspace, state, deepseek, endpoint, env, codex_home, sources)
        validate()
        try:
            yield command, tuple(sources.bind_fds)
        except NamespaceStartFailed:
            validate()
            raise


class ProjectChanged(RuntimeError):
    """A project entry moved before its read-only view was ready."""


class NamespaceStartFailed(RuntimeError):
    """The review payload never reached its ready marker."""


def project_link(text, workspace):
    target = Path(text)
    if not target.is_absolute():
        return text
    try:
        # Preserve the route *inside* the project, including masked entries.
        # Only substitute an absolute prefix that names the project root.
        prefix = workspace if target.is_relative_to(workspace) else next(
            (p for p in (*reversed(target.parents), target) if p.resolve(strict=True) == workspace), None)
        if prefix is None or not Path(os.path.normpath(text)).is_relative_to(prefix):
            return text
        if not target.resolve().is_relative_to(workspace):
            return text
    except (OSError, RuntimeError):  # A missing route or symlink cycle cannot be certified.
        return text
    # Keep intermediate symlinks and exclusions in the guest path traversal.
    return str(Path(PROJECT) / target.relative_to(prefix))


def absolute_link_parents(root_fd, workspace, hidden, canonical_visible):
    # Locate the directories that need reconstructed links; keep all other
    # directories as live read-only binds. Never follow project symlinks.
    parents = set()

    def visit(parent_fd, name, directory, ancestors):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        except PermissionError:
            return
        except (FileNotFoundError, NotADirectoryError) as error:
            raise ProjectChanged("A project directory changed during preparation.") from error
        try:
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            if identity in ancestors:
                return
            with os.scandir(fd) as entries:
                for entry in entries:
                    child = directory / entry.name
                    if child in hidden:
                        continue
                    if entry.is_symlink():
                        link = os.readlink(entry.name, dir_fd=fd)
                        if canonical_visible and Path(link).is_relative_to(workspace):
                            continue
                        if project_link(link, workspace) != link:
                            parents.add(directory)
                    elif entry.is_dir(follow_symlinks=False):
                        visit(fd, entry.name, child, ancestors | {identity})
                        if child in parents:
                            parents.add(directory)
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EINVAL):
                raise ProjectChanged("A project entry changed during link scanning.") from error
            raise
        finally:
            os.close(fd)

    visit(root_fd, ".", workspace, set())
    return parents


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
        bindings.append((fd, target, pinned_path(fd)))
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
    credentials = []
    for path in inputs:
        # Reserve a dangling dotenv link's target too, so a later creation
        # cannot enter a live subdirectory mount.
        target = path.resolve()
        hidden.add(target)
        try:
            fd = sources.pin(path)
        except FileNotFoundError:
            credentials.append((path, target, None))
            continue
        info = os.fstat(fd)
        if not info.st_nlink or pinned_path(fd) != target:
            raise ProjectChanged("A credential input moved during preparation.")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Credential inputs must be regular files with a single hard link.")
        credentials.append((path, target, fd))

    project_fd = sources.pin(workspace, os.O_DIRECTORY | os.O_NOFOLLOW)
    if pinned_path(project_fd) != workspace:
        raise ProjectChanged("The project directory moved during review preparation.")
    guest_paths = [Path(PROJECT), dsh, *(target for _, target, _ in bindings)]
    alias = workspace != Path("/tmp") and all(
        not (workspace.is_relative_to(path) or path.is_relative_to(workspace)) for path in guest_paths
    )
    split = absolute_link_parents(project_fd, workspace, hidden, alias or workspace == Path(PROJECT))

    def project_entries(directory, parent_fd):
        # Resolve each name against its already-open directory. For a symlink,
        # read the link itself; never substitute its host target for a project entry.
        for name in sorted(os.listdir(f"/proc/self/fd/{parent_fd}")):
            child = directory / name
            if child in hidden:
                continue
            try:
                fd = sources.pin(name, os.O_NOFOLLOW, parent=parent_fd)
            except FileNotFoundError as error:
                raise ProjectChanged("A project entry changed during preparation.") from error
            if pinned_path(fd) != child:
                raise ProjectChanged("A project entry moved during review preparation.")
            mode = os.fstat(fd).st_mode
            dest = Path(PROJECT) / child.relative_to(workspace)
            if stat.S_ISLNK(mode):
                args.extend(["--symlink", project_link(os.readlink("", dir_fd=fd), workspace), str(dest)])
            elif stat.S_ISDIR(mode) and (child in split or any(p.is_relative_to(child) for p in hidden)):
                args.extend(["--dir", str(dest)])
                project_entries(child, fd)
            elif stat.S_ISDIR(mode) or stat.S_ISREG(mode):
                read_only(child, dest, fd=fd)

    args.extend(["--tmpfs", PROJECT])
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
    cover_routes = []
    for _, target, credential in credentials:
        for fd, mount, source in bindings:
            if credential is not None and os.path.samestat(os.fstat(credential), os.fstat(fd)):
                raise ValueError("A mounted runtime or profile input aliases a credential file.")
            if target.is_relative_to(source):
                relative = target.relative_to(source)
                visible = mount / relative
                if not (dsh.is_relative_to(mount) and visible.is_relative_to(dsh)):
                    covers.add(visible)
                    cover_routes.append((fd, relative, credential))
    for visible in sorted(covers):
        sources.bind(args, sources.pin("/dev/null"), visible)
    if alias:
        # Nested links in unchanged directory binds can use their absolute
        # spelling without granting a second mount of the host project.
        args.extend(["--symlink", PROJECT, str(workspace)])
    sources.bind(args, sources.pin(endpoint), SOCKET)
    args.extend(["--chdir", PROJECT, "--remount-ro", "/", "--"])

    def check_identity(path, expected_fd, parent_fd=None):
        try:
            current = os.stat(path, dir_fd=parent_fd)
        except (FileNotFoundError, NotADirectoryError):
            if expected_fd is None:
                return
        else:
            if (expected_fd is not None and current.st_nlink == 1
                    and os.path.samestat(current, os.fstat(expected_fd))):
                return
        raise ProjectChanged("A credential path changed before review startup.")

    def validate_credentials():
        for path, target, fd in credentials:
            if path.resolve() != target:
                raise ProjectChanged("A credential input changed its target.")
            check_identity(path, fd)
        for parent_fd, relative, fd in cover_routes:
            check_identity(relative, fd, parent_fd)

    return args, validate_credentials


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


def run_review(workspace, state, deepseek, endpoint, env, codex_home, payload, *, stdout=None):
    # Only this trusted shell writes the ready marker; the model's stderr is
    # never captured. Its ACP stdin/stdout are inherited without buffering.
    ready = b"wsl-team-review-ready"
    start = 'echo wsl-team-review-ready >&2; exec "$@" 2>/dev/null'
    for attempt in range(2):
        try:
            with review_namespace(workspace, state, deepseek, endpoint, env, codex_home) as (args, fds):
                def lost_source():
                    return any(os.fstat(fd).st_nlink == 0 for fd in fds)

                if lost_source():
                    raise ProjectChanged("A mount source was replaced during validation.")
                result = subprocess.run([*args, "/bin/sh", "-c", start, "review", *payload], env=env,
                                        pass_fds=fds, stdout=stdout, stderr=subprocess.PIPE)
                if ready in result.stderr.splitlines():
                    return result.returncode if result.returncode >= 0 else 128 - result.returncode
                if lost_source():
                    raise ProjectChanged("A mount source was replaced before the review started.")
                raise NamespaceStartFailed("The read-only namespace could not start.")
        except ProjectChanged:
            if attempt:
                raise


def launch():
    workspace, state, endpoint, node, entry, codex_home = sys.argv[1:]
    diagnostic_log = os.environ.pop("WSL_TEAM_SETUP_LOG", None)
    try:
        sys.exit(run_review(Path(workspace), Path(state), (node, entry), Path(endpoint),
                            os.environ, codex_home, [node, entry, "--profile", "acp"]))
    except (OSError, RuntimeError, ValueError) as error:
        # No raw host paths, service responses or exception arguments in the log.
        reason = f"system error {error.errno}" if isinstance(error, OSError) else "mount validation failed"
        if isinstance(error, ProjectChanged):
            reason = "project files kept changing during both setup attempts"
        message = f"Could not prepare the read-only DeepSeek workspace ({reason})."
        if diagnostic_log:
            with open(diagnostic_log, "a", encoding="utf-8") as log:
                print(message, file=log)
        sys.exit(message)


if __name__ == "__main__":
    launch()
