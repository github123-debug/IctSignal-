"""Signal journaling is independent of permission to submit exchange orders."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from .trading import explain_trading_error

_NUM = r"\d+(?:\.\d+)?"


def explicit_reentry(text: str) -> bool:
    """Require a current, affirmative re-entry instruction in the channel text."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith(">")]
    unquoted = "\n".join(lines)
    unquoted = re.sub(r"[\"“‘「『][^\"”’」』]*[\"”’」』]", "", unquoted)
    affirmative = re.compile(
        r"(?:可|可以|允许|允許|仍可|仍可以|还能|還能)\s*(?:再次|重新|二次)\s*(?:进场|進場|入场|入場|开仓|開倉|做多|做空|进多|進多|进空|進空)"
        r"|(?:回到|回落到|反弹到|反彈到|回归|回歸)[^。！？!?\n]{0,60}(?:仍可|还可|還可|可以|可继续|可繼續)\s*(?:进空|進空|进多|進多|做空|做多|进场|進場|入场|入場)"
    )
    for clause in re.split(r"[。！？!?，,；;\n]", unquoted):
        if re.search(r"不能|不可|不可以|不建议|不建議|不要|禁止|暂不|暫不|不再|不用|无需|無需|勿", clause):
            continue
        if affirmative.search(clause):
            return True
    return False


def parse_entry_range(text: str) -> tuple[float | None, float | None]:
    """Parse an entry price or a symmetric ``base +/- offset`` range.

    This helper is deliberately limited to extraction.  It does not decide
    whether a signal is executable or which side of the market is intended.
    """
    match = re.search(
        r"(?:入场位|入場位|进场点位|進場點位)\s*[:：]\s*"
        rf"({_NUM})\s*(?:(?:[-–—~～至])\s*({_NUM})|±\s*({_NUM}))?",
        text,
    )
    if not match:
        return None, None
    base = float(match.group(1))
    if match.group(3) is not None:
        offset = float(match.group(3))
        return round(base - offset, 6), round(base + offset, 6)
    if match.group(2) is not None:
        low, high = float(match.group(2)), base
        return round(min(low, high), 6), round(max(low, high), 6)
    return base, base


def extract_signal_preview(text: str) -> dict[str, Any] | None:
    """Recognize explicit channel templates for display ONLY, never for execution."""
    code = re.search(r"(?:⭐️?|编号[:：]?|編號[:：]?)\s*([A-Za-z0-9]+-\d+)", text)
    signal_text = text[code.start():] if code else text
    symbol = re.search(r"#\s*([A-Za-z0-9]+)\b", signal_text) or re.search(
        r"(?:交易币种|交易幣種)\s*[:：]\s*([A-Za-z0-9]+)", signal_text)
    entry = re.search(
        r"(?:入场位|入場位|进场点位|進場點位)\s*[:：]\s*(" + _NUM +
        r")(?:\s*[-–—~～至]\s*(" + _NUM + r")|\s*±\s*(" + _NUM + r"))?",
        signal_text,
    )
    stop = re.search(r"(?:止损位|止損位)\s*[:：]\s*(" + _NUM + r")", signal_text)
    targets = re.search(r"(?:目标位|目標位|止盈位)\s*[:：]\s*([^\n]+)", signal_text)
    if not symbol or not entry or not stop or not targets:
        return None
    # Conflicting directions are a review record, not a guessed side.
    long_side = bool(re.search(r"(?:多单|多單|做多|#\s*\w+\s*多)", signal_text))
    short_side = bool(re.search(r"(?:空单|空單|沽空|做空|#\s*\w+\s*空)", signal_text))
    direction = 'long' if long_side and not short_side else 'short' if short_side and not long_side else ''
    if not long_side and not short_side:
        return None
    low, high = parse_entry_range(text)
    midpoint = (low + high) / 2
    price_tolerance = float(entry[3]) if entry[3] else None
    tp = [float(value) for value in re.findall(_NUM, targets[1])]
    leverage = re.search(r"(" + _NUM + r")\s*[xX倍]", signal_text)
    percent_line = re.search(r"(?:杠杆\+仓位|槓桿\+倉位|仓位占比|倉位佔比|仓位|倉位)\s*[:：]\s*([^\n]+)", signal_text)
    pct = re.search(r"(" + _NUM + r")(?:\s*[-–~～]\s*(" + _NUM + r"))?\s*%", percent_line[1]) if percent_line else None
    contract = symbol[1].upper()
    if not contract.endswith('_USDT'):
        contract = contract[:-4] + '_USDT' if contract.endswith('USDT') else contract + '_USDT'
    preview = {
        'signal_code': code[1] if code else None,
        'contract': contract, 'direction': direction, 'action': 'open',
        'order_type': 'market' if re.search(r'市价|市價|立即|现价|現價', signal_text) else 'limit',
        'entry_min': low, 'entry_max': high,
        'price': midpoint,
        'price_tolerance': price_tolerance,
        'sl': float(stop[1]), 'take_profits': tp,
        'leverage': int(float(leverage[1])) if leverage and float(leverage[1]).is_integer() else None,
        'position_pct': min(float(pct[1]), float(pct[2] or pct[1])) if pct else None,
        'position_pct_max': max(float(pct[1]), float(pct[2] or pct[1])) if pct else None,
    }
    preview['preview_issues'] = signal_preview_issues(preview)
    return preview


