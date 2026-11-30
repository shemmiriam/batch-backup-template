"""SQLite persistence. A fresh connection per call keeps it thread-safe."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = Path(__file__).resolve().parent.parent / "schema.sql"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._conn()) as c:
            c.executescript(SCHEMA.read_text(encoding="utf-8"))
            c.commit()

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def _insert(self, table, **cols):
        keys = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        with closing(self._conn()) as c:
            cur = c.execute(f"INSERT INTO {table} ({keys}) VALUES ({marks})", list(cols.values()))
            c.commit()
            return cur.lastrowid

    def _update(self, table, row_id, **cols):
        # column names come from our own code, never from user input
        sets = ", ".join(f"{k}=?" for k in cols)
        with closing(self._conn()) as c:
            c.execute(f"UPDATE {table} SET {sets} WHERE id=?", [*cols.values(), row_id])
            c.commit()

    def _query(self, sql, args=()):
        with closing(self._conn()) as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    # backups
    def create_backup(self, **cols):
        return self._insert("backups", started_at=utcnow(), **cols)

    def update_backup(self, backup_id, **cols):
        self._update("backups", backup_id, **cols)

    def add_event(self, backup_id, stage, message=""):
        self._insert("backup_events", backup_id=backup_id, ts=utcnow(), stage=stage, message=message)

    def add_files(self, backup_id, rows):
        with closing(self._conn()) as c:
            c.executemany("INSERT OR REPLACE INTO backup_files VALUES (?,?,?,?)",
                          [(backup_id, p, s, h) for p, s, h in rows])
            c.commit()

    def file_hashes(self, backup_id):
        rows = self._query("SELECT rel_path, size, sha256 FROM backup_files WHERE backup_id=?", (backup_id,))
        return {r["rel_path"]: r for r in rows}

    def get_backup(self, backup_id):
        rows = self._query("SELECT * FROM backups WHERE id=?", (backup_id,))
        return rows[0] if rows else None

    def list_backups(self, only_completed=False):
        where = "WHERE status='completed'" if only_completed else ""
        return self._query(f"SELECT * FROM backups {where} ORDER BY id DESC")

    def latest_by_source(self):
        """Most recent backup row per source path."""
        rows = self._query("SELECT * FROM backups ORDER BY id")
        return {r["source_path"]: r for r in rows}

    def events(self, backup_id):
        return self._query("SELECT ts, stage, message FROM backup_events WHERE backup_id=? ORDER BY id", (backup_id,))

    # restores
    def create_restore(self, **cols):
        return self._insert("restores", started_at=utcnow(), **cols)

    def update_restore(self, restore_id, **cols):
        self._update("restores", restore_id, **cols)

    def list_restores(self):
        return self._query("SELECT * FROM restores ORDER BY id DESC")
