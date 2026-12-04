import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import traceback

from board import Board, LEASE_SECONDS, TERMINAL, required_text
from runners import BROKER_ENV, deputy, paid_worker_environment, selected_environment, worker


ROOT = Path(__file__).resolve().parent


def runtime_config():
    return json.loads((ROOT / "runtime.json").read_text(encoding="utf-8"))


def mcp_args(state, workspace, role, run_id=None):
    args = [str(Path(__file__).resolve()), "--state", str(state), "mcp", str(workspace), role]
    if run_id:
        args.extend(["--run-id", run_id])
    return args


def start_job(board, job_id, kind):
    job_dir = board.state / "jobs" / job_id
    args = [sys.executable, str(Path(__file__).resolve()), "--state", str(board.state),
            "run-job", job_id]
    try:
        job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = (paid_worker_environment(os.environ) if kind == "worker"
               else selected_environment(os.environ, BROKER_ENV))
        with (job_dir / "runner.log").open("ab") as log:
            subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True, env=env)
    except OSError:
        board.note_launch_failure(job_id)
        raise


def run_job(board, job_id):
    job = board.claim(job_id)
    if job is None:
        return
    job_dir = board.state / "jobs" / job_id
    try:
        config = runtime_config()
        if job["kind"] == "deputy":
            args = mcp_args(board.state, job["workspace"], "deputy", job["run_id"])
            report = asyncio.run(deputy(board, job, config, job_dir, args))
        else:
            report = worker(board, job, config, job_dir)
    except Exception as error:
        traceback.print_exc()
        board.finish(
            job_id, "failed",
            f"{job['kind'].capitalize()} failed ({type(error).__name__}). Details: {job_dir}",
        )
    else:
        board.finish(job_id, "succeeded", report)


