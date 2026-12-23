"""All requests use httpx.MockTransport and fake retry waits."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from ict_signal import llm as llm_module
from ict_signal.llm import LLMClient, LLMError


ANSWER = {"choices": [{"message": {"content": json.dumps({
    "is_trading": False, "action": "ignore", "confidence": 1})}}]}


@pytest.fixture
def fake_waits(monkeypatch):
    clock = SimpleNamespace(now=0.0, waits=[])

    async def sleep(seconds):
        clock.waits.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(llm_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(llm_module.asyncio, "sleep", sleep)
    return clock


async def model_with_transport(handler, **kwargs):
    model = LLMClient("https://primary.test/v1", "secret-primary", "primary", **kwargs)
    await model.client.aclose()
    model.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return model


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "connection", "429", "500", "503"])
async def test_transient_failure_retries_then_succeeds(failure, fake_waits):
    calls = []

    async def handler(request):
        calls.append(request)
        if len(calls) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("secret response body")
            if failure == "connection":
                raise httpx.ConnectError("secret endpoint URL")
            return httpx.Response(int(failure), headers={"Retry-After": "7"})
        return httpx.Response(200, json=ANSWER)

    model = await model_with_transport(handler)
    try:
        intent = await model.classify("不明确消息")
        assert intent.action == "ignore"
        assert model.last_usage["attempts"] == 2
        assert model.last_usage["source"] == "llm"
        assert fake_waits.waits == ([7] if failure == "429" else [1])
        assert model.last_usage["elapsed_ms"] == sum(fake_waits.waits) * 1000
        assert calls[0].extensions["timeout"]["read"] == 30
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_retries_then_switches_to_backup(fake_waits):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.host == "primary.test":
            return httpx.Response(503, text="secret-primary must never be logged")
        assert request.headers["Authorization"] == "Bearer secret-backup"
        assert json.loads(request.content)["model"] == "backup"
        return httpx.Response(200, json=ANSWER)

    model = await model_with_transport(handler, fallback_base_url="https://backup.test/v1",
                                       fallback_api_key="secret-backup", fallback_model="backup")
    try:
        assert (await model.classify("消息")).action == "ignore"
        assert [call.url.host for call in calls] == ["primary.test"] * 3 + ["backup.test"]
        assert model.last_usage["attempts"] == 4
        assert model.last_usage["source"] == "fallback_llm"
        assert fake_waits.waits == [1, 2]
    finally:
        await model.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_other_client_errors_are_not_retried(status, fake_waits):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, text="secret response body secret-primary")

    model = await model_with_transport(handler, fallback_base_url="https://backup.test",
                                       fallback_api_key="secret-backup", fallback_model="backup")
    try:
        with pytest.raises(LLMError) as caught:
            await model.classify("消息")
        assert str(caught.value) == f"LLM HTTP {status}"
        assert model.last_usage["attempts"] == len(calls) == 1
        assert fake_waits.waits == []
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_final_failure_has_safe_reason_and_attempt_count(fake_waits):
    model = await model_with_transport(lambda request: httpx.Response(503, text="sensitive content"))
    try:
        with pytest.raises(LLMError, match="^LLM HTTP 503$"):
            await model.classify("消息")
        assert model.last_usage["attempts"] == 3
        assert fake_waits.waits == [1, 2]
        assert "secret" not in str(model.last_usage)
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_retry_after_exceeding_budget_does_not_retry_early(fake_waits):
    model = await model_with_transport(lambda request: httpx.Response(429, headers={"Retry-After": "60"}))
    try:
        with pytest.raises(LLMError, match="429"):
            await model.classify("消息", budget_seconds=10)
        assert model.last_usage["attempts"] == 1
        assert fake_waits.waits == []
    finally:
        await model.close()


def test_retry_after_accepts_http_date():
    until = datetime.now(timezone.utc) + timedelta(seconds=30)
    response = httpx.Response(429, headers={"Retry-After": format_datetime(until)})
    assert 28 <= LLMClient._retry_after(response) <= 30


@pytest.mark.asyncio
async def test_budget_cancels_request_before_remaining_message_lifetime():
    async def handler(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json=ANSWER)

    model = await model_with_transport(handler)
    try:
        with pytest.raises(LLMError, match="timeout"):
            await model.classify("消息", budget_seconds=0.01)
        assert model.last_usage["attempts"] == 1
        assert model.last_usage["elapsed_ms"] < 500
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_zero_budget_sends_no_request():
    def handler(request):
        pytest.fail("Expired messages cannot request model recognition")

    model = await model_with_transport(handler)
    try:
        with pytest.raises(LLMError, match="budget"):
            await model.classify("消息", budget_seconds=0)
        assert model.last_usage["attempts"] == 0
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_invalid_model_output_keeps_strict_validation(fake_waits):
    answer = {"choices": [{"message": {"content": '{"is_trading":false,"action":"ignore","confidence":"1"}'}}]}
    model = await model_with_transport(lambda request: httpx.Response(200, json=answer))
    try:
        with pytest.raises(LLMError, match="JSON number"):
            await model.classify("消息")
        assert model.last_usage["attempts"] == 1
    finally:
        await model.close()
