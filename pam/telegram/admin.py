"""Private Telegram administration, invites, and membership controls."""

import asyncio
import logging
import re
import sqlite3
from datetime import UTC, datetime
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
from pam.telegram.membership import InviteSummary, MembershipStore

logger = logging.getLogger("pam.telegram.admin")
ADMIN_CALLBACK_PATTERN = r"^pam_admin:"
_HOME = "pam_admin:home"
_ACCESS = "pam_admin:access"
_INVITE = "pam_admin:invite"
_INVITE_PREFIX = "invite_"
_INVITE_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_DECISION = re.compile(r"pam_admin:(approve|deny):([1-9][0-9]{0,17})")
_LIST_PAGE = re.compile(r"pam_admin:(members|invites):([0-9]{1,6})")
_INVITE_ACTION = re.compile(r"pam_admin:(view_invite|cancel_invite):([1-9][0-9]{0,17})")
_MEMBER_ACTION = re.compile(
    r"pam_admin:(revoke|confirm_revoke):([1-9][0-9]{0,17}):([1-9][0-9]{0,17})"
)
_PAGE_SIZE = 8
_INVITE_UNAVAILABLE = "This invite is invalid, expired, or already used."
_STORAGE_UNAVAILABLE = "Access storage is unavailable. Try again shortly."
_SCREENS = {
    _HOME: (
        "PAM admin",
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("Access policy", callback_data=_ACCESS)],
                [InlineKeyboardButton("Create invite", callback_data=_INVITE)],
                [
                    InlineKeyboardButton(
                        "Members", callback_data="pam_admin:members:0"
                    ),
                    InlineKeyboardButton(
                        "Invites", callback_data="pam_admin:invites:0"
                    ),
                ],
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
            if await self._manage_access(query, data):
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

    async def _manage_access(self, query: CallbackQuery, data: str) -> bool:
        if page := _LIST_PAGE.fullmatch(data):
            await self._show_list(query, page[1], int(page[2]))
            return True
        if invite := _INVITE_ACTION.fullmatch(data):
            invite_id = int(invite[2])
            if invite[1] == "view_invite":
                await self._show_invite(query, invite_id)
            else:
                await self._cancel_invite(query, invite_id)
            return True
        if member := _MEMBER_ACTION.fullmatch(data):
            await self._revoke_member(
                query,
                int(member[2]),
                int(member[3]),
                confirmed=member[1] == "confirm_revoke",
            )
            return True
        return False

    async def _show_list(self, query: CallbackQuery, section: str, page: int) -> None:
        offset = page * _PAGE_SIZE
        if section == "members":
            members = await asyncio.to_thread(
                self._membership.list_members, offset, _PAGE_SIZE + 1
            )
            total_on_page = len(members)
            rows = [
                [
                    InlineKeyboardButton(
                        str(member.user_id),
                        callback_data=f"pam_admin:revoke:{member.user_id}:{member.generation}",
                    )
                ]
                for member in members[:_PAGE_SIZE]
            ]
            text = "Active members\n\nSelect a Telegram user ID to review revocation."
        else:
            invites = await asyncio.to_thread(
                self._membership.list_invites, offset, _PAGE_SIZE + 1
            )
            total_on_page = len(invites)
            rows = [
                [
                    InlineKeyboardButton(
                        f"#{invite.invite_id} · {_invite_label(invite)}",
                        callback_data=f"pam_admin:view_invite:{invite.invite_id}",
                    )
                ]
                for invite in invites[:_PAGE_SIZE]
            ]
            text = "Open invites and pending requests"
        if not rows:
            text = f"{text.splitlines()[0]}\n\nNo results on this page."
        navigation = []
        if page > 0:
            navigation.append(
                InlineKeyboardButton(
                    "Previous", callback_data=f"pam_admin:{section}:{page - 1}"
                )
            )
        if total_on_page > _PAGE_SIZE:
            navigation.append(
                InlineKeyboardButton(
                    "Next", callback_data=f"pam_admin:{section}:{page + 1}"
                )
            )
        if navigation:
            rows.append(navigation)
        rows.append([InlineKeyboardButton("Back", callback_data=_HOME)])
        await _edit_screen(query, text, rows)

    async def _show_invite(self, query: CallbackQuery, invite_id: int) -> None:
        invite = await asyncio.to_thread(self._membership.get_invite, invite_id)
        if invite is None:
            await query.answer("This invite is no longer available.", show_alert=True)
            return
        expires = datetime.fromtimestamp(invite.expires_at, UTC).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        rows = []
        if invite.applicant_id is not None:
            rows.append(_decision_buttons(invite_id))
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        "Cancel invite",
                        callback_data=f"pam_admin:cancel_invite:{invite_id}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "Back to invites", callback_data="pam_admin:invites:0"
                    )
                ],
            ]
        )
        await _edit_screen(
            query,
            f"Invite #{invite_id}\n{_invite_label(invite)}\nExpires {expires}",
            rows,
        )

    async def _cancel_invite(self, query: CallbackQuery, invite_id: int) -> None:
        if not await asyncio.to_thread(self._membership.cancel_invite, invite_id):
            await query.answer("This invite is no longer available.", show_alert=True)
            return
        await _edit_screen(
            query,
            f"Invite #{invite_id} canceled.",
            [
                [
                    InlineKeyboardButton(
                        "Back to invites", callback_data="pam_admin:invites:0"
                    )
                ]
            ],
        )

    async def _revoke_member(
        self, query: CallbackQuery, user_id: int, generation: int, *, confirmed: bool
    ) -> None:
        back = [
            InlineKeyboardButton("Back to members", callback_data="pam_admin:members:0")
        ]
        if not confirmed:
            await _edit_screen(
                query,
                f"Revoke access for Telegram user ID {user_id}?",
                [
                    [
                        InlineKeyboardButton(
                            "Revoke access",
                            callback_data=f"pam_admin:confirm_revoke:{user_id}:{generation}",
                        )
                    ],
                    back,
                ],
            )
            return
        if not await asyncio.to_thread(
            self._membership.revoke_member, user_id, generation
        ):
            await query.answer(
                "This membership changed. Open Members to refresh.", show_alert=True
            )
            return
        await _edit_screen(
            query, f"Access revoked for Telegram user ID {user_id}.", [back]
        )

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
            f"Access {decision} for Telegram user ID {applicant_id}.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "Back to invites", callback_data="pam_admin:invites:0"
                        )
                    ]
                ]
            ),
        )


def _invite_label(invite: InviteSummary) -> str:
    if invite.applicant_id is None:
        return "Open"
    return f"Pending · Telegram user ID {invite.applicant_id}"


def _decision_buttons(invite_id: int) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("Approve", callback_data=f"pam_admin:approve:{invite_id}"),
        InlineKeyboardButton("Deny", callback_data=f"pam_admin:deny:{invite_id}"),
    ]


async def _edit_screen(
    query: CallbackQuery, text: str, rows: list[list[InlineKeyboardButton]]
) -> None:
    await query.answer()
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
