from unittest.mock import AsyncMock, patch

from ict_signal.config import Settings
from ict_signal.trading import GateFuturesClient


def test_model_and_trading_proxies_are_independent(tmp_path, monkeypatch):
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("LLM_PROXY", "")
    monkeypatch.setenv("TRADING_PROXY", "http://127.0.0.1:7890")

    settings = Settings.from_env(env_file)

    assert settings.llm_proxy == ""
    assert settings.trading_proxy == "http://127.0.0.1:7890"


def test_gate_client_passes_trading_proxy_to_httpx():
    fake_client = AsyncMock()
    with patch("ict_signal.trading.httpx.AsyncClient", return_value=fake_client) as factory:
        GateFuturesClient(
            "https://gate.test/api/v4",
            "key",
            "secret",
            proxy="http://proxy.example:7890",
        )

    assert factory.call_args.kwargs["proxy"] == "http://proxy.example:7890"
