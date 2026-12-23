from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from .config import Settings
from .storage import SignalStore


# Gate 的合约说明列出 7 天有效期，API v4 未公布 expiration 的数值上限。
PRICE_ORDER_EXPIRATION_SECONDS = 7 * 24 * 60 * 60


@dataclass
class SignalDeadline:
    expires_ms: int
    rejected: bool = False


# Only the current task's ordinary signal orders inherit this deadline.
signal_deadline: ContextVar[SignalDeadline | None] = ContextVar("signal_deadline", default=None)


class TradingError(RuntimeError):
    def __init__(self, message: str, *, unknown: bool = False, label: str = "", retryable: bool = False) -> None:
        super().__init__(message)
        self.unknown = unknown
        self.label = label
        self.retryable = retryable


def explain_trading_error(value: Any) -> str:
    """Turn exchange errors into stable, actionable operator-facing messages."""
    label = ""
    if isinstance(value, dict):
        label = str(value.get("label") or "")
        value = value.get("error") or value.get("message") or value
    else:
        label = str(getattr(value, "label", "") or "")
    text = str(value)
    if label == "LIQUIDATE_IMMEDIATELY" or "LIQUIDATE_IMMEDIATELY" in text:
        return (
            "Gate 拒绝开仓：按当前标记价和杠杆计算，订单成交后会立即接近或超过强平价 "
            "（LIQUIDATE_IMMEDIATELY）；请降低杠杆或调整入场价后重新发送"
        )
    if label == "CONTRACT_NOT_FOUND" or "CONTRACT_NOT_FOUND" in text:
        if text and text != "CONTRACT_NOT_FOUND" and not text.startswith("{"):
            return text if "CONTRACT_NOT_FOUND" in text else f"{text}（CONTRACT_NOT_FOUND）"
        return "当前交易环境无法查询该合约（CONTRACT_NOT_FOUND）"
    if label == "LEVERAGE_EXCEEDED" or "LEVERAGE_EXCEEDED" in text:
        match = re.search(r"(?:limit|范围)\s*\[\s*(\d+)\s*,\s*(\d+)\s*\]", text)
        if match:
            lower, upper = match.groups()
            return f"Gate 拒绝设置杠杆：当前合约允许 {lower}-{upper} 倍，请将杠杆调整到不超过 {upper} 倍"
        return "Gate 拒绝设置杠杆：请求值超出当前合约允许范围"
    if text == "加仓必须明确正整数数量":
        return "加仓需明确正整数张数或当前仓位比例，例如：加仓5%"
    return text


def gate_sign(
    secret: str, method: str, path_query: str, body: str, timestamp: str
) -> str:
    parsed = urlsplit(path_query)
    body_hash = hashlib.sha512(body.encode("utf-8")).hexdigest()
    message = f"{method.upper()}\n{parsed.path}\n{parsed.query}\n{body_hash}\n{timestamp}"
    return hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha512
    ).hexdigest()


def contract_name(symbol: str) -> str:
    value = symbol.strip().upper()
    if "_" in value:
        return value
    if value.endswith("USDT"):
        return f"{value[:-4]}_USDT"
    return f"{value}_USDT" if value and value.isalnum() else value


def symbol_name(contract: str) -> str:
    return contract.replace("_", "").upper()


@dataclass(frozen=True, slots=True)
class TradeIntent:
    is_trading: bool
    action: str  # open | reopen | add | reduce | close | cancel | move_stop | ignore | review
    contract: str
    direction: str = ""  # long | short
    size: float | None = None
    price: float | None = None
    tp: float | None = None
    sl: float | None = None
    confidence: float = 0.0
    leverage: int | None = None
    position_pct: float | None = None
    position_pct_max: float | None = None
    order_type: str | None = None
    take_profits: tuple[float, ...] = ()
    reduce_pct: float | None = None
    move_sl_to_entry: bool = False
    target_fingerprint: str | None = None
    target_message_id: int | None = None
    price_tolerance: float | None = None
    requires_review: bool = False
    reason: str = ""
    entry_min: float | None = None
    entry_max: float | None = None
    tp_level_reached: int | None = None
    close_ratio: float | None = None
    move_sl_to: str = "NONE"
    reentry_confirmed: bool = False
    reply_target_fingerprint: str | None = None


