---
status: accepted
---

# Recover Telegram messages without replaying stale trades

The original live baseline rule still applies to generated customer notifications. Historical evaluation never emits those notifications.

For the operator's Telegram channel, start from the latest message on first connection. Register live handlers before reading the baseline. On reconnect, recover missing messages in ID order from the channel cursor, then consume buffered events. Acknowledge a message only after durable inbox admission.

Use the Telegram send time for the five-minute execution window. Edits cannot renew that window or open or increase exposure. Expired messages remain visible, and missed position management requires manual verification. Interrupted processing becomes uncertain and cannot be replayed automatically. Manual reclassification records a separate result without submitting orders.
