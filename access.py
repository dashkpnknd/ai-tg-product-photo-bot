import sqlite3
from contextlib import closing
from pathlib import Path


class InviteAccess:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(path)) as database, database:
            database.execute("CREATE TABLE IF NOT EXISTS invite_users (telegram_id INTEGER PRIMARY KEY)")

    def users(self) -> set[int]:
        with closing(sqlite3.connect(self.path)) as database:
            return {row[0] for row in database.execute("SELECT telegram_id FROM invite_users")}

    def grant(self, user_id: int) -> None:
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("INSERT OR IGNORE INTO invite_users (telegram_id) VALUES (?)", (user_id,))
