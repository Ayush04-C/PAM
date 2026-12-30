"""Local storage checks for Telegram membership."""

import sqlite3
from contextlib import closing

from pam.telegram.membership import MembershipStore


def test_empty_membership_store_denies_by_default(tmp_path):
    store = MembershipStore(tmp_path / "members.sqlite3")
    store.initialize()
    assert not store.is_active(123)


def test_membership_persists_in_a_new_store_instance(tmp_path):
    path = tmp_path / "members.sqlite3"
    store = MembershipStore(path)
    store.initialize()
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(
            "INSERT INTO telegram_members (telegram_user_id, active) VALUES (?, 1)",
            (123,),
        )
    reopened = MembershipStore(path)
    reopened.initialize()
    assert reopened.is_active(123)
