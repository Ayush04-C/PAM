# Telegram integration

`pam.telegram.bot` polls Telegram for messages and button presses. The polling
application loads `TelegramSettings` and opens a local SQLite database. The
Telegram process uses no conversation service, model provider, Google API, or
memory backend. Incoming text stays in the Telegram request path. PAM replies
with fixed text and stores numeric account IDs, membership flags, and invite state.

| Request | Access check | Response |
| --- | --- | --- |
| `/admin` and admin buttons | Configured numeric admin ID in their own private chat | Member listing and revocation, invite listing, creation, cancellation, approval and denial |
| `/start` with an invite | Human sender in their own private chat and an unexpired invite | Binds a pending request to the claiming Telegram account |
| `/start` and `/help` | Active membership and the sender’s own private chat | Welcome and command list |
| Other messages | Active membership and the sender’s own private chat | Directions to `/help` |

Membership is read from SQLite on every member request. A new database starts
empty, unknown or inactive IDs are denied, and a failed lookup denies access.
Admin access is independent of membership. The database is created at startup,
and the bot exits if it cannot initialize the database. Routine logs omit
message content, sender IDs, callback data, and database errors.

Invites expire 24 hours after creation, and SQLite stores a digest of each link
token. Claiming a link binds it to a single account. Admin approval and membership
activation occur in the same database transaction so a failed write leaves the
request pending. Pending and completed decisions survive a restart.

Cancellation and approval compete for the same invite. Whichever operation
commits first determines the outcome. Revocation and cancellation of the
member’s pending claims commit together. A confirmation button from a previous
membership cannot revoke a membership granted later.

For configuration and offline checks, see [Local Telegram setup](LOCAL_TELEGRAM.md).
