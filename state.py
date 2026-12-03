"""Durable, per-chat source photos and image-edit jobs."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex

from workflow import Image


@dataclass(frozen=True)
class Session:
    chat_id: int
    source_path: str | None
    rules: str
    next_note: str
    awaiting: str
    fix_job_id: str | None


@dataclass(frozen=True)
class Job:
    id: str
    chat_id: int
    source_path: str
    donor_path: str
    rules: str
    note: str
    correction: str
    previous_path: str | None
    extra_path: str | None
    donor_message_id: int | None
    result_message_id: int | None
    result_path: str | None
    status: str
    choices_json: str
    inspected: int


class State:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.files = root / "images"
        self.files.mkdir(exist_ok=True, mode=0o700)
        os.chmod(self.files, 0o700)
        self.database = root / "bot.sqlite3"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    chat_id INTEGER PRIMARY KEY,
                    source_path TEXT,
                    rules TEXT NOT NULL DEFAULT '',
                    next_note TEXT NOT NULL DEFAULT '',
                    awaiting TEXT NOT NULL DEFAULT 'source',
                    fix_job_id TEXT
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    source_path TEXT NOT NULL,
                    donor_path TEXT NOT NULL,
                    rules TEXT NOT NULL,
                    note TEXT NOT NULL,
                    correction TEXT NOT NULL DEFAULT '',
                    previous_path TEXT,
                    extra_path TEXT,
                    donor_message_id INTEGER,
                    result_message_id INTEGER,
                    result_path TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    choices_json TEXT NOT NULL DEFAULT '[]',
                    inspected INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS jobs_by_result
                    ON jobs(chat_id, result_message_id);
                CREATE INDEX IF NOT EXISTS jobs_by_donor
                    ON jobs(chat_id, donor_message_id);
            """)
        os.chmod(self.database, 0o600)

    def connect(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        return db

    def session(self, chat_id: int) -> Session:
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO sessions(chat_id) VALUES (?)", (chat_id,))
            row = db.execute("SELECT * FROM sessions WHERE chat_id=?", (chat_id,)).fetchone()
        return Session(**dict(row))

    def update_session(self, chat_id: int, **fields) -> Session:
        if not fields or set(fields) - {"source_path", "rules", "next_note", "awaiting", "fix_job_id"}:
            raise ValueError("Invalid session update")
        self.session(chat_id)
        assignments = ", ".join(f"{key}=?" for key in fields)
        with closing(self.connect()) as db, db:
            db.execute(
                f"UPDATE sessions SET {assignments} WHERE chat_id=?",
                (*fields.values(), chat_id),
            )
        return self.session(chat_id)

    def save_image(self, image: Image) -> str:
        suffix = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[image.mime_type]
        path = self.files / (token_hex(16) + suffix)
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(image.content)
        return str(path)

    @staticmethod
    def load_image(path: str) -> Image:
        file = Path(path)
        return Image.from_bytes(file.read_bytes(), file.name)

    def create_job(
        self, chat_id: int, source_path: str, donor_path: str, rules: str, note: str,
        donor_message_id: int | None, correction: str = "", previous_path: str | None = None,
        extra_path: str | None = None,
    ) -> Job:
        job_id = token_hex(8)
        with closing(self.connect()) as db, db:
            db.execute("""
                INSERT INTO jobs(id, chat_id, source_path, donor_path, rules, note,
                                 correction, previous_path, extra_path, donor_message_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (job_id, chat_id, source_path, donor_path, rules, note,
                  correction, previous_path, extra_path, donor_message_id))
        return self.job(job_id)

    def job(self, job_id: str) -> Job | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        values = {key: row[key] for key in Job.__dataclass_fields__}
        return Job(**values)

    def by_result(self, chat_id: int, message_id: int) -> Job | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE chat_id=? AND result_message_id=?",
                (chat_id, message_id),
            ).fetchone()
        return self.job(row["id"]) if row else None

    def by_donor(self, chat_id: int, message_id: int) -> Job | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE chat_id=? AND donor_message_id=?",
                (chat_id, message_id),
            ).fetchone()
        return self.job(row["id"]) if row else None

    def update_job(self, job_id: str, **fields) -> Job:
        if not fields or set(fields) - {"status", "note", "extra_path", "result_path",
                                         "result_message_id", "choices_json", "inspected"}:
            raise ValueError("Invalid job update")
        assignments = ", ".join(f"{key}=?" for key in fields)
        with closing(self.connect()) as db, db:
            db.execute(f"UPDATE jobs SET {assignments} WHERE id=?", (*fields.values(), job_id))
        return self.job(job_id)

    def queued_jobs(self) -> list[Job]:
        with closing(self.connect()) as db:
            ids = [row["id"] for row in db.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY created_at")]
        return [self.job(job_id) for job_id in ids]

    def ready_jobs(self, chat_id: int) -> list[Job]:
        with closing(self.connect()) as db:
            ids = [row["id"] for row in db.execute(
                "SELECT id FROM jobs WHERE chat_id=? AND status='ready' ORDER BY rowid", (chat_id,)
            )]
        return [self.job(job_id) for job_id in ids]

    def interrupted_jobs(self) -> list[Job]:
        with closing(self.connect()) as db, db:
            ids = [row["id"] for row in db.execute("SELECT id FROM jobs WHERE status='running'")]
            db.execute("UPDATE jobs SET status='interrupted' WHERE status='running'")
        return [self.job(job_id) for job_id in ids]
