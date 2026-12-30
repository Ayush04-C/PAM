"""Offline tests for PAM's thin, private, text-only Telegram transport."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest
from telegram import Update
from telegram.request import HTTPXRequest

from pam.application import AvailabilityService, FakeCalendarReader
from pam.config import Settings
from pam.conversation.mcp_client import local_client_from_server
from pam.conversation.models import ModelDecision, ToolCall
from pam.conversation.provider import ScriptedModelProvider
from pam.conversation.service import ConversationService
from pam.domain import DISPLAY_TIMEZONE, CalendarEvent
from pam.mcp.calendar import create_calendar_mcp_server
from pam.telegram import bot
from pam.telegram.adapter import (
    ACCESS_DENIED_MESSAGE,
    HELP_MESSAGE,
    MAX_INCOMING_TEXT_LENGTH,
    MAX_OUTGOING_TEXT_LENGTH,
    PRIVATE_CHAT_MESSAGE,
    SERVICE_FAILURE_MESSAGE,
    START_MESSAGE,
    TEXT_ONLY_MESSAGE,
    TOO_LONG_MESSAGE,
    TelegramAdapter,
    split_telegram_text,
)


class RecordingConversation:
    def __init__(self, response: str = "You are free.") -> None:
        self.response = response
        self.messages: list[str] = []
        self.session_ids: list[str] = []
        self.cleared_session_ids: list[str] = []
        self.fail = False

    async def respond(
        self, user_message: str, *, session_id: str, memory_owner: object
    ) -> str:
        del memory_owner
        self.messages.append(user_message)
        self.session_ids.append(session_id)
        if self.fail:
            raise RuntimeError("TELEGRAM_TOKEN_DO_NOT_LEAK")
        return self.response

    async def clear(self, session_id: str) -> None:
        self.cleared_session_ids.append(session_id)


async def replies_for(
    adapter: TelegramAdapter,
    *,
    user_id: int | None = 7,
    chat_type: str | None = "private",
    text: str | None = "Hello",
) -> list[str]:
    replies: list[str] = []

    async def reply(message: str) -> None:
        replies.append(message)

    await adapter.handle_text(
        user_id=user_id, chat_type=chat_type, text=text, reply=reply
    )
    return replies


@pytest.mark.asyncio
async def test_start_and_help_are_static_and_do_not_call_conversation() -> None:
    conversation = RecordingConversation()
    adapter = TelegramAdapter(conversation, (7,))

    assert await replies_for(adapter, text="/start") == [START_MESSAGE]
    assert await replies_for(adapter, text="/help") == [HELP_MESSAGE]
    assert conversation.messages == []


@pytest.mark.asyncio
async def test_new_clears_only_authorized_private_session_without_model_call() -> None:
    conversation = RecordingConversation()
    adapter = TelegramAdapter(conversation, (7,))

    assert await replies_for(adapter, text="/new") == ["Started a new conversation."]
    assert conversation.cleared_session_ids == ["telegram:7"]
    assert conversation.messages == []
    assert await replies_for(adapter, user_id=8, text="/new") == [ACCESS_DENIED_MESSAGE]
    assert conversation.cleared_session_ids == ["telegram:7"]


@pytest.mark.asyncio
async def test_authorized_private_text_preserves_exact_input_and_response() -> None:
    conversation = RecordingConversation("Your availability is clear.")
    adapter = TelegramAdapter(conversation, (7,))

    assert await replies_for(adapter, text=" How busy am I today? ") == [
        "Your availability is clear."
    ]
    assert conversation.messages == [" How busy am I today? "]
    assert conversation.session_ids == ["telegram:7"]


@pytest.mark.asyncio
async def test_unauthorized_group_and_missing_sender_cannot_invoke_conversation() -> (
    None
):
    conversation = RecordingConversation()
    adapter = TelegramAdapter(conversation, (7,))

    assert await replies_for(adapter, user_id=8) == [ACCESS_DENIED_MESSAGE]
    assert await replies_for(adapter, chat_type="group") == [PRIVATE_CHAT_MESSAGE]
    assert await replies_for(adapter, user_id=None) == [ACCESS_DENIED_MESSAGE]
    assert conversation.messages == []


@pytest.mark.asyncio
async def test_missing_text_unsupported_and_overlong_input_are_safe() -> None:
    conversation = RecordingConversation()
    adapter = TelegramAdapter(conversation, (7,))
    replies: list[str] = []

    async def reply(message: str) -> None:
        replies.append(message)

    assert await replies_for(adapter, text=None) == [TEXT_ONLY_MESSAGE]
    await adapter.handle_unsupported(
        user_id=7,
        chat_type="private",
        reply=reply,
    )
    assert replies == [TEXT_ONLY_MESSAGE]
    assert await replies_for(adapter, text="x" * (MAX_INCOMING_TEXT_LENGTH + 1)) == [
        TOO_LONG_MESSAGE
    ]
    assert conversation.messages == []


@pytest.mark.asyncio
async def test_service_failure_does_not_leak_token_or_private_data() -> None:
    conversation = RecordingConversation()
    conversation.fail = True
    adapter = TelegramAdapter(conversation, (7,))

    replies = await replies_for(adapter)

    assert replies == [SERVICE_FAILURE_MESSAGE]
    assert "TELEGRAM_TOKEN_DO_NOT_LEAK" not in " ".join(replies)


def test_long_plain_text_is_split_at_safe_boundaries() -> None:
    text = ("word " * 1_000).strip()
    chunks = split_telegram_text(text)

    assert len(chunks) > 1
    assert all(len(chunk) <= MAX_OUTGOING_TEXT_LENGTH for chunk in chunks)
    assert " ".join(chunks) == text


def test_telegram_enabled_requires_numeric_allowlist_and_token() -> None:
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        Settings(_env_file=None, telegram_enabled=True, model_provider="fake")
    with pytest.raises(ValueError, match="TELEGRAM_ALLOWED_USER_IDS"):
        Settings(
            _env_file=None,
            telegram_enabled=True,
            model_provider="fake",
            telegram_bot_token="telegram-token-do-not-log",
        )
    settings = Settings(
        _env_file=None,
        telegram_enabled=True,
        model_provider="fake",
        telegram_bot_token="telegram-token-do-not-log",
        telegram_allowed_user_ids="7, 8",
    )
    assert settings.telegram_allowed_user_ids == (7, 8)
    numeric_setting = Settings(
        _env_file=None,
        telegram_enabled=True,
        model_provider="fake",
        telegram_bot_token="telegram-token-do-not-log",
        telegram_allowed_user_ids=7,
    )
    assert numeric_setting.telegram_allowed_user_ids == (7,)


@pytest.mark.asyncio
async def test_real_conversation_and_real_phase_five_mcp_integrate_offline() -> None:
    event = CalendarEvent(
        "Lecture",
        datetime(2026, 10, 5, 10, tzinfo=DISPLAY_TIMEZONE),
        datetime(2026, 10, 5, 12, tzinfo=DISPLAY_TIMEZONE),
    )
    request = {
        "start_date": "2026-10-05",
        "end_date": "2026-10-05",
        "timezone": "Asia/Kolkata",
    }
    provider = ScriptedModelProvider(
        [
            ModelDecision(tool_call=ToolCall("get_weekly_availability", request)),
            ModelDecision(text="You are busy for 2 hours on Monday."),
        ]
    )
    service = ConversationService(
        provider,
        local_client_from_server(
            create_calendar_mcp_server(
                AvailabilityService(FakeCalendarReader((event,)))
            )
        ),
        clock=lambda: datetime(2026, 10, 2, tzinfo=DISPLAY_TIMEZONE),
    )
    adapter = TelegramAdapter(service, (7,))

    assert await replies_for(adapter, text="How busy am I Monday?") == [
        "You are busy for 2 hours on Monday."
    ]
    assert "2 hours busy" in provider.tool_results[0].result["availability"]
    assert not provider.tool_results[0].result["presentation"]["days"][0][
        "candidate_slots"
    ]


def test_invalid_telegram_token_exits_without_echoing_the_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "telegram-token-do-not-echo"

    class FakeApplication:
        def run_polling(self) -> None:
            from telegram.error import InvalidToken

            raise InvalidToken(token)

    settings = Settings(
        _env_file=None,
        telegram_enabled=True,
        telegram_bot_token=token,
        telegram_allowed_user_ids=(7,),
        model_provider="gemini",
        gemini_api_key="gemini-key",
    )
    monkeypatch.setattr(bot, "Settings", lambda: settings)
    monkeypatch.setattr(bot, "build_conversation_service", lambda _: object())
    monkeypatch.setattr(bot, "build_telegram_application", lambda *_: FakeApplication())

    with pytest.raises(SystemExit) as error:
        bot.main()

    assert token not in str(error.value)
    assert "rejected" in str(error.value)


def test_telegram_admin_config_requires_one_positive_id(monkeypatch) -> None:
    monkeypatch.setenv("PAM_TELEGRAM_ADMIN_USER_ID", "7")
    assert Settings(_env_file=None).telegram_admin_user_id == 7
    for value in ("0", "-7", "7,8", "some_username"):
        monkeypatch.setenv("PAM_TELEGRAM_ADMIN_USER_ID", value)
        with pytest.raises(ValueError, match="telegram_admin_user_id"):
            Settings(_env_file=None)


@pytest.fixture
def telegram_settings():
    return Settings(
        _env_file=None,
        telegram_enabled=True,
        telegram_bot_token="123:test-token",
        telegram_allowed_user_ids=(8,),
        telegram_admin_user_id=7,
    )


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
    application = bot.build_telegram_application(
        telegram_settings, Mock(spec=ConversationService)
    )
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
        assert "configured Telegram allowlist" in policy["text"]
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
    application = bot.build_telegram_application(
        telegram_settings, Mock(spec=ConversationService)
    )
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
    application = bot.build_telegram_application(
        telegram_settings, Mock(spec=ConversationService)
    )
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
