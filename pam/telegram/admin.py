"""Private, model-free controls for the configured Telegram administrator."""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from pam.telegram.adapter import ACCESS_DENIED_MESSAGE

ADMIN_CALLBACK_PATTERN = r"^pam_admin:"
_HOME = "pam_admin:home"
_ACCESS = "pam_admin:access"
_SCREENS = {
    _HOME: (
        "PAM admin",
        InlineKeyboardMarkup(
            [[InlineKeyboardButton("Access policy", callback_data=_ACCESS)]]
        ),
    ),
    _ACCESS: (
        "Bot access is controlled by the configured Telegram allowlist.",
        InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data=_HOME)]]),
    ),
}


class TelegramAdmin:
    def __init__(self, admin_user_id: int | None) -> None:
        self._admin_user_id = admin_user_id

    def _is_private_admin(self, update: Update) -> bool:
        return self._admin_user_id is not None and (
            private_user_id(update) == self._admin_user_id
        )

    async def open_menu(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.message
        if message is None:
            return
        if not self._is_private_admin(update):
            await message.reply_text(ACCESS_DENIED_MESSAGE)
            return
        text, keyboard = _SCREENS[_HOME]
        await message.reply_text(text, reply_markup=keyboard)

    async def select(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        if not self._is_private_admin(update) or not isinstance(query.message, Message):
            await query.answer(ACCESS_DENIED_MESSAGE, show_alert=True)
            return
        screen = _SCREENS.get(query.data) if isinstance(query.data, str) else None
        if screen is None:
            await query.answer("Menu option unavailable.", show_alert=True)
            return
        await query.answer()
        text, keyboard = screen
        await query.edit_message_text(text, reply_markup=keyboard)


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
