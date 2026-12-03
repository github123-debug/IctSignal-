import pytest

from ict_signal.config import Settings


def test_trading_env_validation():
    Settings(trading_env="demo").validate()
    Settings(trading_env="real").validate()
    with pytest.raises(ValueError, match="TRADING_ENV"):
        Settings(trading_env="live").validate()


def test_trading_enabled_requires_keys():
    with pytest.raises(ValueError, match="API key/secret"):
        Settings(trading_enabled=True, trading_env="demo").validate()
    Settings(
        trading_enabled=True,
        trading_env="demo",
        gate_demo_api_key="k",
        gate_demo_api_secret="s",
    ).validate()


def test_auto_trade_requires_full_config():
    base = {
        "trading_enabled": True,
        "trading_env": "demo",
        "gate_demo_api_key": "k",
        "gate_demo_api_secret": "s",
        "auto_trade_enabled": True,
        "auto_trade_size": 1.0,
        "llm_base_url": "https://x/v1",
        "llm_api_key": "lk",
        "llm_model": "m",
    }
    Settings(**base).validate()
    with pytest.raises(ValueError, match="AUTO_TRADE_SIZE"):
        Settings(**{**base, "auto_trade_size": 0, "auto_trade_size_mode": "fixed"}).validate()
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        Settings(**{**base, "llm_base_url": ""}).validate()
    with pytest.raises(ValueError, match="TRADING_ENABLED"):
        Settings(**{**base, "trading_enabled": False}).validate()


def test_trading_base_url_by_env():
    demo = Settings(trading_env="demo")
    assert demo.trading_base_url == "https://fx-api-testnet.gateio.ws/api/v4"
    assert demo.trading_api_key == ""
    real = Settings(trading_env="real", gate_real_api_key="rk", gate_real_api_secret="rs")
    assert real.trading_base_url == "https://api.gateio.ws/api/v4"
    assert real.trading_api_key == "rk"
    assert real.trading_api_secret == "rs"


@pytest.mark.parametrize('field,value', [
    ('gate_demo_base_url', 'https://api.gateio.ws/api/v4'),
    ('gate_real_base_url', 'https://fx-api-testnet.gateio.ws/api/v4'),
    ('auto_trade_max_leverage', 101),
    ('auto_trade_max_position_pct', float('nan')),
    ('auto_trade_min_confidence', float('nan')),
    ('auto_trade_tp1_reduce_pct', 100),
    ('auto_trade_monitor_seconds', 0),
])
def test_agent_local_configuration_rejects_unsafe_values(field, value):
    with pytest.raises(ValueError):
        Settings(**{field: value}).validate()


def test_message_margin_mode_does_not_require_default_contract_count():
    Settings(trading_enabled=True, gate_demo_api_key='k', gate_demo_api_secret='s',
        auto_trade_enabled=True, auto_trade_size_mode='message_margin', auto_trade_size=0,
        llm_base_url='https://example.test/v1', llm_api_key='k', llm_model='m').validate()
