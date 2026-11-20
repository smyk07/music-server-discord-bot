import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "reminders.db"


class ReminderDB:
    def __init__(self):
        self.db_path = DB_PATH

    def init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        with sqlite3.connect(self.db_path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS reminder_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_notified_week TEXT
                )
            """)

            db.execute("""
                INSERT OR IGNORE INTO reminder_state
                    (id, last_notified_week)
                VALUES (1, NULL)
            """)

    def get_last_notified_week(self) -> str | None:
        with sqlite3.connect(self.db_path) as db:
            row = db.execute("""
                SELECT last_notified_week
                FROM reminder_state
                WHERE id = 1
            """).fetchone()

            return row[0] if row else None

    def mark_notified(self, week: str):
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                """
                UPDATE reminder_state
                SET last_notified_week = ?
                WHERE id = 1
            """,
                (week,),
            )
