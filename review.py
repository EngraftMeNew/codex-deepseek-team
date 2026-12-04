"""Read-only Linux review process and its run-scoped MCP connection."""

import asyncio
from contextlib import asynccontextmanager, suppress
import os
from pathlib import Path
import shutil
import socket
import sys
from tempfile import TemporaryDirectory


PROJECT = "/workspace"
SOCKET = "/run/wsl-team/deputy.sock"


def review_namespace(workspace, state, deepseek, endpoint, env):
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

    def read_only(source, target=None):
        target = Path(source if target is None else target)
        bindings.append((Path(source).resolve(), target))
        args.extend(["--ro-bind", str(source), str(target)])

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
               Path(os.environ.get("CODEX_HOME") or home / ".codex"), dsh]
    hidden = {workspace / ".env", workspace / ".credentials.yaml"}
    for directory in (p.resolve() for p in private):
        if workspace.is_relative_to(directory):
            raise ValueError("The review workspace is inside a private agent or credentials directory.")
        if directory.is_relative_to(workspace):
            hidden.add(directory)
    inputs = (dsh / ".credentials.yaml", dsh / ".env", workspace / ".env")
    for path in inputs:
        if path.resolve().is_relative_to(workspace):
            hidden.add(path.resolve())

    def project_entries(directory):
        # Compose only the directories containing exclusions. A later creation or
        # atomic replacement at an excluded name must never enter the review.
        for child in sorted(directory.iterdir()):
            if child in hidden:
                continue
            dest = Path(PROJECT) / child.relative_to(workspace)
            if child.is_symlink():
                args.extend(["--symlink", os.readlink(child), str(dest)])
            elif child.is_dir() and any(p.is_relative_to(child) for p in hidden):
                args.extend(["--dir", str(dest)])
                project_entries(child)
            elif child.is_dir() or child.is_file():
                read_only(child, dest)

    args.extend(["--tmpfs", PROJECT])
    project_entries(workspace)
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
    for file in inputs:
        if not file.exists():
            continue
        target = file.resolve()
        if not target.is_file() or target.stat().st_nlink != 1:
            raise ValueError("Credential inputs must be regular files with a single hard link.")
        for source, mount in bindings:
            if target == source:
                raise ValueError("A mounted runtime or profile input aliases a credential file.")
            if target.is_relative_to(source):
                visible = mount / target.relative_to(source)
                if not (dsh.is_relative_to(mount) and visible.is_relative_to(dsh)):
                    covers.add(visible)
    for visible in sorted(covers):
        args.extend(["--ro-bind", "/dev/null", str(visible)])
    args.extend(["--ro-bind", str(endpoint), SOCKET, "--chdir", PROJECT, "--remount-ro", "/", "--"])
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
