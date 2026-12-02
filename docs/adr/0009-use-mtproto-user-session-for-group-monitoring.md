---
status: accepted
---

# Use an MTProto user session to monitor a Telegram group

Operators need to receive every message from one designated Telegram group, immediately and with local history, including messages that do not mention a bot. The Bot API cannot deliver ordinary group traffic without disabling privacy mode in BotFather and cannot read history before the bot joined, so group monitoring is implemented with Telethon and the operator's own MTProto user session (`TG_API_ID`, `TG_API_HASH`, `data/tg_listener.session`), configured per instance through `TG_LISTEN_CHAT`.

The listener is read-only: it stores message text and media metadata in SQLite and never posts, forwards, or reacts. Because the session file grants full access to the account, it lives under the git-ignored `data/` directory, is never exposed through the dashboard API, and must be used by a single process at a time.
