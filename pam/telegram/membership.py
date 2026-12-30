"""Local storage for Telegram membership, keyed by numeric sender ID."""

import logging
import sqlite3
from contextlib import closing
from pathlib import Path

logger = logging.getLogger("pam.telegram.membership")


class MembershipStore:
    def __init__(self, path: Path) -> None:
        self._uri = path.resolve().as_uri()

    def initialize(self) -> None:
        """Create an empty membership table on first startup."""
        with (
            closing(sqlite3.connect(self._uri, uri=True, timeout=1.0)) as database,
            database,
        ):
            database.execute("BEGIN IMMEDIATE")
            database.execute(
                """CREATE TABLE IF NOT EXISTS telegram_members (
                    telegram_user_id INTEGER PRIMARY KEY CHECK (telegram_user_id > 0),
                    active INTEGER NOT NULL CHECK (active IN (0, 1))
                )"""
            )

    def is_active(self, user_id: int) -> bool:
        """Read current membership and deny access if it cannot be verified."""
        try:
            with closing(self._connect_for_read()) as database:
                row = database.execute(
                    "SELECT active FROM telegram_members WHERE telegram_user_id = ?",
                    (user_id,),
                ).fetchone()
        except sqlite3.Error:
            logger.warning("Telegram membership lookup failed")
            return False
        return bool(row == (1,))

    def _connect_for_read(self) -> sqlite3.Connection:
        return sqlite3.connect(f"{self._uri}?mode=ro", uri=True, timeout=1.0)
