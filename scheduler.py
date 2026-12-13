import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path


_DURATION_PART = re.compile(r"(\d+)\s*(sec|s|сек|с|min|m|мин|м|hr|h|ч|d|д)", re.IGNORECASE)
_MAX_DELAY = 366 * 24 * 60 * 60


def parse_duration(value):
    """Parse 30s, 5m, 1h30m, 1h 30m, or the legacy 5 10 (= 5m 10s)."""
    value = (value or "").strip().lower()
    if not value:
        return None

    if re.fullmatch(r"\d+\s+\d+", value):
        minutes, seconds = map(int, value.split())
        total = minutes * 60 + seconds
    elif re.fullmatch(r"\d+", value):
        total = int(value)
    else:
        parts = list(_DURATION_PART.finditer(value))
        if not parts:
            return None
        compact = re.sub(r"\s+", "", value)
        rebuilt = "".join(match.group(0).replace(" ", "") for match in parts)
        if compact != rebuilt:
            return None
        total = 0
        for match in parts:
            amount = int(match.group(1))
            unit = match.group(2)
            if unit in {"s", "sec", "с", "сек"}:
                total += amount
            elif unit in {"m", "min", "м", "мин"}:
                total += amount * 60
            elif unit in {"h", "hr", "ч"}:
                total += amount * 3600
            else:
                total += amount * 86400

    if total < 1 or total > _MAX_DELAY:
        return None
    return total


def format_duration(seconds):
    seconds = max(0, int(seconds))
    parts = []
    for unit, label in ((86400, "д"), (3600, "ч"), (60, "м"), (1, "с")):
        amount, seconds = divmod(seconds, unit)
        if amount:
            parts.append(f"{amount}{label}")
    return " ".join(parts) or "0с"


