"""Offline tests for Telegram administration and model-free membership."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr
from telegram import Update
from telegram.request import HTTPXRequest

from pam.config import TelegramSettings
from pam.telegram import bot
from pam.telegram.adapter import (
    ACCESS_DENIED_MESSAGE,
    COMMANDS_ONLY_MESSAGE,
    HELP_MESSAGE,
    START_MESSAGE,
)
from pam.telegram.membership import MembershipStore


@pytest.fixture
def telegram_requests(monkeypatch: pytest.MonkeyPatch):
    requests = []

    async def do_request(self, url, method, request_data=None, **kwargs):
        assert urlsplit(url).hostname == "api.telegram.org"
        endpoint = url.rsplit("/", 1)[-1]
        payload = request_data.parameters if request_data is not None else {}
        if endpoint == "getMe":
            result = {
                "id": 999,
                "first_name": "PAM",
                "username": "pam_bot",
                "is_bot": True,
            }
        else:
            assert endpoint in {"sendMessage", "answerCallbackQuery", "editMessageText"}
            requests.append((endpoint, payload))
            result = True
            if endpoint == "sendMessage":
                result = {
                    "message_id": 2,
                    "date": 1,
                    "chat": {"id": payload["chat_id"], "type": "private"},
                    "text": payload["text"],
                }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def unexpected_network(*args, **kwargs):
        pytest.fail("Telegram attempted an external request outside the mocked Bot API")

    monkeypatch.setattr(httpx.AsyncClient, "send", unexpected_network)
    monkeypatch.setattr(HTTPXRequest, "do_request", do_request)
    return requests


@pytest.fixture
def telegram_settings(tmp_path):
    return TelegramSettings(
        _env_file=None,
        telegram_enabled=True,
        telegram_bot_token=SecretStr("123:test-token"),
        telegram_admin_user_id=7,
        telegram_membership_path=tmp_path / "members.sqlite3",
    )


def save_membership(path, user_id, active):
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(
            "INSERT OR REPLACE INTO telegram_members (telegram_user_id, active) "
            "VALUES (?, ?)",
            (user_id, active),
        )


def admin_update(
    application,
    *,
    user_id=7,
    chat_id=7,
    chat_type="private",
    callback=None,
    inline=False,
    text="/admin",
    is_bot=False,
):
    sender = {"id": user_id, "first_name": "Tester", "is_bot": is_bot}
    message = {
        "message_id": 1,
        "date": 1,
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
    }
    if text.startswith("/"):
        message["entities"] = [
            {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
        ]
    payload = {"update_id": 1}
    if callback is None:
        if user_id is not None:
            message["from"] = sender
        payload["message"] = message
    else:
        query = {
            "id": "test",
            "from": sender,
            "chat_instance": "test",
            "data": callback,
        }
        if inline:
            query["inline_message_id"] = "test"
        else:
            query["message"] = message
        payload["callback_query"] = query
    return Update.de_json(payload, application.bot)


async def test_private_admin_can_open_and_navigate_menu(
    telegram_requests, telegram_settings
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    async with application:
        await application.process_update(admin_update(application))
        endpoint, menu = telegram_requests[0]
        assert endpoint == "sendMessage"
        assert menu["text"] == "PAM admin"
        access_button = menu["reply_markup"]["inline_keyboard"][0][0]
        assert access_button["text"] == "Access policy"
        await application.process_update(
            admin_update(application, callback=access_button["callback_data"])
        )
        endpoint, policy = telegram_requests[2]
        assert endpoint == "editMessageText"
        assert "active membership" in policy["text"]
        back_button = policy["reply_markup"]["inline_keyboard"][0][0]
        await application.process_update(
            admin_update(application, callback=back_button["callback_data"])
        )
        assert telegram_requests[4][1]["text"] == "PAM admin"

    assert [endpoint for endpoint, _ in telegram_requests] == [
        "sendMessage",
        "answerCallbackQuery",
        "editMessageText",
        "answerCallbackQuery",
        "editMessageText",
    ]


@pytest.mark.parametrize(
    ("admin_id", "user_id", "chat_id", "chat_type"),
    [
        (7, 8, 8, "private"),
        (7, 9, 9, "private"),
        (7, 7, -10, "supergroup"),
        (7, 7, 8, "private"),
        (7, None, 7, "private"),
        (None, 7, 7, "private"),
    ],
)
async def test_admin_menu_rejects_unauthorized_commands(
    telegram_requests, telegram_settings, admin_id, user_id, chat_id, chat_type
) -> None:
    telegram_settings.telegram_admin_user_id = admin_id
    application = bot.build_telegram_application(telegram_settings)
    save_membership(telegram_settings.telegram_membership_path, 8, True)
    async with application:
        await application.process_update(
            admin_update(
                application, user_id=user_id, chat_id=chat_id, chat_type=chat_type
            )
        )

    [(endpoint, payload)] = telegram_requests
    assert endpoint == "sendMessage"
    assert payload["text"] == ACCESS_DENIED_MESSAGE
    assert "reply_markup" not in payload


@pytest.mark.parametrize(
    ("admin_id", "user_id", "chat_id", "chat_type", "inline", "action", "response"),
    [
        (7, 8, 8, "private", False, "access", ACCESS_DENIED_MESSAGE),
        (7, 7, -10, "group", False, "access", ACCESS_DENIED_MESSAGE),
        (7, 7, 8, "private", False, "home", ACCESS_DENIED_MESSAGE),
        (7, 7, 7, "private", True, "home", ACCESS_DENIED_MESSAGE),
        (None, 7, 7, "private", False, "access", ACCESS_DENIED_MESSAGE),
        (7, 7, 7, "private", False, "other", "Menu option unavailable."),
    ],
)
async def test_admin_buttons_reject_unauthorized_or_unknown_requests(
    telegram_requests,
    telegram_settings,
    admin_id,
    user_id,
    chat_id,
    chat_type,
    inline,
    action,
    response,
) -> None:
    telegram_settings.telegram_admin_user_id = admin_id
    application = bot.build_telegram_application(telegram_settings)
    save_membership(telegram_settings.telegram_membership_path, 8, True)
    async with application:
        await application.process_update(
            admin_update(
                application,
                user_id=user_id,
                chat_id=chat_id,
                chat_type=chat_type,
                inline=inline,
                callback=f"pam_admin:{action}",
            )
        )

    [(endpoint, payload)] = telegram_requests
    assert endpoint == "answerCallbackQuery"
    assert payload["text"] == response
    assert payload["show_alert"] is True


def test_telegram_admin_config_requires_one_positive_id(monkeypatch) -> None:
    monkeypatch.setenv("PAM_TELEGRAM_ADMIN_USER_ID", "7")
    assert TelegramSettings(_env_file=None).telegram_admin_user_id == 7
    for value in ("0", "-7", "7,8", "some_username"):
        monkeypatch.setenv("PAM_TELEGRAM_ADMIN_USER_ID", value)
        with pytest.raises(ValueError, match="telegram_admin_user_id"):
            TelegramSettings(_env_file=None)


def test_telegram_starts_with_only_telegram_settings(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "PAM_TELEGRAM_ENABLED=true\n"
        "PAM_TELEGRAM_BOT_TOKEN=123:test-token\n"
        "PAM_TELEGRAM_ADMIN_USER_ID=7\n"
        "PAM_TELEGRAM_MEMBERSHIP_PATH=members.sqlite3\n"
        "PAM_TELEGRAM_ALLOWED_USER_IDS=8\n"
        "PAM_MODEL_PROVIDER=bharatcode\n"
        "PAM_CALENDAR_BACKEND=google\n"
        "PAM_DRIVE_ENABLED=true\n"
        "PAM_MEMORY_BACKEND=supermemory\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pam.telegram import bot

settings = bot.TelegramSettings()
assert settings.telegram_admin_user_id == 7
bot.build_telegram_application(settings)
assert settings.telegram_membership_path.is_file()
assert not hasattr(settings, 'telegram_allowed_user_ids')
assert not any(
    name.startswith(('pam.conversation', 'pam.mcp', 'pam.integrations', 'pam.memory'))
    for name in sys.modules
)
""",
        ],
        cwd=tmp_path,
        check=True,
        timeout=15,
    )


