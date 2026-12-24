"""Conservative local recognition using the existing intent and execution model."""
from __future__ import annotations

import math
import re
from dataclasses import replace
from typing import Any

from .llm import LLMClient, LLMError
from .trade_records import explicit_reentry, signal_preview_issues
from .trading import TradeIntent

_NUMBER = r"\d+(?:\.\d+)?"
_ENTRY = re.compile(r"(?:入场(?:位|价格)?|入場(?:位|價格)?|进场(?:点位|位|价格)?|進場(?:點位|位|價格)?|entry)\s*[:：]?\s*\[?\s*"
                    rf"({_NUMBER})(?:\s*(-|–|—|至|~|～|±|\+/-)\s*({_NUMBER}))?", re.I)
_STOP = re.compile(rf"(?:止损(?:位|价)?|止損(?:位|價)?|stop\s*loss|\bsl\b)\s*[:：]?\s*({_NUMBER})", re.I)
_TARGETS = re.compile(r"(?:目标(?:位|价)?|目標(?:位|價)?|止盈(?:位|价)?|take\s*profit)\s*[:：]?\s*([^\n]+)", re.I)
_SYMBOL = re.compile(r"#\s*([A-Za-z][A-Za-z0-9_]{1,23})|(?:交易币种|交易幣種)\s*[:：]\s*([A-Za-z0-9_]+)")
_SIGNAL_CODE = re.compile(r"(?<![A-Za-z0-9])(\d{4}-\d{2})(?!\d)")
_SIGNAL_HEADER = re.compile(r"(?:⭐️?|编号[:：]?|編號[:：]?)\s*(\d{4}-\d{2})\s*(?=#|交易币种|交易幣種)")
_CLOSE_ALL = re.compile(r"全部\s*(?:出局|平仓|平倉|平掉|离场|離場|离开|退出|止盈|止损)|全仓\s*(?:平仓|平掉|出局)|全平|清仓|清倉|彻底离场|全部出場", re.I)
_REDUCE = re.compile(r"先吃|减仓|減倉|减持|减掉|平掉一部分|部分平仓|适当.{0,3}止盈", re.I)
_EARLY_REDUCE = re.compile(r"(?:未到|还没到|還沒到|尚未到).{0,12}tp\s*1.{0,40}(?:提前.{0,8}(?:提醒|减仓)|减仓.{0,15}(?:保护|止损))", re.I)
_TP = re.compile(r"(?:逼近|到达|到達|打到|触及|觸及|到了|(?<!拿)到|达到|達到)\s*tp\s*([1-9]\d?)(?!\d)|tp\s*([1-9]\d?)\s*(?:了|到达|到達|命中|已到)|(?:到达|到達|打到|触及|觸及)\s*第([一二三四五六七八九])目标", re.I)
_NEGATED = re.compile(r"(?:不要|无需|無需|不用|不必|暂不|暫不|先不|不需要|不进行|禁止|避免|不建议|不建議|不能|不可|勿).{0,18}(?:进场|進場|入场|入場|开仓|開倉|做多|做空|先吃|减仓|減倉|减持|平仓|平倉|全平|出局|离场|離場|止盈)|不(?:减仓|減倉|平仓|平倉|全平|出局|离场)", re.I)
_HYPOTHETICAL = re.compile(r"(?:如果|假如|倘若|若是|假设|假設|等到|待到).{0,100}(?:进场|入场|开仓|减仓|平仓|全平|tp\s*\d|止盈|做多|做空)|(?:^|[，。\s])若.{0,70}(?:再|才|就|则|考虑).{0,20}(?:进场|入场|减仓|平仓|全平|止盈)", re.I)
_QUESTION = re.compile(r"[?？]|(?:是否|要不要|需不需要|能否|可否).{0,20}(?:进场|入场|开仓|平仓|全平|减仓|出局|离场)", re.I)
_CAUTION = re.compile(
    r"别|別|无需|無需|不用|不必|暂不|暫不|先不|不要|不需要|不进行|禁止|避免|不建议|不建議|不能|不可|勿|"
    r"不(?:全平|清仓|清倉|减仓|減倉|止盈|出局|先吃|平仓|平倉)|"
    r"如果|假如|倘若|假设|假設|等到|待到|若|是否|要不要|需不需要|能否|可否|吗|嗎|么[。！\s]*$",
    re.I,
)
_HOLD = re.compile(r"继续持有|继续拿着?|持有底仓|观望|觀望|耐心等待|今日盘面|盘面分析|支撑压力|当前不建议", re.I)
_KEEP_CORE = re.compile(r"可留底仓|留底仓|拿到\s*(?:tp\s*\d+|目标)", re.I)
_METALS = {"GOLD", "SILVER", "XAU", "XAG", "XAUUSD", "XAGUSD", "黄金", "白银"}


def _ignore(reason: str) -> TradeIntent:
    return TradeIntent(is_trading=False, action="ignore", contract="", confidence=1.0, reason=reason)


