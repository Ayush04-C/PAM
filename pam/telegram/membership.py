"""Local storage for Telegram membership, keyed by numeric sender ID."""

import logging
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Literal

logger = logging.getLogger("pam.telegram.membership")
_INVITE_LIFETIME_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class InviteClaim:
    invite_id: int
    needs_notification: bool


class MembershipStore:
    def __init__(self, path: Path) -> None:
        self._uri = path.resolve().as_uri()

    def initialize(self) -> None:
        """Create the membership and invite tables when missing."""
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
            database.execute(
                """CREATE TABLE IF NOT EXISTS telegram_invites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_hash BLOB NOT NULL UNIQUE,
                    expires_at INTEGER NOT NULL,
                    applicant_id INTEGER CHECK (applicant_id > 0),
                    decision TEXT CHECK (decision IN ('approved', 'denied')),
                    admin_notified INTEGER NOT NULL DEFAULT 0
                        CHECK (admin_notified IN (0, 1))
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

    def create_invite(self) -> str:
        """Return the link credential once and persist only its digest."""
        token = secrets.token_urlsafe(24)
        with closing(self._connect_for_write()) as database, database:
            database.execute(
                "INSERT INTO telegram_invites (token_hash, expires_at) VALUES (?, ?)",
                (_token_digest(token), int(time()) + _INVITE_LIFETIME_SECONDS),
            )
        return token

    def claim_invite(self, token: str, user_id: int) -> InviteClaim | None:
        """Bind an unused invite to one sender, or recover their pending claim."""
        digest = _token_digest(token)
        with closing(self._connect_for_write()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            now = int(time())
            if database.execute(
                "SELECT 1 FROM telegram_members "
                "WHERE telegram_user_id = ? AND active = 1",
                (user_id,),
            ).fetchone():
                return None
            row = database.execute(
                """SELECT id, applicant_id, admin_notified FROM telegram_invites
                   WHERE token_hash = ? AND expires_at > ?
                       AND decision IS NULL""",
                (digest, now),
            ).fetchone()
            if row is None:
                return None
            invite_id, applicant_id, admin_notified = row
            if applicant_id is None:
                database.execute(
                    "UPDATE telegram_invites SET applicant_id = ? WHERE id = ?",
                    (user_id, invite_id),
                )
            elif applicant_id != user_id:
                return None
            return InviteClaim(invite_id, not admin_notified)

    def mark_invite_notified(self, invite_id: int) -> None:
        with closing(self._connect_for_write()) as database, database:
            database.execute(
                "UPDATE telegram_invites SET admin_notified = 1 WHERE id = ?",
                (invite_id,),
            )

    def decide_invite(
        self, invite_id: int, decision: Literal["approved", "denied"]
    ) -> int | None:
        """Apply a pending decision and any membership grant in one transaction."""
        with closing(self._connect_for_write()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                """SELECT applicant_id FROM telegram_invites
                   WHERE id = ? AND applicant_id IS NOT NULL
                       AND expires_at > ? AND decision IS NULL
                      """,
                (invite_id, int(time())),
            ).fetchone()
            if row is None:
                return None
            (applicant_id,) = row
            database.execute(
                "UPDATE telegram_invites SET decision = ? WHERE id = ?",
                (decision, invite_id),
            )
            if decision == "approved":
                database.execute(
                    """INSERT INTO telegram_members (telegram_user_id, active)
                       VALUES (?, 1)
                       ON CONFLICT (telegram_user_id) DO UPDATE SET active = 1""",
                    (applicant_id,),
                )
            return int(applicant_id)

    def _connect_for_read(self) -> sqlite3.Connection:
        return sqlite3.connect(f"{self._uri}?mode=ro", uri=True, timeout=1.0)

    def _connect_for_write(self) -> sqlite3.Connection:
        return sqlite3.connect(f"{self._uri}?mode=rw", uri=True, timeout=1.0)


def _token_digest(token: str) -> bytes:
    return sha256(token.encode("ascii")).digest()
