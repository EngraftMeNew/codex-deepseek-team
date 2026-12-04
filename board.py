from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import time
from uuid import uuid4


JOB_TIMEOUT = {"deputy": 900, "worker": 600}
TERMINAL = {"succeeded", "failed"}
LEASE_SECONDS = 60
DEADLINE_RESULT = "The job reached its deadline."


def required_text(text, label):
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{label} must contain text.")
    return text.strip()


class Board:
    def __init__(self, state: Path, owner=None):
        self.state = state
        self.owner = owner or uuid4().hex
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = state / "team.sqlite3"
        with closing(self.connect()) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    workspace TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    max_workers INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS run_approvals (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id),
                    approved_at REAL NOT NULL,
                    closed_at REAL,
                    owner TEXT,
                    lease_until REAL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    kind TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    writable INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    deadline REAL NOT NULL,
                    created_at REAL NOT NULL,
                    worktree TEXT,
                    result TEXT,
                    retry_of TEXT REFERENCES jobs(id)
                );
                CREATE INDEX IF NOT EXISTS jobs_run ON jobs(run_id, created_at);
            """)
        with self.write() as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(run_approvals)")}
            if "owner" not in columns:
                connection.execute("ALTER TABLE run_approvals ADD COLUMN owner TEXT")
            if "lease_until" not in columns:
                connection.execute("ALTER TABLE run_approvals ADD COLUMN lease_until REAL")
            job_columns = {row["name"] for row in connection.execute("PRAGMA table_info(jobs)")}
            if "retry_of" not in job_columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN retry_of TEXT REFERENCES jobs(id)")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_retry_of ON jobs(retry_of) WHERE retry_of IS NOT NULL")
            self.retire_expired(connection, time.time())
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS require_scoped_approval BEFORE INSERT ON run_approvals
                WHEN NEW.owner IS NULL OR NEW.lease_until IS NULL
                BEGIN SELECT RAISE(ABORT, 'A live session is required for authorization.'); END
            """)

    def connect(self):
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def write(self):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def create_approved_run(self, workspace: Path, goal: str, brief: str):
        goal = required_text(goal, "goal")
        brief = brief.strip()
        workspace = str(workspace.resolve())
        title = "Independent analysis"
        run_id = uuid4().hex
        with self.write() as connection:
            now = time.time()
            self.close_owner(connection, now)
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
                (run_id, workspace, goal, 0, now),
            )
            connection.execute(
                "INSERT INTO run_approvals (run_id, approved_at, owner, lease_until) VALUES (?, ?, ?, ?)",
                (run_id, now, self.owner, now + LEASE_SECONDS),
            )
            deputy_id = self.add_job(
                connection, run_id, "deputy", "lead", title, brief, False,
            )
        return {"id": run_id, "deputy_id": deputy_id, "needs_launch": True}

    def require_run(self, connection, run_id, workspace):
        run = connection.execute(
            """SELECT runs.* FROM runs JOIN run_approvals a ON a.run_id = runs.id
               WHERE runs.id = ? AND runs.workspace = ? AND a.owner = ?""",
            (run_id, str(workspace.resolve()), self.owner),
        ).fetchone()
        if run is None:
            raise ValueError("This task does not belong to this session and workspace.")
        return run

    @staticmethod
    def revoke(connection, run_id, now):
        connection.execute("UPDATE run_approvals SET closed_at = ? WHERE run_id = ? AND closed_at IS NULL",
                           (now, run_id))
        connection.execute(
            """UPDATE jobs SET status = 'failed', result = 'Collaboration authorization ended.'
               WHERE run_id = ? AND status IN ('queued', 'running')""", (run_id,),
        )

    @classmethod
    def retire_expired(cls, connection, now):
        rows = connection.execute(
            """SELECT run_id FROM run_approvals WHERE closed_at IS NULL
               AND (owner IS NULL OR lease_until IS NULL OR lease_until <= ?)""", (now,),
        ).fetchall()
        for row in rows:
            cls.revoke(connection, row["run_id"], now)

    def close_owner(self, connection, now):
        for row in connection.execute(
            "SELECT run_id FROM run_approvals WHERE owner = ? AND closed_at IS NULL", (self.owner,)
        ).fetchall():
            self.revoke(connection, row["run_id"], now)

    def disconnect_owner(self):
        with self.write() as connection:
            self.close_owner(connection, time.time())

    def renew_owner(self):
        with self.write() as connection:
            now = time.time()
            self.retire_expired(connection, now)
            updated = connection.execute(
                """UPDATE run_approvals SET lease_until = ? WHERE owner = ? AND closed_at IS NULL
                   AND lease_until > ?""", (now + LEASE_SECONDS, self.owner, now),
            )
            return updated.rowcount > 0

    @staticmethod
    def active_job(connection, job_id):
        now = time.time()
        return connection.execute(
            """SELECT 1 FROM jobs JOIN run_approvals a ON a.run_id = jobs.run_id
               WHERE jobs.id = ? AND jobs.status = 'running' AND a.closed_at IS NULL
               AND a.lease_until > ? AND jobs.deadline > ?""", (job_id, now, now),
        ).fetchone() is not None

    def job_is_active(self, job_id):
        with closing(self.connect()) as connection:
            return self.active_job(connection, job_id)

    @staticmethod
    def add_job(connection, run_id, kind, actor, title, prompt, writable, retry_of=None):
        job_id = uuid4().hex
        now = time.time()
        connection.execute(
            """INSERT INTO jobs
                (id, run_id, kind, actor, title, prompt, writable, status, deadline, created_at, retry_of)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
            (job_id, run_id, kind, actor, title, prompt, writable, now + JOB_TIMEOUT[kind], now, retry_of),
        )
        return job_id

    def submit_worker(self, run_id, workspace, actor, title, task, writable):
        if actor not in {"lead", "deputy"}:
            raise ValueError("Only team coordinators can dispatch a worker.")
        return self.submit_job(run_id, workspace, "worker", actor, title, task, writable)

    def submit_review(self, run_id, workspace, title, task):
        return self.submit_job(run_id, workspace, "deputy", "lead", title, task, False)

    def require_approval(self, connection, run_id, workspace):
        self.require_run(connection, run_id, workspace)
        if connection.execute(
            "SELECT 1 FROM run_approvals WHERE run_id = ? AND closed_at IS NULL AND lease_until > ?",
            (run_id, time.time()),
        ).fetchone() is None:
            raise ValueError("Request user approval for this collaboration first.")

    def submit_job(self, run_id, workspace, kind, actor, title, task, writable):
        title = required_text(title, "title")
        task = required_text(task, "task")
        with self.write() as connection:
            self.require_approval(connection, run_id, workspace)
            existing = connection.execute(
                """SELECT id, status FROM jobs WHERE run_id = ? AND kind = ?
                   AND title = ? AND prompt = ? AND writable = ? AND retry_of IS NULL""",
                (run_id, kind, title, task, writable),
            ).fetchone()
            if existing:
                return {"id": existing["id"], "created": False,
                        "needs_launch": existing["status"] == "queued"}
            job_id = self.add_job(connection, run_id, kind, actor, title, task, writable)
        return {"id": job_id, "created": True, "needs_launch": True}

    def retry_job(self, run_id, workspace, actor, job_id):
        with self.write() as connection:
            self.require_approval(connection, run_id, workspace)
            self.expire_jobs(connection, run_id, time.time())
            parent = connection.execute("SELECT * FROM jobs WHERE run_id = ? AND id = ?", (run_id, job_id)).fetchone()
            if parent is None or parent["status"] != "failed":
                raise ValueError("Select a failed attempt in this collaboration.")
            if actor != "lead" and (actor != "deputy" or parent["kind"] != "worker"):
                raise ValueError("Only the lead can retry a DeepSeek review.")
            existing = connection.execute("SELECT id, status FROM jobs WHERE retry_of = ?", (job_id,)).fetchone()
            if existing:
                return {"id": existing["id"], "kind": parent["kind"], "created": False,
                        "needs_launch": existing["status"] == "queued"}
            child = self.add_job(connection, run_id, parent["kind"], actor, parent["title"],
                                 parent["prompt"], parent["writable"], retry_of=job_id)
            return {"id": child, "kind": parent["kind"], "created": True, "needs_launch": True}

    def claim(self, job_id):
        with self.write() as connection:
            updated = connection.execute(
                """UPDATE jobs SET status = 'running', result = NULL
                   WHERE id = ? AND status = 'queued' AND deadline > ?
                   AND run_id IN (SELECT run_id FROM run_approvals WHERE closed_at IS NULL AND lease_until > ?)""",
                (job_id, time.time(), time.time()),
            )
            if updated.rowcount == 0:
                return None
            row = connection.execute(
                """SELECT jobs.*, runs.workspace, runs.goal, a.owner
                   FROM jobs JOIN runs ON runs.id = jobs.run_id
                   JOIN run_approvals a ON a.run_id = runs.id WHERE jobs.id = ?""",
                (job_id,),
            ).fetchone()
            return dict(row)

    @contextmanager
    def worker_launch(self, job_id, worktree):
        # Serialize the short OS launch and checkout publication with revocation.
        with self.write() as connection:
            if not self.active_job(connection, job_id):
                raise RuntimeError("The task expired or its authorization ended before launch.")
            if worktree is not None:
                connection.execute("UPDATE jobs SET worktree = ? WHERE id = ?", (str(worktree), job_id))
            yield

    def failed_start(self, run_id, workspace, job_id):
        with self.write() as connection:
            self.require_run(connection, run_id, workspace)
            connection.execute(
                """UPDATE jobs SET status='failed', result='Initial DeepSeek runner could not be launched.'
                   WHERE id=? AND run_id=? AND status='queued'""", (job_id, run_id),
            )
            self.revoke(connection, run_id, time.time())

    def note_launch_failure(self, job_id):
        with self.write() as connection:
            connection.execute(
                """UPDATE jobs SET result = 'Local launch failed. Retry the same dispatch.'
                   WHERE id = ? AND status = 'queued'""",
                (job_id,),
            )

    def finish(self, job_id, status, result):
        if status not in TERMINAL:
            raise ValueError("A job must finish with a terminal status.")
        if len(result) > 16000:
            result = result[:12000] + "\n[Report abbreviated. Full result in the job directory.]\n" + result[-3500:]
        with self.write() as connection:
            now = time.time()
            self.retire_expired(connection, now)
            connection.execute(
                """UPDATE jobs SET status = CASE WHEN deadline <= :now THEN 'failed' ELSE :status END,
                       result = CASE WHEN deadline <= :now THEN :expired ELSE :result END
                   WHERE id = :id AND status IN ('queued', 'running')""",
                {"now": now, "expired": DEADLINE_RESULT, "status": status, "result": result, "id": job_id},
            )

    def expire(self, run_id, now=None):
        if now is None:
            now = time.time()
        with self.write() as connection:
            self.expire_jobs(connection, run_id, now)

    @staticmethod
    def expire_jobs(connection, run_id, now):
        connection.execute(
            """UPDATE jobs SET status = 'failed', result = ?
               WHERE run_id = ? AND status IN ('queued', 'running') AND deadline <= ?""",
            (DEADLINE_RESULT, run_id, now),
        )

    def close_run(self, run_id, workspace, cancel_running=False):
        with self.write() as connection:
            self.require_run(connection, run_id, workspace)
            if cancel_running:
                self.revoke(connection, run_id, time.time())
                return True
            self.expire_jobs(connection, run_id, time.time())
            active = connection.execute(
                "SELECT 1 FROM jobs WHERE run_id = ? AND status IN ('queued', 'running') LIMIT 1",
                (run_id,),
            ).fetchone()
            if active:
                return False
            connection.execute(
                "UPDATE run_approvals SET closed_at = COALESCE(closed_at, ?) WHERE run_id = ?",
                (time.time(), run_id),
            )
            return True

    def snapshot(self, run_id, workspace, *, local_operator=False):
        with self.write() as connection:
            if local_operator:
                run = connection.execute("SELECT * FROM runs WHERE id = ? AND workspace = ?",
                                         (run_id, str(workspace.resolve()))).fetchone()
                if run is None:
                    raise ValueError("Unknown task in this workspace.")
            else:
                run = self.require_run(connection, run_id, workspace)
            run = dict(run)
            run.pop("max_workers", None)
            now = time.time()
            self.retire_expired(connection, now)
            self.expire_jobs(connection, run_id, now)
            jobs = connection.execute(
                """SELECT id, kind, actor, title, writable, status, created_at, deadline, retry_of, worktree, result
                   FROM jobs WHERE run_id = ? ORDER BY created_at, id""",
                (run_id,),
            ).fetchall()
        return {"run": run, "jobs": [dict(row) for row in jobs]}
