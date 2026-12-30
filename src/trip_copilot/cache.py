"""Local cache of normalized records. Tuniu keys share a rolling account budget."""

import json
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from time import time


def digest(*parts) -> str:
    # Runner hashes the full v2 query before it knows the capability. Keep the
    # search policy in the hotel request context, outside the shared R1 key.
    if len(parts) == 3 and parts[0] == "v2" and isinstance(parts[2], dict):
        query = parts[2].copy()
        query.pop("hotel_top_k", None)
        parts = (*parts[:2], query)
    return sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Cache:
    def __init__(self, directory: Path):
        self.path = directory / "providers.sqlite3"
        self._reader: sqlite3.Connection | None = None
        self._pending: dict[str, str] = {}

    def _open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(self.path, timeout=0.25)

    @contextmanager
    def batch(self, *, offline: bool):
        """Keep an offline snapshot consistent and batch nonessential writes."""
        try:
            if self.path.exists():
                self._reader = sqlite3.connect(
                    self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.05
                )
                if offline:
                    self._reader.execute("BEGIN")
        except (OSError, sqlite3.Error, ValueError):
            pass
        try:
            yield self
        finally:
            if self._reader:
                self._reader.close()
                self._reader = None
        if self._pending and not offline:
            self._flush()
            self._pending.clear()

    def read(self, key: str) -> str | None:
        if self._reader:
            try:
                row = self._reader.execute(
                    "SELECT payload FROM response WHERE key=?", (key,)
                ).fetchone()
                if row:
                    return row[0]
            except sqlite3.Error:
                pass
        return None

    def queue(self, key: str, payload: str):
        self._pending[key] = payload

    def _flush(self):
        try:
            with closing(self._open()) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS response (key TEXT PRIMARY KEY, payload TEXT)"
                )
                db.executemany(
                    "INSERT OR REPLACE INTO response VALUES (?,?)", self._pending.items()
                )
        except (OSError, sqlite3.Error):
            pass  # The result is still usable without a cache.

    def reserve(self, account: str, *, now: float | None = None) -> float | None:
        """Return next permitted epoch on denial. Exceptions must stop the caller."""
        retry, _ = self.reserve_with_remaining(account, now=now)
        return retry

    def reserve_with_remaining(
        self, account: str, *, now: float | None = None
    ) -> tuple[float | None, int]:
        """Charge one call and snapshot the remaining capacity in the same transaction."""
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = time() if now is None else now
            db.execute("CREATE TABLE IF NOT EXISTS quota (account TEXT, at REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS pause (account TEXT PRIMARY KEY, until REAL)")
            db.execute("DELETE FROM quota WHERE account=? AND at<=?", (account, at - 86400))
            retry = db.execute("SELECT until FROM pause WHERE account=?", (account,)).fetchone()
            used = [
                r[0]
                for r in db.execute(
                    "SELECT at FROM quota WHERE account=? ORDER BY at DESC LIMIT 50", (account,)
                )
            ]
            until = max(
                retry[0] if retry else 0,
                used[4] + 60 if len(used) >= 5 else 0,
                used[49] + 86400 if len(used) >= 50 else 0,
            )
            if until > at:
                return until, 0
            db.execute("INSERT INTO quota VALUES(?,?)", (account, at))
            minute = sum(t > at - 60 for t in used)
            return None, min(5 - minute, 50 - len(used)) - 1

    def pause(self, account: str, until: float):
        with closing(self._open()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS pause (account TEXT PRIMARY KEY, until REAL)")
            db.execute(
                "INSERT INTO pause VALUES(?,?) ON CONFLICT(account) DO UPDATE SET until=max(until,excluded.until)",
                (account, until),
            )