def serve_mcp(board, workspace, role, fixed_run):
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.shared.exceptions import McpError

    if role == "deputy":
        board.snapshot(fixed_run, workspace)
    instructions = (
        "Handle routine tasks in the current Codex session. Investigate first. Propose external "
        "collaboration only if an independent check can resolve a concrete uncertainty, conflicting "
        "evidence, or a costly decision, or if the user requests it. Explain what the reviewer can verify. "
        "This tool asks the user directly and starts a background DeepSeek review only upon approval. "
        "Use the approval for the current task. Choose as many further DeepSeek reviews and Codex "
        "workers as the evidence calls for. Use retry_job with a failed attempt ID for transient errors. "
        "Close the collaboration after the jobs finish. "
        "The current conversation makes the final decisions. "
        "When the user declines or cancels, continue the current task in Codex alone."
        if role == "lead" else
        "These tools are scoped to the current collaboration. Dispatch verification or implementation "
        "tasks directly, retry a failed worker with retry_job when warranted, assess the results, and "
        "report your findings to the originating Codex conversation."
    )
    active = False
    approval_request = 0
    run_directories = {}

    @asynccontextmanager
    async def lifespan(_server):
        async def heartbeat():
            nonlocal active
            while True:
                await asyncio.sleep(LEASE_SECONDS / 4)
                if active:
                    try:
                        active = board.renew_owner()
                    except sqlite3.OperationalError:
                        # The transaction did not renew anything. The next tick still
                        # checks the original deadline, including on the next grant.
                        print("Could not renew the collaboration lease; will check again.", file=sys.stderr, flush=True)

        beat = asyncio.create_task(heartbeat()) if role == "lead" else None
        try:
            yield {}
        finally:
            if beat:
                beat.cancel()
                try:
                    with suppress(asyncio.CancelledError):
                        await beat
                finally:
                    if active:
                        board.disconnect_owner()

    server = FastMCP("wsl_team", instructions=instructions, log_level="WARNING", lifespan=lifespan)

    def scoped_run(run_id):
        if role == "deputy":
            if run_id and run_id != fixed_run:
                raise ValueError("Deputy tools are bound to one run.")
            return fixed_run
        if not run_id:
            raise ValueError("Specify the run ID returned by start_deputy.")
        return run_id

    def review_brief(text, git_diff):
        if git_diff:
            return f"{text}\n\nGit diff selected by the originating Codex session:\n{git_diff}"
        return text

    def run_directory(run_id):
        # The deputy's MCP instance is already rooted in its approved run.
        return run_directories.get(run_id, workspace)

    if role == "lead":
        @server.tool(title="启用外部协作")
        async def start_deputy(ctx: Context, goal: str, brief: str = "", git_diff: str = "",
                               project_dir: str = "") -> dict:
            """Request consent for review of a project. Set project_dir to the project or Git root
            inside the session workspace when starting from a parent directory such as home.
            For a diff-based review in a Git linked worktree,
            pass the relevant staged or unstaged diff in git_diff after checking it for sensitive content."""
            nonlocal active, approval_request
            goal = required_text(goal, "goal")
            brief = brief.strip()
            approval_request += 1
            current_request = approval_request
            if active:
                board.disconnect_owner()
                active = False
            project = (workspace / Path(project_dir).expanduser()).resolve() if project_dir else workspace
            if (not project.is_relative_to(workspace) or not project.is_dir()
                    or Path.home().resolve().is_relative_to(project)
                    or (project_dir and project_root(project) != project)):
                return {"enabled": False, "status": "project_directory_required",
                        "message": "Select a project directory within this session using project_dir. "
                                   "For a Git project, select its repository root."}
            enable = "启用外部协作"
            schema = {
                "type": "object",
                "properties": {"choice": {
                    "type": "string",
                    "title": "本次任务",
                    "enum": ["只用 Codex", enable],
                }},
                "required": ["choice"],
            }
            question = f"独立复核的问题 {brief[:800]}\n" if brief else ""
            attachment = "将向复核进程提供主会话选取的 Git 差异。\n" if git_diff else ""
            prompt = (
                "本次任务是否启用 DeepSeek 和外部 Codex 执行代理？\n\n"
                f"工作目录 {project}\n"
                f"任务 {goal[:600]}\n{question}{attachment}\n"
                "DeepSeek 将只读查看项目，并使用自己的 API 额度。确认后，本次任务可按需追加复核和执行代理。"
                "需要修改的执行任务使用独立工作区。"
            )
            try:
                answer = await ctx.session.elicit_form(prompt, schema, ctx.request_id)
            except McpError:
                return {"enabled": False, "status": "approval_unavailable"}
            if current_request != approval_request:
                return {"enabled": False, "status": "approval_superseded"}
            metadata = answer.model_dump(by_alias=True).get("_meta") or {}
            if (answer.action != "accept" or (answer.content or {}).get("choice") != enable
                    or metadata.get("approvals_reviewer") == "auto_review"):
                return {"enabled": False, "status": "approval_not_granted"}
            run = board.create_approved_run(project, goal, review_brief(brief, git_diff))
            run_directories[run["id"]] = project
            try:
                start_job(board, run["deputy_id"], "deputy")
            except Exception:
                board.failed_start(run["id"], project, run["deputy_id"])
                return {"enabled": False, "status": "launch_failed", "run_id": run["id"], "deputy_id": run["deputy_id"]}
            active = True
            return {"enabled": True, "run_id": run["id"], "deputy_id": run["deputy_id"]}

        @server.tool()
        def start_deepseek_review(run_id: str, title: str, task: str, git_diff: str = "") -> dict:
            """Start another approved review. For linked worktrees, supply the scoped Git diff when relevant."""
            run_id = scoped_run(run_id)
            task = required_text(task, "task")
            job = board.submit_review(run_id, run_directory(run_id), title, review_brief(task, git_diff))
            if job["needs_launch"]:
                start_job(board, job["id"], "deputy")
            return {"run_id": run_id, "job_id": job["id"], "created": job["created"]}

        @server.tool()
        def close_collaboration(run_id: str, cancel_running: bool = False) -> dict:
            """Close a finished task, or revoke immediately and stop pending work with cancel_running."""
            run_id = scoped_run(run_id)
            return {"run_id": run_id, "closed": board.close_run(run_id, run_directory(run_id), cancel_running)}

    @server.tool()
    def start_worker(title: str, task: str, writable: bool = False, run_id: str = "") -> dict:
        """Dispatch a Codex worker in an approved collaboration. Writable tasks get an isolated workspace."""
        run_id = scoped_run(run_id)
        job = board.submit_worker(run_id, run_directory(run_id), role, title, task, writable)
        if job["needs_launch"]:
            start_job(board, job["id"], "worker")
        return {"run_id": run_id, "job_id": job["id"], "created": job["created"]}

    @server.tool()
    def retry_job(job_id: str, run_id: str = "") -> dict:
        """Explicitly retry one failed attempt. Repeating the same parent ID returns its same child."""
        run_id = scoped_run(run_id)
        job = board.retry_job(run_id, run_directory(run_id), role, job_id)
        if job["needs_launch"]:
            start_job(board, job["id"], job["kind"])
        return {"run_id": run_id, "job_id": job["id"], "retry_of": job_id, "created": job["created"]}

    @server.tool()
    def team_status(run_id: str = "") -> dict:
        """Read this run's assignments, progress, worktree paths and finished reports."""
        run_id = scoped_run(run_id)
        return board.snapshot(run_id, run_directory(run_id))

    @server.tool()
    async def wait_team_result(job_id: str = "", run_id: str = "", seconds: int = 20) -> dict:
        """Wait at most 30 seconds for a job or a run. The deputy should pass the worker's job ID."""
        run_id = scoped_run(run_id)
        if role == "deputy" and not job_id:
            raise ValueError("The deputy must name a worker job to wait for.")
        deadline = time.monotonic() + max(0, min(seconds, 30))
        while True:
            status = board.snapshot(run_id, run_directory(run_id))
            if job_id:
                jobs = [job for job in status["jobs"] if job["id"] == job_id]
                if not jobs or (role == "deputy" and jobs[0]["kind"] != "worker"):
                    raise ValueError("The requested job is outside this wait scope.")
                status["jobs"] = jobs
            if all(job["status"] in TERMINAL for job in status["jobs"]):
                return {"ready": True, **status}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"ready": False, **status}
            await asyncio.sleep(min(1, remaining))

    server.run(transport="stdio")


