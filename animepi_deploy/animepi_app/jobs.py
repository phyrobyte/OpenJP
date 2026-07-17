"""Persistent job queue used by web requests and background workers."""

from __future__ import annotations

import json
import time
import uuid


FINAL_STATES = {"completed", "failed", "cancelled"}


class JobRepository:
    def __init__(self, database):
        self.database = database

    def enqueue(self, kind, payload=None, priority=0, dedupe_key=None):
        now = int(time.time())
        job_id = uuid.uuid4().hex
        encoded = json.dumps(payload or {}, separators=(",", ":"))
        with self.database.transaction(immediate=True) as conn:
            if dedupe_key:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE kind=? AND dedupe_key=? AND status IN ('queued','running')",
                    (kind, dedupe_key),
                ).fetchone()
                if existing:
                    return self._public(existing)
            conn.execute(
                """INSERT INTO jobs(id,kind,payload,priority,status,dedupe_key,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (job_id, kind, encoded, int(priority), "queued", dedupe_key, now, now),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._public(row)

    def get(self, job_id):
        with self.database.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._public(row) if row else None

    def claim(self, worker_id, kinds=None, lease_seconds=300):
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE jobs SET status='queued',worker_id=NULL,lease_expires=NULL,updated_at=? "
                "WHERE status='running' AND lease_expires<?",
                (now, now),
            )
            args = []
            where = "status='queued'"
            if kinds:
                marks = ",".join("?" for _ in kinds)
                where += f" AND kind IN ({marks})"
                args.extend(kinds)
            row = conn.execute(
                f"SELECT * FROM jobs WHERE {where} ORDER BY priority DESC,created_at LIMIT 1", args
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """UPDATE jobs SET status='running',worker_id=?,lease_expires=?,attempts=attempts+1,
                   started_at=COALESCE(started_at,?),updated_at=? WHERE id=?""",
                (worker_id, now + lease_seconds, now, now, row["id"]),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        return self._public(row)

    def recover_interrupted(self, kinds):
        """Requeue jobs owned by a restarted singleton worker class."""
        kinds = tuple(kinds or ())
        if not kinds:
            return 0
        now = int(time.time())
        marks = ",".join("?" for _ in kinds)
        with self.database.transaction(immediate=True) as conn:
            cursor = conn.execute(
                f"""UPDATE jobs SET status='queued',worker_id=NULL,lease_expires=NULL,
                       message='Resuming after worker restart',updated_at=?
                    WHERE status='running' AND kind IN ({marks})""",
                (now, *kinds),
            )
        return cursor.rowcount

    def update(self, job_id, progress=None, message=None, lease_seconds=300):
        now = int(time.time())
        values = {"updated_at": now, "lease_expires": now + lease_seconds}
        if progress is not None:
            values["progress"] = max(0.0, min(1.0, float(progress)))
        if message is not None:
            values["message"] = str(message)[:500]
        self._update(job_id, values)
        return self.get(job_id)

    def complete(self, job_id, message="Complete"):
        now = int(time.time())
        self._update(job_id, {"status": "completed", "progress": 1.0, "message": message,
                              "completed_at": now, "lease_expires": None, "updated_at": now})
        return self.get(job_id)

    def fail(self, job_id, error, retry=False):
        now = int(time.time())
        self._update(job_id, {"status": "queued" if retry else "failed", "error": str(error)[:2000],
                              "lease_expires": None, "worker_id": None, "updated_at": now,
                              "completed_at": None if retry else now})
        return self.get(job_id)

    def _update(self, job_id, values):
        columns = ",".join(f"{key}=?" for key in values)
        with self.database.transaction(immediate=True) as conn:
            conn.execute(f"UPDATE jobs SET {columns} WHERE id=?", [*values.values(), job_id])

    @staticmethod
    def _public(row):
        value = dict(row)
        value["payload"] = json.loads(value.get("payload") or "{}")
        return value
