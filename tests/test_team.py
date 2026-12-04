from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import subprocess
import sqlite3
import shlex
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from board import Board
from runners import allocate_worktree, paid_worker_environment, writable_workspace
import team
import runners


class TeamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.workspace = self.root / "repo with spaces"
        self.workspace.mkdir()
        self.board = Board(self.root / "state")
        self.run = self.board.create_approved_run(self.workspace, "Fix one local bug", "")

    def submit(self, actor, title, writable=False):
        return self.board.submit_worker(
            self.run["id"], self.workspace, actor, title, "Inspect " + title, writable
        )

    def test_both_dispatchers_share_a_durable_board(self):
        lead = self.submit("lead", "read the implementation")
        deputy = self.submit("deputy", "confirm the failure")
        self.assertNotEqual(lead["id"], deputy["id"])
        claims = self.board.claim(deputy["id"])
        self.assertEqual(claims["actor"], "deputy")
        self.assertIsNone(self.board.claim(deputy["id"]))
        self.board.finish(deputy["id"], "succeeded", "The fixture reproduced the bug.")
        fresh = Board(self.root / "state", owner=self.board.owner)
        status = fresh.snapshot(self.run["id"], self.workspace)
        jobs = {row["id"]: row for row in status["jobs"]}
        self.assertEqual(jobs[deputy["id"]]["result"], "The fixture reproduced the bug.")
        self.assertEqual(jobs[lead["id"]]["actor"], "lead")

    def test_duplicate_submission_and_concurrent_admission_without_a_fixed_limit(self):
        job = self.submit("lead", "same task")
        self.assertEqual(self.submit("deputy", "same task")["id"], job["id"])

        def try_submit(title):
            return self.submit("deputy", title)["id"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            created = list(pool.map(try_submit, (f"worker-{index}" for index in range(24))))
        self.assertEqual(len(set(created)), 24)
        for index in range(20):
            self.board.submit_review(self.run["id"], self.workspace, f"review-{index}", "Check this")
        jobs = self.board.snapshot(self.run["id"], self.workspace)["jobs"]
        self.assertEqual(len([job for job in jobs if job["kind"] == "worker"]), 25)
        self.assertEqual(len([job for job in jobs if job["kind"] == "deputy"]), 21)

    def test_retry_of_unstarted_job_can_launch_and_failed_duplicate_launch_keeps_claim(self):
        job = self.submit("deputy", "recover the dispatch")
        retried = self.submit("deputy", "recover the dispatch")
        self.assertEqual(retried["id"], job["id"])
        self.assertFalse(retried["created"])
        self.assertTrue(retried["needs_launch"])
        self.board.note_launch_failure(job["id"])
        self.assertTrue(self.submit("deputy", "recover the dispatch")["needs_launch"])
        claimed = self.board.claim(job["id"])
        self.assertIsNotNone(claimed)
        self.assertIsNone(claimed["result"])
        self.board.note_launch_failure(job["id"])
        retried = self.submit("deputy", "recover the dispatch")
        self.assertFalse(retried["needs_launch"])
        jobs = self.board.snapshot(self.run["id"], self.workspace)["jobs"]
        self.assertEqual(next(row["status"] for row in jobs if row["id"] == job["id"]), "running")

    def test_equal_briefs_in_two_sessions_have_independent_authorizations(self):
        other = Board(self.board.state)
        another = other.create_approved_run(self.workspace, "Fix one local bug", "")
        self.assertNotEqual(another["id"], self.run["id"])
        for action in (
            lambda: other.snapshot(self.run["id"], self.workspace),
            lambda: other.close_run(self.run["id"], self.workspace, cancel_running=True),
            lambda: other.submit_review(self.run["id"], self.workspace, "review", "check"),
            lambda: other.submit_worker(self.run["id"], self.workspace, "lead", "task", "check", False),
        ):
            with self.assertRaises(ValueError):
                action()
        self.assertIsNotNone(self.board.claim(self.run["deputy_id"]))
        self.assertIsNotNone(other.claim(another["deputy_id"]))

    def test_new_approval_in_one_session_creates_a_new_task_and_retires_the_old_one(self):
        new_run = self.board.create_approved_run(self.workspace, "Fix one local bug", "")
        self.assertNotEqual(new_run["id"], self.run["id"])
        self.assertIsNone(self.board.claim(self.run["deputy_id"]))
        with self.assertRaises(ValueError):
            self.submit("deputy", "late")

    def test_orphaned_grant_expires_without_a_status_poll_and_cannot_be_renewed(self):
        with patch("board.time.time", return_value=time.time() + 3600):
            self.board.renew_owner()
            self.assertIsNone(self.board.claim(self.run["deputy_id"]))
            with self.assertRaises(ValueError):
                self.submit("deputy", "late")
            self.assertEqual(self.board.snapshot(self.run["id"], self.workspace)["jobs"][0]["status"], "failed")

    def test_revocation_prevents_late_results_from_overwriting_the_terminal_state(self):
        self.assertIsNotNone(self.board.claim(self.run["deputy_id"]))
        self.assertTrue(self.board.close_run(self.run["id"], self.workspace, cancel_running=True))
        self.board.finish(self.run["deputy_id"], "succeeded", "stale")
        self.assertFalse(self.board.job_is_active(self.run["deputy_id"]))
        self.assertEqual(self.board.snapshot(self.run["id"], self.workspace)["jobs"][0]["status"], "failed")

    def test_upgrade_retires_unowned_grants_and_preserves_old_reports(self):
        state = self.root / "old"
        legacy = Board(state)
        grant = legacy.create_approved_run(self.workspace, "previous task", "audit")
        old = grant["id"]
        legacy.finish(grant["deputy_id"], "succeeded", "saved report")
        pending = legacy.submit_worker(old, self.workspace, "lead", "queued", "test", False)["id"]
        with sqlite3.connect(state / "team.sqlite3") as db:
            db.execute("DROP TABLE run_approvals")
            db.execute("CREATE TABLE run_approvals (run_id TEXT PRIMARY KEY, approved_at REAL, closed_at REAL)")
            db.execute("INSERT INTO run_approvals VALUES (?, 100, NULL)", (old,))
        migrated = Board(state)
        with migrated.write() as db:
            self.assertIsNotNone(db.execute("SELECT closed_at FROM run_approvals").fetchone()[0])
        with self.assertRaises(ValueError):
            migrated.submit_review(old, self.workspace, "reuse", "test")
        jobs = {j["id"]: j for j in migrated.snapshot(old, self.workspace, local_operator=True)["jobs"]}
        self.assertEqual(jobs[grant["deputy_id"]]["result"], "saved report")
        self.assertEqual(jobs[pending]["status"], "failed")

    def test_upgrade_adds_retry_lineage_to_existing_failed_jobs(self):
        failed = self.submit("lead", "legacy attempt")["id"]
        self.board.finish(failed, "failed", "old evidence")
        with self.board.write() as db:
            db.execute("DROP INDEX jobs_retry_of")
            db.execute("ALTER TABLE jobs DROP COLUMN retry_of")
        upgraded = Board(self.board.state, owner=self.board.owner)
        retry = upgraded.retry_job(self.run["id"], self.workspace, "lead", failed)
        jobs = {j["id"]: j for j in upgraded.snapshot(self.run["id"], self.workspace)["jobs"]}
        self.assertIsNone(jobs[failed]["retry_of"])
        self.assertEqual(jobs[failed]["result"], "old evidence")
        self.assertEqual(jobs[retry["id"]]["retry_of"], failed)

    def test_codex_cd_selects_the_team_workspace(self):
        self.assertEqual(team.launch_workspace(["exec", "-C", str(self.workspace), "task"]), self.workspace)
        self.assertEqual(team.launch_workspace([f"--cd={self.workspace}"]), self.workspace)

    def test_jobs_cannot_cross_workspaces(self):
        with self.assertRaises(ValueError):
            self.board.snapshot(self.run["id"], self.root)
        with self.assertRaises(ValueError):
            self.board.submit_worker(self.run["id"], self.root, "lead", "a", "b", False)

    def test_a_run_without_an_approval_cannot_launch_or_accept_work(self):
        with self.board.write() as connection:
            connection.execute("DELETE FROM run_approvals WHERE run_id = ?", (self.run["id"],))
        self.assertIsNone(self.board.claim(self.run["deputy_id"]))
        with self.assertRaises(ValueError):
            self.submit("lead", "unapproved work")
        with self.assertRaises(ValueError):
            self.board.submit_review(self.run["id"], self.workspace, "second review", "check")

    def test_closed_task_keeps_reports_and_stops_accepting_jobs(self):
        self.assertFalse(self.board.close_run(self.run["id"], self.workspace))
        self.board.claim(self.run["deputy_id"])
        self.board.finish(self.run["deputy_id"], "succeeded", "Evidence")
        self.assertTrue(self.board.close_run(self.run["id"], self.workspace))
        with self.assertRaises(ValueError):
            self.submit("lead", "a new assignment")
        self.assertEqual(self.board.snapshot(self.run["id"], self.workspace)["jobs"][0]["result"], "Evidence")

    def test_an_expired_worker_remains_failed_if_a_late_result_arrives(self):
        worker = self.submit("deputy", "slow task")
        self.board.claim(worker["id"])
        self.board.expire(self.run["id"], time.time() + 7200)
        self.board.finish(worker["id"], "succeeded", "Late result")
        jobs = self.board.snapshot(self.run["id"], self.workspace)["jobs"]
        record = next(row for row in jobs if row["id"] == worker["id"])
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("Late result", record["result"])

    def test_deadline_gives_the_same_result_with_or_without_a_status_poll(self):
        now = time.time()
        ids = [self.submit("lead", label)["id"] for label in ("finish first", "poll first")]
        for jid in ids:
            self.board.claim(jid)
        with self.board.write() as db:
            db.executemany("UPDATE jobs SET deadline=? WHERE id=?", [(now + 2, jid) for jid in ids])
        with patch("board.time.time", return_value=now + 2):
            self.board.finish(ids[0], "succeeded", "late")
            self.board.snapshot(self.run["id"], self.workspace)
            self.board.finish(ids[1], "succeeded", "late")
        jobs = {j["id"]: j for j in self.board.snapshot(self.run["id"], self.workspace)["jobs"]}
        for jid in ids:
            self.assertEqual((jobs[jid]["status"], jobs[jid]["result"]), ("failed", "The job reached its deadline."))

    def test_explicit_retries_are_idempotent_per_failed_attempt_and_keep_their_lineage(self):
        parent = self.submit("lead", "unstable", writable=True)["id"]
        retry = lambda jid: self.board.retry_job(self.run["id"], self.workspace, "lead", jid)
        with self.assertRaises(ValueError):
            retry(parent)
        self.board.finish(parent, "failed", "transient")
        with ThreadPoolExecutor(max_workers=4) as pool:
            children = list(pool.map(retry, [parent] * 8))
        child = children[0]["id"]
        self.assertNotEqual(child, parent)
        self.assertEqual(len({r["id"] for r in children}), 1)
        self.assertEqual(sum(r["created"] for r in children), 1)
        self.assertEqual(self.submit("lead", "unstable", writable=True)["id"], parent)
        current = self.board.claim(child)
        self.assertEqual((current["retry_of"], current["prompt"], current["writable"]),
                         (parent, "Inspect unstable", 1))
        self.assertFalse(retry(parent)["needs_launch"])
        self.board.finish(child, "failed", "again")
        self.assertNotEqual(retry(child)["id"], child)
        self.assertEqual(retry(parent)["id"], child)
        with self.assertRaises(ValueError):
            Board(self.board.state).retry_job(self.run["id"], self.workspace, "lead", child)
        self.board.finish(self.run["deputy_id"], "failed", "review failed")
        with self.assertRaises(ValueError):
            self.board.retry_job(self.run["id"], self.workspace, "deputy", self.run["deputy_id"])
        self.board.close_run(self.run["id"], self.workspace, cancel_running=True)
        with self.assertRaises(ValueError):
            retry(child)

    def test_write_worker_uses_its_own_worktree(self):
        def git(*args):
            return subprocess.run(
                ("git", "-C", str(self.workspace), *args),
                check=True, capture_output=True, text=True,
            ).stdout.strip()

        git("init", "-q")
        (self.workspace / "source.txt").write_text("original", encoding="utf-8")
        git("add", "source.txt")
        git("-c", "user.name=Team Test", "-c", "user.email=team@test.invalid",
            "commit", "-qm", "fixture")
        head = git("rev-parse", "HEAD")
        (self.workspace / "source.txt").write_text("local edit", encoding="utf-8")
        task_dir = self.root / "workers" / "one"
        worktree = allocate_worktree(self.workspace, task_dir, "one", head)
        self.assertEqual((worktree / "source.txt").read_text(), "original")
        (worktree / "source.txt").write_text("worker edit", encoding="utf-8")
        self.assertEqual((self.workspace / "source.txt").read_text(), "local edit")
        self.assertEqual(git("rev-parse", "HEAD"), head)

    def test_checkout_preparation_disables_hooks_and_runs_conversion_in_the_private_worktree(self):
        def git(*args):
            return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.workspace), *args], text=True).strip()

        git("init", "-q")
        (self.workspace / ".gitattributes").write_text("notes filter=fixture\n")
        (self.workspace / "notes").write_text("ordinary content\n")
        git("add", ".gitattributes", "notes")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@test.invalid", "commit", "-qm", "initial")
        # A normal read-only conversion reports its working directory. The
        # fixture has no hooks or host-side effects.
        probe = ("import os; print(os.getcwd()); print(os.readlink('/proc/self/ns/net')); "
                 "print(bool(os.statvfs('/git/objects').f_flag & os.ST_RDONLY)); "
                 f"print(os.path.exists({str(self.workspace / 'notes')!r}))")
        git("config", "filter.fixture.smudge", shlex.join(["/usr/bin/python3", "-c", probe]))
        git("config", "core.hooksPath", str(self.root / "unused-hooks"))
        git("config", "filter.fixture.required", "true")
        commands = []
        original = runners.subprocess.Popen

        def observe(args, *positional, **options):
            if Path(args[0]).name == "git":
                commands.append(list(args))
                self.assertIn("core.hooksPath=/dev/null", args)
                if "worktree" in args and "add" in args:
                    self.assertIn("--no-checkout", args)
            return original(args, *positional, **options)

        revision = git("rev-parse", "HEAD")
        with patch("runners.subprocess.Popen", side_effect=observe):
            checkout = allocate_worktree(self.workspace, self.root / "jobs/convert", "convert", revision)
        self.assertTrue(commands)
        cwd, network, objects_readonly, original_visible = (checkout / "notes").read_text().splitlines()
        self.assertEqual(cwd, "/checkout")
        self.assertNotEqual(network, os.readlink("/proc/self/ns/net"))
        self.assertEqual((objects_readonly, original_visible), ("True", "False"))
        self.assertEqual((self.workspace / "notes").read_text(), "ordinary content\n")
        self.assertEqual(git("-C", str(checkout), "rev-parse", "HEAD"), revision)

    def test_required_checkout_filter_failure_removes_the_new_branch_and_worktree(self):
        def git(*args):
            return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.workspace), *args], text=True)

        git("init", "-q", "--object-format=sha256")
        (self.workspace / ".gitattributes").write_text("notes filter=fixture\n")
        (self.workspace / "notes").write_text("source\n")
        git("add", ".gitattributes", "notes")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@test.invalid", "commit", "-qm", "base")
        git("config", "filter.fixture.required", "true")
        git("config", "filter.fixture.smudge", "/bin/false")
        job_dir = self.root / "jobs/recover"
        revision = git("rev-parse", "HEAD").strip()
        with self.assertRaisesRegex(RuntimeError, "Isolated Git checkout failed"):
            allocate_worktree(self.workspace, job_dir, "recover", revision)
        self.assertFalse((job_dir / "worktree").exists())
        self.assertNotIn(str(job_dir), git("worktree", "list", "--porcelain"))
        self.assertEqual(git("branch", "--list", "codex-team/recover"), "")
        git("config", "filter.fixture.smudge", "/bin/cat")
        checkout = allocate_worktree(self.workspace, job_dir, "recover", revision)
        self.assertEqual((checkout / "notes").read_text(), "source\n")

    def test_non_git_project_gets_a_separate_writable_copy(self):
        source = self.workspace / "main.c"
        source.write_text("original", encoding="utf-8")
        copy = writable_workspace(self.workspace, self.root / "jobs" / "copy", "copy")
        (copy / "main.c").write_text("worker edit", encoding="utf-8")
        self.assertEqual(source.read_text(encoding="utf-8"), "original")
        self.assertFalse((self.workspace / ".git").exists())

    def fixture_commit(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.workspace), *args], text=True).strip()
        git("init", "-q")
        (self.workspace / "source.txt").write_bytes(b"first\nsecond\n")
        git("add", "source.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@test.invalid", "commit", "-qm", "base")
        return git, git("rev-parse", "HEAD")

    def test_user_attributes_match_native_checkout_and_local_overrides_fail_clearly(self):
        with patch.dict(os.environ, HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / "config")):
            git, revision = self.fixture_commit()
            rules = self.root / "custom rules"
            rules.write_text("*.txt text eol=crlf\n")
            git("config", "--global", "core.attributesFile", str(rules))
            native = self.root / "native"
            git("worktree", "add", "-q", "--detach", str(native), revision)
            checkout = allocate_worktree(self.workspace, self.root / "jobs/attrs", "attrs", revision)
            self.assertEqual((native / "source.txt").read_bytes(), b"first\r\nsecond\r\n")
            self.assertEqual((checkout / "source.txt").read_bytes(), (native / "source.txt").read_bytes())
            local_rules = self.root / "other rules"
            local_rules.write_text("*.txt text eol=lf\n")
            git("config", "--local", "core.attributesFile", str(local_rules))
            with self.assertRaisesRegex(ValueError, "core.attributesFile"):
                allocate_worktree(self.workspace, self.root / "jobs/local", "local", revision)
            self.assertEqual(git("branch", "--list", "codex-team/local"), "")

    def test_shared_object_store_supports_worker_checkout(self):
        _git, revision = self.fixture_commit()
        shared = self.root / "shared"
        subprocess.run(["git", "clone", "-q", "--shared", str(self.workspace), str(shared)], check=True)
        checkout = allocate_worktree(shared, self.root / "jobs/shared", "shared", revision)
        self.assertEqual((checkout / "source.txt").read_bytes(), b"first\nsecond\n")
        self.assertEqual(subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"],
                                                 text=True).strip(), revision)

    def test_failed_worktree_removal_preserves_registered_branch(self):
        from contextlib import ExitStack
        git, revision = self.fixture_commit()
        rollback = ExitStack()
        checkout = allocate_worktree(self.workspace, self.root / "jobs/retain", "retain", revision,
                                     rollback=rollback)
        original = runners.git_command
        def fail_remove(repo, *args, **options):
            if args[:2] == ("worktree", "remove"):
                return subprocess.CompletedProcess(args, 1)
            return original(repo, *args, **options)
        with patch("runners.git_command", side_effect=fail_remove), self.assertRaisesRegex(RuntimeError, "worktree"):
            rollback.close()
        self.assertIn(str(checkout), git("worktree", "list", "--porcelain"))
        self.assertEqual(git("rev-parse", "refs/heads/codex-team/retain"), revision)

    def test_nested_state_in_non_git_home_uses_an_external_copy_with_project_files(self):
        home = self.workspace
        state = home / "team" / ".state"
        board = Board(state)
        run = board.create_approved_run(home, "isolated home", "copy")
        jid = board.submit_worker(run["id"], home, "lead", "edit", "edit main", True)["id"]
        job_dir = state / "jobs" / jid
        job_dir.mkdir(parents=True)
        job = board.claim(jid)
        (state / "private").write_text("task board")
        (home / ".ssh").mkdir()
        (home / ".env").write_text("fake")
        (home / "src").mkdir()
        (home / "src" / ".editorconfig").write_text("root = true")
        (home / "src" / "main.c").write_text("original")
        stub = self.root / "fixture-codex"
        stub.write_text("""#!/usr/bin/python3
from pathlib import Path
import sys
if sys.argv[1:] == ['login','status']:
    print('Logged in using ChatGPT')
else:
    sys.stdin.read()
    Path('src/main.c').write_text('worker')
    Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('fixture result')
""")
        stub.chmod(0o700)
        with patch.dict("os.environ", HOME=str(home)):
            self.assertEqual(runners.worker(board, job, {"codex": str(stub)}, job_dir), "fixture result")
        info = next(j for j in board.snapshot(run["id"], home)["jobs"] if j["id"] == jid)
        copied = Path(info["worktree"])
        self.addCleanup(runners.shutil.rmtree, copied.parent)
        self.assertEqual(copied.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(copied.is_relative_to(home))
        self.assertFalse((copied / "team/.state").exists())
        self.assertFalse((copied / ".ssh").exists())
        self.assertFalse((copied / ".env").exists())
        self.assertTrue((copied / "src/.editorconfig").is_file())
        self.assertEqual((copied / "src/main.c").read_text(), "worker")
        self.assertEqual((home / "src/main.c").read_text(), "original")

    def test_cancellation_interrupts_a_real_rsync_in_the_middle_of_one_file(self):
        state = self.workspace / ".state"
        job_dir = state / "jobs/mid-copy"
        job_dir.mkdir(parents=True)
        (self.workspace / "large").write_bytes(b"fixture-data" * 220000)
        marker = self.root / "started"
        bindir = self.root / "bin"
        bindir.mkdir()
        wrapper = bindir / "rsync"
        rsync = runners.shutil.which("rsync")
        self.assertIsNotNone(rsync)
        wrapper.write_text(f"""#!/usr/bin/python3
from pathlib import Path
import os,sys
Path({str(marker)!r}).write_text(str(os.getpid())+'\\n'+sys.argv[-1])
os.execv({rsync!r}, [{rsync!r}, '--inplace', '--bwlimit=128', *sys.argv[1:]])
""")
        wrapper.chmod(0o700)
        jid = self.submit("lead", "copy")["id"]
        self.board.claim(jid)
        def check():
            if not self.board.job_is_active(jid):
                raise RuntimeError("revoked")
        with patch.dict(os.environ, PATH=str(bindir) + ":" + os.environ["PATH"]), ThreadPoolExecutor(1) as pool:
            future = pool.submit(writable_workspace, self.workspace, job_dir, jid, check=check, state=state)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                if marker.exists() and len(marker.read_text().splitlines()) == 2:
                    pid, location = marker.read_text().splitlines()
                    incomplete = Path(location) / "large"
                    if incomplete.is_file() and 0 < incomplete.stat().st_size < (self.workspace / "large").stat().st_size:
                        break
                time.sleep(0.03)
            else:
                self.board.close_run(self.run["id"], self.workspace, cancel_running=True)
                self.fail("The rate-limited copy did not reach a partial file")
            self.board.close_run(self.run["id"], self.workspace, cancel_running=True)
            with self.assertRaises(RuntimeError):
                future.result(timeout=4)
            self.assertFalse(Path(location).parent.exists())
            self.assertFalse(Path(f"/proc/{pid}").exists())

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "requires Linux process groups")
    def test_cleanup_stops_the_group_after_its_leader_has_exited(self):
        import sys
        with (self.root / "child-ready").open("w+") as ready:
            child = ("import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                     "print(os.getpid(), flush=True); time.sleep(20)")
            parent = "import subprocess,sys; subprocess.Popen([sys.executable, '-c', sys.argv[1]])"
            leader = subprocess.Popen([sys.executable, "-c", parent, child], stdout=ready, start_new_session=True)
            try:
                leader.wait(timeout=5)
                end = time.monotonic() + 3
                while not (pid := (self.root / "child-ready").read_text().strip()):
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.02)
                runners.stop_process_group(leader)
                state = Path(f"/proc/{pid}/stat")
                end = time.monotonic() + 1
                while state.exists():
                    if state.read_text().split(") ")[-1].startswith("Z"):
                        break
                    self.assertLess(time.monotonic(), end, "a worker descendant is still running")
                    time.sleep(0.02)
            finally:
                try:
                    os.killpg(leader.pid, 9)
                except ProcessLookupError:
                    pass

    def test_revoke_during_login_never_starts_preparation_or_exec(self):
        jid = self.submit("lead", "cancel during login", writable=True)["id"]
        job = self.board.claim(jid)
        job_dir = self.board.state / "jobs" / jid
        job_dir.mkdir(parents=True)
        stub = self.root / "codex"
        # A controlled login process revokes the grant before reporting success.
        stub.write_text(f"""#!/usr/bin/python3
import sqlite3,sys
from pathlib import Path
if sys.argv[1:] == ['login','status']:
    with sqlite3.connect({str(self.board.database)!r}) as db:
        db.execute("UPDATE run_approvals SET closed_at=1 WHERE run_id=?", ({job['run_id']!r},))
    print('Logged in using ChatGPT')
else:
    Path({str(self.root / 'exec-reached')!r}).touch()
""")
        stub.chmod(0o700)
        with patch("runners.writable_workspace", wraps=writable_workspace) as prepare:
            with self.assertRaises(RuntimeError):
                runners.worker(self.board, job, {"codex": str(stub)}, job_dir)
            prepare.assert_not_called()
        self.assertFalse((self.root / "exec-reached").exists())

    def test_revocation_after_preparation_discards_unregistered_copy_and_git_branch(self):
        for git in (False, True):
            with self.subTest(git=git):
                if git:
                    subprocess.run(["git", "init", "-q", str(self.workspace)], check=True)
                    subprocess.run(["git", "-C", str(self.workspace), "-c", "user.name=Fixture",
                                    "-c", "user.email=f@invalid", "commit", "--allow-empty", "-qm", "base"], check=True)
                self.run = self.board.create_approved_run(self.workspace, "new grant", "prepare")
                jid = self.submit("lead", "stop before exec", writable=True)["id"]
                job = self.board.claim(jid)
                job_dir = self.board.state / "jobs" / jid
                job_dir.mkdir(parents=True)
                stub = self.root / "codex-login"
                stub.write_text("#!/bin/sh\nif [ \"$1\" = login ]; then echo 'Logged in using ChatGPT'; "
                                "else touch \"$HOME/unexpected-fixture-exec\"; fi\n")
                stub.chmod(0o700)
                prepared = []
                def revoke_after_prepare(*args, **kwargs):
                    path = writable_workspace(*args, **kwargs)
                    prepared.append(path)
                    self.board.close_run(job["run_id"], self.workspace, cancel_running=True)
                    return path
                with patch.dict("os.environ", HOME=str(self.root)), patch("runners.writable_workspace", revoke_after_prepare):
                    with self.assertRaises(RuntimeError):
                        runners.worker(self.board, job, {"codex": str(stub)}, job_dir)
                self.assertEqual(len(prepared), 1)
                self.assertFalse(prepared[0].exists())
                self.assertFalse((self.root / "unexpected-fixture-exec").exists())
                rows = self.board.snapshot(job["run_id"], self.workspace)["jobs"]
                self.assertIsNone(next(j for j in rows if j["id"] == jid)["worktree"])
                if git:
                    refs = subprocess.check_output(["git", "-C", str(self.workspace), "branch", "--list",
                                                    f"codex-team/{jid}"], text=True)
                    trees = subprocess.check_output(["git", "-C", str(self.workspace), "worktree", "list"], text=True)
                    self.assertEqual(refs.strip(), "")
                    self.assertNotIn(str(prepared[0]), trees)

    def test_worker_uses_saved_login_over_api_override(self):
        env = paid_worker_environment({
            "DEEPSEEK_API_KEY": "synthetic",
            "DSH_HOME": "/deepseek-only",
            "UNRELATED_DEPLOY_TOKEN": "synthetic",
            "CODEX_API_KEY": "test-only",
            "OPENAI_API_KEY": "test-only",
            "HOME": "/example",
            "HTTPS_PROXY": "http://127.0.0.1:1234",
        })
        self.assertNotIn("CODEX_API_KEY", env)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("DEEPSEEK_API_KEY", env)
        self.assertNotIn("DSH_HOME", env)
        self.assertNotIn("UNRELATED_DEPLOY_TOKEN", env)
        self.assertEqual(env["HOME"], "/example")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:1234")