def _validated(data: dict, text: str, context: dict[str, Any] | None) -> TradeIntent:
    try:
        intent = LLMClient._to_intent(data, text, context)
    except (LLMError, ValueError, OverflowError):
        return TradeIntent(is_trading=True, action="review", contract="", confidence=1,
                           requires_review=True, reason="规则识别字段校验失败，需人工核对")
    if intent.action in {"open", "reopen"}:
        issues = signal_preview_issues({
            "direction": intent.direction, "entry_min": intent.entry_min,
            "entry_max": intent.entry_max, "sl": intent.sl, "take_profits": intent.take_profits,
        })
        if issues:
            intent = replace(intent, action="review", requires_review=True, reason="；".join(issues))
    return intent


def _target(text: str, context: dict[str, Any]) -> dict:
    rows = [row for row in context.get("managed_trades", []) if isinstance(row, dict)]
    fingerprint = context.get("reply_target_fingerprint")
    if fingerprint:
        matched = [row for row in rows if row.get("fingerprint") == fingerprint]
    elif context.get("reply_to_message_id"):
        # A reply with an unresolved chain cannot select a different position.
        matched = []
    else:
        code = _SIGNAL_CODE.search(text)
        if code:
            matched = [row for row in rows if row.get("signal_code") == code[1]
                       or code[1] in str(row.get("source_text") or "")]
        else:
            matched = []
            for row in rows:
                base = str(row.get("contract") or "").removesuffix("_USDT").removesuffix("USDT")
                if base and re.search(rf"(?<![A-Za-z0-9]){re.escape(base)}(?:_?USDT)?(?![A-Za-z0-9])", text, re.I):
                    matched.append(row)
    return matched[0] if len(matched) == 1 else {}


def _new_numbered_reply(text: str, context: dict[str, Any]) -> bool:
    """Only a complete local opening with its own, distinct header can stand alone."""
    header = _SIGNAL_HEADER.match(text)
    if not header or context.get("reply_ambiguous") or explicit_reentry(text):
        return False
    code = header[1]
    if _SIGNAL_CODE.findall(text) != [code] or _CLOSE_ALL.search(text) or _TP.search(text):
        return False
    # A discretionary note such as “盈利自行减仓” is common on new cards.
    if _REDUCE.search(re.sub(r"自行(?:减仓|減倉)", "", text)) or re.search(
            r"加仓|加倉|补仓|補倉|撤单|撤單|跟进|跟進|更新|修改|调整|調整|重发|重發|引用", text):
        return False
    for row in context.get("managed_trades", []):
        if row.get("signal_code") == code or code in str(row.get("source_text") or ""):
            return False
    for row in (context.get("reply"), context.get("original_signal"), *context.get("history", [])):
        if row and code in str(row.get("text") or ""):
            return False
    return True


def _opening(text: str, context: dict[str, Any]) -> TradeIntent | None:
    symbol, entry, stop = _SYMBOL.search(text), _ENTRY.search(text), _STOP.search(text)
    targets = _TARGETS.search(text)
    indexed_targets = re.findall(rf"\btp\s*\d+\s*[:：]\s*({_NUMBER})", text, re.I)
    if not (symbol and entry and stop and (targets or indexed_targets)):
        return None
    raw_symbol = next(value for value in symbol.groups() if value).upper()
    base = raw_symbol.removesuffix("_USDT").removesuffix("USDT")
    if base in _METALS:
        return _ignore("黄金白银不自动开仓")
    side_area = text[symbol.end():symbol.end() + 32]
    long_side = bool(re.search(r"做多|看多|多|\blong\b|\bbuy\b", side_area, re.I))
    short_side = bool(re.search(r"做空|看空|空|\bshort\b|\bsell\b", side_area, re.I))
    if not long_side and not short_side:
        return None
    first, second = float(entry[1]), float(entry[3]) if entry[3] else float(entry[1])
    if entry[2] in {"±", "+/-"}:
        low, high = first - second, first + second
    else:
        low, high = min(first, second), max(first, second)
    target_text = re.split(r"杠杆|槓桿|仓位|倉位|leverage|position", targets[1], flags=re.I)[0] if targets else ""
    target_text = re.split(r"\s+\d+\s*[xX倍]", target_text, maxsplit=1)[0]
    profits = [float(value) for value in (indexed_targets or re.findall(_NUMBER, target_text))]
    leverage = re.search(r"(?<![.\d])(\d{1,4})\s*(?:[xX]|倍)", text)
    sizing = re.search(r"(?:杠杆\s*[+＋]\s*仓位|槓桿\s*[+＋]\s*倉位|仓位占比|倉位佔比|仓位|倉位|position)\s*[:：]?\s*([^\n]+)", text, re.I)
    if not sizing:
        sizing = re.search(r"\d+\s*(?:[xX]|倍)\s*[+＋]\s*([^\n]+)", text)
    percentage = re.search(rf"({_NUMBER})(?:\s*[-–~～]\s*({_NUMBER}))?\s*%", sizing[1]) if sizing else None
    data = {"is_trading": True, "action": "open", "contract": base,
            "direction": "long" if long_side and not short_side else "short" if short_side and not long_side else "",
            "confidence": 1, "entry_min": low, "entry_max": high, "price": (low + high) / 2,
            "sl": float(stop[1]), "take_profits": profits,
            "order_type": "market" if re.search(r"市价|市價|立即|现价|現價|\bmarket\b", text, re.I) else "limit"}
    if leverage:
        data["leverage"] = int(leverage[1])
    if percentage:
        data["position_pct"] = float(percentage[1])
        if percentage[2]:
            data["position_pct_max"] = float(percentage[2])
    if entry[2] in {"±", "+/-"}:
        data["price_tolerance"] = second
    if not profits or not all(math.isfinite(value) and value > 0 for value in (low, high, *profits)):
        data.update(action="review", requires_review=True, reason="模板价格不完整或超出范围")
    if (sizing and not percentage) or (percentage and float(percentage[1]) <= 0):
        data.update(action="review", requires_review=True, reason="仓位比例不完整或超出范围")
    if re.search(r"杠杆|槓桿|leverage|\d+\s*[xX倍]", text, re.I) and not leverage:
        data.update(action="review", requires_review=True, reason="杠杆格式不明确")
    if len(_SYMBOL.findall(text)) > 1 or len(_ENTRY.findall(text)) > 1 or len(_STOP.findall(text)) > 1:
        data.update(action="review", requires_review=True, reason="开仓模板含多个合约、入场或止损")
    if data["action"] == "open" and context.get("reply_to_message_id") and _new_numbered_reply(text, context):
        # Do not bind an independent signal to the referenced trade.
        return _validated(data, text, None)
    return _validated(data, text, context)


