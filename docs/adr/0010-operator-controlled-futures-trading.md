---
status: accepted
---

# Operator-controlled futures trading (manual + message-triggered auto-execution)

This intentionally relaxes ADR 0002 (signal-only). Trading remains operator-controlled: funds and API keys belong to the operator's own Gate account, and the product never custodies funds. The dashboard exposes manual USDT perpetual operations (place/add/close orders, take-profit and stop-loss, cancel, amend, leverage), and an optional auto-trading path that classifies monitored Telegram group messages with an LLM and, when the message is a trading instruction, executes open/add/close actions.

Environment isolation is mandatory: `demo` (Gate TestNet) and `real` (production) use separate API keys and base URLs, auto-trading is disabled by default, every mutation is written to an audit log, and mutating requests are never automatically retried to avoid double execution.
