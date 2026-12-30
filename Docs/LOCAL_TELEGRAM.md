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

An existing `PAM_TELEGRAM_ALLOWED_USER_IDS` setting grants no membership. Keep the database in a private directory.
It is ordinary SQLite and contains numeric Telegram IDs, and membership status. Use one poller per bot token and press `Ctrl+C` when you finish
a local test.

## Run the local Telegram tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q pam/tests/test_telegram.py
```

Tests use temporary databases and simulated Telegram updates.