@pytest.mark.parametrize("token", [None, " "])
def test_enabled_telegram_requires_a_token(token) -> None:
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        TelegramSettings(
            _env_file=None, telegram_enabled=True, telegram_bot_token=token
        )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/start", START_MESSAGE),
        ("/start synthetic-invite", START_MESSAGE),
        ("/help", HELP_MESSAGE),
        ("My private message and appointment details", COMMANDS_ONLY_MESSAGE),
        ("/new", COMMANDS_ONLY_MESSAGE),
        ("/unknown", COMMANDS_ONLY_MESSAGE),
    ],
)
async def test_member_requests_return_fixed_replies(
    telegram_requests, telegram_settings, text, expected
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    save_membership(telegram_settings.telegram_membership_path, 8, True)
    async with application:
        await application.process_update(
            admin_update(application, user_id=8, chat_id=8, text=text)
        )

    [(endpoint, payload)] = telegram_requests
    assert endpoint == "sendMessage"
    assert payload["text"] == expected


@pytest.mark.parametrize(
    ("user_id", "chat_id", "chat_type", "is_bot"),
    [
        (9, 9, "private", False),  # unknown
        (10, 10, "private", False),  # inactive
        (7, 7, "private", False),  # admin without membership
        (8, 8, "private", True),
        (8, -10, "group", False),
        (8, 9, "private", False),
        (None, 8, "private", False),
    ],
)
async def test_member_access_denied_outside_active_private_membership(
    telegram_requests, telegram_settings, user_id, chat_id, chat_type, is_bot
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    save_membership(telegram_settings.telegram_membership_path, 8, True)
    save_membership(telegram_settings.telegram_membership_path, 10, False)
    async with application:
        await application.process_update(
            admin_update(
                application,
                user_id=user_id,
                chat_id=chat_id,
                chat_type=chat_type,
                is_bot=is_bot,
                text="/start",
            )
        )

    [(endpoint, payload)] = telegram_requests
    assert endpoint == "sendMessage"
    assert payload["text"] == ACCESS_DENIED_MESSAGE


async def test_membership_persists_and_is_checked_each_time(
    telegram_requests, telegram_settings
) -> None:
    path = telegram_settings.telegram_membership_path
    first = bot.build_telegram_application(telegram_settings)
    async with first:
        await first.process_update(
            admin_update(first, user_id=8, chat_id=8, text="/help")
        )
        save_membership(path, 8, True)
        await first.process_update(
            admin_update(first, user_id=8, chat_id=8, text="/help")
        )

    second = bot.build_telegram_application(telegram_settings)
    async with second:
        await second.process_update(
            admin_update(second, user_id=8, chat_id=8, text="/help")
        )
        save_membership(path, 8, False)
        await second.process_update(
            admin_update(second, user_id=8, chat_id=8, text="/help")
        )

    assert [payload["text"] for _, payload in telegram_requests] == [
        ACCESS_DENIED_MESSAGE,
        HELP_MESSAGE,
        HELP_MESSAGE,
        ACCESS_DENIED_MESSAGE,
    ]


@pytest.mark.parametrize("broken_store", ["missing", "corrupt"])
async def test_storage_failure_denies_access(
    telegram_requests, telegram_settings, broken_store, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(logging.getLogger("pam"), "propagate", True)
    application = bot.build_telegram_application(telegram_settings)
    path = telegram_settings.telegram_membership_path
    save_membership(path, 8, True)
    if broken_store == "missing":
        path.unlink()
    else:
        path.write_bytes(b"invalid SQLite data")
    async with application:
        await application.process_update(
            admin_update(application, user_id=8, chat_id=8, text="/help")
        )

    [(endpoint, payload)] = telegram_requests
    assert endpoint == "sendMessage"
    assert payload["text"] == ACCESS_DENIED_MESSAGE
    assert caplog.messages == ["Telegram membership lookup failed"]


def test_unavailable_storage_at_startup_stops_before_polling(
    telegram_settings, monkeypatch
) -> None:
    telegram_settings.telegram_membership_path = (
        telegram_settings.telegram_membership_path.parent
        / "missing"
        / "members.sqlite3"
    )
    monkeypatch.setattr(bot, "TelegramSettings", lambda: telegram_settings)
    with pytest.raises(SystemExit, match="membership storage is unavailable"):
        bot.main()


def test_invalid_telegram_token_exits_without_echoing_the_secret(
    telegram_settings, monkeypatch
) -> None:
    from telegram.error import InvalidToken

    token = "telegram-token-do-not-echo"
    telegram_settings.telegram_bot_token = SecretStr(token)
    application = bot.build_telegram_application(telegram_settings)

    def reject_token(self, **kwargs):
        assert kwargs["allowed_updates"] == ["message", "callback_query"]
        raise InvalidToken(token)

    monkeypatch.setattr(bot, "TelegramSettings", lambda: telegram_settings)
    monkeypatch.setattr(type(application), "run_polling", reject_token)
    with pytest.raises(SystemExit, match="was rejected") as error:
        bot.main()
    assert token not in str(error.value)


async def create_invite_via_menu(application, requests):
    await application.process_update(admin_update(application))
    keyboard = requests[-1][1]["reply_markup"]["inline_keyboard"]
    [button] = [row[0] for row in keyboard if row[0]["text"] == "Create invite"]
    await application.process_update(
        admin_update(application, callback=button["callback_data"])
    )
    endpoint, invite_message = requests[-1]
    assert endpoint == "editMessageText"
    link = urlsplit(invite_message["text"].splitlines()[-1])
    assert (link.scheme, link.netloc, link.path) == ("https", "t.me", "/pam_bot")
    assert invite_message["link_preview_options"]["is_disabled"] is True
    return parse_qs(link.query)["start"][0]


async def claim_invite_via_start(application, payload, user_id):
    await application.process_update(
        admin_update(
            application, user_id=user_id, chat_id=user_id, text=f"/start {payload}"
        )
    )


def decision_buttons(requests):
    endpoint, prompt = requests[-2]
    assert endpoint == "sendMessage"
    assert prompt["chat_id"] == 7
    assert prompt["protect_content"] is True
    return {
        button["text"]: button["callback_data"]
        for button in prompt["reply_markup"]["inline_keyboard"][0]
    }


@pytest.mark.parametrize("choice", ["Approve", "Deny"])
async def test_admin_invite_and_decision_survive_a_restart(
    telegram_requests, telegram_settings, choice
) -> None:
    first = bot.build_telegram_application(telegram_settings)
    async with first:
        payload = await create_invite_via_menu(first, telegram_requests)
        await claim_invite_via_start(first, payload, user_id=8)
        assert (
            telegram_requests[-2][1]["text"]
            == "Bot access request from Telegram user ID 8."
        )
        buttons = decision_buttons(telegram_requests)
        assert (
            telegram_requests[-1][1]["text"]
            == "Your request is pending admin approval."
        )

        before_retry = len(telegram_requests)
        await claim_invite_via_start(first, payload, user_id=8)
        assert len(telegram_requests) == before_retry + 1
        await claim_invite_via_start(first, payload, user_id=9)
        assert "already used" in telegram_requests[-1][1]["text"]
        await first.process_update(
            admin_update(first, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE

    with closing(
        sqlite3.connect(telegram_settings.telegram_membership_path)
    ) as database:
        rows = database.execute("SELECT * FROM telegram_invites").fetchall()
    assert len(rows) == 1
    assert len(rows[0][1]) == 32
    assert (
        payload.removeprefix("invite_").encode()
        not in telegram_settings.telegram_membership_path.read_bytes()
    )

    second = bot.build_telegram_application(telegram_settings)
    async with second:
        await second.process_update(admin_update(second, callback=buttons[choice]))
        assert telegram_requests[-2][1]["chat_id"] == 8
        result = "approved" if choice == "Approve" else "denied"
        assert (
            telegram_requests[-1][1]["text"]
            == f"Access {result} for Telegram user ID 8."
        )
        other = "Deny" if choice == "Approve" else "Approve"
        await second.process_update(admin_update(second, callback=buttons[other]))
        assert telegram_requests[-1][0] == "answerCallbackQuery"
        assert "already handled" in telegram_requests[-1][1]["text"]

    third = bot.build_telegram_application(telegram_settings)
    async with third:
        await third.process_update(
            admin_update(third, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == (
            HELP_MESSAGE if choice == "Approve" else ACCESS_DENIED_MESSAGE
        )
        await third.process_update(
            admin_update(third, user_id=9, chat_id=9, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE


async def test_invites_reject_out_of_scope_actions(
    telegram_requests, telegram_settings
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    async with application:
        await application.process_update(
            admin_update(application, user_id=8, chat_id=8, callback="pam_admin:invite")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE
        payload = await create_invite_via_menu(application, telegram_requests)
        await application.process_update(
            admin_update(
                application,
                user_id=9,
                chat_id=-10,
                chat_type="group",
                text=f"/start {payload}",
            )
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE
        await claim_invite_via_start(application, payload + " !", user_id=9)
        assert "invalid" in telegram_requests[-1][1]["text"]
        await claim_invite_via_start(application, payload, user_id=8)
        buttons = decision_buttons(telegram_requests)
        for sender, chat, chat_type in [(8, 8, "private"), (7, -10, "group")]:
            await application.process_update(
                admin_update(
                    application,
                    user_id=sender,
                    chat_id=chat,
                    chat_type=chat_type,
                    callback=buttons["Approve"],
                )
            )
            assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE
        await application.process_update(
            admin_update(application, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE


async def test_invite_expires_for_both_claim_and_approval(
    telegram_requests, telegram_settings, monkeypatch
) -> None:
    monkeypatch.setattr("pam.telegram.membership.time", lambda: 100)
    application = bot.build_telegram_application(telegram_settings)
    async with application:
        still_unused = await create_invite_via_menu(application, telegram_requests)
        to_claim = await create_invite_via_menu(application, telegram_requests)
        await claim_invite_via_start(application, to_claim, user_id=8)
        buttons = decision_buttons(telegram_requests)
        monkeypatch.setattr("pam.telegram.membership.time", lambda: 100 + 24 * 60 * 60)
        await claim_invite_via_start(application, still_unused, user_id=9)
        assert "expired" in telegram_requests[-1][1]["text"]
        await application.process_update(
            admin_update(application, callback=buttons["Approve"])
        )
        assert "expired" in telegram_requests[-1][1]["text"]
        await application.process_update(
            admin_update(application, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE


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


async def test_failed_admin_notification_can_be_retried_only_by_claimant(
    telegram_requests, telegram_settings, monkeypatch
) -> None:
    original_request = HTTPXRequest.do_request
    failed_once = False

    async def fail_first_notification(self, url, method, request_data=None, **kwargs):
        nonlocal failed_once
        if (
            not failed_once
            and url.endswith("/sendMessage")
            and request_data.parameters["text"].startswith("Bot access request")
        ):
            failed_once = True
            return 403, b'{"ok": false, "error_code": 403, "description": "Forbidden"}'
        return await original_request(self, url, method, request_data, **kwargs)

    monkeypatch.setattr(HTTPXRequest, "do_request", fail_first_notification)
    application = bot.build_telegram_application(telegram_settings)
    async with application:
        payload = await create_invite_via_menu(application, telegram_requests)
        await claim_invite_via_start(application, payload, user_id=8)
        assert "retry delivery" in telegram_requests[-1][1]["text"]
        await claim_invite_via_start(application, payload, user_id=9)
        assert "already used" in telegram_requests[-1][1]["text"]
        await claim_invite_via_start(application, payload, user_id=8)
        assert "Approve" in decision_buttons(telegram_requests)
        assert (
            telegram_requests[-1][1]["text"]
            == "Your request is pending admin approval."
        )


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


def screen_buttons(requests):
    return {
        button["text"]: button["callback_data"]
        for row in requests[-1][1]["reply_markup"]["inline_keyboard"]
        for button in row
    }


async def press_admin_button(application, requests, label):
    callback = screen_buttons(requests)[label]
    await application.process_update(admin_update(application, callback=callback))
    return callback


async def test_stage4_lists_open_and_pending_invites_and_cancels_both(
    telegram_requests, telegram_settings, monkeypatch
) -> None:
    monkeypatch.setattr("pam.telegram.membership.time", lambda: 100)
    store = MembershipStore(telegram_settings.telegram_membership_path)
    store.initialize()
    store.create_invite()
    monkeypatch.setattr("pam.telegram.membership.time", lambda: 100 + 24 * 60 * 60)

    application = bot.build_telegram_application(telegram_settings)
    async with application:
        open_payload = await create_invite_via_menu(application, telegram_requests)
        pending_payload = await create_invite_via_menu(application, telegram_requests)
        await claim_invite_via_start(application, pending_payload, user_id=8)
        approval = decision_buttons(telegram_requests)["Approve"]
        await application.process_update(admin_update(application))
        await press_admin_button(application, telegram_requests, "Invites")
        invite_buttons = screen_buttons(telegram_requests)
        assert "#1 · Open" not in invite_buttons
        assert "#2 · Open" in invite_buttons
        assert "#3 · Pending · Telegram user ID 8" in invite_buttons
        await press_admin_button(application, telegram_requests, "#2 · Open")
        assert "Expires " in telegram_requests[-1][1]["text"]
        assert "Approve" not in screen_buttons(telegram_requests)
        cancel_open = await press_admin_button(
            application, telegram_requests, "Cancel invite"
        )
        assert telegram_requests[-1][1]["text"] == "Invite #2 canceled."
        await application.process_update(
            admin_update(application, callback=cancel_open)
        )
        assert "no longer available" in telegram_requests[-1][1]["text"]
        await claim_invite_via_start(application, open_payload, user_id=9)
        assert "invalid" in telegram_requests[-1][1]["text"]

        await application.process_update(
            admin_update(application, callback="pam_admin:invites:0")
        )
        await press_admin_button(
            application, telegram_requests, "#3 · Pending · Telegram user ID 8"
        )
        assert {"Approve", "Deny", "Cancel invite"} <= screen_buttons(
            telegram_requests
        ).keys()
        await press_admin_button(application, telegram_requests, "Cancel invite")
        assert telegram_requests[-1][1]["text"] == "Invite #3 canceled."

    restarted = bot.build_telegram_application(telegram_settings)
    async with restarted:
        await restarted.process_update(admin_update(restarted, callback=approval))
        assert "already handled" in telegram_requests[-1][1]["text"]
        await claim_invite_via_start(restarted, pending_payload, user_id=8)
        assert "invalid" in telegram_requests[-1][1]["text"]
        await restarted.process_update(
            admin_update(restarted, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE
        await restarted.process_update(
            admin_update(restarted, callback="pam_admin:invites:0")
        )
        assert "No results" in telegram_requests[-1][1]["text"]


async def test_stage4_can_approve_from_pending_invite_details(
    telegram_requests, telegram_settings
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    async with application:
        payload = await create_invite_via_menu(application, telegram_requests)
        await claim_invite_via_start(application, payload, user_id=8)
        await application.process_update(
            admin_update(application, callback="pam_admin:invites:0")
        )
        await press_admin_button(
            application, telegram_requests, "#1 · Pending · Telegram user ID 8"
        )
        await press_admin_button(application, telegram_requests, "Approve")
        assert (
            telegram_requests[-1][1]["text"]
            == "Access approved for Telegram user ID 8."
        )
        await press_admin_button(application, telegram_requests, "Back to invites")
        assert "No results" in telegram_requests[-1][1]["text"]
        await application.process_update(
            admin_update(application, callback="pam_admin:members:0")
        )
        assert "8" in screen_buttons(telegram_requests)


async def test_stage4_revokes_immediately_and_rejects_stale_buttons_after_reapproval(
    telegram_requests, telegram_settings
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    store = MembershipStore(telegram_settings.telegram_membership_path)
    initial = store.claim_invite(store.create_invite(), 8)
    extra = store.claim_invite(store.create_invite(), 8)
    assert initial is not None and extra is not None
    assert store.decide_invite(initial.invite_id, "approved") == 8

    async with application:
        await application.process_update(admin_update(application))
        await press_admin_button(application, telegram_requests, "Members")
        await press_admin_button(application, telegram_requests, "8")
        assert (
            telegram_requests[-1][1]["text"] == "Revoke access for Telegram user ID 8?"
        )
        await application.process_update(
            admin_update(application, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == HELP_MESSAGE
        await application.process_update(
            admin_update(application, callback="pam_admin:members:0")
        )
        await press_admin_button(application, telegram_requests, "8")
        confirmation = await press_admin_button(
            application, telegram_requests, "Revoke access"
        )
        assert (
            telegram_requests[-1][1]["text"] == "Access revoked for Telegram user ID 8."
        )
        await application.process_update(
            admin_update(application, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE

    restarted = bot.build_telegram_application(telegram_settings)
    async with restarted:
        await restarted.process_update(
            admin_update(restarted, callback=f"pam_admin:approve:{extra.invite_id}")
        )
        assert "already handled" in telegram_requests[-1][1]["text"]
        await restarted.process_update(admin_update(restarted, callback=confirmation))
        assert "membership changed" in telegram_requests[-1][1]["text"]
        await restarted.process_update(
            admin_update(restarted, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE
        reapply = store.claim_invite(store.create_invite(), 8)
        assert reapply is not None
        assert store.decide_invite(reapply.invite_id, "approved") == 8
        await restarted.process_update(admin_update(restarted, callback=confirmation))
        assert "membership changed" in telegram_requests[-1][1]["text"]
        await restarted.process_update(
            admin_update(restarted, user_id=8, chat_id=8, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == HELP_MESSAGE


@pytest.mark.parametrize(
    "callback",
    [
        "members:0",
        "invites:0",
        "view_invite:1",
        "cancel_invite:1",
        "revoke:8:1",
        "confirm_revoke:8:1",
    ],
)
async def test_stage4_member_cannot_view_or_mutate_admin_state(
    telegram_requests, telegram_settings, callback
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    store = MembershipStore(telegram_settings.telegram_membership_path)
    token = store.create_invite()
    save_membership(telegram_settings.telegram_membership_path, 8, True)
    async with application:
        await application.process_update(
            admin_update(
                application, user_id=8, chat_id=8, callback=f"pam_admin:{callback}"
            )
        )
    [(endpoint, payload)] = telegram_requests
    assert endpoint == "answerCallbackQuery"
    assert payload["text"] == ACCESS_DENIED_MESSAGE
    assert store.is_active(8)
    assert store.claim_invite(token, 9) is not None


async def test_stage4_lists_paginate_and_exclude_inactive_members(
    telegram_requests, telegram_settings
) -> None:
    application = bot.build_telegram_application(telegram_settings)
    path = telegram_settings.telegram_membership_path
    store = MembershipStore(path)
    for user_id in range(10, 19):
        save_membership(path, user_id, True)
        store.create_invite()
    save_membership(path, 9, False)
    async with application:
        for section, first, last in [
            ("Members", "10", "18"),
            ("Invites", "#9 · Open", "#1 · Open"),
        ]:
            await application.process_update(admin_update(application))
            await press_admin_button(application, telegram_requests, section)
            buttons = screen_buttons(telegram_requests)
            assert first in buttons and last not in buttons and "9" not in buttons
            await press_admin_button(application, telegram_requests, "Next")
            buttons = screen_buttons(telegram_requests)
            assert last in buttons and "Next" not in buttons
            await press_admin_button(application, telegram_requests, "Previous")
            assert first in screen_buttons(telegram_requests)


async def test_stage4_cancel_and_approval_cannot_both_succeed(tmp_path) -> None:
    store = MembershipStore(tmp_path / "members.sqlite3")
    store.initialize()
    claim = store.claim_invite(store.create_invite(), 8)
    assert claim is not None
    canceled, approved = await asyncio.gather(
        asyncio.to_thread(store.cancel_invite, claim.invite_id),
        asyncio.to_thread(store.decide_invite, claim.invite_id, "approved"),
    )
    assert canceled == (approved is None)
    assert store.is_active(8) == (approved == 8)
    assert store.get_invite(claim.invite_id) is None


def test_stage4_migrates_existing_memberships_and_invites(tmp_path) -> None:
    from hashlib import sha256

    path = tmp_path / "members.sqlite3"
    token = "existing-invite-token"
    with closing(sqlite3.connect(path)) as database, database:
        database.executescript(
            """CREATE TABLE telegram_members (
                telegram_user_id INTEGER PRIMARY KEY, active INTEGER NOT NULL
            );
            CREATE TABLE telegram_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash BLOB NOT NULL UNIQUE,
                expires_at INTEGER NOT NULL, applicant_id INTEGER,
                decision TEXT CHECK (decision IN ('approved', 'denied')),
                admin_notified INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO telegram_members VALUES (8, 1);"""
        )
        database.execute(
            "INSERT INTO telegram_invites (token_hash, expires_at) VALUES (?, ?)",
            (sha256(token.encode()).digest(), 4_000_000_000),
        )
    store = MembershipStore(path)
    store.initialize()
    store.initialize()
    [member] = store.list_members(0, 8)
    assert member.user_id == 8 and store.is_active(8)
    assert store.claim_invite(token, 9) is not None
    assert store.cancel_invite(1)
    assert store.revoke_member(member.user_id, member.generation)
    assert store.list_members(0, 8) == []
    assert store.list_invites(0, 8) == []
