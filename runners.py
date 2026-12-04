import asyncio
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, suppress
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp

from board import JOB_TIMEOUT
from review import MountSources, PROJECT, SOCKET, deputy_connection


COMMON_ENV = ("HOME", "USER", "LOGNAME", "SHELL", "PATH", "TERM", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR")
NETWORK_ENV = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE",
    "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)
WORKER_ENV = ("CODEX_HOME", *NETWORK_ENV)
REVIEW_ENV = ("DSH_HOME", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DSH_TELEMETRY_DISABLED")
BROKER_ENV = (*WORKER_ENV, *REVIEW_ENV)


def selected_environment(environment, keys):
    return {key: environment[key] for key in (*COMMON_ENV, *keys) if key in environment}


def paid_worker_environment(environment):
    return selected_environment(environment, WORKER_ENV)


def review_environment(environment):
    env = selected_environment(environment, (*NETWORK_ENV, *REVIEW_ENV))
    home = Path(env.get("HOME") or Path.home()).resolve()
    env["HOME"] = str(home)
    env["DSH_HOME"] = str(Path(env.get("DSH_HOME") or home / ".dsh").expanduser().resolve())
    env["DSH_PERMISSION_MODE"] = "read-only"
    env["TMPDIR"] = "/tmp"
    return env


def stop_process_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        process.poll()  # Reap the leader even while other group members are exiting.
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.025)
    else:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def checked_command(args, check, timeout, *, env=None, pass_fds=(),
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE):
    """Interrupt expensive preparation even in the middle of a single large file."""
    check()
    end = time.monotonic() + timeout
    with subprocess.Popen(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE,
                          env=paid_worker_environment(os.environ) if env is None else env,
                          pass_fds=pass_fds, start_new_session=True) as process:
        try:
            while True:
                check()
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Worker preparation timed out.")
                try:
                    output, errors = process.communicate(timeout=min(0.25, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            stop_process_group(process)
        check()
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args, output, errors)
        return ((output or b"") + errors).decode(errors="replace")


def preparation_git(workspace, *args):
    return ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "core.splitIndex=false", "-c", "submodule.recurse=false", "-C", str(workspace), *args]


def preparation_env():
    return {**selected_environment(os.environ, ("XDG_CONFIG_HOME",)), "PATH": os.defpath,
            "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0"}


def git_command(workspace, *args, check=True):
    return subprocess.run(preparation_git(workspace, *args), check=check, capture_output=True,
                          timeout=15, env=preparation_env())


def checkout_environment(worktree):
    # Forward only conversion rules. Repository URLs, credentials and the user's
    # home configuration are not inputs to the checkout subprocess.
    pattern = (r"^(filter\..*\.(smudge|process|required)|"
               r"core\.(autocrlf|eol|safecrlf|checkroundtripencoding|symlinks|filemode))$")
    settings = git_command(worktree, "config", "--null", "--get-regexp", pattern, check=False)
    if settings.returncode not in (0, 1):
        settings.check_returncode()
    env = {"HOME": "/tmp", "PATH": "/usr/bin:/bin", "GIT_DIR": "/git", "GIT_WORK_TREE": "/checkout",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": "",
           "GIT_TERMINAL_PROMPT": "0", "LANG": "C"}
    records = settings.stdout.rstrip(b"\0").split(b"\0") if settings.stdout else []
    env["GIT_CONFIG_COUNT"] = str(len(records))
    for index, record in enumerate(records):
        key, separator, value = record.partition(b"\n")
        env[f"GIT_CONFIG_KEY_{index}"] = os.fsdecode(key)
        env[f"GIT_CONFIG_VALUE_{index}"] = os.fsdecode(value) if separator else "true"
    return env


def bind_checkout_attributes(worktree, sources, args):
    # Only a user/system setting may select an arbitrary host file. A local
    # repository override cannot grant a checkout filter access to that file.
    configured = git_command(worktree, "config", "--null", "--show-scope", "--path", "--get",
                             "core.attributesFile", check=False)
    if configured.returncode not in (0, 1):
        configured.check_returncode()
    default = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git/attributes"
    path = default
    if configured.returncode == 0:
        scope, raw = configured.stdout.removesuffix(b"\0").split(b"\0", 1)
        path = Path(os.fsdecode(raw))
        if path == Path("/dev/null"):
            path = None
        elif not path.is_absolute() or (scope not in (b"global", b"system") and path != default):
            raise ValueError("Unsupported core.attributesFile for isolated checkout. Use .gitattributes, "
                             "info/attributes, or an absolute attributes file set in user Git configuration.")
    for source, target in ((path, "/git/user-attributes"), (Path("/etc/gitattributes"), "/etc/gitattributes")):
        if source is None:
            continue
        try:
            fd = sources.pin(source)
        except FileNotFoundError:
            continue  # Git treats an absent attributes file as an empty rule set.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular Git attributes file.")
        sources.bind(args, fd, target)


def checkout_objects(worktree, revision, common_fd, sources, check):
    objects = sources.pin("objects", os.O_DIRECTORY | os.O_NOFOLLOW, parent=common_fd)
    if not os.path.lexists(f"/proc/self/fd/{objects}/info/alternates"):
        return objects
    # Export the selected commit and its tree only. External object databases
    # and their local paths never enter the filter namespace.
    staging = Path(sources.enter_context(TemporaryDirectory(prefix="team-objects-")))
    pack = staging / "pack"
    pack.mkdir()
    with TemporaryFile() as names:
        checked_command(preparation_git(worktree, "rev-list", "--objects", "--no-object-names",
                                        "--no-walk", revision), check, 30, env=preparation_env(), stdout=names)
        names.seek(0)
        checked_command(preparation_git(worktree, "pack-objects", str(pack / "pack")), check, 30,
                        env=preparation_env(), stdin=names)
    return sources.pin(staging, os.O_DIRECTORY | os.O_NOFOLLOW)


def checkout_files(worktree, revision, check):
    # The host has already populated the private index without touching files.
    # Filters see Git objects and this index read-only; only the new worktree
    # is writable on the host. Git never runs a checkout against the live tree.
    common = git_command(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout
    admin = git_command(worktree, "rev-parse", "--absolute-git-dir").stdout
    common = Path(os.fsdecode(common.removesuffix(b"\n")))
    admin = Path(os.fsdecode(admin.removesuffix(b"\n")))
    bwrap = shutil.which("bwrap", path=os.defpath)
    if not bwrap:
        raise RuntimeError("Preparing a Git checkout requires bubblewrap.")
    args = [bwrap, "--unshare-all", "--new-session", "--die-with-parent", "--cap-drop", "ALL"]
    for path in ("/usr", "/bin", "/lib", "/lib64", "/etc/alternatives", "/etc/ld.so.cache"):
        if os.path.exists(path):
            args.extend(["--ro-bind", path, path])
    args.extend(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--dir", "/git/refs"])
    with MountSources() as sources, TemporaryFile() as head, TemporaryFile() as config:
        head.write(revision.encode("ascii") + b"\n")
        head.seek(0)
        if len(revision) == 64:
            config.write(b"[core]\nrepositoryformatversion = 1\n[extensions]\nobjectFormat = sha256\n")
            config.seek(0)
        args.extend(["--file", str(head.fileno()), "/git/HEAD", "--file", str(config.fileno()), "/git/config"])
        directory = os.O_DIRECTORY | os.O_NOFOLLOW
        common_fd = sources.pin(common, directory)
        admin_path = admin.relative_to(common)
        if len(admin_path.parts) != 2 or admin_path.parts[0] != "worktrees":
            raise ValueError("Expected a linked Git worktree for checkout.")
        registrations = sources.pin("worktrees", directory, parent=common_fd)
        admin_fd = sources.pin(admin_path.name, directory, parent=registrations)
        sources.bind(args, checkout_objects(worktree, revision, common_fd, sources, check), "/git/objects")
        index_fd = sources.pin("index", os.O_NOFOLLOW, parent=admin_fd)
        if not stat.S_ISREG(os.fstat(index_fd).st_mode):
            raise ValueError("Expected a regular worktree index.")
        sources.bind(args, index_fd, "/git/index")
        try:
            info = sources.pin("info", directory, parent=common_fd)
            attrs = sources.pin("attributes", os.O_NOFOLLOW, parent=info)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(os.fstat(attrs).st_mode):
                raise ValueError("Expected a regular Git attributes file.")
            sources.bind(args, attrs, "/git/info/attributes")
        bind_checkout_attributes(worktree, sources, args)
        destination = sources.pin(worktree, os.O_DIRECTORY | os.O_NOFOLLOW)
        args.extend(["--bind-fd", str(destination), "/checkout", "--remount-ro", "/", "--chdir", "/checkout",
                     "--", *preparation_git("/checkout", "-c", "core.attributesFile=/git/user-attributes",
                                            "checkout-index", "--all")])
        try:
            checked_command(args, check, 30, env=checkout_environment(worktree),
                            pass_fds=(*sources.bind_fds, destination, head.fileno(), config.fileno()))
        except subprocess.CalledProcessError:
            raise RuntimeError("Isolated Git checkout failed. Check local Git objects and required offline filters.") from None


def remove_worktree(workspace, path, ref, revision):
    result = git_command(workspace, "worktree", "remove", "--force", "--force", str(path), check=False)
    if result.returncode:
        registered = git_command(workspace, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0")
        if b"worktree " + os.fsencode(path) in registered or b"branch " + os.fsencode(ref) in registered:
            raise RuntimeError(f"Unable to remove worktree at {path}. Retained {ref} for recovery.")
    if path.exists():
        shutil.rmtree(path)
    git_command(workspace, "update-ref", "-d", ref, revision)


def allocate_worktree(workspace, job_dir, job_id, revision, *, check=lambda: None, rollback=None):
    job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    worktree = job_dir / "worktree"
    if os.path.lexists(worktree):
        raise FileExistsError(worktree)
    branch = f"codex-team/{job_id}"
    ref = f"refs/heads/{branch}"
    check()
    with ExitStack() as undo:
        git_command(workspace, "update-ref", ref, revision, "")
        undo.callback(remove_worktree, workspace, worktree, ref, revision)
        checked_command(preparation_git(workspace, "worktree", "add", "--no-checkout", str(worktree), branch),
                        check, 30, env=preparation_env())
        checked_command(preparation_git(worktree, "read-tree", "--reset", "-i", revision),
                        check, 30, env=preparation_env())
        checkout_files(worktree, revision, check)
        owned = undo.pop_all()
        if rollback is not None:
            rollback.callback(owned.close)
    return worktree


def copy_exclusions(workspace, state):
    patterns = [".git", ".env", ".credentials.yaml"]
    private = [Path(__file__).resolve().parent, state, Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"),
               Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")]

    def anchored(relative):
        # Escape rsync glob metacharacters in user-selected directory names.
        return "/" + "".join("\\" + c if c in "\\*?[" else c for c in relative.as_posix())

    for directory in private:
        if directory is not None:
            directory = directory.resolve()
            if directory != workspace and directory.is_relative_to(workspace):
                patterns.append(anchored(directory.relative_to(workspace)))
    home = Path.home().resolve()
    if home.is_relative_to(workspace):
        home_prefix = "" if home == workspace else anchored(home.relative_to(workspace))
        patterns.append(home_prefix + "/.*")
    return ["--exclude=" + pattern for pattern in patterns]


def writable_workspace(workspace, job_dir, job_id, *, check=lambda: None, rollback=None, state=None):
    check()
    workspace = workspace.resolve()
    head = git_command(workspace, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode == 0:
        return allocate_worktree(workspace, job_dir, job_id, head.stdout.decode().strip(), check=check, rollback=rollback)
    check()
    with ExitStack() as undo:
        parent = job_dir.resolve()
        if parent.is_relative_to(workspace):
            bases = [Path("/var/tmp").resolve(), Path("/tmp").resolve()]
            base = next((p for p in bases if not p.is_relative_to(workspace) and os.access(p, os.W_OK | os.X_OK)), None)
            if base is None:
                raise RuntimeError("No writable location outside this workspace is available for a copy.")
            parent = Path(mkdtemp(prefix=f"codex-team-{job_id}-", dir=base))
            undo.callback(shutil.rmtree, parent)
        else:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        copied = parent / "workspace"
        copied.mkdir(mode=0o700)
        if parent == job_dir.resolve():
            undo.callback(shutil.rmtree, copied)
        checked_command(["rsync", "-rlpt", "--safe-links", "--chmod=Du+rwx,Fu+rw",
                         *copy_exclusions(workspace, state), "--", str(workspace) + "/", str(copied) + "/"],
                        check, JOB_TIMEOUT["worker"])
        owned = undo.pop_all()
        if rollback is not None:
            rollback.callback(owned.close)
    return copied


def worker(board, job, config, job_dir):
    env = paid_worker_environment(os.environ)

    def check():
        if not board.job_is_active(job["id"]):
            raise RuntimeError("The task expired or its collaboration authorization ended.")

    login = checked_command([config["codex"], "login", "status"], check, 15)
    if "logged in using chatgpt" not in login.lower():
        raise RuntimeError("Configure a saved ChatGPT login for the Codex worker.")

    task = (
        "This is a delegated assignment. Complete it in the supplied workspace, then return the result and evidence. "
        "The originating Codex conversation handles integration and any authorized publication. "
        "Handle this assignment yourself.\n\n"
        f"Overall goal: {job['goal']}\n"
        f"Assigned by: {'DeepSeek' if job['actor'] == 'deputy' else 'Codex'}\n"
        f"Task: {job['title']}\n{job['prompt']}"
    )
    result_path = job_dir / "result.txt"
    mode = "workspace-write" if job["writable"] else "read-only"
    args = [
        config["codex"], "exec", "--sandbox", mode, "--ignore-user-config",
        "-c", 'model_provider="openai"', "-c", "agents.enabled=false",
        "-c", 'forced_login_method="chatgpt"', "-c", "sandbox_workspace_write.writable_roots=[]",
        "--skip-git-repo-check", "--ephemeral", "--output-last-message", str(result_path), "-",
    ]
    with ExitStack() as pending, (job_dir / "codex.log").open("wb") as log:
        cwd = Path(job["workspace"])
        check()
        if job["writable"]:
            cwd = writable_workspace(cwd, job_dir, job["id"], check=check, rollback=pending, state=board.state)
        with ExitStack() as running:
            with board.worker_launch(job["id"], cwd if job["writable"] else None):
                process = running.enter_context(subprocess.Popen(
                    args, cwd=cwd, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                    env=env, start_new_session=True,
                ))
                running.callback(stop_process_group, process)
            pending.pop_all()  # The committed job now owns the registered workspace.
            input_data = task.encode()
            while True:
                remaining = job["deadline"] - time.time()
                if remaining <= 0:
                    raise TimeoutError("Codex worker timed out.")
                check()
                try:
                    process.communicate(input_data, timeout=min(2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    input_data = None
            if process.returncode:
                raise RuntimeError(f"Codex worker exited with code {process.returncode}.")
    report = result_path.read_text(encoding="utf-8").strip()
    if not report:
        raise RuntimeError("Codex worker returned an empty report.")
    return report


async def deputy(board, job, config, job_dir, deputy_mcp_args):
    import acp
    from acp.schema import AgentMessageChunk, AllowedOutcome, DeniedOutcome
    from acp.schema import McpServerStdio, RequestPermissionResponse, TextContentBlock, ToolCallStart

    class DeputyClient(acp.Client):
        def __init__(self):
            self.parts = []
            self.announced_calls = {}

        async def session_update(self, session_id, update, **kwargs):
            if isinstance(update, AgentMessageChunk) and isinstance(update.content, TextContentBlock):
                self.parts.append(update.content.text)
            if isinstance(update, ToolCallStart):
                self.announced_calls[session_id, update.tool_call_id] = update.name or update.title

        async def request_permission(self, session_id, tool_call, options, **kwargs):
            tools = {"start_worker", "retry_job", "team_status", "wait_team_result"}
            allowed_names = {"mcp__team_deputy__" + tool for tool in tools}
            name = tool_call.name or self.announced_calls.get((session_id, tool_call.tool_call_id))
            if name in allowed_names:
                allow = next((option for option in options if option.kind == "allow_once"), None)
                if allow is not None:
                    return RequestPermissionResponse(outcome=AllowedOutcome(optionId=allow.option_id))
            deny = next((option for option in options if option.kind == "reject_once"), None)
            outcome = AllowedOutcome(optionId=deny.option_id) if deny else DeniedOutcome()
            return RequestPermissionResponse(outcome=outcome)

    attachment = McpServerStdio(
        name="team_deputy", command="/usr/bin/nc", args=["-N", "-U", SOCKET], env=[],
    )
    prompt = (
        "The live project is mounted read-only at /workspace. Paths in the brief are relative to "
        f"the original project {job['workspace']}. Evaluate the user's goal and the evidence independently. Look for unnecessary complexity, "
        "unsupported assumptions, and missing tests. When a check will resolve a question, dispatch "
        "a Codex worker directly with start_worker. Give each worker a clearly scoped task and describe "
        "the evidence to return. Read-only tasks inspect the current checkout. Implementation tasks get "
        "an isolated workspace based on committed HEAD or a copy of the project files. "
        "Collect the worker reports that bear on your recommendation. "
        "Return your findings, supporting evidence, remaining disagreements, and relevant worker IDs "
        "to the originating Codex conversation for review and integration.\n\n"
        f"User goal: {job['goal']}\n\nReview brief: {job['prompt']}"
    )
    if (Path(job["workspace"]) / ".git").is_file():
        prompt += ("\n\nGit metadata is outside this checkout. Use the scoped diff supplied in the brief. "
                   "If a comparison is necessary and evidence is missing, ask a read-only worker for the "
                   "relevant diff, or report the missing evidence. Do not infer a clean checkout.")
    client = DeputyClient()
    env = review_environment(os.environ)
    broker_env = paid_worker_environment(os.environ)
    broker_env["WSL_TEAM_OWNER"] = job["owner"]

    async def review(endpoint):
        node, entry = config["deepseek"]
        helper = str(Path(__file__).with_name("review-auth.mjs"))
        launcher = str(Path(__file__).with_name("review.py"))
        codex_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        command = [node, helper, entry, job["workspace"], sys.executable, "-I", launcher, job["workspace"],
                   str(board.state), str(endpoint), node, entry, codex_home]
        # Only the trusted launch stages can append their setup diagnostics.
        # The ACP adapter's unfiltered stderr may contain provider or project data.
        launch_env = {**env, "WSL_TEAM_SETUP_LOG": str(job_dir / "runner.log")}
        async with acp.spawn_agent_process(client, *command, cwd="/", env=launch_env,
                                          transport_kwargs={"stderr": subprocess.DEVNULL}) as (agent, _):
            await agent.initialize(protocol_version=1)
            session = await agent.new_session(cwd=PROJECT, mcp_servers=[attachment])
            response = await agent.prompt(session_id=session.session_id, prompt=[TextContentBlock(text=prompt)])
            if response.stop_reason != "end_turn":
                raise RuntimeError(f"DeepSeek stopped with {response.stop_reason}.")

    async with asyncio.timeout(max(1, job["deadline"] - time.time())):
        async with deputy_connection(deputy_mcp_args, broker_env, job_dir) as endpoint:
            if not board.job_is_active(job["id"]):
                raise RuntimeError("Collaboration authorization ended.")
            task = asyncio.create_task(review(endpoint))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=2)
                    if not board.job_is_active(job["id"]):
                        raise RuntimeError("Collaboration authorization ended.")
                await task
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
    report = "".join(client.parts).strip()
    if not report:
        raise RuntimeError("DeepSeek returned an empty report.")
    (job_dir / "result.txt").write_text(report, encoding="utf-8")
    return report
