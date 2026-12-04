"""Install the user-level MCP registration and setup skill without copying credentials."""
import asyncio
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

if sys.version_info < (3, 11):
    raise SystemExit("需要 Python 3.11 或更新版本。")
import tomllib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from review import MountSources
from runners import BROKER_ENV

SERVER = "wsl_team"
SKILL = "setup-codex-deepseek-team"
SKILL_SOURCE = ROOT / ".agents" / "skills" / SKILL
CONFIG_MARKS = ("# wsl-team:begin", "# wsl-team:end")
RULE_MARKS = ("<!-- wsl-team:begin -->", "<!-- wsl-team:end -->")


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def capture(args, timeout=15, *, pass_fds=()):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False, pass_fds=pass_fds)


def runtime_paths():
    for name in ("node", "npm", "git", "rsync", "codex"):
        if not shutil.which(name):
            raise ValueError(f"PATH 中找不到 {name}，请按 README 安装或启用它。")
    probe = capture(["node", "-p", "JSON.stringify([process.versions.node,process.execPath,typeof process.execve])"])
    if probe.returncode:
        raise ValueError("无法运行 Node.js。")
    version, node, execve = json.loads(probe.stdout)
    if tuple(map(int, version.split("-")[0].split("."))) < (24, 9, 0) or execve != "function":
        raise ValueError("DSH 需要 Node.js 24.9.0 及以上，且支持 process.execve。")
    entry = ROOT / "runtime/node_modules/.bin/dsh"
    return {"codex": os.path.abspath(shutil.which("codex")), "deepseek": [node, str(entry)]}


def preflight():
    if sys.platform != "linux":
        raise ValueError("请从 Linux 或 WSL2 的 Linux 终端安装。")
    paths = runtime_paths()
    if not Path("/usr/bin/nc").is_file():
        raise ValueError("需要 /usr/bin/nc（netcat-openbsd）。")
    nc = capture(["/usr/bin/nc", "-h"])
    if not all(flag in nc.stderr + nc.stdout for flag in ("-N", "-U")):
        raise ValueError("需要支持 -N 和 -U 的 netcat-openbsd。")
    bwrap = shutil.which("bwrap", path=os.defpath)
    if not bwrap:
        raise ValueError("请安装 bubblewrap。")
    with TemporaryDirectory() as scratch, MountSources() as sources:
        root_fd = sources.pin("/", os.O_DIRECTORY)
        scratch_fd = sources.pin(scratch, os.O_DIRECTORY)
        probe = capture([bwrap, "--unshare-all", "--die-with-parent", "--cap-drop", "ALL",
                         "--ro-bind-fd", str(root_fd), "/", "--bind-fd", str(scratch_fd), scratch,
                         "--proc", "/proc", "--dev", "/dev", "--", "/bin/true"],
                        pass_fds=(root_fd, scratch_fd))
    if probe.returncode:
        raise ValueError("请检查 bubblewrap 的 --ro-bind-fd、--bind-fd 以及用户和网络命名空间支持。")
    flags = capture([paths["codex"], "exec", "--help"])
    if flags.returncode or any(f not in flags.stdout for f in ("--ignore-user-config", "--ephemeral", "--output-last-message")):
        raise ValueError("Codex CLI 缺少需要的 exec 选项，请使用 README 中的已验证版本。")
    return paths


def read(path):
    return path.read_bytes().decode("utf-8") if path.exists() else ""


def replace_section(text, marks, block):
    lines = text.splitlines(keepends=True)
    indexes = [[i for i, line in enumerate(lines) if line.rstrip("\r\n") == mark] for mark in marks]
    if indexes != [[], []]:
        if any(len(group) != 1 for group in indexes) or indexes[0][0] >= indexes[1][0]:
            raise ValueError("发现不完整或重复的 wsl-team 管理标记，请修复后重试。")
        start, end = indexes[0][0], indexes[1][0]
        return "".join(lines[:start]) + block + "".join(lines[end + 1:])
    if not block:
        return text
    return text + ("\n" if text and not text.endswith("\n") else "") + block


def write_private(path, data):
    if read(path) == data:
        return
    # Keep dotfile-manager symlinks and replace their target atomically.
    dest = path.resolve()
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("wb", dir=dest.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data.encode("utf-8"))
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            temp.replace(dest)
        finally:
            temp.unlink(missing_ok=True)


def server_block():
    registration = {"command": str(ROOT / ".venv/bin/python"), "args": [str(ROOT / "team.py"), "mcp", ".", "lead"],
                    "env_vars": list(BROKER_ENV), "tool_timeout_sec": 900}
    fields = [f"{name} = {json.dumps(value, ensure_ascii=False)}" for name, value in registration.items()]
    return "\n".join([CONFIG_MARKS[0], f"[mcp_servers.{SERVER}]", *fields, CONFIG_MARKS[1], ""])


