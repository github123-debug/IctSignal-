from __future__ import annotations

import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any

from .trading import TradingError


def _amount(value: Any, field: str, *, positive: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        number = None
    if number is None or not number.is_finite() or (positive and number <= 0):
        raise TradingError(f"无法核实{field}")
    return number


def _rows(value: Any, source: str) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise TradingError(f"{source}数据不完整")
    return value


async def _today(method, start: int, end: int, field: str) -> list[dict]:
    rows = []
    seen = {}
    for offset in range(0, 100000, 100):
        page = _rows(await method(start, end, limit=100, offset=offset), "当日流水")
        before = len(rows)
        for row in page:
            ts = _amount(row.get(field), "流水时间", positive=True)
            if ts >= 100_000_000_000:
                ts /= 1000
            if not start <= ts < end:
                continue
            key = row.get("id")
            if key is not None:
                if key in seen:
                    if seen[key] != row:
                        raise TradingError("当日流水编号冲突")
                    continue
                seen[key] = row
            elif len(page) == 100 or offset:
                raise TradingError("当日分页流水缺少编号")
            rows.append(row)
        if len(page) < 100:
            return rows
        if len(rows) == before:
            break
    raise TradingError("无法完整读取当日流水")


def _signed_position(row: dict) -> Decimal:
    size = _amount(row.get("size"), "实时持仓数量")
    if row.get("mode") == "dual_short":
        return -abs(size)
    if row.get("mode") == "dual_long":
        return abs(size)
    return size


def _leg(contract: str, size: Decimal, margin: str) -> tuple:
    if not contract or margin not in {"cross", "isolated"}:
        raise TradingError("无法核实仓位所属合约或保证金模式")
    return contract, "long" if size > 0 else "short", margin


def _flag(row: dict, *fields: str) -> bool:
    return any(str(row.get(key)).lower() in {"true", "1"} for key in fields)


class AccountRisk:
    """One read-only account check immediately before adding exposure."""

    def __init__(self, client, settings, trades: list[dict]):
        self.client = client
        self.settings = settings
        self.trades = trades
        self.multipliers: dict[str, Decimal] = {}

    async def _multiplier(self, contract: str) -> Decimal:
        if contract not in self.multipliers:
            spec = await self.client.get_contract(contract)
            self.multipliers[contract] = _amount(spec.get("quanto_multiplier"), f"{contract} 合约乘数", positive=True)
        return self.multipliers[contract]

    async def _opening_pnl(self, start: int, end: int, positions: list[dict], realised: Decimal) -> Decimal:
        # Reverse today's fills. Signed cost at midnight equals current cost
        # minus signed fill value and realised trading PnL (fees excluded).
        quantities = defaultdict(Decimal)
        cost = Decimal(0)
        for row in positions:
            size = _signed_position(row)
            if size:
                contract = row["contract"]
                quantities[contract] += size
                entry = _amount(row.get("entry_price"), "持仓均价", positive=True)
                cost += size * entry * await self._multiplier(contract)
        fills = await _today(self.client.get_personal_trades, start, end, "create_time")
        if not fills and realised:
            raise TradingError("账变有平仓盈亏但无法读取当日成交")
        for fill in fills:
            contract = fill["contract"]
            size = _amount(fill.get("size"), "成交张数")
            price = _amount(fill.get("price"), "成交价", positive=True)
            quantities[contract] -= size
            cost -= size * price * await self._multiplier(contract)
        pnl = realised - cost
        for contract, size in quantities.items():
            if size:
                mark = await self.client.get_midnight_mark(contract, start)
                pnl += size * _amount(mark, "UTC 零点标记价", positive=True) * await self._multiplier(contract)
        return pnl

    async def _daily_loss(self, balance: Decimal, positions: list[dict], start: int, end: int) -> None:
        flows = await _today(self.client.get_account_book, start, end, "time")
        changes = defaultdict(Decimal)
        for row in flows:
            kind = row.get("type")
            if kind not in {"pnl", "fee", "fund", "dnw", "refr"}:
                raise TradingError("当日账变类型无法核实，暂停新增仓位")
            changes[kind] += _amount(row.get("change"), "当日账变金额")
        net = changes["pnl"] + changes["fee"] + changes["fund"]
        opening = balance - sum(changes.values())
        opening += await self._opening_pnl(start, end, positions, changes["pnl"])
        if opening <= 0:
            raise TradingError("无法核实 UTC 当日起始权益")
        limit = Decimal(str(getattr(self.settings, "auto_trade_max_daily_loss_pct", 10)))
        if -net > opening * limit / 100:
            raise TradingError(f"UTC 当日已实现净亏损 {-net:f} USDT 超过起始权益 {opening:f} USDT 的 {limit:g}% 上限")

    async def _existing_risk(self, positions: list[dict]) -> Decimal:
        orders = _rows(await self.client.get_orders(status="open", limit=100), "未成交委托")
        triggers = _rows(await self.client.get_price_orders(status="open", limit=100), "价格触发单")
        if len(orders) >= 100 or len(triggers) >= 100:
            raise TradingError("未完成委托可能超过查询范围，无法核实总止损风险")
        managed = {}
        pending = {}
        for trade in self.trades:
            if trade["status"] == "unknown":
                raise TradingError("存在结果未知的委托，无法核实总止损风险")
            key = (trade["contract"], trade["direction"], trade.get("margin_mode", "cross"))
            if key in managed:
                raise TradingError("同方向存在多笔仓位，无法唯一核实止损")
            managed[key] = trade
            if trade.get("entry_orders"):
                for leg in trade["entry_orders"]:
                    if leg.get("left_size") and leg.get("status") in {"open", "pending", "new", "put"}:
                        pending[str(leg["order_id"])] = (key, leg["left_size"], leg["price"])
            elif trade.get("state") in {"pending_entry", "pending_add"} or (
                    trade.get("status") == "pending" and not trade.get("filled_size")):
                adding = trade.get("state") == "pending_add"
                order_id = trade.get("pending_order_id" if adding else "entry_order_id")
                if not order_id:
                    raise TradingError("未成交入场单缺少订单号")
                left = int(trade["requested_size"]) - (0 if adding else int(trade.get("entry_filled_size") or 0))
                price = trade.get("add_reference_price") if adding else trade.get("execution_price") or trade.get("price")
                pending[str(order_id)] = (key, left, price)

        protections = defaultdict(list)
        for order in triggers:
            initial = order.get("initial") or {}
            auto = initial.get("auto_size")
            if not (_flag(initial, "reduce_only", "close") or _flag(order, "reduce_only", "close")
                    or auto in {"close_long", "close_short"}):
                order_id = order.get("id")
                contract = initial.get("contract") or order.get("contract") or "未知合约"
                identity = f"{contract} 条件单 {order_id}" if order_id else f"{contract} 条件单"
                raise TradingError(
                    f"存在无法核实止损的条件入场单（{identity} 未标记为只减仓或平仓）"
                )
            if auto in {"close_long", "close_short"}:
                side = auto.removeprefix("close_")
                trigger = order.get("trigger") or {}
                if str(trigger.get("rule")) == ("2" if side == "long" else "1"):
                    key = (initial.get("contract"), side, order.get("pos_margin_mode", "cross"))
                    protections[key].append((str(order.get("id") or ""), trigger.get("price")))

        total = Decimal(0)
        live = set()
        for row in positions:
            size = _signed_position(row)
            if not size:
                continue
            key = _leg(row["contract"], size, row.get("pos_margin_mode") or row.get("margin_mode", "cross"))
            if key in live:
                raise TradingError("同方向持仓无法唯一核实止损")
            live.add(key)
            trade = managed.get(key)
            stops = protections[key]
            if trade:
                stop = _amount(trade.get("stop_price"), "托管止损价", positive=True)
                stop_id = trade.get("stop_order_id")
                if stop_id and not any(oid == str(stop_id) for oid, _ in stops):
                    raise TradingError(f"{key[0]} 已登记的止损单未在交易所核实")
                if any(_amount(level, "交易所止损价", positive=True) != stop for _, level in stops):
                    raise TradingError(f"{key[0]} 交易所止损价与托管止损不一致")
            elif len(stops) == 1:
                stop = stops[0][1]
            else:
                raise TradingError(f"{key[0]} 外部持仓缺少唯一可核实的止损")
            total += await self._loss(key[0], abs(size), row.get("entry_price"), stop)

        for key, trade in managed.items():
            if key not in live and trade.get("filled_size"):
                raise TradingError(f"{key[0]} 托管持仓与实时持仓不一致，无法核实总止损风险")
            if trade.get("status") == "review" and key not in live:
                raise TradingError("待核对仓位的止损风险不明确")
        for order in orders:
            if _flag(order, "is_reduce_only", "reduce_only", "is_close", "close") or order.get("auto_size"):
                continue
            if not order.get("id"):
                raise TradingError("未成交入场单缺少订单号")
            oid = str(order["id"])
            size = _amount(order.get("size"), "委托张数")
            key = _leg(order["contract"], size, order.get("pos_margin_mode", "cross"))
            known = pending.get(oid)
            if not known or known[0] != key:
                if key not in managed or oid != str(managed[key].get("entry_order_id")):
                    raise TradingError(f"{key[0]} 未成交入场单缺少可核实的止损")
            left = abs(_amount(order.get("left"), "未成交张数"))
            if left > abs(size):
                raise TradingError("委托剩余张数超过原始张数")
            price = _amount(order.get("price"), "委托价")
            pending[oid] = (key, left, price or (known[2] if known else None))
        for key, left, price in pending.values():
            if left:
                total += await self._loss(key[0], left, price, managed[key].get("stop_price"))
        return total

    async def _loss(self, contract: str, size, price, stop) -> Decimal:
        quantity = _amount(size, "剩余张数", positive=True)
        entry = _amount(price, "入场参考价", positive=True)
        stop_price = _amount(stop, "当前止损价", positive=True)
        return quantity * await self._multiplier(contract) * abs(entry - stop_price)

    async def check(self, account, equity: Decimal, contract: str, spec: dict, size: int, price, stop) -> None:
        now = int(time.time())
        start = now - now % 86400
        self.multipliers[contract] = _amount(spec.get("quanto_multiplier"), "合约乘数", positive=True)
        positions = _rows(await self.client.get_positions(), "合约持仓")
        await self._daily_loss(_amount(account.get("total"), "合约余额"), positions, start, now + 1)
        total = await self._existing_risk(positions) + await self._loss(contract, size, price, stop)
        limit = Decimal(str(getattr(self.settings, "auto_trade_max_total_risk_pct", 15)))
        if total > equity * limit / 100:
            raise TradingError(f"总止损风险 {total:f} USDT 超过账户总权益 {equity:f} USDT 的 {limit:g}% 上限")
        if int(time.time()) // 86400 != start // 86400:
            raise TradingError("核对期间跨越 UTC 零点，请重新核实当日风险")