def project_root(cwd=None):
    cwd = (cwd or Path.cwd()).resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
        check=False, timeout=10, cwd=cwd, env=paid_worker_environment(os.environ),
    )
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else cwd


def launch_workspace(codex_args):
    cwd = Path.cwd()
    args = iter(codex_args)
    for arg in args:
        if arg == "--":
            break
        if arg == "--worktree":
            raise SystemExit("For a team session, start team-codex from the prepared worktree.")
        if arg in ("-C", "--cd"):
            value = next(args, "")
        elif arg.startswith("--cd="):
            value = arg.removeprefix("--cd=")
        elif arg.startswith("-C"):
            value = arg.removeprefix("-C").removeprefix("=")
        else:
            continue
        if value:
            cwd = Path(value).expanduser()
    return project_root(cwd)


def launch(state, codex_args):
    config = runtime_config()
    workspace = launch_workspace(codex_args)
    key = "mcp_servers.wsl_team"
    args = mcp_args(state, workspace, "lead")
    overrides = [
        "-c", f"{key}.command={json.dumps(sys.executable, ensure_ascii=False)}",
        "-c", f"{key}.args={json.dumps(args, ensure_ascii=False)}",
        "-c", f"{key}.env_vars={json.dumps(BROKER_ENV)}",
        "-c", f"{key}.tool_timeout_sec=900",
    ]
    command = [config["codex"], *overrides, *codex_args]
    # The interactive login owns the environment used to start its trusted MCP server.
    env = {k: v for k, v in os.environ.items() if k not in {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"}}
    os.execvpe(command[0], command, env)


def main():
    os.umask(0o077)
    default_state = os.environ.get("TEAM_STATE_DIR", str(ROOT / ".state"))
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, default=Path(default_state))
    commands = parser.add_subparsers(dest="command", required=True)
    launcher = commands.add_parser("launch", add_help=False)
    launcher.add_argument("args", nargs=argparse.REMAINDER)
    job = commands.add_parser("run-job")
    job.add_argument("job_id")
    server = commands.add_parser("mcp")
    server.add_argument("workspace", type=Path)
    server.add_argument("role", choices=("lead", "deputy"))
    server.add_argument("--run-id")
    show = commands.add_parser("status")
    show.add_argument("run_id")
    args = parser.parse_args()
    state = args.state.expanduser().resolve()
    if args.command == "launch":
        codex_args = args.args[1:] if args.args[:1] == ["--"] else args.args
        launch(state, codex_args)
        return
    if args.command == "mcp":
        owner = None
        if args.role == "deputy":
            owner = os.environ.pop("WSL_TEAM_OWNER", None)
            if not owner or args.run_id is None:
                parser.error("The deputy requires its originating session and run.")
        board = Board(state, owner=owner)
        workspace = project_root(args.workspace) if args.role == "lead" else args.workspace.resolve()
        serve_mcp(board, workspace, args.role, args.run_id)
    elif args.command == "run-job":
        run_job(Board(state), args.job_id)
    elif args.command == "status":
        print(json.dumps(Board(state).snapshot(args.run_id, project_root(), local_operator=True),
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
