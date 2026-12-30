"""Private Telegram administration, invites, and membership controls."""

import asyncio
import logging
import re
import sqlite3
from typing import Literal

from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import ContextTypes
from telegram.helpers import create_deep_linked_url

from pam.telegram.adapter import ACCESS_DENIED_MESSAGE, private_user_id
from pam.telegram.membership import MembershipStore

logger = logging.getLogger("pam.telegram.admin")
ADMIN_CALLBACK_PATTERN = r"^pam_admin:"
_HOME = "pam_admin:home"
_ACCESS = "pam_admin:access"
_INVITE = "pam_admin:invite"
_INVITE_PREFIX = "invite_"
_INVITE_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_DECISION = re.compile(r"pam_admin:(approve|deny):([1-9][0-9]{0,17})")
_INVITE_UNAVAILABLE = "This invite is invalid, expired, or already used."
_STORAGE_UNAVAILABLE = "Access storage is unavailable. Try again shortly."
_SCREENS = {
    _HOME: (
        "PAM admin",
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("Access policy", callback_data=_ACCESS)],
                [InlineKeyboardButton("Create invite", callback_data=_INVITE)],
            ]
        ),
    ),
    _ACCESS: (
        "Bot access requires an active membership.",
        InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data=_HOME)]]),
    ),
}


class TelegramAdmin:
    def __init__(self, admin_user_id: int | None, membership: MembershipStore) -> None:
        self._admin_user_id = admin_user_id
        self._membership = membership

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
        data = query.data if isinstance(query.data, str) else ""
        try:
            if data == _INVITE:
                await self._create_invite(query, context)
                return
            decision = _DECISION.fullmatch(data)
            if decision is not None:
                await self._decide_invite(
                    query, context, int(decision[2]), approve=decision[1] == "approve"
                )
                return
        except sqlite3.Error:
            logger.warning("Telegram access storage operation failed")
            await query.answer(_STORAGE_UNAVAILABLE, show_alert=True)
            return
        screen = _SCREENS.get(data)
        if screen is None:
            await query.answer("Menu option unavailable.", show_alert=True)
            return
        await query.answer()
        text, keyboard = screen
        await query.edit_message_text(text, reply_markup=keyboard)

    async def _create_invite(
        self, query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        token = await asyncio.to_thread(self._membership.create_invite)
        link = create_deep_linked_url(context.bot.username, f"{_INVITE_PREFIX}{token}")
        await query.answer()
        await query.edit_message_text(
            "Share this single-use link with your guest. It expires in 24 hours."
            f"\n\n{link}",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Back", callback_data=_HOME)]]
            ),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    async def claim_if_invitation(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> bool:
        """Consume invite-specific /start messages before normal member dispatch."""
        args = context.args or []
        message = update.message
        if message is None or not args or not args[0].startswith(_INVITE_PREFIX):
            return False
        user_id = private_user_id(update)
        admin_id = self._admin_user_id
        if user_id is None:
            await message.reply_text(ACCESS_DENIED_MESSAGE)
            return True
        token = args[0].removeprefix(_INVITE_PREFIX)
        if admin_id is None or len(args) != 1 or _INVITE_TOKEN.fullmatch(token) is None:
            await message.reply_text(_INVITE_UNAVAILABLE)
            return True
        try:
            claim = await asyncio.to_thread(
                self._membership.claim_invite, token, user_id
            )
        except sqlite3.Error:
            logger.warning("Telegram invite storage operation failed")
            await message.reply_text(_STORAGE_UNAVAILABLE)
            return True
        if claim is None:
            await message.reply_text(_INVITE_UNAVAILABLE)
            return True
        if claim.needs_notification:
            try:
                await self._notify_admin(context, admin_id, user_id, claim.invite_id)
            except (TelegramError, sqlite3.Error):
                logger.warning("Telegram invite notification failed")
                await message.reply_text(
                    "Your request is saved. Open the invite again to retry delivery."
                )
                return True
        await message.reply_text("Your request is pending admin approval.")
        return True

    async def _notify_admin(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        admin_id: int,
        user_id: int,
        invite_id: int,
    ) -> None:
        await context.bot.send_message(
            chat_id=admin_id,
            text=f"Bot access request from Telegram user ID {user_id}.",
            reply_markup=InlineKeyboardMarkup([_decision_buttons(invite_id)]),
            protect_content=True,
        )
        await asyncio.to_thread(self._membership.mark_invite_notified, invite_id)

    async def _decide_invite(
        self,
        query: CallbackQuery,
        context: ContextTypes.DEFAULT_TYPE,
        invite_id: int,
        *,
        approve: bool,
    ) -> None:
        decision: Literal["approved", "denied"] = "approved" if approve else "denied"
        applicant_id = await asyncio.to_thread(
            self._membership.decide_invite, invite_id, decision
        )
        if applicant_id is None:
            await query.answer(
                "This request has expired or was already handled.", show_alert=True
            )
            return
        await query.answer()
        try:
            text = (
                "Access approved. Send /help to get started."
                if approve
                else "Your access request was denied."
            )
            await context.bot.send_message(chat_id=applicant_id, text=text)
        except TelegramError:
            logger.warning("Telegram invite decision notification failed")
        await query.edit_message_text(
            f"Access {decision} for Telegram user ID {applicant_id}."
        )


def _decision_buttons(invite_id: int) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("Approve", callback_data=f"pam_admin:approve:{invite_id}"),
        InlineKeyboardButton("Deny", callback_data=f"pam_admin:deny:{invite_id}"),
    ]
