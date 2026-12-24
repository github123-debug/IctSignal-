"""Local recognition only, with no Telegram, model or exchange connections."""
from dataclasses import replace

import pytest

from ict_signal.config import Settings
from ict_signal.rules import classify_rule


SIGNAL = "⭐1216-01\n# ZEC 空单\n入场位：100±2\n止损位：110\n目标位：80/70\n杠杆+仓位：10X+2%"
TARGET = {"fingerprint": "tg:10:100", "message_id": 100, "contract": "ZEC_USDT",
          "direction": "short", "signal_code": "1216-01", "status": "open"}
CONTEXT = {"reply_to_message_id": 100, "reply_target_fingerprint": "tg:10:100",
           "reply_context_complete": True, "managed_trades": [TARGET]}


def test_explicit_template_produces_existing_intent_without_model():
    intent = classify_rule(SIGNAL)
    assert (intent.action, intent.contract, intent.direction) == ("open", "ZEC_USDT", "short")
    assert (intent.entry_min, intent.entry_max, intent.price) == (98, 102, 100)
    assert intent.take_profits == (80, 70)
    assert (intent.leverage, intent.position_pct) == (10, 2)
    assert intent.confidence == 1
    assert not intent.requires_review


@pytest.mark.parametrize("text,action,level", [
    ("全部平仓", "close_all", None), ("全平", "close_all", None),
    ("tp1了", "take_profit_step", 1), ("tp2了", "take_profit_step", 2),
    ("到达第三目标", "take_profit_step", 3), ("逼近tp1，可考虑适当减仓", "take_profit_step", 1),
    ("获利了可考虑减仓，下移止损保护利润", "early_reduce", None),
    ("尚未到tp1，提前减仓保护止损", "early_reduce", None),
    ("还没到TP1，减仓保护止损", "early_reduce", None),
    ("TP1尚未到达，提前提醒减仓", "early_reduce", None),
    ("先吃一半，剩下留底仓拿到TP3", "early_reduce", None),
])
def test_management_uses_existing_stage_actions(text, action, level):
    intent = classify_rule(text, CONTEXT)
    assert intent.action == action
    assert intent.target_fingerprint == TARGET["fingerprint"]
    assert intent.tp_level_reached == level
    if action == "early_reduce":
        assert intent.reduce_pct == 70


@pytest.mark.parametrize("text", [
    "继续观望，不要平仓", "不要全平", "无需减仓", "不建议做空", "不用止盈",
    "如果到了tp1就全平", "若到达tp1才减仓", "假设触及目标再平仓", "等到tp2再平仓",
    "是否全平", "要不要减仓", "全平？", "tp1了?", "留底仓拿到TP3",
    "全平吗", "先别清仓", "暂不清仓", "若跌破就清仓", "如果持有先吃",
    "昨日复盘\n" + SIGNAL, "#黄金 多 入场100 止损90 目标110", "#XAG 多 入场100 止损90 目标110",
    "x" * 5001,
])
def test_exclusions_are_final_ignore_decisions(text):
    intent = classify_rule(text, CONTEXT)
    assert intent is not None and not intent.is_trading and intent.action == "ignore"


def test_retrospective_context_with_current_instruction_still_reduces():
    assert classify_rule("昨天ZEC空单到TP1了，可以先吃", CONTEXT).action == "take_profit_step"


def test_rule_validates_price_geometry():
    intent = classify_rule(SIGNAL.replace("止损位：110", "止损位：99"))
    assert intent.action == "review" and intent.requires_review


def test_rules_require_unique_resolved_target():
    assert classify_rule("全平").action == "review"
    assert classify_rule("ZEC全平", {"managed_trades": [TARGET]}).action == "close_all"
    other = {**TARGET, "fingerprint": "tg:10:101", "message_id": 101}
    assert classify_rule("ZEC全平", {"managed_trades": [TARGET, other]}).action == "review"
    assert classify_rule("全平", {**CONTEXT, "reply_context_complete": False}).action == "review"
    assert classify_rule("ZEC全平", {**CONTEXT, "reply_target_fingerprint": None}).action == "review"


def test_numbered_signal_can_resolve_unique_target_without_reply():
    intent = classify_rule("1216-01 全平", {"managed_trades": [TARGET]})
    assert intent.action == "close_all"


def test_reply_template_cannot_become_new_opening():
    assert classify_rule(SIGNAL, CONTEXT).action == "review"


def test_distinct_numbered_card_does_not_inherit_a_resolved_trade():
    intent = classify_rule(SIGNAL.replace("1216-01", "1216-02"), CONTEXT)
    assert intent.action == "open" and not intent.requires_review
    assert intent.target_fingerprint is intent.reply_target_fingerprint is None


@pytest.mark.parametrize("text", [
    SIGNAL.split("\n", 1)[1], SIGNAL + "\n跟进 1215-02", SIGNAL + "\n全部平仓",
    SIGNAL + "\n现在减仓", SIGNAL + "\n止损调整", SIGNAL + "\n可重新进场",
    SIGNAL.replace("110", "99"), "引用原文\n" + SIGNAL, "> " + SIGNAL,
])
def test_unresolved_reply_cannot_open_from_ambiguous_or_invalid_card(text):
    intent = classify_rule(text, {"reply_to_message_id": 2437, "reply_context_complete": False})
    assert intent.action in {"review", "ignore"}


def test_quoted_signal_does_not_open_without_current_instruction():
    assert classify_rule("> " + SIGNAL).action == "ignore"
    assert classify_rule("> tp1了\n继续持有", CONTEXT).action == "ignore"


def test_unclear_message_uses_llm_fallback():
    assert classify_rule("请把刚才的保护位调整到开仓均价附近", CONTEXT) is None
    assert classify_rule("止损移至120", CONTEXT) is None
    assert classify_rule("推止损到保本", CONTEXT) is None


def test_inline_sizing_and_invalid_risk_parameters():
    inline = "# ETH 空 入场 1427-1433 止损 1440 目标 1400/1350/1310 100X+2%"
    intent = classify_rule(inline)
    assert (intent.action, intent.leverage, intent.position_pct) == ("open", 100, 2)
    assert intent.take_profits == (1400, 1350, 1310)
    assert classify_rule(inline.replace("2%", "不确定")).action == "review"
    assert classify_rule(inline.replace("100X", "3.5X")).action == "review"
    assert classify_rule(inline + "\n" + SIGNAL).action == "review"


def test_recap_or_hold_with_trade_verbs_is_ignored():
    assert classify_rule("复盘，之前的策略是全平", CONTEXT).action == "ignore"
    assert classify_rule("保持观望，晚点再减仓", CONTEXT).action == "ignore"


def test_config_defaults_and_fallback_validation():
    settings = Settings()
    assert settings.llm_timeout_seconds == 30
    assert settings.llm_total_budget_seconds == 90
    settings.validate()
    with pytest.raises(ValueError, match="configured together"):
        replace(settings, llm_fallback_model="backup").validate()
    with pytest.raises(ValueError, match="90"):
        replace(settings, llm_total_budget_seconds=91).validate()


def test_rule_only_trading_does_not_require_model_configuration():
    Settings(trading_enabled=True, auto_trade_enabled=True,
             gate_demo_api_key="fake", gate_demo_api_secret="fake").validate()
