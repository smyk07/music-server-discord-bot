
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "links.db"

ENTITY_TTL = 30 * 24 * 3600
LOOKUP_TTL = 30 * 24 * 3600
SEARCH_TTL = 7 * 24 * 3600


class LinkCache:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or DB_PATH
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self):
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS resolved_links (
                    url TEXT PRIMARY KEY,
                    entity_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS api_cache (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS idx_api_cache_expires
                ON api_cache (expires_at)
            """)
            db.execute(
                "DELETE FROM api_cache WHERE expires_at <= ?", (time.time(),)
            )
        self._ready = True

    def _ensure(self):
        if not self._ready:
            self.init_db()

    def get_entity(self, url: str, ttl: float = ENTITY_TTL) -> dict[str, Any] | None:
        self._ensure()
        with self._connect() as db:
            row = db.execute(
                "SELECT entity_json, updated_at FROM resolved_links WHERE url = ?",
                (url,),
            ).fetchone()
        if not row:
            return None
        if time.time() - row["updated_at"] > ttl:
            return None
        try:
            data = json.loads(row["entity_json"])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def set_entity(self, url: str, entity: dict[str, Any]):
        self._ensure()
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO resolved_links (url, entity_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT (url) DO UPDATE SET
                    entity_json = excluded.entity_json,
                    updated_at = excluded.updated_at
                """,
                (url, json.dumps(entity), time.time()),
            )

    def get_api(self, key: str) -> Any | None:
        self._ensure()
        with self._connect() as db:
            row = db.execute(
                "SELECT value_json, expires_at FROM api_cache WHERE key = ?",
                (key,),
            ).fetchone()
        if not row or row["expires_at"] <= time.time():
            return None
        try:
            return json.loads(row["value_json"])
        except (TypeError, ValueError):
            return None

    def set_api(self, key: str, value: Any, ttl: float = SEARCH_TTL):
        if value is None:
            return
        self._ensure()
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO api_cache (key, value_json, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT (key) DO UPDATE SET
                    value_json = excluded.value_json,
                    expires_at = excluded.expires_at
                """,
                (key, json.dumps(value), time.time() + ttl),
            )

    def purge_expired(self):
        self._ensure()
        with self._connect() as db:
            db.execute(
                "DELETE FROM api_cache WHERE expires_at <= ?", (time.time(),)
            )