def signal_preview_issues(preview: dict[str, Any]) -> list[str]:
    """Flag explicit price geometry conflicts before a signal reaches execution."""
    direction = preview.get('direction')
    lower, upper = preview.get('entry_min'), preview.get('entry_max')
    stop = preview.get('sl')
    targets = preview.get('take_profits') or []
    issues = []
    if direction not in {'long', 'short'}:
        issues.append('交易方向冲突，需人工确认')
    elif direction == 'short' and stop <= upper:
        issues.append('空单止损必须高于整个入场区间')
    elif direction == 'long' and stop >= lower:
        issues.append('多单止损必须低于整个入场区间')
    if targets:
        first_target = targets[0]
        if direction == 'short' and first_target >= lower:
            issues.append('空单首级止盈必须低于整个入场区间')
        elif direction == 'long' and first_target <= upper:
            issues.append('多单首级止盈必须高于整个入场区间')
        if direction == 'short' and any(current >= previous for previous, current in zip(targets, targets[1:])):
            issues.append('空单止盈目标应由高到低排列')
        elif direction == 'long' and any(current <= previous for previous, current in zip(targets, targets[1:])):
            issues.append('多单止盈目标应由低到高排列')
    return issues


def record_channel_signal(store: Any, env: str, message: dict, *, historical: bool = False) -> bool:
    if store.message_was_cleared(message['chat_id'], message['message_id']):
        return False
    if store.deleted_channel_record(env, message['chat_id'], message['message_id']):
        return False
    preview = extract_signal_preview(str(message.get('text') or ''))
    if preview is None:
        return False
    issues = preview.get('preview_issues') or []
    status = 'historical_preview' if historical else 'review' if issues else 'pending_model'
    reason = '启动时历史消息仅生成模板预览，未调用 Agent 或回放交易'
    if not historical:
        reason = '模板价格关系需人工核对' if issues else '模板预览，尚未经 Agent 确认；未提交交易所'
    if issues:
        reason += '；' + '；'.join(issues)
    store.save_channel_trade_record(env, message, preview, recognition_status=status,
        execution_status='not_submitted', reason=reason)
    return True


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return default
    return value if value is not None else default


