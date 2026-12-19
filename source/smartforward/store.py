"""SQLite state: what was sent (dedup + reply mapping), resume checkpoints, failures."""
import json
import secrets
import sqlite3
import time
from typing import List, Optional, Tuple


class Store:
    def __init__(self, path: str = "resources/smartforward.db"):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS sent(
            src_chat INTEGER, src_msg INTEGER, dest_chat INTEGER, dest_msg INTEGER, dest_topic INTEGER,
            PRIMARY KEY(src_chat, src_msg, dest_chat));
        CREATE TABLE IF NOT EXISTS files(
            dest_chat INTEGER, topic INTEGER, uid TEXT, PRIMARY KEY(dest_chat, topic, uid));
        CREATE TABLE IF NOT EXISTS checkpoints(route_key TEXT PRIMARY KEY, last_id INTEGER);
        CREATE TABLE IF NOT EXISTS failed(
            id INTEGER PRIMARY KEY AUTOINCREMENT, route_key TEXT, msg_ids TEXT, error TEXT, at REAL);
        CREATE TABLE IF NOT EXISTS sessions(
            id TEXT PRIMARY KEY, label TEXT, status TEXT, mode TEXT, dry_run INTEGER, queue INTEGER,
            retry_failed INTEGER, config TEXT, started REAL, updated REAL, ended REAL, runs INTEGER DEFAULT 1,
            sent INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, error TEXT);
        CREATE TABLE IF NOT EXISTS transfers(
            id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, msg_id INTEGER, name TEXT, direction TEXT,
            total INTEGER, done INTEGER, state TEXT, attempt INTEGER, started REAL, updated REAL, finished REAL,
            error TEXT);
        CREATE TABLE IF NOT EXISTS file_jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session TEXT, route_key TEXT, src_chat INTEGER, src_msg INTEGER, file_size INTEGER,
            status TEXT, retries INTEGER DEFAULT 0, max_retries INTEGER DEFAULT 3,
            part_index INTEGER, parts INTEGER, file_id INTEGER, parts_uploaded INTEGER DEFAULT 0,
            error TEXT, created REAL, updated REAL, done REAL,
            UNIQUE(route_key, src_msg));
        """)
        self.db.commit()

    # -- duplicates / mapping -------------------------------------------------
    def was_sent(self, src_chat: int, src_msg: int, dest_chat: int) -> bool:
        return self.db.execute("SELECT 1 FROM sent WHERE src_chat=? AND src_msg=? AND dest_chat=?",
                               (src_chat, src_msg, dest_chat)).fetchone() is not None

    def file_sent(self, dest_chat: int, topic: Optional[int], uid: str) -> bool:
        return self.db.execute("SELECT 1 FROM files WHERE dest_chat=? AND topic=? AND uid=?",
                               (dest_chat, topic or 0, uid)).fetchone() is not None

    def record_sent(self, src_chat, src_msg, dest_chat, dest_msg, dest_topic, uid: Optional[str], uid_topic: Optional[int]):
        self.db.execute("INSERT OR REPLACE INTO sent VALUES(?,?,?,?,?)",
                        (src_chat, src_msg, dest_chat, dest_msg, dest_topic or 0))
        if uid:
            self.db.execute("INSERT OR IGNORE INTO files VALUES(?,?,?)", (dest_chat, uid_topic or 0, uid))
        self.db.commit()

    def get_mapping(self, src_chat, src_msg, dest_chat) -> Optional[Tuple[int, int]]:
        row = self.db.execute("SELECT dest_msg, dest_topic FROM sent WHERE src_chat=? AND src_msg=? AND dest_chat=?",
                              (src_chat, src_msg, dest_chat)).fetchone()
        return (row[0], row[1]) if row else None

    # -- checkpoints ------------------------------------------------------------
    def get_checkpoint(self, route_key: str) -> int:
        row = self.db.execute("SELECT last_id FROM checkpoints WHERE route_key=?", (route_key,)).fetchone()
        return row[0] if row else 0

    def set_checkpoint(self, route_key: str, last_id: int):
        self.db.execute("INSERT INTO checkpoints VALUES(?,?) ON CONFLICT(route_key) DO UPDATE SET "
                        "last_id=MAX(last_id, excluded.last_id)", (route_key, last_id))
        self.db.commit()

    # -- failures -----------------------------------------------------------------
    def record_failed(self, route_key: str, msg_ids: List[int], error: str):
        self.db.execute("DELETE FROM failed WHERE route_key=? AND msg_ids=?", (route_key, json.dumps(msg_ids)))
        self.db.execute("INSERT INTO failed(route_key, msg_ids, error, at) VALUES(?,?,?,?)",
                        (route_key, json.dumps(msg_ids), error[:500], time.time()))
        self.db.commit()

    def list_failed(self, route_key: str):
        rows = self.db.execute("SELECT id, msg_ids FROM failed WHERE route_key=? ORDER BY id", (route_key,)).fetchall()
        return [(r[0], json.loads(r[1])) for r in rows]

    def clear_failed(self, row_id: int):
        self.db.execute("DELETE FROM failed WHERE id=?", (row_id,))
        self.db.commit()

    # -- status -------------------------------------------------------------------
    def count_sent(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM sent").fetchone()[0]

    def checkpoints(self):
        return dict(self.db.execute("SELECT route_key, last_id FROM checkpoints").fetchall())

    def count_failed(self, route_key: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM failed WHERE route_key=?", (route_key,)).fetchone()[0]

    # -- sessions: every run has an id and can be resumed -----------------------------
    SESSION_FIELDS = {"label", "status", "mode", "dry_run", "queue", "retry_failed", "config", "updated", "ended",
                      "runs", "sent", "failed", "skipped", "error"}

    def _rows(self, sql: str, args=()) -> list:
        cur = self.db.execute(sql, args)
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    def new_session(self, label: str, mode: str, dry_run: bool, queue: bool, retry_failed: bool, config: str) -> str:
        sid, now = secrets.token_hex(4), time.time()
        self.db.execute("INSERT INTO sessions(id, label, status, mode, dry_run, queue, retry_failed, config, started, "
                        "updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (sid, label, "running", mode, int(dry_run), int(queue), int(retry_failed), config, now, now))
        self.db.commit()
        return sid

    def find_session(self, ident: str) -> Optional[dict]:
        """By full id or a unique prefix. Raises ValueError when the prefix is ambiguous."""
        ident = (ident or "").strip().lower()
        if not ident:
            return None
        rows = self._rows("SELECT * FROM sessions WHERE id LIKE ? ORDER BY started DESC", (ident + "%",))
        exact = [r for r in rows if r["id"] == ident]
        if exact:
            return exact[0]
        if len(rows) > 1:
            raise ValueError(f"'{ident}' matches {len(rows)} sessions; use more characters.")
        return rows[0] if rows else None

    def update_session(self, sid: str, **fields):
        fields = {k: v for k, v in fields.items() if k in self.SESSION_FIELDS}
        if fields:
            self.db.execute(f"UPDATE sessions SET {', '.join(k + '=?' for k in fields)} WHERE id=?",
                            (*fields.values(), sid))
            self.db.commit()

    def list_sessions(self, limit: int = 10) -> list:
        return self._rows("SELECT * FROM sessions ORDER BY started DESC LIMIT ?", (limit,))

    def mark_stale(self, max_age: float = 120) -> int:
        """Sessions still 'running' with no sign of life belong to a process that died."""
        cur = self.db.execute("UPDATE sessions SET status='interrupted' WHERE status='running' AND updated<?",
                              (time.time() - max_age,))
        self.db.execute("UPDATE transfers SET state='interrupted' WHERE state='running' AND updated<?",
                        (time.time() - max_age,))
        self.db.commit()
        return cur.rowcount

    # -- per-file transfers ------------------------------------------------------------
    def add_transfer(self, session: str, msg_id, name: str, direction: str, total: int, attempt: int) -> int:
        now = time.time()
        cur = self.db.execute("INSERT INTO transfers(session, msg_id, name, direction, total, done, state, attempt, "
                              "started, updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (session, msg_id, name[:200], direction, total, 0, "running", attempt, now, now))
        self.db.commit()
        return cur.lastrowid

    def update_transfer(self, row_id: int, done: int, total: int, state: str = "running", error: str = ""):
        now = time.time()
        self.db.execute("UPDATE transfers SET done=?, total=?, state=?, error=?, updated=?, "
                        "finished=CASE WHEN ?='running' THEN NULL ELSE ? END WHERE id=?",
                        (done, total, state, error[:300], now, state, now, row_id))
        self.db.commit()

    def list_transfers(self, session: str, state: Optional[str] = None, limit: int = 20) -> list:
        sql, args = "SELECT * FROM transfers WHERE session=?", [session]
        if state:
            sql, args = sql + " AND state=?", args + [state]
        return self._rows(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))

    def transfer_totals(self, session: str) -> dict:
        out = {"done": 0, "failed": 0, "running": 0, "down": 0, "up": 0}
        for state, direction, count, size in self.db.execute(
                "SELECT state, direction, COUNT(*), COALESCE(SUM(done), 0) FROM transfers WHERE session=? "
                "GROUP BY state, direction", (session,)).fetchall():
            if state in out:
                out[state] += count
            if state == "done":
                out["down" if direction == "down" else "up"] += size
        return out

    # -- durable file jobs (streaming pipeline) ---------------------------------------
    FILE_JOB_FIELDS = {"status", "retries", "max_retries", "part_index", "parts", "file_id",
                       "parts_uploaded", "error", "updated", "done"}

    def add_file_job(self, session: str, route_key: str, src_chat: int, src_msg: int,
                     file_size: int, max_retries: int = 3) -> int:
        """Create or reset a file job. Returns the job id. A DONE job is reused as-is."""
        now = time.time()
        row = self.db.execute(
            "SELECT id, status FROM file_jobs WHERE route_key=? AND src_msg=?",
            (route_key, src_msg)).fetchone()
        if row:
            job_id, status = row
            if status == "done":
                return job_id
            self.db.execute(
                "UPDATE file_jobs SET status='queued', retries=0, error=NULL, max_retries=?, "
                "file_size=?, updated=? WHERE id=?",
                (max_retries, file_size, now, job_id))
            self.db.commit()
            return job_id
        cur = self.db.execute(
            "INSERT INTO file_jobs(session, route_key, src_chat, src_msg, file_size, status, retries, "
            "max_retries, created, updated) VALUES(?,?,?,?,?,'queued',0,?,?,?)",
            (session, route_key, src_chat, src_msg, file_size, max_retries, now, now))
        self.db.commit()
        return cur.lastrowid

    def file_job_status(self, route_key: str, src_msg: int) -> Optional[str]:
        row = self.db.execute(
            "SELECT status FROM file_jobs WHERE route_key=? AND src_msg=?",
            (route_key, src_msg)).fetchone()
        return row[0] if row else None

    def update_file_job(self, job_id: int, **fields) -> None:
        fields = {k: v for k, v in fields.items() if k in self.FILE_JOB_FIELDS}
        if not fields:
            return
        now = time.time()
        fields["updated"] = now
        self.db.execute(
            f"UPDATE file_jobs SET {', '.join(k + '=?' for k in fields)} WHERE id=?",
            (*fields.values(), job_id))
        self.db.commit()

    def mark_file_jobs_done(self, route_key: str, src_msgs: list) -> None:
        now = time.time()
        for src_msg in src_msgs:
            self.db.execute(
                "UPDATE file_jobs SET status='done', done=?, updated=? WHERE route_key=? AND src_msg=? "
                "AND status!='done'",
                (now, now, route_key, src_msg))
        self.db.commit()

    def mark_file_jobs_failed(self, route_key: str, src_msgs: list, error: str) -> None:
        now = time.time()
        for src_msg in src_msgs:
            self.db.execute(
                "UPDATE file_jobs SET status='failed', retries=retries+1, error=?, updated=? "
                "WHERE route_key=? AND src_msg=? AND status!='done'",
                (error[:300], now, route_key, src_msg))
        self.db.commit()

    def list_file_jobs(self, route_key: str, status: Optional[str] = None, limit: int = 1000) -> list:
        sql = "SELECT * FROM file_jobs WHERE route_key=?"
        args: list = [route_key]
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return self._rows(sql, tuple(args))

    def reset_stale_file_jobs(self, max_age: float = 600) -> int:
        """Mark in-flight jobs from a dead process as queued so the next run retries them."""
        cutoff = time.time() - max_age
        cur = self.db.execute(
            "UPDATE file_jobs SET status='queued', updated=? WHERE status IN ('downloading','uploading','committing') "
            "AND updated<?",
            (time.time(), cutoff))
        self.db.commit()
        return cur.rowcount

    def close(self):
        self.db.close()
