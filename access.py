import sqlite3
from contextlib import closing
from pathlib import Path
from secrets import compare_digest


class InviteAccess:
    def __init__(self, path: Path, code: str) -> None:
        self.path = path
        self.code = code.strip().casefold().encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(path)) as database, database:
            database.execute("CREATE TABLE IF NOT EXISTS invite_users (telegram_id INTEGER PRIMARY KEY)")

    def users(self) -> set[int]:
        with closing(sqlite3.connect(self.path)) as database:
            return {row[0] for row in database.execute("SELECT telegram_id FROM invite_users")}

    def grant(self, user_id: int, message: str) -> bool:
        if not self.code or not compare_digest(message.strip().casefold().encode("utf-8"), self.code):
            return False
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("INSERT OR IGNORE INTO invite_users (telegram_id) VALUES (?)", (user_id,))
        return True
