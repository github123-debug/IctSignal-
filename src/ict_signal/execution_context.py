"""Stable exchange client IDs for durable, non-replayed operations."""
from contextvars import ContextVar
import hashlib
import uuid

operation_id: ContextVar[str | None] = ContextVar('trade_operation_id', default=None)


def client_order_id(key: str | None = None) -> str:
    value = key or operation_id.get()
    digest = hashlib.sha256(value.encode('utf-8')).hexdigest()[:26] if value else uuid.uuid4().hex[:26]
    return f't-{digest}'
