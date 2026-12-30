"""Long-polling runner for PAM's private, model-free Telegram bot."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from pydantic import ValidationError
from pydantic_settings import SettingsError
from telegram import Update
from telegram.error import InvalidToken, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
    JobQueue,
    MessageHandler,
    filters,
)

from pam.config import TelegramSettings
from pam.logging import configure_logging
from pam.telegram.adapter import TelegramAdapter
from pam.telegram.admin import ADMIN_CALLBACK_PATTERN, TelegramAdmin
from pam.telegram.membership import MembershipStore

logger = logging.getLogger("pam.telegram")

type TelegramContext = CallbackContext[
    ExtBot[None], dict[Any, Any], dict[Any, Any], dict[Any, Any]
]
type TelegramApplication = Application[
    ExtBot[None],
    TelegramContext,
    dict[Any, Any],
    dict[Any, Any],
    dict[Any, Any],
    JobQueue[TelegramContext],
]


async def _report_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.warning("Telegram update failed")


def build_telegram_application(settings: TelegramSettings) -> TelegramApplication:
    """Wire only Telegram and the local membership store into polling."""
    if settings.telegram_bot_token is None:
        raise ValueError("Telegram bot token is required")
    membership = MembershipStore(settings.telegram_membership_path)
    membership.initialize()
    adapter = TelegramAdapter(membership)
    admin = TelegramAdmin(settings.telegram_admin_user_id, membership)
    application = (
        ApplicationBuilder()
        .token(settings.telegram_bot_token.get_secret_value())
        .build()
    )

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await admin.claim_if_invitation(update, context):
            await adapter.start(update, context)

    messages = filters.UpdateType.MESSAGE
    application.add_handler(CommandHandler("admin", admin.open_menu, filters=messages))
    application.add_handler(CommandHandler("start", start, filters=messages))
    application.add_handler(CommandHandler("help", adapter.help, filters=messages))
    application.add_handler(
        CallbackQueryHandler(admin.select, pattern=ADMIN_CALLBACK_PATTERN)
    )
    application.add_handler(MessageHandler(messages, adapter.other_message))
    application.add_error_handler(_report_error)
    return application


def main() -> None:
    """Start polling only when explicitly enabled."""
    configure_logging()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    try:
        settings = TelegramSettings()
    except (ValidationError, SettingsError, OSError):
        raise SystemExit(
            "Invalid Telegram configuration. Check your settings."
        ) from None
    if not settings.telegram_enabled:
        raise ValueError("Set PAM_TELEGRAM_ENABLED=true to start Telegram polling")
    try:
        application = build_telegram_application(settings)
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        raise SystemExit("Telegram membership storage is unavailable.") from None
    try:
        application.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
    except InvalidToken:
        raise SystemExit(
            "Telegram bot token was rejected. Regenerate it through BotFather and "
            "store the complete replacement token in .env."
        ) from None
    except TelegramError:
        logger.error("Telegram polling stopped")
        raise SystemExit("Telegram polling stopped. Please try again.") from None


if __name__ == "__main__":
    main()
