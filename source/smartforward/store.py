"""SQLite state: what was sent (dedup + reply mapping), resume checkpoints, failures."""
import json
import sqlite3
import time
from typing import List, Optional, Tuple


class Store:
    def __init__(self, path: str = "resources/smartforward.db"):
        self.db = sqlite3.connect(path)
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

    def close(self):
        self.db.close()
