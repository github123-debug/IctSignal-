from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import time
import uuid
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any
from urllib.parse import urlencode

import httpx

from .trading import TradingError, contract_name, symbol_name


def _decimal(value: Any, default: str = "0") -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception:
        return Decimal(default)
    return result if result.is_finite() else Decimal(default)


class BinanceUsdmFuturesClient:
    """USD-M futures REST adapter with Gate-compatible integer lot sizes."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        api_secret: str,
        timeout: float = 15.0,
        *,
        read_only: bool = False,
        transport: Any = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.read_only = read_only
        self.client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            headers={"X-MBX-APIKEY": api_key, "Accept": "application/json"},
        )
        self._contracts: dict[str, dict[str, Any]] = {}
        self._order_symbols: dict[str, str] = {}
        self._algo_symbols: dict[str, str] = {}

    async def close(self) -> None:
        await self.client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        signed: bool = True,
    ) -> Any:
        method = method.upper()
        values = {key: value for key, value in (params or {}).items() if value is not None}
        if self.read_only and method != "GET":
            raise TradingError("账户只读模式：禁止下单、撤单或修改仓位")
        attempts = 4 if method == "GET" else 1
        for attempt in range(attempts):
            query = dict(values)
            if signed:
                query.setdefault("timestamp", int(time.time() * 1000))
                query.setdefault("recvWindow", 5000)
                encoded = urlencode(query)
                query["signature"] = hmac.new(
                    self.api_secret.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256
                ).hexdigest()
            try:
                response = await self.client.request(
                    method,
                    f"{self.base_url}{path}",
                    params=query if method == "GET" else None,
                    content=urlencode(query) if method != "GET" else None,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            except httpx.HTTPError as exc:
                if method == "GET" and attempt < attempts - 1:
                    await asyncio.sleep(min(2**attempt, 8))
                    continue
                raise TradingError(
                    f"Binance request failed: {type(exc).__name__}", unknown=method != "GET"
                ) from None
            if response.status_code in {429, 500, 502, 503, 504} and method == "GET" and attempt < attempts - 1:
                await asyncio.sleep(min(2**attempt, 8))
                continue
            try:
                payload = response.json() if response.content else {}
            except ValueError:
                payload = {}
            if response.status_code >= 400:
                message = str(payload.get("msg") or response.reason_phrase) if isinstance(payload, dict) else response.reason_phrase
                if self.api_key:
                    message = message.replace(self.api_key, "[hidden]")
                code = payload.get("code") if isinstance(payload, dict) else None
                raise TradingError(
                    f"Binance rejected {method} {path} (HTTP {response.status_code}, code {code}): {message}",
                    unknown=method != "GET" and response.status_code >= 500,
                    label=str(code or ""),
                )
            return payload
        raise TradingError("Binance request failed after retry limit")

    async def _exchange_info(self) -> dict[str, Any]:
        rows = await self._request("GET", "/fapi/v1/exchangeInfo", signed=False)
        for row in rows.get("symbols", []) if isinstance(rows, dict) else []:
            if row.get("quoteAsset") != "USDT" or row.get("contractType") not in {"PERPETUAL", "CURRENT_QUARTER", "NEXT_QUARTER"}:
                continue
            filters = {item.get("filterType"): item for item in row.get("filters", [])}
            lot = filters.get("LOT_SIZE", {})
            market_lot = filters.get("MARKET_LOT_SIZE", {})
            steps = [
                _decimal(lot.get("stepSize")),
                _decimal(market_lot.get("stepSize")),
            ]
            step = max((value for value in steps if value > 0), default=Decimal(1))
            min_qty = max(
                _decimal(lot.get("minQty")), _decimal(market_lot.get("minQty"))
            )
            max_qty = min(
                (value for value in (
                    _decimal(lot.get("maxQty"), "1E30"),
                    _decimal(market_lot.get("maxQty"), "1E30"),
                ) if value > 0),
                default=Decimal("1E30"),
            )
            min_notional = max(
                (_decimal(item.get("notional"), "0") for item in row.get("filters", [])
                 if item.get("filterType") in {"MIN_NOTIONAL", "NOTIONAL"}),
                default=Decimal(0),
            )
            internal_contract = contract_name(row["symbol"])
            self._contracts[internal_contract] = {
                "contract": internal_contract,
                "quanto_multiplier": str(step),
                "order_size_min": int((min_qty / step).to_integral_value(rounding=ROUND_UP)),
                "order_size_max": int((max_qty / step).to_integral_value(rounding=ROUND_DOWN)),
                "order_size_step": 1,
                "order_size_min_quote": float(min_notional),
                "price_tick_size": str(_decimal(filters.get("PRICE_FILTER", {}).get("tickSize"), "0.00000001")),
                "quantity_step_size": str(step),
                "status": row.get("status"),
            }
        return self._contracts

    async def get_contract(self, contract: str) -> dict[str, Any]:
        name = contract_name(contract)
        if not self._contracts:
            await self._exchange_info()
        info = self._contracts.get(name)
        if info is None or info["status"] != "TRADING":
            raise TradingError(f"Binance 当前环境不支持可交易合约 {name}", label="CONTRACT_NOT_FOUND")
        return dict(info)

    async def get_account(self) -> dict[str, Any]:
        account, mode = await asyncio.gather(
            self._request("GET", "/fapi/v2/account"),
            self._request("GET", "/fapi/v1/positionSide/dual"),
        )
        return {
            "total": account.get("totalWalletBalance", "0"),
            "available": account.get("availableBalance", "0"),
            "unrealised_pnl": account.get("totalUnrealizedProfit", "0"),
            "position_margin": account.get("totalPositionInitialMargin", "0"),
            "order_margin": account.get("totalOpenOrderInitialMargin", "0"),
            "mode": "dual" if mode.get("dualSidePosition") else "single",
        }

    async def get_positions(self, contract: str | None = None) -> list[dict[str, Any]]:
        rows = await self._request(
            "GET", "/fapi/v2/positionRisk",
            {"symbol": symbol_name(contract)} if contract else None,
        )
        results = []
        for row in rows if isinstance(rows, list) else []:
            if contract and row.get("symbol") != symbol_name(contract):
                continue
            name = contract_name(row.get("symbol", ""))
            info = await self.get_contract(name)
            step = _decimal(info["quanto_multiplier"], "1")
            quantity = _decimal(row.get("positionAmt"))
            lots = int((quantity / step).to_integral_value(rounding=ROUND_DOWN))
            results.append({
                "contract": name,
                "size": lots,
                "quantity": str(quantity),
                "display_size": str(quantity),
                "entry_price": row.get("entryPrice", "0"),
                "mark_price": row.get("markPrice", "0"),
                "liq_price": row.get("liquidationPrice", "0"),
                "unrealised_pnl": row.get("unRealizedProfit", "0"),
                "leverage": row.get("leverage", ""),
                "mode": row.get("marginType", ""),
            })
        return results

    async def get_position(self, contract: str) -> dict[str, Any]:
        name = contract_name(contract)
        rows = await self.get_positions(name)
        return next((row for row in rows if row["contract"] == name), {
            "contract": name, "size": 0, "quantity": "0", "entry_price": "0",
        })

    async def get_ticker(self, contract: str) -> dict[str, Any]:
        row = await self._request(
            "GET", "/fapi/v1/premiumIndex", {"symbol": symbol_name(contract)}, signed=False
        )
        return {"mark_price": row.get("markPrice"), "last": row.get("indexPrice")}

    async def _internal_quantity(self, contract: str, quantity: Any) -> int:
        step = _decimal((await self.get_contract(contract))["quanto_multiplier"], "1")
        return int((_decimal(quantity) / step).to_integral_value(rounding=ROUND_DOWN))

    def _remember_order(self, row: dict[str, Any], contract: str) -> dict[str, Any]:
        order_id = str(row.get("orderId") or row.get("id") or "")
        if order_id:
            self._order_symbols[order_id] = contract
        return row

    async def get_order(self, order_id: str, contract: str | None = None) -> dict[str, Any]:
        name = contract_name(contract or self._order_symbols.get(str(order_id), ""))
        if not contract and name == "":
            raise TradingError("Binance 查询订单需要合约")
        row = await self._request("GET", "/fapi/v1/order", {"symbol": symbol_name(name), "orderId": order_id})
        self._remember_order(row, name)
        step = _decimal((await self.get_contract(name))["quanto_multiplier"], "1")
        size = int((_decimal(row.get("origQty")) / step).to_integral_value(rounding=ROUND_DOWN))
        filled = int((_decimal(row.get("executedQty")) / step).to_integral_value(rounding=ROUND_DOWN))
        return {
            "id": str(row.get("orderId", order_id)),
            "client_order_id": row.get("clientOrderId"),
            "contract": name,
            "size": size if row.get("side") == "BUY" else -size,
            "left": max(0, size - filled),
            "filled": filled,
            "status": str(row.get("status", "")).lower(),
            "finish_as": str(row.get("status", "")).lower(),
            "price": row.get("price"),
            "average": row.get("avgPrice"),
        }

    async def get_price_order(self, order_id: str, contract: str | None = None) -> dict[str, Any]:
        name = contract_name(contract or self._algo_symbols.get(str(order_id), ""))
        if not contract and name == "":
            raise TradingError("Binance 查询条件单需要合约")
        row = await self._request("GET", "/fapi/v1/algoOrder", {
            "symbol": symbol_name(name), "algoId": order_id,
        })
        self._algo_symbols[str(row.get("algoId", order_id))] = name
        status = str(row.get("algoStatus", "")).upper()
        trigger = _decimal(row.get("triggerPrice"))
        side = str(row.get("side", "")).upper()
        order_type = str(row.get("orderType", "")).upper()
        rule = 1 if (side == "SELL" and order_type.startswith("TAKE_PROFIT")) or (side == "BUY" and order_type.startswith("STOP")) else 2
        return {
            "id": str(row.get("algoId", order_id)),
            "contract": name,
            "size": int((_decimal(row.get("quantity")) / _decimal((await self.get_contract(name))["quanto_multiplier"], "1")).to_integral_value(rounding=ROUND_DOWN)),
            "status": status.lower(),
            "finish_as": "succeeded" if status in {"TRIGGERED", "FINISHED"} else "cancelled" if status == "CANCELED" else "failed" if status in {"REJECTED", "EXPIRED"} else "open",
            "trade_id": str(row.get("actualOrderId") or "") or None,
            "trigger": {"price": trigger, "rule": rule},
            "order_type": order_type,
        }

    async def get_orders(self, status: str = "open", contract: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._request("GET", "/fapi/v1/openOrders", {
            "symbol": symbol_name(contract) if contract else None,
        })
        result = []
        for row in rows[:limit] if isinstance(rows, list) else []:
            self._remember_order(row, contract_name(row.get("symbol", "")))
            result.append(await self.get_order(str(row["orderId"]), contract_name(row["symbol"])))
        return result

    async def get_price_orders(self, status: str = "open", contract: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._request("GET", "/fapi/v1/openAlgoOrders", {
            "algoType": "CONDITIONAL", "symbol": symbol_name(contract) if contract else None,
        })
        orders = rows.get("orders", []) if isinstance(rows, dict) else rows
        result = []
        for row in orders[:limit] if isinstance(orders, list) else []:
            name = contract_name(row.get("symbol", ""))
            self._algo_symbols[str(row.get("algoId"))] = name
            trigger = _decimal(row.get("triggerPrice"))
            side = str(row.get("side", "")).upper()
            order_type = str(row.get("orderType", "")).upper()
            rule = 1 if (side == "SELL" and order_type.startswith("TAKE_PROFIT")) or (side == "BUY" and order_type.startswith("STOP")) else 2
            info = await self.get_contract(name)
            quantity = int((_decimal(row.get("quantity")) / _decimal(info["quanto_multiplier"], "1")).to_integral_value(rounding=ROUND_DOWN))
            result.append({"id": str(row.get("algoId")), "contract": name, "size": quantity, "display_size": row.get("quantity"), "status": str(row.get("algoStatus", "")).lower(), "trigger": {"price": trigger, "rule": rule}})
        return result

    async def place_order(
        self,
        contract: str,
        size: float,
        price: float | str = "0",
        tif: str = "ioc",
        reduce_only: bool = False,
        close: bool = False,
        text: str = "t-ict",
    ) -> dict[str, Any]:
        if isinstance(size, bool) or not math.isfinite(float(size)) or float(size) != int(size):
            raise TradingError("Binance order size must be an integer internal lot count")
        name = contract_name(contract)
        info = await self.get_contract(name)
        quantity = _decimal(info["quanto_multiplier"]) * abs(int(size))
        if close and quantity == 0:
            position = await self.get_position(name)
            quantity = abs(_decimal(position.get("quantity")))
        if quantity <= 0:
            raise TradingError("Binance order quantity must be positive")
        params: dict[str, Any] = {
            "symbol": symbol_name(name),
            "side": "BUY" if size > 0 else "SELL",
            "type": "MARKET" if str(price) == "0" else "LIMIT",
            "quantity": format(quantity, "f"),
            "newClientOrderId": f"ict-{uuid.uuid4().hex[:26]}",
            "newOrderRespType": "RESULT",
        }
        if params["type"] == "LIMIT":
            if tif.lower() not in {"gtc", "ioc", "fok", "gtx"}:
                raise TradingError("Unsupported Binance order time-in-force")
            params["timeInForce"] = {"gtc": "GTC", "ioc": "IOC", "fok": "FOK", "gtx": "GTX"}[tif.lower()]
            params["price"] = format(_decimal(price), "f")
        if reduce_only:
            params["reduceOnly"] = "true"
        row = await self._request("POST", "/fapi/v1/order", params)
        self._remember_order(row, name)
        return {
            "id": str(row.get("orderId", "")),
            "client_order_id": row.get("clientOrderId", params["newClientOrderId"]),
            "contract": name,
            "size": int(size),
            "status": str(row.get("status", "NEW")).lower(),
            "fill_price": row.get("avgPrice"),
            "price": row.get("price"),
            "origQty": row.get("origQty", format(quantity, "f")),
            "executedQty": row.get("executedQty", "0"),
        }

    async def cancel_order(self, order_id: str, contract: str | None = None) -> Any:
        name = contract_name(contract or self._order_symbols.get(str(order_id), ""))
        if not name:
            raise TradingError("Binance 撤销订单需要合约")
        row = await self._request("DELETE", "/fapi/v1/order", {"symbol": symbol_name(name), "orderId": order_id})
        self._remember_order(row, name)
        return row

    async def amend_order(self, order_id: str, size: float | None = None, price: float | None = None, contract: str | None = None) -> Any:
        name = contract_name(contract or self._order_symbols.get(str(order_id), ""))
        if not name:
            raise TradingError("Binance 修改订单需要合约")
        params: dict[str, Any] = {"symbol": symbol_name(name), "orderId": order_id}
        if size is not None:
            info = await self.get_contract(name)
            params["quantity"] = format(_decimal(info["quanto_multiplier"]) * abs(_decimal(size)), "f")
        if price is not None:
            params["price"] = format(_decimal(price), "f")
        row = await self._request("PUT", "/fapi/v1/order", params)
        self._remember_order(row, name)
        return row

    async def set_leverage(self, contract: str, leverage: int) -> Any:
        return await self._request("POST", "/fapi/v1/leverage", {
            "symbol": symbol_name(contract), "leverage": int(leverage),
        })

    async def close_position(self, contract: str, size: float | None = None, price: float | None = None) -> Any:
        position = await self.get_position(contract)
        live = int(position.get("size") or 0)
        if not live:
            raise TradingError(f"{contract} has no open position")
        close_size = abs(int(size)) if size is not None else abs(live)
        signed = -close_size if live > 0 else close_size
        return await self.place_order(contract, signed, price=price or "0", tif="ioc", reduce_only=True)

    async def place_price_order(
        self,
        contract: str,
        size: float,
        trigger_price: float,
        rule: int,
        close: bool = True,
        order_price: float | str = "0",
        reduce_only: bool = True,
    ) -> dict[str, Any]:
        if isinstance(size, bool) or not math.isfinite(float(size)) or float(size) != int(size):
            raise TradingError("Binance trigger size must be an integer internal lot count")
        if not math.isfinite(float(trigger_price)) or trigger_price <= 0 or rule not in {1, 2}:
            raise TradingError("Invalid trigger price or rule")
        name = contract_name(contract)
        info = await self.get_contract(name)
        side = "BUY" if size > 0 else "SELL"
        is_stop = (side == "SELL" and rule == 2) or (side == "BUY" and rule == 1)
        params: dict[str, Any] = {
            "algoType": "CONDITIONAL",
            "symbol": symbol_name(name),
            "side": side,
            "type": "STOP_MARKET" if is_stop else "TAKE_PROFIT_MARKET",
            "triggerPrice": format(_decimal(trigger_price), "f"),
            "workingType": "MARK_PRICE",
            "clientAlgoId": f"ict-{uuid.uuid4().hex[:26]}",
        }
        if close:
            params["closePosition"] = "true"
        else:
            params["quantity"] = format(_decimal(info["quanto_multiplier"]) * abs(int(size)), "f")
            if reduce_only:
                params["reduceOnly"] = "true"
        row = await self._request("POST", "/fapi/v1/algoOrder", params)
        order_id = str(row.get("algoId", ""))
        self._algo_symbols[order_id] = name
        return {
            **row,
            "id": order_id,
            "contract": name,
            "size": int(size),
            "status": str(row.get("algoStatus", "NEW")).lower(),
            "trigger": {"price": trigger_price, "rule": rule},
        }

    async def cancel_price_order(self, order_id: str, contract: str | None = None) -> Any:
        name = contract_name(contract or self._algo_symbols.get(str(order_id), ""))
        if not name:
            raise TradingError("Binance 撤销条件单需要合约")
        row = await self._request("DELETE", "/fapi/v1/algoOrder", {
            "symbol": symbol_name(name), "algoId": order_id,
        })
        self._algo_symbols.pop(str(order_id), None)
        return row
