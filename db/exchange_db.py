import json
import sqlite3

from .paths import DB_PATH

SUBMISSION_METADATA_COLUMNS = (
    ("title", "TEXT"),
    ("artists_json", "TEXT"),
    ("year", "INTEGER"),
    ("cover_url", "TEXT"),
    ("links_json", "TEXT"),
    ("notes", "TEXT"),
)

WEEK_COLUMNS = {
    "submit_reminded_at",
    "paired_at",
    "review_reminded_at",
    "closed_at",
}

class ExchangeDB:
    def __init__(self, db_path=None):
        self.db_path = db_path or DB_PATH

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS exchange_weeks (
                    week_key TEXT PRIMARY KEY,
                    submit_reminded_at TEXT,
                    paired_at TEXT,
                    review_reminded_at TEXT,
                    closed_at TEXT
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS exchange_submissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    week_key TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (week_key, user_id)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS exchange_pairs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    week_key TEXT NOT NULL,
                    reviewer_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    UNIQUE (week_key, reviewer_id)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS exchange_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    week_key TEXT NOT NULL,
                    reviewer_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    rating INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (week_key, reviewer_id)
                )
            """)

            existing = {
                row["name"]
                for row in db.execute(
                    "PRAGMA table_info(exchange_submissions)"
                ).fetchall()
            }
            for name, col_type in SUBMISSION_METADATA_COLUMNS:
                if name not in existing:
                    db.execute(
                        f"ALTER TABLE exchange_submissions "
                        f"ADD COLUMN {name} {col_type}"
                    )

    def ensure_week(self, week_key: str):
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO exchange_weeks (week_key) VALUES (?)",
                (week_key,),
            )

    def get_week(self, week_key: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM exchange_weeks WHERE week_key = ?",
                (week_key,),
            ).fetchone()
            return dict(row) if row else None

    def update_week(self, week_key: str, **fields):
        for name in fields:
            if name not in WEEK_COLUMNS:
                raise ValueError(f"Unknown week column: {name}")

        if not fields:
            return

        self.ensure_week(week_key)

        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = [*fields.values(), week_key]

        with self._connect() as db:
            db.execute(
                f"UPDATE exchange_weeks SET {assignments} WHERE week_key = ?",
                values,
            )

    def get_unclosed_weeks_before(self, week_key: str) -> list[str]:
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT week_key FROM exchange_weeks
                WHERE closed_at IS NULL AND week_key < ?
                ORDER BY week_key ASC
                """,
                (week_key,),
            ).fetchall()
            return [r["week_key"] for r in rows]

    def reset_week(self, week_key: str):
        with self._connect() as db:
            for table in (
                "exchange_reviews",
                "exchange_pairs",
                "exchange_submissions",
                "exchange_weeks",
            ):
                db.execute(
                    f"DELETE FROM {table} WHERE week_key = ?",
                    (week_key,),
                )

    def add_submission(
        self,
        week_key: str,
        user_id: int,
        url: str,
        created_at: str,
        *,
        title: str | None = None,
        artists: list[str] | None = None,
        year: int | None = None,
        cover_url: str | None = None,
        links: dict[str, str] | None = None,
        notes: str | None = None,
    ):
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO exchange_submissions
                    (week_key, user_id, url, created_at, title,
                     artists_json, year, cover_url, links_json, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (week_key, user_id)
                DO UPDATE SET
                    url = excluded.url,
                    created_at = excluded.created_at,
                    title = excluded.title,
                    artists_json = excluded.artists_json,
                    year = excluded.year,
                    cover_url = excluded.cover_url,
                    links_json = excluded.links_json,
                    notes = excluded.notes
                """,
                (
                    week_key,
                    user_id,
                    url,
                    created_at,
                    title,
                    json.dumps(artists or []),
                    year,
                    cover_url,
                    json.dumps(links or {}),
                    notes,
                ),
            )

    def get_submission(self, week_key: str, user_id: int) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                """
                SELECT * FROM exchange_submissions
                WHERE week_key = ? AND user_id = ?
                """,
                (week_key, user_id),
            ).fetchone()
            return dict(row) if row else None

    def get_submissions(self, week_key: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM exchange_submissions
                WHERE week_key = ?
                ORDER BY created_at ASC
                """,
                (week_key,),
            ).fetchall()
            return [dict(r) for r in rows]

    def remove_submission(self, week_key: str, user_id: int) -> bool:
        with self._connect() as db:
            cur = db.execute(
                """
                DELETE FROM exchange_submissions
                WHERE week_key = ? AND user_id = ?
                """,
                (week_key, user_id),
            )
            return cur.rowcount > 0

    def set_pairs(self, week_key: str, pairs: list[tuple[int, int]]):
        with self._connect() as db:
            db.execute(
                "DELETE FROM exchange_pairs WHERE week_key = ?",
                (week_key,),
            )
            db.executemany(
                """
                INSERT INTO exchange_pairs (week_key, reviewer_id, owner_id)
                VALUES (?, ?, ?)
                """,
                [(week_key, reviewer, owner) for reviewer, owner in pairs],
            )

    def get_pairs(self, week_key: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM exchange_pairs WHERE week_key = ?",
                (week_key,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_pair_for_reviewer(self, week_key: str, reviewer_id: int) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                """
                SELECT * FROM exchange_pairs
                WHERE week_key = ? AND reviewer_id = ?
                """,
                (week_key, reviewer_id),
            ).fetchone()
            return dict(row) if row else None

    def save_review(
        self,
        week_key: str,
        reviewer_id: int,
        owner_id: int,
        rating: int,
        body: str,
        now: str,
    ):
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO exchange_reviews
                    (week_key, reviewer_id, owner_id, rating, body, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (week_key, reviewer_id)
                DO UPDATE SET
                    owner_id = excluded.owner_id,
                    rating = excluded.rating,
                    body = excluded.body,
                    updated_at = excluded.updated_at
                """,
                (week_key, reviewer_id, owner_id, rating, body, now, now),
            )

    def get_review(self, week_key: str, reviewer_id: int) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                """
                SELECT * FROM exchange_reviews
                WHERE week_key = ? AND reviewer_id = ?
                """,
                (week_key, reviewer_id),
            ).fetchone()
            return dict(row) if row else None

    def get_reviews(self, week_key: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM exchange_reviews
                WHERE week_key = ?
                ORDER BY created_at ASC
                """,
                (week_key,),
            ).fetchall()
            return [dict(r) for r in rows]
