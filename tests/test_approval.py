import asyncio
import json
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import ElicitResult
except ModuleNotFoundError:
    ClientSession = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from board import Board
import team


def run_harness(state, workspace, mode=""):
    if mode == "renewal-error":
        team.LEASE_SECONDS = 0.2  # shorten only the heartbeat interval
        renew = Board.renew_owner

        def flaky(board):
            if not (state / "transient").exists():
                (state / "transient").touch()
                raise sqlite3.OperationalError("temporary fixture database error")
            renewed = renew(board)
            if renewed:
                (state / "renewed").touch()
            return renewed

        Board.renew_owner = flaky

    def record_launch(board, job_id, kind):
        with (state / "launches.txt").open("a", encoding="utf-8") as output:
            output.write(f"{job_id}\n")

    if mode == "fail-launch":
        with patch("team.subprocess.Popen", side_effect=OSError("fixture launch failure")):
            team.serve_mcp(Board(state), workspace, "lead", None)
    else:
        team.start_job = record_launch
        team.serve_mcp(Board(state), workspace, "lead", None)


@unittest.skipIf(ClientSession is None, "requires the project's MCP environment")
class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "repo"
        self.workspace.mkdir()
        self.state = self.root / "state"
        self.questions = []

    async def action(self, action, choice=None, dispatch_more=False, auto_review=False):
        options = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).resolve()), "--harness", str(self.state), str(self.workspace)],
        )

        async def decide(context, params):
            self.questions.append(params.message)
            self.assertFalse((self.state / "launches.txt").exists())
            return ElicitResult(
                action=action, content={"choice": choice} if choice else None,
                _meta={"approvals_reviewer": "auto_review"} if auto_review else None,
            )

        async with stdio_client(options) as (reader, writer):
            async with ClientSession(reader, writer, elicitation_callback=decide) as client:
                await client.initialize()
                result = await client.call_tool("start_deputy", {"goal": "Review the implementation",
                                                                 "brief": "Check two conflicting results."})
                self.assertFalse(result.isError, result.content)
                payload = result.structuredContent or json.loads(result.content[0].text)
                if dispatch_more:
                    run_id = payload["run_id"]
                    for name in ("API checks", "Testing gaps"):
                        sent = await client.call_tool(
                            "start_deepseek_review",
                            {"run_id": run_id, "title": name, "task": "Check " + name},
                        )
                        self.assertFalse(sent.isError, sent.content)
                    sent = await client.call_tool(
                        "start_worker",
                        {"run_id": run_id, "title": "Compile", "task": "Check the build"},
                    )
                    self.assertFalse(sent.isError, sent.content)
                return payload

    async def test_decline_does_not_start_a_job(self):
        result = await self.action("decline")
        self.assertFalse(result["enabled"])
        self.assertEqual(len(self.questions), 1)
        self.assertIn(str(self.workspace), self.questions[0])
        self.assertFalse((self.state / "launches.txt").exists())
        with Board(self.state).connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)

    async def test_a_form_accept_without_selecting_collaboration_still_blocks(self):
        result = await self.action("accept", "只用 Codex")
        self.assertFalse(result["enabled"])
        self.assertFalse((self.state / "launches.txt").exists())

    async def test_auto_review_does_not_grant_user_approval(self):
        result = await self.action("accept", "启用外部协作", auto_review=True)
        self.assertFalse(result["enabled"])
        self.assertFalse((self.state / "launches.txt").exists())

    async def test_declining_a_new_task_ends_the_previous_tasks_grant(self):
        options = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).resolve()), "--harness", str(self.state), str(self.workspace)])
        choices = iter(["启用外部协作", "只用 Codex"])

        async def decide(_context, _params):
            return ElicitResult(action="accept", content={"choice": next(choices)})

        async with stdio_client(options) as streams, ClientSession(*streams, elicitation_callback=decide) as client:
            await client.initialize()
            first = await client.call_tool("start_deputy", {"goal": "first"})
            run = (first.structuredContent or json.loads(first.content[0].text))["run_id"]
            next_task = await client.call_tool("start_deputy", {"goal": "second"})
            self.assertFalse((next_task.structuredContent or json.loads(next_task.content[0].text))["enabled"])
            denied = await client.call_tool("start_worker", {"run_id": run, "title": "stale", "task": "stale"})
            self.assertTrue(denied.isError)
        self.assertEqual(len((self.state / "launches.txt").read_text().splitlines()), 1)

    async def test_initial_launch_failure_immediately_closes_grant_and_returns_failure_ids(self):
        options = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).resolve()), "--harness", str(self.state), str(self.workspace), "fail-launch"])
        async def approve(_context, _params):
            return ElicitResult(action="accept", content={"choice": "启用外部协作"})
        async with stdio_client(options) as streams, ClientSession(*streams, elicitation_callback=approve) as client:
            await client.initialize()
            result = await client.call_tool("start_deputy", {"goal": "fail at Popen"})
            self.assertFalse(result.isError, result.content)
            payload = result.structuredContent or json.loads(result.content[0].text)
            self.assertEqual((payload["enabled"], payload["status"]), (False, "launch_failed"))
            with Board(self.state).connect() as db:
                self.assertIsNotNone(db.execute("SELECT closed_at FROM run_approvals WHERE run_id=?",
                                                (payload["run_id"],)).fetchone()[0])
                row = db.execute("SELECT status,result FROM jobs WHERE id=?", (payload["deputy_id"],)).fetchone()
                self.assertEqual(row[0], "failed")
                self.assertIn("launch", row[1].lower())
            denied = await client.call_tool("start_worker", {"run_id": payload["run_id"], "title": "x", "task": "x"})
            self.assertTrue(denied.isError)

    async def test_the_same_connection_renews_after_a_transient_database_error(self):
        options = StdioServerParameters(command=sys.executable,
            args=[str(Path(__file__).resolve()), "--harness", str(self.state), str(self.workspace), "renewal-error"])

        async def approve(_context, _params):
            return ElicitResult(action="accept", content={"choice": "启用外部协作"})

        async def wait_for_file(name):
            async with asyncio.timeout(3):
                while not (self.state / name).exists():
                    await asyncio.sleep(0.02)

        async with stdio_client(options) as streams, ClientSession(*streams, elicitation_callback=approve) as client:
            await client.initialize()
            first = await client.call_tool("start_deputy", {"goal": "first"})
            self.assertFalse(first.isError, first.content)
            rid = (first.structuredContent or json.loads(first.content[0].text))["run_id"]
            await wait_for_file("transient")
            await wait_for_file("renewed")
            with Board(self.state).connect() as db:
                db.execute("UPDATE run_approvals SET lease_until=0 WHERE run_id=?", (rid,))
            denied = await client.call_tool("start_worker", {"run_id": rid, "title": "late", "task": "late"})
            self.assertTrue(denied.isError)
            (self.state / "renewed").unlink()
            second = await client.call_tool("start_deputy", {"goal": "second"})
            self.assertFalse(second.isError, second.content)
            self.assertNotEqual((second.structuredContent or json.loads(second.content[0].text))["run_id"], rid)
            await wait_for_file("renewed")

    async def test_retry_tool_starts_a_distinct_attempt_once_for_the_same_failed_id(self):
        options = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).resolve()), "--harness", str(self.state), str(self.workspace)])
        async def approve(_context, _params):
            return ElicitResult(action="accept", content={"choice": "启用外部协作"})
        async with stdio_client(options) as streams, ClientSession(*streams, elicitation_callback=approve) as client:
            await client.initialize()
            async def call(name, **args):
                result = await client.call_tool(name, args)
                self.assertFalse(result.isError, result.content)
                return result.structuredContent or json.loads(result.content[0].text)
            rid = (await call("start_deputy", goal="retry fixture"))["run_id"]
            first = (await call("start_worker", run_id=rid, title="build", task="check build"))["job_id"]
            board = Board(self.state)
            board.finish(first, "failed", "one-time failure")
            second = await call("retry_job", run_id=rid, job_id=first)
            self.assertTrue(second["created"])
            self.assertEqual(second["retry_of"], first)
            self.assertNotEqual(second["job_id"], first)
            board.claim(second["job_id"])
            duplicate = await call("retry_job", run_id=rid, job_id=first)
            self.assertFalse(duplicate["created"])
            self.assertEqual(duplicate["job_id"], second["job_id"])
            self.assertEqual((self.state / "launches.txt").read_text().splitlines().count(second["job_id"]), 1)

    async def test_one_approval_applies_to_the_current_task_and_additional_jobs(self):
        result = await self.action("accept", "启用外部协作", dispatch_more=True)
        self.assertTrue(result["enabled"])
        self.assertEqual(len(self.questions), 1)
        jobs = Board(self.state).snapshot(result["run_id"], self.workspace, local_operator=True)["jobs"]
        self.assertEqual(sorted(row["kind"] for row in jobs), ["deputy", "deputy", "deputy", "worker"])
        self.assertTrue(all(row["status"] == "failed" for row in jobs), "disconnect must revoke queued jobs")
        self.assertIn("Check two conflicting results.", self.questions[0])
        self.assertEqual(len((self.state / "launches.txt").read_text().splitlines()), 4)


if __name__ == "__main__" and sys.argv[1:2] == ["--harness"]:
    run_harness(Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve(), next(iter(sys.argv[4:]), ""))
