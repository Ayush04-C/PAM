# Telegram integration

`pam.telegram.bot` polls Telegram for messages and button presses. The polling
application loads `TelegramSettings` and opens a local SQLite database. The
Telegram process uses no conversation service, model provider, Google API, or
memory backend. Incoming text stays in the Telegram request path. PAM replies
with fixed text and stores numeric account IDs and membership flags.

| Request | Access check | Response |
| --- | --- | --- |
| `/admin` and admin buttons | Configured numeric admin ID in their own private chat | Admin menu and access policy |
| `/start` and `/help` | Active membership and the sender’s own private chat | Welcome and command list |
| Other messages | Active membership and the sender’s own private chat | Directions to `/help` |

Membership is read from SQLite on every member request. A new database starts
empty, unknown or inactive IDs are denied, and a failed lookup denies access.
Admin access is independent of membership. The database is created at startup,
and the bot exits if it cannot initialize the database. Routine logs omit
message content, sender IDs, callback data, and database errors.

For configuration and offline checks, see [Local Telegram setup](LOCAL_TELEGRAM.md).
