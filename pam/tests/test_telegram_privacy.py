"""Verify the Telegram process never forwards or persists message content."""

import json
import logging
import socket

import pytest

from pam.telegram import bot
from pam.telegram.adapter import ACCESS_DENIED_MESSAGE, COMMANDS_ONLY_MESSAGE
from pam.tests import test_telegram as telegram_fixtures
from pam.tests.test_telegram import (
    admin_update,
    claim_invite_via_start,
    create_invite_via_menu,
    decision_buttons,
)

telegram_requests = telegram_fixtures.telegram_requests
telegram_settings = telegram_fixtures.telegram_settings


async def test_raw_telegram_text_stays_out_of_requests_logs_and_storage(
    telegram_requests, telegram_settings, monkeypatch, caplog
) -> None:
    marker = "PAM_STAGE_5_SYNTHETIC_PRIVATE_TEXT"
    guest_id = 8080
    monkeypatch.setattr(logging.getLogger("pam"), "propagate", True)
    caplog.set_level(logging.DEBUG, logger="pam")

    def reject_network(*args, **kwargs):
        pytest.fail("Telegram made a network call outside its mocked Bot API")

    # The fixture supplies every Bot API response at the HTTP transport boundary.
    # Any attempt to open a real socket from the running handlers fails.
    async with bot.build_telegram_application(telegram_settings) as app:
        with monkeypatch.context() as network:
            network.setattr(socket.socket, "connect", reject_network)
            network.setattr(socket.socket, "connect_ex", reject_network)
            network.setattr(socket.socket, "sendto", reject_network)
            payload = await create_invite_via_menu(app, telegram_requests)
            await claim_invite_via_start(app, payload, guest_id)
            approval = decision_buttons(telegram_requests)["Approve"]
            await app.process_update(
                admin_update(
                    app, user_id=guest_id, chat_id=guest_id, text=f"Remember {marker}"
                )
            )
            assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE
            await app.process_update(admin_update(app, callback=approval))
            for user_id in (guest_id, 7):
                await app.process_update(
                    admin_update(
                        app, user_id=user_id, chat_id=user_id, text=f"Remember {marker}"
                    )
                )
            assert [payload["text"] for _, payload in telegram_requests[-2:]] == [
                COMMANDS_ONLY_MESSAGE,
                ACCESS_DENIED_MESSAGE,
            ]

    assert marker not in json.dumps(telegram_requests)
    assert marker not in caplog.text
    database = telegram_settings.telegram_membership_path
    assert database.is_file()
    assert all(
        marker.encode() not in file.read_bytes()
        for file in database.parent.glob(f"{database.name}*")
    )
