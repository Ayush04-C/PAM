"""Model-free membership checks and fixed replies for Telegram messages."""

import asyncio

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from pam.telegram.membership import MembershipStore

ACCESS_DENIED_MESSAGE = "Access denied."
START_MESSAGE = "Welcome to PAM. Use /help to see the available commands."
HELP_MESSAGE = "Available commands: /start and /help."
COMMANDS_ONLY_MESSAGE = (
    "PAM accepts built-in commands. Use /help to see what’s available."
)


def private_user_id(update: Update) -> int | None:
    """Identify a human sender in their own private bot chat."""
    user = update.effective_user
    chat = update.effective_chat
    if (
        user is not None
        and not user.is_bot
        and user.id > 0
        and chat is not None
        and chat.type == ChatType.PRIVATE
        and chat.id == user.id
    ):
        return user.id
    return None


class TelegramAdapter:
    def __init__(self, membership: MembershipStore) -> None:
        self._membership = membership

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._reply_to_member(update, START_MESSAGE)

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._reply_to_member(update, HELP_MESSAGE)

    async def other_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._reply_to_member(update, COMMANDS_ONLY_MESSAGE)

    async def _reply_to_member(self, update: Update, response: str) -> None:
        message = update.message
        if message is None:
            return
        user_id = private_user_id(update)
        if user_id is None or not await asyncio.to_thread(
            self._membership.is_active, user_id
        ):
            await message.reply_text(ACCESS_DENIED_MESSAGE)
            return
        await message.reply_text(response)
