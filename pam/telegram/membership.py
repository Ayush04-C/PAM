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


@dataclass(frozen=True)
class MemberSummary:
    user_id: int
    generation: int


@dataclass(frozen=True)
class InviteSummary:
    invite_id: int
    expires_at: int
    applicant_id: int | None


class MembershipStore:
    def __init__(self, path: Path) -> None:
        self._uri = path.resolve().as_uri()

    def initialize(self) -> None:
        """Initialize or upgrade the local database in one transaction."""
        with (
            closing(sqlite3.connect(self._uri, uri=True, timeout=1.0)) as database,
            database,
        ):
            database.execute("BEGIN IMMEDIATE")
            database.execute(
                """CREATE TABLE IF NOT EXISTS telegram_members (
                    telegram_user_id INTEGER PRIMARY KEY CHECK (telegram_user_id > 0),
                    active INTEGER NOT NULL CHECK (active IN (0, 1)),
                    generation INTEGER NOT NULL DEFAULT 1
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
                        CHECK (admin_notified IN (0, 1)),
                    canceled_at INTEGER
                )"""
            )
            if "generation" not in {
                row[1]
                for row in database.execute("PRAGMA table_info(telegram_members)")
            }:
                database.execute(
                    "ALTER TABLE telegram_members "
                    "ADD COLUMN generation INTEGER NOT NULL DEFAULT 1"
                )
            if "canceled_at" not in {
                row[1]
                for row in database.execute("PRAGMA table_info(telegram_invites)")
            }:
                database.execute(
                    "ALTER TABLE telegram_invites ADD COLUMN canceled_at INTEGER"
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
                       AND decision IS NULL AND canceled_at IS NULL""",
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
                       AND canceled_at IS NULL""",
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
                       ON CONFLICT (telegram_user_id) DO UPDATE
                       SET active = 1, generation = generation + 1
                       WHERE active = 0""",
                    (applicant_id,),
                )
            return int(applicant_id)

    def list_members(self, offset: int, limit: int) -> list[MemberSummary]:
        with closing(self._connect_for_read()) as database:
            rows = database.execute(
                """SELECT telegram_user_id, generation FROM telegram_members
                   WHERE active = 1 ORDER BY telegram_user_id LIMIT ? OFFSET ?""",
                (limit, offset),
            )
            return [MemberSummary(*row) for row in rows]

    def list_invites(self, offset: int, limit: int) -> list[InviteSummary]:
        with closing(self._connect_for_read()) as database:
            rows = database.execute(
                """SELECT id, expires_at, applicant_id FROM telegram_invites
                   WHERE expires_at > ? AND decision IS NULL AND canceled_at IS NULL
                   ORDER BY id DESC LIMIT ? OFFSET ?""",
                (int(time()), limit, offset),
            )
            return [InviteSummary(*row) for row in rows]

    def get_invite(self, invite_id: int) -> InviteSummary | None:
        with closing(self._connect_for_read()) as database:
            row = database.execute(
                """SELECT id, expires_at, applicant_id FROM telegram_invites
                   WHERE id = ? AND expires_at > ?
                       AND decision IS NULL AND canceled_at IS NULL""",
                (invite_id, int(time())),
            ).fetchone()
            return InviteSummary(*row) if row is not None else None

    def cancel_invite(self, invite_id: int) -> bool:
        with closing(self._connect_for_write()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            now = int(time())
            update = database.execute(
                """UPDATE telegram_invites SET canceled_at = ?
                   WHERE id = ? AND expires_at > ?
                       AND decision IS NULL AND canceled_at IS NULL""",
                (now, invite_id, now),
            )
            return update.rowcount == 1

    def revoke_member(self, user_id: int, generation: int) -> bool:
        """Revoke the selected membership and invalidate its pending invites."""
        with closing(self._connect_for_write()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            update = database.execute(
                """UPDATE telegram_members SET active = 0
                   WHERE telegram_user_id = ? AND active = 1 AND generation = ?""",
                (user_id, generation),
            )
            if update.rowcount != 1:
                return False
            database.execute(
                """UPDATE telegram_invites SET canceled_at = ? WHERE applicant_id = ?
                   AND decision IS NULL AND canceled_at IS NULL""",
                (int(time()), user_id),
            )
            return True

    def _connect_for_read(self) -> sqlite3.Connection:
        return sqlite3.connect(f"{self._uri}?mode=ro", uri=True, timeout=1.0)

    def _connect_for_write(self) -> sqlite3.Connection:
        return sqlite3.connect(f"{self._uri}?mode=rw", uri=True, timeout=1.0)


def _token_digest(token: str) -> bytes:
    return sha256(token.encode("ascii")).digest()