def classify_rule(text: str, context: dict[str, Any] | None = None) -> TradeIntent | None:
    """Return a validated rule decision, or None when LLM interpretation is needed."""
    if not isinstance(text, str) or not text.strip():
        return _ignore("消息无文字内容")
    # Quoted signal text is context. Only current, unquoted text may trigger a rule.
    current_text = "\n".join(line for line in text.splitlines()
                              if not line.lstrip().startswith(">")).strip()
    if not current_text:
        return _ignore("消息只包含引用内容")
    if text.lstrip().startswith(">") and _ENTRY.search(current_text):
        return _ignore("引用的开仓模板不触发交易")
    context = context or {}
    if len(current_text) > 5000:
        return _ignore("消息过长，不自动处理")
    if _NEGATED.search(current_text) or _HYPOTHETICAL.search(current_text) or _QUESTION.search(current_text):
        return _ignore("否定、假设或疑问句不触发交易")
    if _CAUTION.search(current_text) and (
            _CLOSE_ALL.search(current_text) or _REDUCE.search(current_text) or _TP.search(current_text)
            or _ENTRY.search(current_text)):
        return _ignore("否定、假设或疑问句不触发交易")
    if _HOLD.search(current_text):
        return _ignore("观望或持有消息")
    if _KEEP_CORE.search(current_text) and not (_REDUCE.search(current_text) or _CLOSE_ALL.search(current_text)):
        return _ignore("留底仓消息没有当前减仓指令")
    if re.search(r"复盘|復盤|回顾|回顧", current_text):
        return _ignore("复盘消息不触发交易")
    if re.search(r"昨日|昨天", current_text) and _ENTRY.search(current_text):
        return _ignore("复盘中的开仓模板不触发交易")
    if re.search(r"#\s*(?:黄金|白银|GOLD|SILVER|XAU(?:USD)?|XAG(?:USD)?)\b", current_text, re.I) and _ENTRY.search(current_text):
        return _ignore("黄金白银不自动开仓")
    opening = _opening(current_text, context)
    if opening is not None:
        return opening
    if len(current_text) > 1200:
        return _ignore("管理消息过长，不自动处理")
    early_reduce = bool(_EARLY_REDUCE.search(current_text))
    level = next((match for match in _TP.finditer(current_text)
                  if not re.search(r"(?:未到|还没到|還沒到|尚未到)\s*tp\s*\d+$",
                                   current_text[max(0, match.start() - 16):match.end()], re.I)), None)
    if _CLOSE_ALL.search(current_text):
        action = "close_all"
    elif level and not early_reduce:
        action = "take_profit_step"
    elif early_reduce or _REDUCE.search(current_text):
        action = "early_reduce"
    elif re.search(r"复盘|復盤|回顾|回顧|昨日|昨天|流动性", current_text):
        return _ignore("复盘消息没有当前交易指令")
    else:
        return None
    target = _target(text, context)
    data = {"is_trading": True, "action": action, "confidence": 1,
            "contract": target.get("contract"), "direction": target.get("direction", ""),
            "target_fingerprint": target.get("fingerprint"), "target_message_id": target.get("message_id")}
    if level and not early_reduce:
        data["tp_level_reached"] = int(level[1] or level[2]) if level[1] or level[2] else "一二三四五六七八九".index(level[3]) + 1
    if context.get("reply_to_message_id") and not context.get("reply_context_complete"):
        data.update(requires_review=True, reason="回复目标或交易所仓位未核实，需人工复核")
    return _validated(data, text, context)