def trade_record_view(row: dict, decision: dict | None, managed: dict | None) -> dict:
    """Keep signal recognition, submission and actual fills as separate facts."""
    payload = _json(row.get('payload'), {})
    result = _json(decision.get('result'), {}) if decision else {}
    intent = _json(decision.get('intent'), {}) if decision else {}
    if isinstance(intent, dict):
        payload.update({key: value for key, value in intent.items() if value is not None})
    sent = row.get('sent_ts')
    view = {**payload, 'id': row['id'], 'env': row['env'], 'chat_id': row['chat_id'],
            'message_id': row['message_id'], 'raw_text': row['raw_text'],
            'sent_at': datetime.fromtimestamp(sent / 1000, timezone.utc).isoformat().replace('+00:00', 'Z') if sent else None,
            'recognition_status': row['recognition_status'], 'execution_status': row['execution_status'],
            'fill_status': 'not_submitted', 'requested_size': None, 'filled_size': None,
            'entry_order_id': None, 'reason': row.get('reason') or ''}
    if decision:
        status = decision['status']
        view['recognition_status'] = 'error' if status == 'error' and not intent else 'identified' if intent else 'review' if status == 'review' else 'processing'
        view['execution_status'] = {'identified': 'not_submitted', 'ignored': 'not_submitted', 'processing': 'not_submitted'}.get(status, status)
        view['reason'] = explain_trading_error(result.get('reason') or result.get('error') or view['reason'])
    if managed:
        view['execution_status'] = managed.get('status', view['execution_status'])
        view['entry_order_id'] = managed.get('entry_order_id')
        view['requested_size'] = managed.get('requested_size')
        view['filled_size'] = managed.get('entry_filled_size', managed.get('filled_size'))
        view['reason'] = explain_trading_error(managed.get('error') or view['reason'])
        view['lifecycle'] = managed.get('lifecycle')
        view['breakeven_done'] = bool(managed.get('breakeven_done'))
        view['first_reduce_done'] = bool(managed.get('first_reduce_done'))
        view['second_reduce_done'] = bool(managed.get('second_reduce_done'))
        for key in ('notify_count', 'reentry_of', 'sizing_mode', 'risk_budget_usdt',
                    'size_mode', 'margin_usdt', 'estimated_margin_usdt'):
            if key in managed:
                view[key] = managed[key]
        if managed.get('reentry_of'):
            view.update(price=managed.get('price'), entry_min=managed.get('entry_min'),
                        entry_max=managed.get('entry_max'), sl=managed.get('stop_price'),
                        take_profits=managed.get('take_profits'), leverage=managed.get('leverage'),
                        order_type=managed.get('order_type'))
        if managed.get('manual_review'):
            view['reason'] = '人工核对结案：' + managed['manual_review']['note']
        if managed.get('status') == 'missed':
            view.update(execution_status='missed', fill_status='unfilled', filled_size=0,
                        reason=managed.get('missed_reason') or '行情已到达目标，未成交入场单已撤销')
            return view
        if managed.get('status') == 'cancelled':
            view.update(execution_status='cancelled', fill_status='unfilled', filled_size=0,
                        reason=managed.get('cancelled_reason') or '未成交入场信号已撤回，委托已取消')
            return view
        requested, filled = view['requested_size'] or 0, view['filled_size'] or 0
        if view['entry_order_id']:
            view['fill_status'] = 'filled' if requested > 0 and filled >= requested else 'partial' if filled > 0 else 'unfilled'
        if managed.get('status') == 'unknown' or (managed.get('status') == 'closed' and 'entry_filled_size' not in managed):
            view['fill_status'] = 'unknown'
        # Legacy cancelled entries predate entry_filled_size; their terminal phase
        # still distinguishes a zero-fill cancellation from a closed position.
        if (managed.get('status') == 'closed'
                and managed.get('state') in {'entry_cancelled', 'range_unfilled'}
                and not filled and view['entry_order_id']):
            view['execution_status'] = 'cancelled'
            view['fill_status'] = 'unfilled'
            view['filled_size'] = 0
            view['reason'] = managed.get('error') or '入场委托已结束，未成交'
            if managed.get('cancel_requested'):
                view['reason'] = '入场限价单被旧版 5 分钟超时规则自动撤销，未成交'
    elif result.get('status') == 'unknown':
        view['fill_status'] = 'unknown'
    return view
