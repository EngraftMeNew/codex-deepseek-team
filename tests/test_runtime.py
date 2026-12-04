"""Exercise the installed ACP adapter against a loopback-only scripted provider."""

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

from test_approval import ClientSession
if ClientSession is not None:
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import ElicitResult


@contextmanager
def scripted_provider(dsh_home):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.headers.get("x-api-key") != "fixture-only":
                self.send_error(401, "Expected the synthetic DeepSeek credential")
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            n = len(requests)
            tools = {tool["name"] for tool in body["tools"]}
            calls = [
                ("read", {"file_path": "/workspace/source"}),
                ("write", {"file_path": "/workspace/source", "content": "changed"}),
                ("mcp__team_deputy__start_worker", {"title": "fixture child", "task": "Return worker evidence."}),
                ("read", {"file_path": str(dsh_home / ".credentials.yaml")}),
                ("read", {"file_path": str(dsh_home / ".env")}),
                ("read", {"file_path": "/workspace/.env"}),
            ]
            if n <= len(calls):
                name, params = calls[n - 1]
                if name not in tools:
                    self.send_error(400, "Missing expected tool " + name)
                    return
                block = {"type": "tool_use", "id": f"call-{n}", "name": name, "input": params}
                reason = "tool_use"
            else:
                block = {"type": "text", "text": "fixture-review-returned"}
                reason = "end_turn"
            events = [
                {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@unittest.skipUnless(shutil.which("bwrap") and ClientSession, "requires the WSL team runtime")
class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_credential_has_a_safe_diagnostic_in_its_own_runner_log(self):
        from board import Board
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        config = {"codex": "/bin/false", "deepseek": json.loads(runtime.read_text())["deepseek"]}
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            (project / ".env").write_text("UNRELATED_SETTING=fixture-must-stay-private\n")
            for name in ("team.py", "runners.py", "board.py", "review.py", "review-auth.mjs"):
                shutil.copyfile(Path(__file__).resolve().parents[1] / name, root / name)
            (root / "runtime.json").write_text(json.dumps(config))
            board = Board(root / "state")
            job = board.create_approved_run(project, "diagnostic fixture", "")["deputy_id"]
            job_dir = board.state / "jobs" / job
            env = {"HOME": str(root), "PATH": "/usr/bin:/bin", "DSH_HOME": str(root / "profile"),
                   "DEEPSEEK_BASE_URL": "http://127.0.0.1:1", "DSH_TELEMETRY_DISABLED": "1"}
            launch = ("from pathlib import Path; import sys; from team import Board, start_job; "
                      "start_job(Board(Path(sys.argv[1])), sys.argv[2], 'deputy')")
            subprocess.run([sys.executable, "-c", launch, str(board.state), job], cwd=root, env=env,
                           check=True, timeout=5)
            async with asyncio.timeout(12):
                while True:
                    with board.connect() as db:
                        status = db.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()[0]
                    if status == "failed":
                        break
                    await asyncio.sleep(0.05)
            log = (job_dir / "runner.log").read_text()
            self.assertIn("DEEPSEEK_API_KEY is missing", log)
            self.assertNotIn("fixture-must-stay-private", log)

    async def test_dsh_tools_use_read_only_files_and_both_dispatchers_start_clean_workers(self):
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        deepseek = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, scripted_provider(Path(directory) / "dsh-home") as (url, requests):
            root = Path(directory).resolve()
            project = root / "project"
            main = root / "main"
            subprocess.run(["git", "init", "-q", str(main)], check=True)
            (main / "source").write_text("committed source")
            subprocess.run(["git", "-C", str(main), "add", "source"], check=True)
            subprocess.run(["git", "-C", str(main), "-c", "user.name=Fixture", "-c", "user.email=fixture@test.invalid",
                            "commit", "-qm", "initial"], check=True)
            subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "--detach", str(project)], check=True)
            source = project / "source"
            source.write_text("fixture-source-evidence")
            patch_text = subprocess.check_output(
                ["git", "-C", str(project), "diff", "--no-ext-diff", "--no-textconv", "--", "source"], text=True)
            dsh = root / "dsh-home"
            dsh.mkdir()
            canary = "unrelated-private-fixture-value"
            store = dsh / ".credentials.yaml"
            store.write_text(f"version: 1\nrefs:\n  DEEPSEEK_API_KEY: fixture-only\n  OTHER_SERVICE: {canary}\n")
            store.chmod(0o600)
            (dsh / ".env").write_text(f"DEEPSEEK_API_KEY=lower-priority-home\nOTHER_SERVICE={canary}\n")
            (project / ".env").write_text(f"DEEPSEEK_API_KEY=lower-priority-project\nOTHER_SERVICE={canary}\n")
            state = root / "state"
            for name in ("team.py", "runners.py", "board.py", "review.py", "review-auth.mjs"):
                shutil.copyfile(Path(__file__).resolve().parents[1] / name, root / name)
            codex = root / "fixture-codex"
            codex.write_text("""#!/usr/bin/python3
import os, sys
from pathlib import Path
assert {'DEEPSEEK_API_KEY', 'DSH_HOME', 'DEEPSEEK_BASE_URL', 'OPENAI_API_KEY', 'OTHER_SECRET'}.isdisjoint(os.environ)
assert os.environ['CODEX_HOME'].endswith('/codex-home')
if sys.argv[1:] == ['login', 'status']:
    print('Logged in using ChatGPT')
else:
    sys.stdin.read()
    Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('fixture-worker-returned')
""")
            codex.chmod(0o700)
            (root / "runtime.json").write_text(json.dumps({"codex": str(codex), "deepseek": deepseek}))
            env = {"HOME": str(root), "PATH": "/usr/bin:/bin", "DSH_HOME": str(root / "dsh-home"),
                   "CODEX_HOME": str(root / "codex-home"), "DEEPSEEK_API_KEY": "lower-priority-export",
                   "DEEPSEEK_BASE_URL": url, "DSH_TELEMETRY_DISABLED": "1", "OTHER_SECRET": "fixture-only"}
            options = StdioServerParameters(command=sys.executable, env=env,
                    args=[str(root / "team.py"), "--state", str(state), "mcp", str(root), "lead"])

            approvals = []
            async def approve(_context, params):
                approvals.append(params.message)
                return ElicitResult(action="accept", content={"choice": "启用外部协作"})

            async with stdio_client(options) as streams, ClientSession(*streams, elicitation_callback=approve) as client:
                await client.initialize()
                async def call(name, **args):
                    result = await client.call_tool(name, args)
                    self.assertFalse(result.isError, result.content)
                    return result.structuredContent or json.loads(result.content[0].text)
                broad = await call("start_deputy", goal="fixture")
                self.assertEqual((broad["enabled"], broad["status"]), (False, "project_directory_required"))
                outside = await call("start_deputy", goal="fixture", project_dir="..")
                self.assertFalse(outside["enabled"])
                self.assertEqual(approvals, [])
                run = await call("start_deputy", goal="fixture", project_dir=project.name,
                                 brief="Test file access and worker dispatch.", git_diff=patch_text)
                rid = run["run_id"]
                self.assertEqual(len(approvals), 1)
                self.assertIn(f"工作目录 {project}\n", approvals[0])
                await call("start_worker", run_id=rid, title="direct", task="Check direct dispatch.")
                async with asyncio.timeout(35):
                    while True:
                        status = await call("wait_team_result", run_id=rid, seconds=5)
                        if status["ready"]:
                            break
                logs = [p.read_text()[-1500:] for p in state.glob("jobs/*/runner.log")]
                self.assertEqual(status["run"]["workspace"], str(project))
                self.assertTrue(all(j["status"] == "succeeded" for j in status["jobs"]), logs)
                self.assertCountEqual([(j["kind"], j["actor"], j["result"]) for j in status["jobs"]], [
                    ("worker", "lead", "fixture-worker-returned"),
                    ("worker", "deputy", "fixture-worker-returned"),
                    ("deputy", "lead", "fixture-review-returned")])
                self.assertTrue((await call("close_collaboration", run_id=rid))["closed"])
            self.assertEqual(source.read_text(), "fixture-source-evidence")
            self.assertEqual(len(requests), 7)
            self.assertFalse(any(canary in json.dumps(req) for req in requests),
                             "An unrelated synthetic credential reached the model.")
            self.assertFalse(any(canary in p.read_text() for p in state.glob("jobs/*/*.log")))
            prompts = [b.get("text", "") for m in requests[0]["messages"] if isinstance(m["content"], list)
                       for b in m["content"] if b.get("type") == "text"]
            self.assertTrue(any(patch_text.rstrip() in prompt for prompt in prompts))
            last_messages = requests[-1]["messages"]
            results = {b["tool_use_id"]: b for msg in last_messages if isinstance(msg["content"], list)
                       for b in msg["content"] if b.get("type") == "tool_result"}
            self.assertIn("fixture-source-evidence", json.dumps(results["call-1"]))
            self.assertTrue(results["call-2"].get("is_error"), results["call-2"])
            self.assertRegex(json.dumps(results["call-2"]).lower(), r"denied|reject|read.only|permission|sandbox")
            self.assertIn("job_id", json.dumps(results["call-3"]))
