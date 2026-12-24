"""A small on-disk cache for archive lookups and extracted pages. Deleting the file is always safe."""

import json
import sqlite3
import threading
import time
from pathlib import Path


class Cache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, expires REAL)")
        self.db.execute("DELETE FROM cache WHERE expires < ?", (time.time(),))

    def get(self, *key) -> tuple[bool, object]:
        """(found, value): a cached None means the archive was asked and has nothing."""
        with self.lock:
            row = self.db.execute(
                "SELECT value FROM cache WHERE key = ? AND expires > ?", (json.dumps(key), time.time())
            ).fetchone()
        return (True, json.loads(row[0])) if row else (False, None)

    def put(self, *key, value, days: float) -> None:
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO cache VALUES (?, ?, ?)",
                (json.dumps(key), json.dumps(value), time.time() + days * 86400),
            )
