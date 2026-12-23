"""The suite uses fake clients, in-process ASGI and httpx.MockTransport only."""
import socket

import httpx
import pytest


@pytest.fixture(autouse=True)
def offline_clients(monkeypatch):
    monkeypatch.setenv("AUTO_TRADE_ENABLED", "false")

    async def offline(self, request):
        return httpx.Response(403, json={"label": "OFFLINE_TEST"}, request=request)

    def local_only(connect):
        def guarded(sock, address):
            if isinstance(address, tuple) and address[0] not in {"::1", "127.0.0.1"}:
                raise AssertionError("External network disabled in test suite")
            return connect(sock, address)
        return guarded

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    monkeypatch.setattr(socket.socket, "connect", local_only(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", local_only(socket.socket.connect_ex))