class GateFuturesClient:
    """Authenticated Gate USDT perpetual futures client (demo/TestNet or real)."""

    def __init__(self, base_url: str, api_key: str, api_secret: str, timeout: float = 15.0,
                 *, read_only: bool = False, proxy: str | None = None) -> None:
        self.read_only = read_only
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.proxy = proxy or None
        self.client = httpx.AsyncClient(
            timeout=timeout,
            proxy=self.proxy,
            headers={
                "Accept": "application/json",
                "User-Agent": "ict-signal-trading/0.1",
            },
        )

    async def __aenter__(self) -> "GateFuturesClient":
        return self

    async def __aexit__(self, *_args) -> None:
        await self.close()

    async def close(self) -> None:
        await self.client.aclose()

    def _headers(self, method: str, path_query: str, body: str) -> dict[str, str]:
        timestamp = str(int(time.time()))
        return {
            "KEY": self.api_key,
            "SIGN": gate_sign(self.api_secret, method, path_query, body, timestamp),
            "Timestamp": timestamp,
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        if self.read_only and method.upper() != 'GET':
            raise TradingError('账户只读模式：禁止下单、撤单或修改仓位')
        deadline = signal_deadline.get()
        if (deadline and method == "POST" and path == "/futures/usdt/orders"
                and int(time.time() * 1000) > deadline.expires_ms):
            deadline.rejected = True
            raise TradingError("频道消息已过期，未提交订单", label="SIGNAL_EXPIRED")
        query = urlencode(sorted((params or {}).items()))
        path_query = path + (f"?{query}" if query else "")
        body = json.dumps(json_body, separators=(",", ":")) if json_body is not None else ""
        url = f"{self.base_url}{path_query}"
        signed_path = urlsplit(url).path + (f"?{query}" if query else "")
        attempts = 4 if retry and method == "GET" else 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                response = await self.client.request(
                    method, url, headers={**self._headers(method, signed_path, body), **(extra_headers or {})},
                    content=body or None, follow_redirects=False,
                )
                if response.status_code in {429, 500, 502, 503, 504} and retry and attempt < attempts - 1:
                    last_error = RuntimeError(f"HTTP {response.status_code}")
                    await asyncio.sleep(min(2**attempt, 8))
                    continue
                payload: Any = None
                if response.content:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                if not response.is_success:
                    label = message = ""
                    if isinstance(payload, dict):
                        label = str(payload.get("label") or "")
                        message = str(payload.get("message") or "")
                    detail = f"{label}: {message}".strip(": ")
                    for secret in (self.api_key, self.api_secret):
                        if secret:
                            detail = detail.replace(secret, '[hidden]')
                    if label == 'INVALID_KEY':
                        detail += '；请检查 Key 是否有效，以及是否属于当前模拟盘/真实盘环境'
                    elif label in {'IP_FORBIDDEN', 'FORBIDDEN', 'READ_ONLY'}:
                        detail += '；请检查 API 权限与 IP 白名单'
                    unknown = method != "GET" and (
                        response.status_code < 400 or response.status_code == 408 or response.status_code >= 500
                    )
                    outcome = "Gate 写入结果未知，请先核对交易所记录" if unknown else "Gate rejected"
                    raise TradingError(
                        f"{outcome} {method} {path} (HTTP {response.status_code}) {detail}".rstrip(),
                        unknown=unknown,
                        label=label,
                        retryable=method == "GET" and response.status_code in {429, 500, 502, 503, 504},
                    )
                if method == "POST" and path in {"/futures/usdt/orders", "/futures/usdt/price_orders"}:
                    # A successful HTTP status alone cannot identify the order for reconciliation.
                    order_id = payload.get("id") if isinstance(payload, dict) else None
                    if not (type(order_id) is int and order_id > 0 or
                            isinstance(order_id, str) and re.fullmatch(r"[1-9][0-9]*", order_id)):
                        raise TradingError(
                            "Gate 下单回执缺少有效订单号，结果未知，请先核对交易所记录",
                            unknown=True, label="INVALID_ORDER_ACK",
                        )
                return payload
            except TradingError:
                raise
            except httpx.HTTPError as exc:
                last_error = exc
                if retry and attempt < attempts - 1:
                    await asyncio.sleep(min(2**attempt, 8))
                    continue
                raise TradingError(
                    f"Gate request failed: {exc.__class__.__name__}", unknown=method != "GET", retryable=method == "GET"
                ) from exc
        raise TradingError(f"Gate request failed: {last_error}")

    # ------------------------------------------------------------- read-only
    async def get_account(self) -> Any:
        return await self._request("GET", "/futures/usdt/accounts", retry=True)

    @staticmethod
    def _account_position_mode(account: Any) -> str | None:
        if not isinstance(account, dict):
            return None
        mode = str(account.get("position_mode") or "").strip().lower()
        if mode:
            return mode if mode in {"single", "dual", "dual_plus"} else None
        legacy_mode = str(account.get("mode") or "").strip().lower()
        if legacy_mode in {"dual_plus", "split", "分仓"}:
            return "dual_plus"
        value = account.get("in_dual_mode", account.get("dual_mode"))
        if str(value).strip().lower() in {"true", "yes", "1"} or legacy_mode in {"dual", "hedge", "双向"}:
            return "dual"
        if str(value).strip().lower() in {"false", "no", "0"} or legacy_mode in {"single", "one-way", "one_way", "单向"}:
            return "single"
        return None

    @classmethod
    def _account_uses_dual_mode(cls, account: Any) -> bool:
        return cls._account_position_mode(account) in {"dual", "dual_plus"}

    @classmethod
    def _account_uses_split_mode(cls, account: Any) -> bool:
        return cls._account_position_mode(account) == "dual_plus"

    @staticmethod
    def _normalize_dual_positions(positions: Any, *, position_mode: str = "dual") -> Any:
        if not isinstance(positions, list):
            return positions
        normalized = []
        for position in positions:
            if not isinstance(position, dict):
                normalized.append(position)
                continue
            row = dict(position)
            mode = str(row.get("mode") or "").lower()
            direction = "long" if mode == "dual_long" else "short" if mode == "dual_short" else None
            if direction is not None:
                try:
                    size = abs(Decimal(str(row.get("size", 0))))
                    signed_size = size if direction == "long" else -size
                    row["size"] = int(signed_size) if signed_size == signed_size.to_integral_value() else float(signed_size)
                    row["direction"] = direction
                    row.setdefault("position_mode", position_mode)
                    if row.get("pos_margin_mode") is not None:
                        row["margin_mode"] = row["pos_margin_mode"]
                    elif row["position_mode"] != "dual_plus":
                        leverage = Decimal(str(row.get("leverage")))
                        row["margin_mode"] = "cross" if leverage == 0 else "isolated"
                except (InvalidOperation, TypeError, ValueError, OverflowError):
                    pass
            normalized.append(row)
        return normalized

    async def get_positions(self, contract: str | None = None) -> Any:
        if contract:
            positions = await self.get_position(contract)
            return self._normalize_dual_positions(positions)
        account = await self.get_account()
        positions = await self._request("GET", "/futures/usdt/positions", retry=True)
        if self._account_uses_split_mode(account):
            return self._normalize_dual_positions(positions, position_mode="dual_plus")
        if self._account_uses_dual_mode(account):
            return self._normalize_dual_positions(positions)
        return positions

    async def get_position(self, contract: str) -> Any:
        account = await self.get_account()
        if self._account_uses_split_mode(account):
            # The list includes both margin modes on both sides of a contract.
            rows = await self._request("GET", "/futures/usdt/positions", retry=True)
            if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("contract") for row in rows):
                raise TradingError("Gate 返回的分仓持仓列表无效")
            positions = [dict(row, position_mode="dual_plus") for row in rows if row["contract"] == contract]
            if any(row.get("pos_margin_mode") not in {"cross", "isolated"}
                   or row.get("mode") not in {"dual_long", "dual_short"} for row in positions):
                raise TradingError(f"Gate 未确认 {contract} 分仓的方向或保证金模式")
            return positions
        if self._account_uses_dual_mode(account):
            try:
                return await self._request(
                    "GET", f"/futures/usdt/dual_comp/positions/{contract}", retry=True
                )
            except TradingError as exc:
                # Gate returns POSITION_NOT_FOUND for a contract with no
                # dual-mode position yet. Treat that as two empty legs so a
                # first opening can proceed; other read failures stay fatal.
                if exc.label == "POSITION_NOT_FOUND":
                    return []
                raise
        return await self._request("GET", f"/futures/usdt/positions/{contract}", retry=True)

    async def get_midnight_mark(self, contract: str, start: int) -> Any:
        rows = await self._request("GET", "/futures/usdt/candlesticks", retry=True, params={
            "contract": f"mark_{contract}", "interval": "1m", "from": start, "to": min(start + 59, int(time.time())),
        })
        if isinstance(rows, list):
            for row in rows:
                if str(row.get("t")) == str(start):
                    return row.get("o")
        raise TradingError(f"无法读取 {contract} UTC 零点标记价")

    async def get_ticker(self, contract: str) -> Any:
        rows = await self._request("GET", "/futures/usdt/tickers",
                                   params={"contract": contract}, retry=True)
        if isinstance(rows, list):
            return next((row for row in rows if row.get("contract") == contract), None)
        return rows if isinstance(rows, dict) else None


    async def get_contract(self, contract: str) -> Any:
        return await self._request("GET", f"/futures/usdt/contracts/{contract}", retry=True,
                                   extra_headers={"X-Gate-Size-Decimal": "1"})

    async def get_order(self, order_id: str) -> Any:
        return await self._request("GET", f"/futures/usdt/orders/{order_id}", retry=True)

    async def get_price_order(self, order_id: str) -> Any:
        return await self._request("GET", f"/futures/usdt/price_orders/{order_id}", retry=True)

    async def get_orders(self, status: str = "open", contract: str | None = None, limit: int = 100) -> Any:
        params: dict[str, Any] = {"status": status, "limit": limit}
        if contract:
            params["contract"] = contract
        return await self._request("GET", "/futures/usdt/orders", params=params, retry=True)

    async def get_personal_trades(self, start: int, end: int, *, limit: int = 1000,
                                  offset: int = 0, contract: str | None = None,
                                  decimal_sizes: bool = False) -> Any:
        params: dict[str, Any] = {"from": start, "to": end, "limit": limit, "offset": offset}
        if contract:
            params["contract"] = contract
        return await self._request("GET", "/futures/usdt/my_trades_timerange", params=params, retry=True,
                                   extra_headers={"X-Gate-Size-Decimal": "1"} if decimal_sizes else None)

    async def get_history_trades(self, start: int, end: int, *, limit: int, offset: int) -> Any:
        return await self.get_personal_trades(start, end, limit=limit, offset=offset, decimal_sizes=True)

    async def get_account_book(self, start: int, end: int, *, limit: int = 1000,
                               offset: int = 0) -> Any:
        return await self._request("GET", "/futures/usdt/account_book",
                                   params={"from": start, "to": end, "limit": limit, "offset": offset}, retry=True)

    async def get_price_orders(self, status: str = "open", contract: str | None = None, limit: int = 100) -> Any:
        params: dict[str, Any] = {"status": status, "limit": limit}
        if contract:
            params["contract"] = contract
        return await self._request("GET", "/futures/usdt/price_orders", params=params, retry=True)

    # ------------------------------------------------------------- write
    async def _order_position_mode(self, pos_margin_mode: str | None) -> str:
        if pos_margin_mode not in {None, "cross", "isolated"}:
            raise TradingError("保证金模式必须为 cross 或 isolated")
        mode = self._account_position_mode(await self.get_account())
        if mode is None:
            raise TradingError("无法确认 Gate 账户持仓模式，未提交委托")
        if pos_margin_mode is not None and mode != "dual_plus":
            raise TradingError("请将 Gate USDT 永续合约账户持仓模式设置为分仓后再提交委托")
        return mode

    async def place_order(
        self,
        contract: str,
        size: float,
        price: float | str = "0",
        tif: str = "ioc",
        reduce_only: bool = False,
        close: bool = False,
        text: str = "t-ict",
        auto_size: str | None = None,
        *,
        pos_margin_mode: str | None = None,
    ) -> Any:
        if isinstance(size, bool) or not math.isfinite(float(size)) or float(size) != int(size):
            raise TradingError("Only whole-contract sizes are supported")
        if tif not in {"ioc", "gtc", "poc", "fok"} or (close and size != 0):
            raise TradingError("Invalid order time-in-force or close size")
        if auto_size is not None:
            if auto_size not in {"close_long", "close_short"} or size != 0 or not reduce_only:
                raise TradingError("Dual-mode close requires size=0, reduce_only=true, and a valid auto_size")
        mode = await self._order_position_mode(pos_margin_mode)
        if auto_size is not None and mode == "single":
            raise TradingError("auto_size is only valid in Gate dual position mode")
        body: dict[str, Any] = {
            "contract": contract,
            "size": int(size),
            "price": str(price),
            "tif": tif,
            "text": text,
        }
        if reduce_only:
            body["reduce_only"] = True
        if close:
            body["close"] = True
        if auto_size is not None:
            body["auto_size"] = auto_size
        if mode == "dual_plus":
            body["pos_margin_mode"] = pos_margin_mode or "cross"
        return await self._request("POST", "/futures/usdt/orders", json_body=body)

    async def cancel_order(self, order_id: str) -> Any:
        return await self._request("DELETE", f"/futures/usdt/orders/{order_id}")

    async def amend_order(self, order_id: str, size: float | None = None, price: float | None = None) -> Any:
        body: dict[str, Any] = {}
        if size is not None:
            body["size"] = size
        if price is not None:
            body["price"] = str(price)
        return await self._request("PUT", f"/futures/usdt/orders/{order_id}", json_body=body)

    async def set_leverage(self, contract: str, leverage: int) -> Any:
        """Configure cross margin and confirm it before allowing an entry."""
        if type(leverage) is not int or not 1 <= leverage <= 100:
            raise TradingError("全仓杠杆必须为 1 至 100 的整数")

        # Gate's leverage range is contract- and risk-tier-specific.  Check
        # it before changing the position so an invalid request cannot reach
        # the exchange, and use the position limit when it is lower than the
        # static contract limit.
        account = await self.get_account()
        split_mode = self._account_uses_split_mode(account)
        dual_mode = self._account_uses_dual_mode(account)
        contract_info = await self.get_contract(contract)
        current_position = await self.get_position(contract)
        current_positions = current_position if isinstance(current_position, list) else [current_position]
        if split_mode:
            current_positions = [row for row in current_positions if row.get("pos_margin_mode") == "cross"]
        had_positions = bool(current_positions)
        limits: list[tuple[str, int]] = []
        for row in [contract_info, *current_positions]:
            if not isinstance(row, dict):
                continue
            for field in ("leverage_min", "leverage_max"):
                raw = row.get(field)
                try:
                    parsed = Decimal(str(raw))
                except (InvalidOperation, TypeError, ValueError):
                    continue
                if parsed.is_finite() and parsed == parsed.to_integral_value() and parsed > 0:
                    limits.append((field, int(parsed)))
        minimums = [value for field, value in limits if field == "leverage_min"]
        maximums = [value for field, value in limits if field == "leverage_max"]
        minimum = max(minimums, default=1)
        maximum = min(maximums, default=100)
        if leverage < minimum or leverage > maximum:
            raise TradingError(
                f"{contract} 杠杆 {leverage}x 超出交易所范围 [{minimum}, {maximum}]",
                label="LEVERAGE_EXCEEDED",
            )
        if split_mode:
            result = await self._request(
                "POST", f"/futures/usdt/positions/{contract}/set_leverage",
                params={"margin_mode": "cross", "leverage": str(leverage)},
            )
            # Both sides share the cross leverage. Gate requires a side for this read.
            confirmed = await self._request(
                "GET", f"/futures/usdt/get_leverage/{contract}",
                params={"pos_margin_mode": "cross", "dual_side": "dual_long"}, retry=True,
            )
            try:
                actual = Decimal(str(confirmed.get("Lever", confirmed.get("lever"))))
            except (AttributeError, InvalidOperation):
                actual = None
            if actual is None or not actual.is_finite() or actual != leverage:
                raise TradingError("交易所未确认分仓的全仓杠杆，未提交开仓订单", label="MARGIN_MODE_UNCONFIRMED")
            return result
        leverage_path = (f"/futures/usdt/dual_comp/positions/{contract}/leverage" if dual_mode
                         else f"/futures/usdt/positions/{contract}/leverage")
        await self._request(
            "POST", leverage_path,
            params={"leverage": "0", "cross_leverage_limit": str(leverage)},
        )
        position = await self.get_position(contract)
        positions = position if isinstance(position, list) else [position]
        if dual_mode and not had_positions and not positions:
            # No existing leg exists to echo the new leverage yet. The dual
            # leverage endpoint accepted the cross setting; the opening order
            # will create the first position and be reconciled afterward.
            return position
        if not positions or any(not isinstance(row, dict) for row in positions):
            raise TradingError("无法确认全仓保证金模式，未提交开仓订单", label="MARGIN_MODE_UNCONFIRMED")
        confirmations = []
        for row in positions:
            raw_mode = row.get("pos_margin_mode", row.get("margin_mode"))
            if raw_mode is not None:
                normalized_mode = str(raw_mode).strip().lower()
                cross = normalized_mode == "cross"
                isolated = normalized_mode in {"isolated", "isolated_margin"}
            else:
                raw_leverage = row.get("leverage")
                try:
                    leverage_value = Decimal(str(raw_leverage))
                    cross = type(raw_leverage) in (str, int, float) and leverage_value == 0
                    isolated = type(raw_leverage) in (str, int, float) and leverage_value > 0
                except InvalidOperation:
                    cross = False
                    isolated = False
            try:
                limit = float(row.get("cross_leverage_limit"))
            except (TypeError, ValueError, OverflowError):
                limit = None
            if dual_mode:
                side_mode = str(row.get("mode") or "").lower()
                if side_mode not in {"dual_long", "dual_short"}:
                    continue
                if isolated:
                    # The split mode can keep an isolated position on the
                    # opposite side. Cross leverage changes must not require
                    # or overwrite that independent leg's leverage.
                    continue
            confirmations.append(cross and limit == leverage)
        if not confirmations or not all(confirmations):
            raise TradingError("交易所未确认全仓模式或指定杠杆，未提交开仓订单", label="MARGIN_MODE_UNCONFIRMED")
        return position

    async def close_position(self, contract: str, size: float | None = None, price: float | None = None,
                             *, auto_size: str | None = None, pos_margin_mode: str | None = None) -> Any:
        if auto_size is not None:
            if size is not None or auto_size not in {"close_long", "close_short"}:
                raise TradingError("Dual-mode full close requires a valid auto_size and no explicit size")
            return await self.place_order(
                contract, 0, price=price or "0", tif="gtc" if price else "ioc",
                reduce_only=True, auto_size=auto_size, pos_margin_mode=pos_margin_mode,
            )
        return await self.place_order(
            contract, size if size is not None else 0, price=price or "0",
            tif="gtc" if price else "ioc", reduce_only=True, close=size is None, pos_margin_mode=pos_margin_mode,
        )

    async def place_price_order(
        self,
        contract: str,
        size: float,
        trigger_price: float,
        rule: int,
        close: bool = True,
        order_price: float | str = "0",
        reduce_only: bool = True,
        auto_size: str | None = None,
        *,
        pos_margin_mode: str | None = None,
    ) -> Any:
        if isinstance(size, bool) or not math.isfinite(float(size)) or float(size) != int(size):
            raise TradingError("Only whole-contract trigger sizes are supported")
        if not math.isfinite(float(trigger_price)) or float(trigger_price) <= 0 or rule not in {1, 2}:
            raise TradingError("Invalid trigger price or rule")
        mode = await self._order_position_mode(pos_margin_mode)
        dual_mode = mode in {"dual", "dual_plus"}
        if auto_size is not None:
            if auto_size not in {"close_long", "close_short"} or not close or size != 0 or not reduce_only:
                raise TradingError("Dual-mode stop close requires size=0, reduce_only=true, and a valid auto_size")
            if not dual_mode:
                raise TradingError("auto_size is only valid in Gate dual position mode")
        dual_partial_close = close and size != 0 and dual_mode
        if dual_partial_close and not reduce_only:
            raise TradingError("Dual-mode partial stop orders must be reduce-only")
        body: dict[str, Any] = {
            "initial": {
                "contract": contract,
                "size": int(size) if dual_partial_close else 0 if close else int(size),
                "price": str(order_price),
                "reduce_only": reduce_only,
                "tif": "ioc" if str(order_price) == "0" else "gtc",
            },
            "trigger": {
                "strategy_type": 0,
                "price_type": 0,
                "price": str(trigger_price),
                "rule": rule,
                "expiration": PRICE_ORDER_EXPIRATION_SECONDS,
            },
        }
        if close and auto_size is None and not dual_partial_close:
            body["initial"]["close"] = True
        if auto_size is not None:
            body["initial"]["auto_size"] = auto_size
        if mode == "dual_plus":
            body["pos_margin_mode"] = pos_margin_mode or "cross"
        return await self._request("POST", "/futures/usdt/price_orders", json_body=body)

    async def amend_price_order(self, order_id: str, trigger_price: float) -> Any:
        return await self._request(
            "PUT", f"/futures/usdt/price_orders/amend/{order_id}",
            json_body={"order_id": int(order_id), "settle": "usdt", "trigger_price": str(trigger_price)},
        )

    async def cancel_price_order(self, order_id: str) -> Any:
        return await self._request("DELETE", f"/futures/usdt/price_orders/{order_id}")