def registration_changes(install):
    home = codex_home()
    config = home / "config.toml"
    original = read(config)
    stripped = replace_section(original, CONFIG_MARKS, "")
    existing = tomllib.loads(original).get("mcp_servers", {}).get(SERVER)
    unmanaged = SERVER in tomllib.loads(stripped).get("mcp_servers", {})
    if unmanaged and install:
        raise ValueError("已有手动注册的 wsl_team。请先核对并迁移该条配置，再运行安装。")
    if stripped != original and (not isinstance(existing, dict) or
            existing.get("args", [])[:1] != [str(ROOT / "team.py")]):
        raise ValueError("现有 wsl_team 属于另一份安装。请先从原安装目录运行 --uninstall。")
    configured = replace_section(original, CONFIG_MARKS, server_block() if install else "")
    tomllib.loads(configured)
    changes = {config: configured}
    rules = home / "AGENTS.md"
    override = home / "AGENTS.override.md"
    effective = override if read(override).strip() else rules
    template = (ROOT / "templates/AGENTS.md").read_text(encoding="utf-8") if install else ""
    for path in (rules, override):
        changes[path] = replace_section(read(path), RULE_MARKS, template if path == effective else "")
    return changes


def skill_path():
    return Path.home() / ".agents" / "skills" / SKILL


def skill_state(install):
    link = skill_path()
    if not os.path.lexists(link):
        return "missing"
    if link.is_symlink() and link.resolve() == SKILL_SOURCE:
        return "linked"
    doc = link / "SKILL.md"
    if link.is_dir() and not link.is_symlink() and doc.is_file() and doc.read_bytes() == (SKILL_SOURCE / "SKILL.md").read_bytes():
        return "copy"
    if install:
        raise ValueError(f"{link} 已有其他版本的 skill，请先核对其内容并迁移。")
    return "foreign"


@contextmanager
def configuration_lock():
    home = codex_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(home, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def configure(install):
    with configuration_lock():
        changes = registration_changes(install)
        skill = skill_state(install)
        if install:
            paths = runtime_paths()
            if not Path(paths["deepseek"][1]).is_file() or not (ROOT / ".venv/bin/python").is_file():
                raise ValueError("运行时未安装完整，请运行 bash scripts/install.sh。")
            write_private(ROOT / "runtime.json", json.dumps(paths, indent=2) + "\n")
        link = skill_path()
        if install and skill == "missing":
            link.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            link.symlink_to(SKILL_SOURCE, target_is_directory=True)
        for path, data in changes.items():
            write_private(path, data)
        if not install and skill == "linked":
            link.unlink()


async def check_mcp():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with TemporaryDirectory() as directory:
        args = [str(ROOT / "team.py"), "--state", str(Path(directory) / "state"), "mcp", directory, "lead"]
        p = StdioServerParameters(command=str(ROOT / ".venv/bin/python"), args=args)
        async with stdio_client(p) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            expected = {"start_deputy", "start_deepseek_review", "start_worker", "retry_job",
                        "team_status", "wait_team_result", "close_collaboration"}
            if not expected.issubset(tools):
                raise ValueError("协作 MCP 返回的工具不完整。")


def doctor():
    current = preflight()
    config = ROOT / "runtime.json"
    if not config.is_file() or json.loads(read(config)) != current or not Path(current["deepseek"][1]).is_file():
        raise ValueError("运行时路径已改变或安装不完整，请重新执行安装脚本。")
    if skill_state(True) == "missing" or any(read(p) != data for p, data in registration_changes(True).items()):
        raise ValueError("全局入口或 skill 缺失，请重新执行安装脚本。")
    registration = capture([current["codex"], "mcp", "get", SERVER, "--json"])
    if registration.returncode:
        raise ValueError("原生 Codex 未加载 wsl_team，请检查 CODEX_HOME 和 Codex 配置。")
    transport = json.loads(registration.stdout)
    if not transport.get("enabled") or transport.get("transport", {}).get("args") != [str(ROOT / "team.py"), "mcp", ".", "lead"]:
        raise ValueError("原生 Codex 中的 wsl_team 未启用或路径与本次安装不符。")
    asyncio.run(asyncio.wait_for(check_mcp(), 25))
    login = capture([current["codex"], "login", "status"])
    signed_in = "logged in using chatgpt" in (login.stdout + login.stderr).lower()
    print("通过：Linux 隔离、运行时、全局规则、skill 和 MCP 工具。")
    print("ChatGPT 登录已就绪。" if signed_in else "使用外部 Codex 执行代理前，请运行 codex login 并选择 ChatGPT。")


def main():
    os.umask(0o077)
    action = sys.argv[1:] or ["check"]
    if action == ["doctor"]:
        python = ROOT / ".venv/bin/python"
        if not python.is_file():
            raise ValueError("请先运行 bash scripts/install.sh。")
        if Path(sys.prefix) != ROOT / ".venv":
            os.execv(str(python), [str(python), __file__, "doctor"])
        doctor()
    elif action in (["register"], ["uninstall"]):
        configure(action == ["register"])
        print("安装完成。在项目目录新开 codex 即可。" if action == ["register"] else "已移除本安装的全局入口、协作规则和 skill 链接。")
    elif action == ["check"]:
        preflight()
        registration_changes(True)
        skill_state(True)
        print("环境与全局配置预检通过。")
    else:
        raise ValueError("未知的安装操作。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.TimeoutExpired, TimeoutError) as exc:
        sys.exit(f"安装检查失败：{exc}")
