# Local Telegram setup

The Telegram bot uses private chats, local SQLite membership, and fixed replies.
It runs independently of the model provider, Google integrations, and memory.

## Configure a test bot

1. Create a separate bot with `/newbot` in [@BotFather](https://t.me/BotFather).
2. In your checkout’s ignored `.env`, set the bot token and your numeric Telegram
   user ID. The admin ID is optional. Use the default Git-ignored database path.

   ```dotenv
   PAM_TELEGRAM_ENABLED=true
   PAM_TELEGRAM_BOT_TOKEN=replace-with-your-test-bot-token
   PAM_TELEGRAM_ADMIN_USER_ID=123456789
   PAM_TELEGRAM_MEMBERSHIP_PATH=.pam-telegram-members.sqlite3
   ```

3. From the repository root, start polling:

   ```powershell
   .\.venv\Scripts\python.exe -m pam.telegram.bot
   ```

4. In your private chat with the test bot, send `/admin`. This works for the
   configured admin regardless of membership. On a new database, `/help`
   returns `Access denied.` because membership starts empty.

An existing `PAM_TELEGRAM_ALLOWED_USER_IDS` setting grants no membership. Stage 2
introduced the database and read checks. Keep the database in a private directory.
It is ordinary SQLite and contains numeric Telegram IDs, membership status, and
invite records. Use one poller per bot token and press `Ctrl+C` when you finish
a local test.

## Invite someone from Telegram

1. In `/admin`, tap **Create invite** and share the generated link with the intended
   recipient. The link expires in 24 hours. The first account to open it and tap
   **Start** claims it and waits for your decision.
2. In your private bot chat, confirm the applicant’s numeric Telegram ID before
   tapping **Approve** or **Deny**. A forwarded link can be claimed by someone
   else. Approval is the step that grants access, and it must happen before the
   link expires.
3. After approval, the member can send `/help` and `/start`. If the member is told
   that the approval request could not be delivered, they can reopen the same
   link from the account that first claimed it.

## Manage members and invites

- In `/admin` → **Members**, select an active member’s numeric Telegram ID, then
  tap **Revoke access** to confirm. Their next request is denied, and any pending
  invites already claimed by that account are canceled.
- In `/admin` → **Invites**, select an open link or pending request to see its
  expiration time in UTC. Tap **Cancel invite** to invalidate it immediately.
  Pending requests also have **Approve** and **Deny** buttons in this view.
- Use **Next** and **Previous** to browse longer lists. An aborted or repeated
  action leaves the current membership or invite state intact.

The bot upgrades existing membership databases at startup and retains their
records. Only the configured admin can view or use these screens from their own
private bot chat.

## Run the local Telegram tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q pam/tests/test_telegram.py
```

The tests use temporary SQLite databases and simulated Telegram updates. They
cover membership, invite expiry and cancellation, concurrent claims and decisions,
revocation and stale buttons, database upgrades, notification retry, and
unauthorized admin actions. Test traffic uses no live Telegram or AI calls and
needs no second account.