class JobStore:
    """Small SQLite-backed timer queue. A job is claimed before sending."""

    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self):
        with self._lock, self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_name TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    due_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL,
                    source_message_id INTEGER,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT
                )
                """
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_due "
                "ON jobs(status, account_name, due_at)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_chat "
                "ON jobs(account_name, chat_id, status, id)"
            )

    def add_job(self, account_name, chat_id, body, due_at, source_message_id=None):
        body = str(body)
        if not body.strip():
            raise ValueError("Timer message cannot be empty.")
        if len(body) > 4096:
            raise ValueError("Telegram messages cannot exceed 4096 characters.")
        now = time.time()
        with self._lock, self._connect() as db:
            chat_count = db.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE account_name=? AND chat_id=?
                  AND status IN ('pending','paused','sending','uncertain')
                """,
                (str(account_name), int(chat_id)),
            ).fetchone()[0]
            if chat_count >= 50:
                raise ValueError("Лимит: не более 50 активных таймеров в одном чате.")
            account_count = db.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE account_name=?
                  AND status IN ('pending','paused','sending','uncertain')
                """,
                (str(account_name),),
            ).fetchone()[0]
            if account_count >= 500:
                raise ValueError("Лимит: не более 500 активных таймеров на аккаунт.")
            cursor = db.execute(
                """
                INSERT INTO jobs
                    (account_name, chat_id, body, due_at, status, created_at, source_message_id)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
                """,
                (str(account_name), int(chat_id), str(body), float(due_at), now, source_message_id),
            )
            return int(cursor.lastrowid)

    def list_jobs(self, account_name, chat_id, limit=15):
        with self._lock, self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM jobs
                WHERE account_name=? AND chat_id=?
                  AND status IN ('pending', 'paused', 'sending', 'uncertain', 'failed')
                ORDER BY due_at ASC, id ASC LIMIT ?
                """,
                (str(account_name), int(chat_id), max(1, min(int(limit), 50))),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_job(self, job_id, account_name, chat_id=None):
        query = "SELECT * FROM jobs WHERE id=? AND account_name=?"
        args = [int(job_id), str(account_name)]
        if chat_id is not None:
            query += " AND chat_id=?"
            args.append(int(chat_id))
        with self._lock, self._connect() as db:
            row = db.execute(query, args).fetchone()
            return dict(row) if row else None

    def cancel_job(self, job_id, account_name, chat_id=None):
        query = (
            "UPDATE jobs SET status='cancelled' "
            "WHERE id=? AND account_name=? AND status IN ('pending','paused','uncertain','failed')"
        )
        args = [int(job_id), str(account_name)]
        if chat_id is not None:
            query += " AND chat_id=?"
            args.append(int(chat_id))
        with self._lock, self._connect() as db:
            cursor = db.execute(query, args)
            return cursor.rowcount == 1

    def cancel_all(self, account_name, chat_id):
        with self._lock, self._connect() as db:
            cursor = db.execute(
                """
                UPDATE jobs SET status='cancelled'
                WHERE account_name=? AND chat_id=? AND status IN ('pending','paused')
                """,
                (str(account_name), int(chat_id)),
            )
            return cursor.rowcount

    def pause_job(self, job_id, account_name, chat_id=None):
        query = (
            "UPDATE jobs SET status='paused' "
            "WHERE id=? AND account_name=? AND status='pending'"
        )
        args = [int(job_id), str(account_name)]
        if chat_id is not None:
            query += " AND chat_id=?"
            args.append(int(chat_id))
        with self._lock, self._connect() as db:
            cursor = db.execute(query, args)
            return cursor.rowcount == 1

    def resume_job(self, job_id, account_name, chat_id=None):
        query = (
            "UPDATE jobs SET status='pending' "
            "WHERE id=? AND account_name=? AND status='paused'"
        )
        args = [int(job_id), str(account_name)]
        if chat_id is not None:
            query += " AND chat_id=?"
            args.append(int(chat_id))
        with self._lock, self._connect() as db:
            cursor = db.execute(query, args)
            return cursor.rowcount == 1

    def claim_due_jobs(self, account_name, now=None, limit=5):
        now = time.time() if now is None else float(now)
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """
                SELECT * FROM jobs
                WHERE account_name=? AND status='pending' AND due_at<=?
                ORDER BY due_at ASC, id ASC LIMIT ?
                """,
                (str(account_name), now, max(1, min(int(limit), 25))),
            ).fetchall()
            if not rows:
                db.commit()
                return []
            ids = [int(row["id"]) for row in rows]
            placeholders = ",".join("?" for _ in ids)
            db.execute(
                f"UPDATE jobs SET status='sending', attempts=attempts+1 "
                f"WHERE id IN ({placeholders}) AND status='pending'",
                ids,
            )
            db.commit()
            return [dict(row) for row in rows]

    def mark_sent(self, job_id):
        with self._lock, self._connect() as db:
            db.execute(
                "UPDATE jobs SET status='sent', last_error=NULL WHERE id=? AND status='sending'",
                (int(job_id),),
            )

    def retry_job(self, job_id, due_at, error):
        with self._lock, self._connect() as db:
            db.execute(
                """
                UPDATE jobs SET status='pending', due_at=?, last_error=?
                WHERE id=? AND status='sending'
                """,
                (float(due_at), str(error)[:1000], int(job_id)),
            )

    def mark_failed(self, job_id, error):
        with self._lock, self._connect() as db:
            db.execute(
                """
                UPDATE jobs SET status='failed', last_error=?
                WHERE id=? AND status='sending'
                """,
                (str(error)[:1000], int(job_id)),
            )

    def mark_uncertain(self, job_id, error):
        with self._lock, self._connect() as db:
            db.execute(
                """
                UPDATE jobs SET status='uncertain', last_error=?
                WHERE id=? AND status='sending'
                """,
                (str(error)[:1000], int(job_id)),
            )

    def retry_uncertain(self, job_id, account_name, chat_id=None):
        query = (
            "UPDATE jobs SET status='pending', due_at=?, last_error=NULL "
            "WHERE id=? AND account_name=? AND status='uncertain'"
        )
        args = [time.time(), int(job_id), str(account_name)]
        if chat_id is not None:
            query += " AND chat_id=?"
            args.append(int(chat_id))
        with self._lock, self._connect() as db:
            cursor = db.execute(query, args)
            return cursor.rowcount == 1

    def recover_interrupted_jobs(self):
        """Never blindly resend a job that may have been sent just before a crash."""
        with self._lock, self._connect() as db:
            cursor = db.execute(
                """
                UPDATE jobs
                SET status='uncertain',
                    last_error='Process stopped during send; not resent automatically'
                WHERE status='sending'
                """
            )
            return cursor.rowcount
