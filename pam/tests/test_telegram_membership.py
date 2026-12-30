"""Local storage checks for Telegram membership."""

import asyncio
import sqlite3
from contextlib import closing

import pytest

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


async def test_concurrent_claims_and_decisions_have_one_winner(tmp_path) -> None:
    store = MembershipStore(tmp_path / "members.sqlite3")
    store.initialize()
    token = store.create_invite()
    accounts = (8, 9, 10)
    claims = await asyncio.gather(
        *(
            asyncio.to_thread(store.claim_invite, token, candidate)
            for candidate in accounts
        )
    )
    [(applicant, claim)] = [
        (candidate, claim)
        for candidate, claim in zip(accounts, claims, strict=True)
        if claim is not None
    ]
    assert all(not store.is_active(candidate) for candidate in accounts)
    decisions = await asyncio.gather(
        asyncio.to_thread(store.decide_invite, claim.invite_id, "approved"),
        asyncio.to_thread(store.decide_invite, claim.invite_id, "denied"),
    )
    assert decisions.count(None) == 1 and applicant in decisions
    assert not any(
        store.is_active(candidate) for candidate in accounts if candidate != applicant
    )
    assert store.is_active(applicant) == (decisions[0] == applicant)


def test_membership_write_failure_rolls_back_approval(tmp_path) -> None:
    path = tmp_path / "members.sqlite3"
    store = MembershipStore(path)
    store.initialize()
    claim = store.claim_invite(store.create_invite(), 8)
    assert claim is not None
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(
            """CREATE TRIGGER reject_membership BEFORE INSERT ON telegram_members
               BEGIN SELECT RAISE(ABORT, 'test write failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="test write failure"):
        store.decide_invite(claim.invite_id, "approved")
    assert not store.is_active(8)
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("DROP TRIGGER reject_membership")
    assert store.decide_invite(claim.invite_id, "approved") == 8
    assert store.is_active(8)
