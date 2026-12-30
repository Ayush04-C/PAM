"""End-to-end offline acceptance for the Telegram admin lifecycle."""

from pam.telegram import bot
from pam.telegram.adapter import ACCESS_DENIED_MESSAGE, HELP_MESSAGE
from pam.tests import test_telegram as telegram_fixtures
from pam.tests.test_telegram import (
    admin_update,
    claim_invite_via_start,
    create_invite_via_menu,
    decision_buttons,
    press_admin_button,
)

telegram_requests = telegram_fixtures.telegram_requests
telegram_settings = telegram_fixtures.telegram_settings


async def test_invite_approval_access_and_revocation_across_restarts(
    telegram_requests, telegram_settings
) -> None:
    guest_id = 8080
    first = bot.build_telegram_application(telegram_settings)
    async with first:
        invite = await create_invite_via_menu(first, telegram_requests)
        await claim_invite_via_start(first, invite, guest_id)
        approval = decision_buttons(telegram_requests)["Approve"]
        await first.process_update(
            admin_update(first, user_id=guest_id, chat_id=guest_id, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE

    second = bot.build_telegram_application(telegram_settings)
    async with second:
        await second.process_update(admin_update(second, callback=approval))
        assert telegram_requests[-1][1]["text"] == (
            f"Access approved for Telegram user ID {guest_id}."
        )
        await second.process_update(
            admin_update(second, user_id=guest_id, chat_id=guest_id, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == HELP_MESSAGE

        await second.process_update(admin_update(second))
        await press_admin_button(second, telegram_requests, "Members")
        await press_admin_button(second, telegram_requests, str(guest_id))
        revoke = await press_admin_button(second, telegram_requests, "Revoke access")
        assert telegram_requests[-1][1]["text"] == (
            f"Access revoked for Telegram user ID {guest_id}."
        )
        await second.process_update(
            admin_update(second, user_id=guest_id, chat_id=guest_id, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE

    restarted = bot.build_telegram_application(telegram_settings)
    async with restarted:
        await claim_invite_via_start(restarted, invite, guest_id)
        assert "already used" in telegram_requests[-1][1]["text"]
        await restarted.process_update(admin_update(restarted, callback=approval))
        assert "already handled" in telegram_requests[-1][1]["text"]
        await restarted.process_update(admin_update(restarted, callback=revoke))
        assert "membership changed" in telegram_requests[-1][1]["text"]
        await restarted.process_update(
            admin_update(restarted, user_id=guest_id, chat_id=guest_id, text="/help")
        )
        assert telegram_requests[-1][1]["text"] == ACCESS_DENIED_MESSAGE