def _signed_size(direction: str, size: float) -> float:
    return abs(size) if direction == "long" else -abs(size)


class TradeExecutor:
    """Execute a TradeIntent against Gate and record it in SQLite."""

    def __init__(self, settings: Settings, store: SignalStore, client: GateFuturesClient) -> None:
        self.settings = settings
        self.store = store
        self.client = client
        self.env = getattr(settings, "trading_scope", settings.trading_env)

    def _log(self, action: str, contract: str, payload: dict, order_id=None, status="success", message=None) -> None:
        try:
            self.store.record_trade_log(
                self.env, action, contract, payload, order_id=order_id, status=status, message=message
            )
        except Exception:  # noqa: BLE001 - audit must never crash trading
            pass

    async def _position_entry_price(self, contract: str) -> float | None:
        try:
            position = await self.client.get_positions(contract)
        except TradingError:
            return None
        price = position.get("entry_price") if isinstance(position, dict) else None
        try:
            return float(price) if price else None
        except (TypeError, ValueError):
            return None

    async def execute(self, fingerprint: str, intent: TradeIntent) -> dict[str, Any]:
        if not intent.is_trading or intent.action not in {"open", "add", "close"}:
            return {"action": intent.action, "status": "ignored"}
        contract = contract_name(intent.contract or "")
        if not contract.endswith("_USDT"):
            return {"action": intent.action, "status": "error", "error": f"不支持的合约 {intent.contract}"}
        try:
            if intent.action == "open":
                return await self._open(fingerprint, contract, intent)
            if intent.action == "add":
                return await self._add(fingerprint, contract, intent)
            return await self._close(fingerprint, contract, intent)
        except TradingError as exc:
            self._log(intent.action, contract, {"direction": intent.direction, "size": intent.size}, status="error", message=str(exc))
            return {"action": intent.action, "status": "error", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
            self._log(intent.action, contract, {}, status="error", message=message)
            return {"action": intent.action, "status": "error", "error": message}

    async def _open(self, fingerprint: str, contract: str, intent: TradeIntent) -> dict[str, Any]:
        open_trades = self.store.open_auto_trades()
        if any(row["contract"] == contract for row in open_trades):
            return {"action": "open", "status": "duplicate", "error": f"{contract} 已有自动持仓"}
        if len(open_trades) >= self.settings.auto_trade_max_positions:
            return {
                "action": "open",
                "status": "error",
                "error": f"自动持仓已达上限 {self.settings.auto_trade_max_positions}",
            }
        direction = intent.direction or "long"
        size = abs(intent.size or self.settings.auto_trade_size)
        signed = _signed_size(direction, size)
        try:
            await self.client.set_leverage(contract, self.settings.auto_trade_leverage)
        except TradingError as exc:
            self._log("set_leverage", contract, {"leverage": self.settings.auto_trade_leverage}, status="error", message=str(exc))
            raise
        order = await self.client.place_order(
            contract, signed, price=intent.price if intent.price is not None else "0", tif="ioc", text="t-ict-auto"
        )
        entry_order_id = str(order.get("id")) if isinstance(order, dict) and order.get("id") else None
        entry_price = float(order.get("fill_price") or 0) if isinstance(order, dict) else 0.0
        if not entry_price:
            entry_price = await self._position_entry_price(contract) or (intent.price or 0.0)
        tp_order_id = sl_order_id = None
        errors: list[str] = []
        if entry_price and (self.settings.auto_trade_tp_pct or intent.tp):
            tp_order_id, error = await self._place_tp(contract, direction, size, entry_price, intent.tp)
            if error:
                errors.append(error)
        if entry_price and (self.settings.auto_trade_sl_pct or intent.sl):
            sl_order_id, error = await self._place_sl(contract, direction, size, entry_price, intent.sl)
            if error:
                errors.append(error)
        symbol = symbol_name(contract)
        self.store.record_auto_trade(
            fingerprint,
            symbol,
            direction,
            contract,
            size,
            entry_order_id=entry_order_id,
            tp_order_id=tp_order_id,
            sl_order_id=sl_order_id,
            status="open",
            error="; ".join(errors) or None,
        )
        self._log("auto_open", contract, {"direction": direction, "size": size}, order_id=entry_order_id)
        return {"action": "open", "status": "success", "order_id": entry_order_id, "error": "; ".join(errors) or None}

    async def _add(self, fingerprint: str, contract: str, intent: TradeIntent) -> dict[str, Any]:
        open_trades = self.store.open_auto_trades()
        existing = next((row for row in open_trades if row["contract"] == contract), None)
        if existing is None:
            return {"action": "add", "status": "error", "error": f"{contract} 没有可加仓的自动持仓"}
        direction = str(existing["direction"])
        size = abs(intent.size or self.settings.auto_trade_size)
        signed = _signed_size(direction, size)
        order = await self.client.place_order(contract, signed, price="0", tif="ioc", text="t-ict-add")
        order_id = str(order.get("id")) if isinstance(order, dict) and order.get("id") else None
        self._log("auto_add", contract, {"direction": direction, "size": size}, order_id=order_id)
        self.store.update_auto_trade(str(existing["fingerprint"]), size=float(existing["size"]) + size)
        return {"action": "add", "status": "success", "order_id": order_id}

    async def _close(self, fingerprint: str, contract: str, intent: TradeIntent) -> dict[str, Any]:
        open_trades = self.store.open_auto_trades()
        existing = next((row for row in open_trades if row["contract"] == contract), None)
        size = None
        if intent.size is not None:
            direction = str(existing["direction"]) if existing is not None else "long"
            size = -_signed_size(direction, abs(intent.size))
        result = await self.client.close_position(contract, size=size)
        self._log("auto_close", contract, {"size": intent.size}, order_id=str(result.get("id")) if isinstance(result, dict) else None)
        if existing is not None:
            self.store.update_auto_trade(str(existing["fingerprint"]), status="closed")
        return {"action": "close", "status": "success"}

    async def _place_tp(self, contract: str, direction: str, size: float, entry: float, tp: float | None) -> tuple[str | None, str | None]:
        price = tp if tp else entry * (1 + self.settings.auto_trade_tp_pct / 100) if direction == "long" else entry * (1 - self.settings.auto_trade_tp_pct / 100)
        rule = 1 if direction == "long" else 2
        return await self._place_trigger(contract, direction, size, price, rule)

    async def _place_sl(self, contract: str, direction: str, size: float, entry: float, sl: float | None) -> tuple[str | None, str | None]:
        price = sl if sl else entry * (1 - self.settings.auto_trade_sl_pct / 100) if direction == "long" else entry * (1 + self.settings.auto_trade_sl_pct / 100)
        rule = 2 if direction == "long" else 1
        return await self._place_trigger(contract, direction, size, price, rule)

    async def _place_trigger(self, contract: str, direction: str, size: float, price: float, rule: int) -> tuple[str | None, str | None]:
        try:
            order = await self.client.place_price_order(contract, -_signed_size(direction, size), price, rule, close=True)
            return (str(order.get("id")) if isinstance(order, dict) else None), None
        except TradingError as exc:
            return None, str(exc)
