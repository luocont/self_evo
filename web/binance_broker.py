"""币安 USD-M 永续合约执行桥。

策略仍由项目内部引擎决策；本模块把本地状态变化同步到币安合约测试网或显式启用的实盘：
开仓、TP1 半仓减仓、最终平仓，并在交易所侧同步挂出止损/止盈保护单。
实盘必须同时显式配置 mode=live、实盘域名和 confirm_live=true，并使用独立状态文件，
避免测试网历史事件被重放到真实账户。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import queue
import tempfile
import threading
import time
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx

_LOG = logging.getLogger(__name__)
DEFAULT_BASE = "https://testnet.binancefuture.com"
LIVE_BASE = "https://fapi.binance.com"
DEMO_HOSTS = {"testnet.binancefuture.com", "demo.binance.com"}
LIVE_HOST = "fapi.binance.com"
MODE_ALIASES = {"prod": "live", "production": "live", "real": "live"}
VALID_MODES = {"live", "demo", "testnet"}
DEFAULT_CONFIG_FILE = Path(os.environ.get(
    "BINANCE_CONFIG_FILE",
    str(Path.home() / ".config" / "self-evolving-trader" / "binance.json"),
))
DEFAULT_STATE_FILE = Path(os.environ.get(
    "BINANCE_STATE_FILE",
    str(Path.home() / ".config" / "self-evolving-trader" / "binance_bridge_state.json"),
))
_TERMINAL = {"done", "failed", "skipped"}
_REPLAYABLE = {"queued", "submitting", "retry", "submitted", "pending_fill"}
_ORDER_TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
# 单笔交易最大保证金亏损比例；未显式配置 max_stop_pct 时，按杠杆反推价格止损上限。
MAX_MARGIN_RISK_PCT = 0.10
ROLLOVER_PROFIT_RATIO = Decimal("0.5")
_TRANSFER_TYPES = {
    "TRANSFER", "INTERNAL_TRANSFER", "CROSS_COLLATERAL_TRANSFER",
    "COIN_SWAP_DEPOSIT", "COIN_SWAP_WITHDRAW", "AUTO_EXCHANGE",
}


def _is_entry_clid(clid: object) -> bool:
    """识别开仓/加仓挂单的客户端 ID，兼容旧的 bnt+hash 格式。"""
    text = str(clid or "")
    if text.startswith("bntE"):
        return True
    if not text.startswith("bnt") or text.startswith(("bnts", "bnt1", "bnt2")):
        return False
    suffix = text[3:]
    return len(suffix) == 28 and all(ch in "0123456789abcdef" for ch in suffix)


class BinanceApiError(RuntimeError):
    def __init__(self, code: object, message: str, *, http_status: int = 0):
        super().__init__(f"Binance {code}: {message}")
        self.code = str(code)
        self.message = message or "接口拒绝请求"
        self.http_status = int(http_status or 0)

    @property
    def transient(self) -> bool:
        return (
            self.http_status in (429, 500, 502, 503, 504)
            or self.code in {"-1000", "-1001", "-1003", "-1006", "-1007", "-1021"}
        )


class BinanceBridgeError(RuntimeError):
    pass


def _safe_error(exc: BaseException) -> str:
    if isinstance(exc, BinanceApiError):
        text = f"币安合约 {exc.code}: {exc.message}"
    elif isinstance(exc, httpx.TimeoutException):
        text = "币安合约请求超时"
    elif isinstance(exc, httpx.HTTPError):
        text = f"币安合约网络错误（{type(exc).__name__}）"
    else:
        text = str(exc) or type(exc).__name__
    return text.replace("\n", " ")[:400]


def _validate_base(base: str, requested_mode: str = "") -> tuple[
    str, str, bool, bool, bool, str
]:
    normalized = str(base or DEFAULT_BASE).strip().rstrip("/")
    parsed = urlparse(normalized)
    if parsed.scheme != "https":
        return normalized, "", True, True, False, "币安合约地址必须使用 HTTPS"
    host_mode = {
        LIVE_HOST: "live",
        "testnet.binancefuture.com": "testnet",
        "demo.binance.com": "demo",
    }.get(parsed.hostname or "")
    if not host_mode:
        return normalized, "", True, True, False, "仅允许币安 USDⓈ-M 测试网、Demo 或实盘域名"
    mode = str(requested_mode or "").strip().lower()
    mode = MODE_ALIASES.get(mode, mode)
    if mode and mode not in VALID_MODES:
        return normalized, host_mode, host_mode != "live", host_mode != "live", host_mode == "live", (
            f"未知币安运行模式 {mode!r}，仅支持 live、demo、testnet"
        )
    if not mode:
        if host_mode == "live":
            return (
                normalized, host_mode, False, False, True,
                "使用币安实盘域名必须显式设置 mode=live",
            )
        mode = "testnet" if host_mode in DEMO_HOSTS else host_mode
    if host_mode == "live" and mode != "live":
        return (
            normalized, host_mode, False, False, True,
            "实盘域名只能与 mode=live 配合使用",
        )
    if mode == "live" and host_mode != "live":
        return (
            normalized, host_mode, True, True, False,
            f"mode=live 必须使用 {LIVE_BASE}",
        )
    if mode == "demo" and host_mode != "demo":
        return (
            normalized, host_mode, True, True, False,
            "mode=demo 必须使用 https://demo.binance.com",
        )
    if mode == "testnet" and host_mode not in {"testnet", "demo"}:
        return (
            normalized, host_mode, True, True, False,
            "mode=testnet 只能使用币安测试网或 Demo 域名",
        )
    live = host_mode == "live"
    return normalized, host_mode, not live, not live, live, ""


def load_config(path: Path | None = None) -> dict:
    path = Path(path or DEFAULT_CONFIG_FILE)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    api_key = os.environ.get("BINANCE_API_KEY") or raw.get("api_key") or raw.get("apiKey") or ""
    secret_key = (
        os.environ.get("BINANCE_SECRET_KEY")
        or raw.get("secret_key")
        or raw.get("secretKey")
        or ""
    )
    try:
        margin = float(raw.get("margin_usdt", 10.0))
    except (TypeError, ValueError):
        margin = 10.0
    if not math.isfinite(margin) or margin <= 0:
        margin = 10.0
    margin = min(max(margin, 1.0), 10000.0)
    try:
        leverage = int(raw.get("leverage", 5))
    except (TypeError, ValueError):
        leverage = 5
    leverage = min(max(leverage, 1), 125)
    try:
        next_leverage = int(raw.get("next_leverage", leverage))
    except (TypeError, ValueError):
        next_leverage = leverage
    next_leverage = min(max(next_leverage, 1), 125)
    default_max_stop = min(MAX_MARGIN_RISK_PCT / leverage, 0.5)
    raw_max_stop = raw.get("max_stop_pct")
    if raw_max_stop in (None, ""):
        max_stop_pct = default_max_stop
    else:
        try:
            max_stop_pct = float(raw_max_stop)
        except (TypeError, ValueError):
            max_stop_pct = default_max_stop
        if not math.isfinite(max_stop_pct) or max_stop_pct <= 0:
            max_stop_pct = default_max_stop
        max_stop_pct = min(max(max_stop_pct, 0.0005), 0.5)
    requested_mode = str(raw.get("mode") or "").strip().lower()
    requested_mode = MODE_ALIASES.get(requested_mode, requested_mode)
    default_base = LIVE_BASE if requested_mode == "live" else DEFAULT_BASE
    base, mode, demo, testnet, live, base_error = _validate_base(
        raw.get("base") or default_base, requested_mode
    )
    symbol = str(raw.get("symbol") or "SOLUSDT").strip().upper()
    configured_enabled = raw.get("enabled", not live)
    raw_symbol_settings = raw.get("symbol_settings")
    symbol_settings = {}
    if isinstance(raw_symbol_settings, dict):
        for raw_symbol, values in raw_symbol_settings.items():
            key = str(raw_symbol or "").strip().upper()
            if key and isinstance(values, dict):
                symbol_settings[key] = dict(values)
    return {
        "api_key": str(api_key).strip(),
        "secret_key": str(secret_key).strip(),
        "enabled": configured_enabled is True,
        "confirm_live": raw.get("confirm_live", False) is True,
        "mode": mode or requested_mode or "testnet",
        "live": live,
        "demo": demo,
        "testnet": testnet,
        "margin_usdt": margin,
        "leverage": leverage,
        "next_leverage": next_leverage,
        "max_stop_pct": max_stop_pct,
        "symbol": symbol,
        "symbol_settings": symbol_settings,
        "base": base,
        "base_error": base_error,
        "config_path": str(path),
    }


def _decimal(value: object, default: str = "0") -> Decimal:
    try:
        number = Decimal(str(value if value not in (None, "") else default))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)
    return number if number.is_finite() else Decimal(default)


def _floor_step(amount: Decimal, step: Decimal) -> Decimal:
    if amount <= 0 or step <= 0:
        return Decimal("0")
    return (amount / step).to_integral_value(rounding=ROUND_FLOOR) * step


def _ceil_step(amount: Decimal, step: Decimal) -> Decimal:
    if amount <= 0 or step <= 0:
        return Decimal("0")
    return (amount / step).to_integral_value(rounding=ROUND_CEILING) * step


def _fmt_qty(size: Decimal, step: Decimal) -> str:
    if size <= 0:
        return "0"
    decimals = max(0, -step.as_tuple().exponent)
    text = format(size, f".{decimals}f").rstrip("0").rstrip(".")
    return text or "0"


def _fmt_price(value: object, tick: Decimal) -> str:
    price = _decimal(value, "0")
    if tick <= 0:
        return format(price, "f")
    aligned = (price / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
    decimals = max(0, -tick.as_tuple().exponent)
    return format(aligned, f".{decimals}f")


def _order_ref(row: dict | None) -> str:
    if not isinstance(row, dict):
        return ""
    return str(row.get("algoId") or row.get("orderId") or "")


class BinanceClient:
    def __init__(self, config: dict, *, transport: httpx.BaseTransport | None = None):
        self.config = config
        self.base = str(config.get("base") or DEFAULT_BASE).rstrip("/")
        self._http = httpx.Client(
            timeout=httpx.Timeout(12.0, connect=5.0, pool=5.0),
            trust_env=False,
            transport=transport,
        )
        self._time_offset_ms = 0
        self._exchange_symbols: dict[str, dict] | None = None
        self._dual_mode: tuple[float, bool] | None = None
        self._leverage_cache: dict[str, tuple[float, int]] = {}
        self.last_margin_type: str | None = None

    def _headers(self, *, private: bool) -> dict:
        headers = {"Accept": "application/json"}
        if private:
            headers["X-MBX-APIKEY"] = self.config["api_key"]
        return headers

    def _server_time_ms(self) -> int:
        payload = self._raw_request("GET", "/fapi/v1/time", {}, private=False, retry_time=False)
        server_time = int(payload.get("serverTime") or 0)
        if server_time <= 0:
            raise BinanceBridgeError("币安合约未返回服务器时间")
        self._time_offset_ms = server_time - int(time.time() * 1000)
        return server_time

    def _raw_request(self, method: str, path: str, params: dict, *, private: bool,
                     retry_time: bool = True, base: str | None = None) -> dict | list:
        method = method.upper()
        query_params = dict(params or {})
        if private:
            query_params.setdefault("recvWindow", 5000)
            query_params["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
            query = urlencode(query_params)
            signature = hmac.new(
                self.config["secret_key"].encode("utf-8"),
                query.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            request_path = f"{path}?{query}&signature={signature}"
        else:
            query = urlencode(query_params)
            request_path = f"{path}?{query}" if query else path
        try:
            response = self._http.request(
                method,
                (base or self.base) + request_path,
                headers=self._headers(private=private),
            )
        except httpx.HTTPError:
            raise
        try:
            payload = response.json()
        except ValueError:
            raise BinanceApiError(
                "invalid_json", "响应不是 JSON", http_status=response.status_code
            ) from None
        if response.status_code != 200:
            code = payload.get("code", response.status_code) if isinstance(payload, dict) else response.status_code
            message = payload.get("msg") if isinstance(payload, dict) else ""
            if str(code) == "-1021" and retry_time:
                self._server_time_ms()
                return self._raw_request(
                    method, path, params, private=private, retry_time=False, base=base
                )
            raise BinanceApiError(
                code,
                str(message or f"HTTP {response.status_code}"),
                http_status=response.status_code,
            )
        if isinstance(payload, dict):
            code = payload.get("code")
            if code not in (None, 0, "0", 200, "200", "000000") and "msg" in payload:
                raise BinanceApiError(
                    code, str(payload.get("msg") or "接口拒绝请求"),
                    http_status=response.status_code,
                )
        return payload

    def public_get(self, path: str, params: dict | None = None) -> dict | list:
        return self._raw_request("GET", path, params or {}, private=False)

    def private_get(self, path: str, params: dict | None = None) -> dict | list:
        return self._raw_request("GET", path, params or {}, private=True)

    def private_post(self, path: str, params: dict | None = None) -> dict | list:
        return self._raw_request("POST", path, params or {}, private=True)

    def private_delete(self, path: str, params: dict | None = None) -> dict | list:
        return self._raw_request("DELETE", path, params or {}, private=True)

    def instrument(self, symbol: str) -> dict:
        symbol = symbol.strip().upper()
        if self._exchange_symbols is None:
            payload = self.public_get("/fapi/v1/exchangeInfo")
            rows = payload.get("symbols") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise BinanceBridgeError("币安合约未返回合约列表")
            self._exchange_symbols = {
                str(row.get("symbol") or "").upper(): row
                for row in rows if isinstance(row, dict)
            }
        row = self._exchange_symbols.get(symbol)
        if row is None:
            raise BinanceBridgeError(f"币安合约未找到合约 {symbol}")
        if str(row.get("status") or "").upper() != "TRADING":
            raise BinanceBridgeError(f"币安合约 {symbol} 当前不可交易")
        filters = row.get("filters") or []
        by_type = {
            str(item.get("filterType") or ""): item
            for item in filters if isinstance(item, dict)
        }
        lot = by_type.get("LOT_SIZE") or {}
        market_lot = by_type.get("MARKET_LOT_SIZE") or {}
        min_notional = by_type.get("MIN_NOTIONAL") or {}
        price_filter = by_type.get("PRICE_FILTER") or {}
        step = _decimal(market_lot.get("stepSize") or lot.get("stepSize"), "0.01")
        min_qty = max(
            _decimal(lot.get("minQty"), "0.01"),
            _decimal(market_lot.get("minQty"), "0.01"),
        )
        max_qty = min(
            _decimal(lot.get("maxQty"), "1000000"),
            _decimal(market_lot.get("maxQty"), "1000000"),
        )
        return {
            "symbol": symbol,
            "step_size": step,
            "min_qty": min_qty,
            "max_qty": max_qty,
            "min_notional": _decimal(min_notional.get("notional"), "5"),
            "tick_size": _decimal(price_filter.get("tickSize"), "0.01"),
            "quantity_precision": int(row.get("quantityPrecision") or 0),
            "price_precision": int(row.get("pricePrecision") or 0),
        }

    def price(self, symbol: str) -> float:
        symbol = symbol.strip().upper()
        payload = self.public_get("/fapi/v1/ticker/price", {"symbol": symbol})
        if not isinstance(payload, dict):
            raise BinanceBridgeError("币安合约未返回行情")
        value = float(payload.get("price") or 0)
        if not math.isfinite(value) or value <= 0:
            raise BinanceBridgeError(f"币安合约 {symbol} 最新价无效")
        return value

    def account(self) -> dict:
        payload = self.private_get("/fapi/v2/account")
        if not isinstance(payload, dict):
            raise BinanceBridgeError("币安合约未返回账户信息")
        def number(value, default=0.0):
            try:
                parsed = float(value)
                return parsed if math.isfinite(parsed) else default
            except (TypeError, ValueError):
                return default
        assets = payload.get("assets") or []
        usdt = next(
            (row for row in assets if isinstance(row, dict)
             and str(row.get("asset") or "").upper() == "USDT"),
            {},
        )
        return {
            "total_eq": number(payload.get("totalMarginBalance") or payload.get("totalWalletBalance")),
            "usdt_eq": number(usdt.get("marginBalance") or payload.get("totalMarginBalance")),
            "usdt_avail": number(payload.get("availableBalance") or usdt.get("availableBalance")),
            "usdt_wallet": number(usdt.get("walletBalance") or payload.get("totalWalletBalance")),
            "upl": number(payload.get("totalUnrealizedProfit")),
        }

    def income_history(self, *, start_time_ms: int = 0,
                       limit: int = 1000) -> list[dict]:
        cursor = max(0, int(start_time_ms or 0))
        rows: list[dict] = []
        seen: set[tuple] = set()
        for _ in range(100):
            payload = self.private_get("/fapi/v1/income", {
                "startTime": cursor,
                "limit": max(1, min(int(limit), 1000)),
            })
            if not isinstance(payload, list) or not payload:
                break
            added = 0
            max_time = cursor
            for row in payload:
                if not isinstance(row, dict):
                    continue
                try:
                    timestamp = int(row.get("time") or 0)
                except (TypeError, ValueError):
                    timestamp = 0
                signature = (
                    timestamp,
                    str(row.get("incomeType") or ""),
                    str(row.get("tranId") or ""),
                    str(row.get("tradeId") or ""),
                    str(row.get("income") or ""),
                    str(row.get("asset") or ""),
                    str(row.get("symbol") or ""),
                )
                if signature in seen:
                    continue
                seen.add(signature)
                rows.append(row)
                added += 1
                max_time = max(max_time, timestamp)
            if len(payload) < limit or added == 0:
                break
            next_cursor = max_time + 1
            if next_cursor <= cursor:
                break
            cursor = next_cursor
        rows.sort(key=lambda row: int(row.get("time") or 0))
        return rows

    def api_restrictions(self) -> dict:
        payload = self._raw_request(
            "GET", "/sapi/v1/account/apiRestrictions", {},
            private=True, base="https://api.binance.com",
        )
        if not isinstance(payload, dict):
            raise BinanceBridgeError("币安未返回 API 权限信息")
        return {
            "available": True,
            "enable_reading": bool(payload.get("enableReading")),
            "enable_futures": bool(payload.get("enableFutures")),
            "enable_withdrawals": bool(payload.get("enableWithdrawals")),
            "ip_restrict": bool(payload.get("ipRestrict")),
        }

    def is_hedge_mode(self) -> bool:
        now = time.monotonic()
        if self._dual_mode and now - self._dual_mode[0] < 60:
            return self._dual_mode[1]
        payload = self.private_get("/fapi/v1/positionSide/dual")
        dual = bool(payload.get("dualSidePosition")) if isinstance(payload, dict) else False
        self._dual_mode = (now, dual)
        return dual

    def position_snapshot(self, symbol: str) -> tuple[dict | None, float | None]:
        symbol = symbol.strip().upper()
        payload = self.private_get("/fapi/v2/positionRisk", {"symbol": symbol})
        if not isinstance(payload, list):
            raise BinanceBridgeError("币安合约未返回持仓信息")
        signed = Decimal("0")
        weighted_entry = Decimal("0")
        upl = 0.0
        leverage = None
        pos_side = ""
        liquidation_price = None
        margin_type = None
        for row in payload:
            if not isinstance(row, dict):
                continue
            if row.get("marginType"):
                margin_type = str(row.get("marginType")).lower()
            try:
                leverage = float(row.get("leverage")) if row.get("leverage") is not None else leverage
            except (TypeError, ValueError):
                pass
            raw_amt = _decimal(row.get("positionAmt"), "0")
            row_side = str(row.get("positionSide") or "BOTH").upper()
            if raw_amt == 0:
                continue
            amount = abs(raw_amt)
            if row_side == "SHORT":
                signed -= amount
            elif row_side == "LONG":
                signed += amount
            else:
                signed += raw_amt
            weighted_entry += _decimal(row.get("entryPrice"), "0") * amount
            try:
                upl += float(row.get("unRealizedProfit") or 0)
            except (TypeError, ValueError):
                pass
            pos_side = row_side
            try:
                liq = float(row.get("liquidationPrice") or 0)
                if math.isfinite(liq) and liq > 0:
                    liquidation_price = liq
            except (TypeError, ValueError):
                pass
        self.last_margin_type = margin_type
        if signed == 0:
            return None, leverage
        quantity = abs(signed)
        side = "buy" if signed > 0 else "sell"
        return {
            "side": side,
            "quantity": quantity,
            "avg_px": float(weighted_entry / quantity) if quantity else 0.0,
            "upl": upl,
            "position_side": pos_side or "BOTH",
            "leverage": leverage,
            "liquidation_price": liquidation_price,
            "margin_type": margin_type,
        }, leverage

    def position(self, symbol: str) -> dict | None:
        position, _ = self.position_snapshot(symbol)
        return position

    def set_leverage(self, symbol: str, leverage: int) -> int:
        symbol = symbol.strip().upper()
        payload = self.private_post("/fapi/v1/leverage", {
            "symbol": symbol,
            "leverage": int(leverage),
        })
        if not isinstance(payload, dict) or "leverage" not in payload:
            raise BinanceBridgeError("币安合约未返回杠杆设置结果")
        actual = int(payload["leverage"])
        if actual != int(leverage):
            raise BinanceBridgeError(f"币安合约杠杆设置为 {actual}x，不是目标 {leverage}x")
        self._leverage_cache[symbol] = (time.monotonic(), actual)
        return actual

    def ensure_leverage(self, symbol: str, leverage: int) -> int:
        # 杠杆可能在测试网网页端被手工修改，开仓前始终重新写入并核对。
        return self.set_leverage(symbol, leverage)

    def set_cross_margin(self, symbol: str) -> str:
        symbol = symbol.strip().upper()
        try:
            self.private_post("/fapi/v1/marginType", {
                "symbol": symbol,
                "marginType": "CROSSED",
            })
        except BinanceApiError as exc:
            message = exc.message.lower()
            if (exc.code not in {"-4046", "-4168"}
                    and "no need to change margin type" not in message
                    and "multi-assets mode" not in message):
                raise
        self.last_margin_type = "cross"
        return "cross"

    def open_orders(self, symbol: str) -> list:
        payload = self.private_get("/fapi/v1/openOrders", {"symbol": symbol.strip().upper()})
        return payload if isinstance(payload, list) else []

    def open_algo_orders(self, symbol: str) -> list:
        payload = self.private_get("/fapi/v1/openAlgoOrders", {
            "symbol": symbol.strip().upper(),
        })
        return payload if isinstance(payload, list) else []

    def bridge_orders(self, symbol: str) -> list[dict]:
        rows = []
        for row in self.open_orders(symbol):
            if not isinstance(row, dict):
                continue
            clid = str(row.get("clientOrderId") or "")
            if clid.startswith("bnt"):
                item = dict(row)
                item["_algo"] = False
                rows.append(item)
        for row in self.open_algo_orders(symbol):
            if not isinstance(row, dict):
                continue
            clid = str(row.get("clientAlgoId") or row.get("clientOrderId") or "")
            if clid.startswith("bnt"):
                item = dict(row)
                item["clientOrderId"] = clid
                item["orderId"] = _order_ref(row)
                item["status"] = str(row.get("algoStatus") or row.get("status") or "")
                item["_algo"] = True
                rows.append(item)
        return rows

    def place_market_order(self, symbol: str, side: str, quantity: str, clid: str, *,
                           reduce_only: bool = False, position_side: str | None = None) -> dict:
        params = {
            "symbol": symbol.strip().upper(),
            "side": side.upper(),
            "type": "MARKET",
            "quantity": quantity,
            "newClientOrderId": clid,
        }
        if position_side and position_side.upper() != "BOTH":
            params["positionSide"] = position_side.upper()
        elif reduce_only:
            params["reduceOnly"] = "true"
        payload = self.private_post("/fapi/v1/order", params)
        if not isinstance(payload, dict) or not payload.get("orderId"):
            raise BinanceBridgeError("币安合约下单接口没有返回 orderId")
        return payload

    def place_entry_order(self, symbol: str, side: str, quantity: str, price: str,
                          kind: str, clid: str,
                          position_side: str | None = None) -> dict:
        symbol = symbol.strip().upper()
        normalized_kind = str(kind or "").lower()
        if normalized_kind == "stop":
            return self._place_conditional(
                "STOP_MARKET", symbol, side, price, clid,
                close_position=False, quantity=quantity,
                reduce_only=False, position_side=position_side,
            )
        params = {
            "symbol": symbol,
            "side": side.upper(),
            "quantity": quantity,
            "newClientOrderId": clid,
        }
        if position_side and position_side.upper() != "BOTH":
            params["positionSide"] = position_side.upper()
        if normalized_kind == "limit":
            params.update({
                "type": "LIMIT",
                "timeInForce": "GTC",
                "price": price,
            })
        else:
            raise BinanceBridgeError(f"不支持的入场挂单类型：{kind}")
        payload = self.private_post("/fapi/v1/order", params)
        if not isinstance(payload, dict) or not payload.get("orderId"):
            raise BinanceBridgeError("币安合约入场挂单接口没有返回 orderId")
        return payload

    def _place_conditional(self, order_type: str, symbol: str, side: str, stop_price: str,
                           clid: str, *, close_position: bool, quantity: str | None = None,
                           reduce_only: bool = False, position_side: str | None = None) -> dict:
        params = {
            "algoType": "CONDITIONAL",
            "symbol": symbol.strip().upper(),
            "side": side.upper(),
            "type": order_type,
            "triggerPrice": stop_price,
            "workingType": "CONTRACT_PRICE",
            "clientAlgoId": clid,
        }
        if close_position:
            params["closePosition"] = "true"
        else:
            if not quantity:
                raise ValueError("非 closePosition 条件单必须提供 quantity")
            params["quantity"] = quantity
            if reduce_only:
                params["reduceOnly"] = "true"
        if position_side and position_side.upper() != "BOTH":
            params["positionSide"] = position_side.upper()
        payload = self.private_post("/fapi/v1/algoOrder", params)
        if not isinstance(payload, dict) or not _order_ref(payload):
            raise BinanceBridgeError("币安合约条件单接口没有返回 algoId")
        return payload

    def place_stop_market(self, symbol: str, side: str, stop_price: str, clid: str, *,
                          close_position: bool = True, quantity: str | None = None,
                          reduce_only: bool = False,
                          position_side: str | None = None) -> dict:
        return self._place_conditional(
            "STOP_MARKET", symbol, side, stop_price, clid,
            close_position=close_position, quantity=quantity,
            reduce_only=reduce_only, position_side=position_side,
        )

    def place_take_profit_market(self, symbol: str, side: str, stop_price: str, clid: str, *,
                                 close_position: bool = False, quantity: str | None = None,
                                 reduce_only: bool = True,
                                 position_side: str | None = None) -> dict:
        return self._place_conditional(
            "TAKE_PROFIT_MARKET", symbol, side, stop_price, clid,
            close_position=close_position, quantity=quantity,
            reduce_only=reduce_only, position_side=position_side,
        )

    def cancel_order(self, symbol: str, *, order_id: str = "", clid: str = "") -> dict | None:
        params = {"symbol": symbol.strip().upper()}
        if order_id:
            params["orderId"] = order_id
        elif clid:
            params["origClientOrderId"] = clid
        else:
            raise ValueError("需要 orderId 或 clid")
        try:
            payload = self.private_delete("/fapi/v1/order", params)
        except BinanceApiError as exc:
            if exc.code in {"-2011", "-2013"} or "unknown order" in exc.message.lower():
                return None
            raise
        return payload if isinstance(payload, dict) else None

    def cancel_algo_order(self, *, algo_id: str = "", clid: str = "") -> dict | None:
        params = {}
        if algo_id:
            params["algoId"] = str(algo_id)
        elif clid:
            params["clientAlgoId"] = clid
        else:
            raise ValueError("需要 algoId 或 clientAlgoId")
        try:
            payload = self.private_delete("/fapi/v1/algoOrder", params)
        except BinanceApiError as exc:
            if exc.code in {"-2011", "-2013"} or "unknown order" in exc.message.lower():
                return None
            raise
        return payload if isinstance(payload, dict) else None

    def cancel_bridge_orders(self, symbol: str, *, keep_order_ids=None,
                             prefixes: tuple[str, ...] | None = None) -> list[str]:
        keep = {str(item) for item in (keep_order_ids or ()) if str(item)}
        canceled = []
        for row in self.bridge_orders(symbol):
            clid = str(row.get("clientOrderId") or "")
            if prefixes is not None:
                matched = clid.startswith(prefixes)
                if "bntE" in prefixes and _is_entry_clid(clid):
                    matched = True
                if not matched:
                    continue
            order_id = str(row.get("orderId") or "")
            if not order_id:
                continue
            if order_id in keep:
                continue
            if row.get("_algo"):
                self.cancel_algo_order(algo_id=order_id, clid=clid)
            else:
                self.cancel_order(symbol, order_id=order_id)
            canceled.append(order_id)
        return canceled

    def get_order(self, symbol: str, *, order_id: str = "", clid: str = "") -> dict | None:
        params = {"symbol": symbol.strip().upper()}
        if order_id:
            params["orderId"] = order_id
        elif clid:
            params["origClientOrderId"] = clid
        else:
            raise ValueError("需要 orderId 或 clid")
        try:
            payload = self.private_get("/fapi/v1/order", params)
        except BinanceApiError as exc:
            if exc.code in {"-2011", "-2013"} or "does not exist" in exc.message.lower():
                payload = None
            else:
                raise
        if isinstance(payload, dict) and payload:
            return payload
        try:
            algo = self.get_algo_order(symbol, algo_id=order_id, clid=clid)
        except BinanceApiError:
            return None
        return algo

    def get_algo_order(self, symbol: str, *, algo_id: str = "", clid: str = "") -> dict | None:
        params = {}
        if algo_id:
            params["algoId"] = str(algo_id)
        elif clid:
            params["clientAlgoId"] = clid
        else:
            raise ValueError("需要 algoId 或 clientAlgoId")
        try:
            payload = self.private_get("/fapi/v1/algoOrder", params)
        except BinanceApiError as exc:
            if exc.code in {"-2011", "-2013"} or "does not exist" in exc.message.lower():
                return None
            raise
        return payload if isinstance(payload, dict) else None

    def await_order(self, symbol: str, *, order_id: str = "", clid: str = "",
                    timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict | None = None
        while True:
            last = self.get_order(symbol, order_id=order_id, clid=clid)
            if last is not None:
                status = str(last.get("status") or "").upper()
                if status == "FILLED":
                    return last
                if status in _ORDER_TERMINAL:
                    raise BinanceBridgeError(f"币安合约订单未完全成交（status={status}）")
            if time.monotonic() >= deadline:
                if last is None:
                    raise BinanceBridgeError("币安合约订单查询超时")
                status = str(last.get("status") or "unknown").upper()
                raise BinanceApiError("-1007", f"订单尚未完全成交（status={status}）", http_status=504)
            time.sleep(0.25)

    def leverage_setting(self, symbol: str) -> float | None:
        _, leverage = self.position_snapshot(symbol)
        return leverage


class BinanceExecutionBridge:
    def __init__(self, *, config_file: Path | None = None, state_file: Path | None = None):
        self.config_file = Path(config_file or DEFAULT_CONFIG_FILE)
        self.config = load_config(self.config_file)
        self.state_file = Path(state_file or DEFAULT_STATE_FILE)
        if state_file is None and config_file is not None:
            state_name = (
                "binance_live_bridge_state.json"
                if self.config.get("live") else "binance_bridge_state.json"
            )
            self.state_file = self.config_file.with_name(state_name)
        elif (state_file is None and self.config.get("live")
              and not os.environ.get("BINANCE_STATE_FILE")):
            self.state_file = DEFAULT_STATE_FILE.with_name("binance_live_bridge_state.json")
        self.configured = bool(self.config.get("api_key") and self.config.get("secret_key"))
        self.enabled = bool(self.configured and self.config.get("enabled", True))
        self.config_error = ""
        if not self.configured:
            self.config_error = f"未配置币安合约凭据：{self.config_file}"
        elif self.config.get("base_error"):
            self.configured = False
            self.enabled = False
            self.config_error = str(self.config.get("base_error"))
        elif self.enabled and self.config.get("live") and not self.config.get("confirm_live"):
            self.enabled = False
            self.config_error = "币安实盘自动下单需要 confirm_live=true"
        elif not self.enabled:
            self.config_error = (
                "币安实盘执行已在配置中关闭"
                if self.config.get("live") else "币安模拟盘执行已在配置中关闭"
            )
        self._client = BinanceClient(self.config) if self.configured else None
        self._lock = threading.RLock()
        self._config_lock = threading.Lock()
        self._settings_lock = threading.RLock()
        self._leverage_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._queue: queue.Queue[dict] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._started = False
        self._pnl_lock = threading.Lock()
        self._pnl_cache: dict | None = None
        self._pnl_cache_ts = 0.0
        self._market = self.config.get("symbol") or "SOLUSDT"
        self._instruments: dict[str, dict] = {}
        self._last_refresh_log = 0.0
        self._last_leverage_promote_error = 0.0
        self._last_protect_recovery: tuple[float, str] = (0.0, "")
        self._state = self._load_state()
        self._status = {
            "enabled": self.enabled,
            "configured": self.configured,
            "connected": False,
            "mode": self.config.get("mode"),
            "live": bool(self.config.get("live")),
            "demo": bool(self.config.get("demo")),
            "testnet": bool(self.config.get("testnet")),
            "symbol": self._market,
            "account_equity": None,
            "usdt_equity": None,
            "usdt_available": None,
            "position_side": "",
            "position_contracts": 0.0,
            "position_avg_px": None,
            "position_upl": None,
            "liquidation_price": None,
            "margin_type": None,
            "protection_state": "flat",
            "protection_ok": True,
            "entry_orders": 0,
            "entry_order_id": "",
            "entry_price": None,
            "bridge_open_orders": 0,
            "sl_order_id": "",
            "tp1_order_id": "",
            "tp2_order_id": "",
            "leverage": self.config.get("leverage"),
            "next_leverage": self.config.get("next_leverage", self.config.get("leverage")),
            "account_leverage": None,
            "leverage_sync_error": "",
            "margin_usdt": self.config.get("margin_usdt"),
            "base_margin_usdt": self.config.get("margin_usdt"),
            "planned_margin_usdt": self.config.get("margin_usdt"),
            "effective_margin_usdt": self.config.get("margin_usdt"),
            "rollover_profit_usdt": 0.0,
            "last_closed_net_pnl": None,
            "last_closed_episode_id": "",
            "margin_capped_by_available": False,
            "order_notional_usdt": (
                float(self.config.get("margin_usdt", 0))
                * float(self.config.get("leverage", 1))
            ),
            "max_stop_pct": self.config.get("max_stop_pct"),
            "max_stop_loss_usdt": (
                float(self.config.get("margin_usdt", 0))
                * float(self.config.get("leverage", 1))
                * float(self.config.get("max_stop_pct") or 0)
            ),
            "total_limit_usdt": None,
            "last_order_id": "",
            "last_order_action": "",
            "last_sync_ts": None,
            "last_refresh_ts": None,
            "refresh_error": "",
            "order_error": "",
            "last_error": self.config_error,
        }
        self._status_defaults = dict(self._status)
        self._symbol_status: dict[str, dict] = {}
        self._tracked_markets: set[str] = {self._market}

    def _new_symbol_status(self, symbol: str) -> dict:
        market = str(symbol or self._market).strip().upper()
        out = dict(self._status_defaults)
        for key in (
            "connected", "account_equity", "usdt_equity", "usdt_available",
        ):
            out[key] = self._status.get(key)
        settings = self._symbol_settings(market)
        plan = self._margin_plan(market, account=None, allow_fetch=False)
        out.update({
            "symbol": market,
            "leverage": settings["leverage"],
            "next_leverage": settings["next_leverage"],
            **self._margin_status_fields(plan, market),
        })
        return out

    def _symbol_status_entry(self, symbol: str) -> dict:
        market = str(symbol or self._market).strip().upper()
        with self._lock:
            entry = self._symbol_status.get(market)
            if entry is None:
                entry = self._new_symbol_status(market)
                self._symbol_status[market] = entry
            self._tracked_markets.add(market)
            return entry

    def _update_symbol_status(self, market_symbol: str, **fields) -> dict:
        market = str(market_symbol or self._market).strip().upper()
        with self._lock:
            entry = self._symbol_status.get(market)
            if entry is None:
                entry = self._new_symbol_status(market)
                self._symbol_status[market] = entry
            entry.update(fields)
            self._tracked_markets.add(market)
            if self._market == market:
                self._status = dict(entry)
            return dict(entry)

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("events"), dict):
                if not isinstance(data.get("episodes"), dict):
                    data["episodes"] = {}
                if not isinstance(data.get("rollover"), dict):
                    data["rollover"] = {}
                if not isinstance(data.get("rollovers"), dict):
                    data["rollovers"] = {}
                return data
        except (OSError, ValueError):
            pass
        return {"version": 3, "events": {}, "episodes": {}, "rollover": {}, "rollovers": {}}

    def _save_state(self) -> None:
        with self._lock:
            self._state["version"] = 3
            if not isinstance(self._state.get("rollover"), dict):
                self._state["rollover"] = {}
            if not isinstance(self._state.get("rollovers"), dict):
                self._state["rollovers"] = {}
            self._state["updated_at"] = time.time()
            episodes = self._state.get("episodes")
            if isinstance(episodes, dict) and len(episodes) > 100:
                ordered = sorted(
                    episodes.items(),
                    key=lambda item: item[1].get("updated_at", 0)
                    if isinstance(item[1], dict) else 0,
                )
                self._state["episodes"] = dict(ordered[-100:])
            try:
                self.state_file.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(self.state_file.parent, 0o700)
                except OSError:
                    pass
                tmp = self.state_file.with_name(self.state_file.name + f".{time.time_ns()}.tmp")
                tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, self.state_file)
            except OSError as exc:
                self._update_symbol_status(
                    self._market,
                    order_error=f"桥接状态保存失败：{type(exc).__name__}",
                )

    def _persist_event(self, event: dict) -> None:
        with self._lock:
            self._state["events"][event["key"]] = event
            done = [
                item for item in self._state["events"].values()
                if item.get("status") in _TERMINAL
            ]
            if len(done) > 400:
                done.sort(key=lambda item: item.get("finished_at") or item.get("created_at") or 0)
                for old in done[:-300]:
                    self._state["events"].pop(old.get("key"), None)
            self._save_state()

    def _ensure_worker(self) -> None:
        if not self.enabled or self._started:
            return
        with self._start_lock:
            if self._started:
                return
            self._started = True
            with self._lock:
                for item in self._state["events"].values():
                    if isinstance(item, dict) and item.get("symbol"):
                        self._tracked_markets.add(str(item["symbol"]).upper())
                pending = [
                    dict(event) for event in self._state["events"].values()
                    if event.get("status") in _REPLAYABLE
                ]
            for event in pending:
                if event.get("status") == "pending_fill":
                    event["status"] = "queued"
                    event["next_retry_at"] = 0
            pending.sort(key=lambda item: item.get("created_at") or 0)
            for event in pending:
                self._queue.put(event)
            self._worker = threading.Thread(
                target=self._worker_loop, name="binance-execution-bridge", daemon=True
            )
            self._worker.start()

    def set_market(self, symbol: str) -> None:
        normalized = str(symbol or self._market).strip().upper()
        with self._lock:
            self._market = normalized
            self._tracked_markets.add(normalized)
            self._status = dict(self._symbol_status_entry(normalized))
            self._status["symbol"] = normalized
        if self.enabled:
            self._ensure_worker()

    def status(self, symbol: str | None = None) -> dict:
        if symbol:
            self.set_market(symbol)
        market = str(symbol or self._market).strip().upper()
        settings = self._symbol_settings(market)
        with self._lock:
            entry = self._symbol_status_entry(market)
            pending = sum(
                1 for event in self._state["events"].values()
                if isinstance(event, dict)
                and str(event.get("symbol") or "").upper() == market
                and event.get("status") not in _TERMINAL
            )
            out = dict(entry)
            account = None
            if (out.get("usdt_available") is not None
                    and out.get("usdt_equity") is not None):
                account = {
                    "usdt_avail": out.get("usdt_available"),
                    "usdt_eq": out.get("usdt_equity"),
                }
            out["symbol"] = market
            out["leverage"] = settings["leverage"]
            out["next_leverage"] = settings["next_leverage"]
        plan = self._margin_plan(
            market,
            account=account,
            allow_fetch=False,
        )
        out.update(self._margin_status_fields(plan, market))
        out["last_error"] = (
            out.get("order_error") or out.get("refresh_error")
            or out.get("leverage_sync_error") or self.config_error or ""
        )
        out["events_pending"] = pending
        out["queue_size"] = self._queue.qsize()
        return out

    def _fresh_position_snapshot(self, symbol: str) -> tuple[bool, dict | None, str]:
        """直接向币安查询最新持仓，并同步刷新页面状态里的仓位字段。"""
        market = str(symbol or self._market).strip().upper()
        if self._client is None or not self.enabled:
            return False, None, self.config_error or "币安合约执行未启用"
        try:
            raw, leverage = self._client.position_snapshot(market)
        except Exception as exc:
            return False, None, _safe_error(exc)
        position = None
        if raw is not None and _decimal(raw.get("quantity"), "0") > 0:
            position = {
                "side": str(raw.get("side") or ""),
                "quantity": float(raw.get("quantity") or 0),
                "avg_px": float(raw["avg_px"]) if raw.get("avg_px") is not None else None,
                "upl": raw.get("upl"),
                "liquidation_price": raw.get("liquidation_price"),
            }
        with self._lock:
            fields = {
                "position_side": position["side"] if position else "",
                "position_contracts": position["quantity"] if position else 0.0,
                "position_avg_px": position["avg_px"] if position else None,
                "position_upl": position["upl"] if position else None,
                "liquidation_price": position["liquidation_price"] if position else None,
            }
            if leverage is not None:
                fields["account_leverage"] = leverage
            self._update_symbol_status(market, **fields)
        return True, position, ""

    def execution_snapshot(self, episode_id: str, symbol: str | None = None, *,
                           check_entry_order: bool = True) -> dict:
        """策略对账快照：以币安真实持仓为准，附带本局挂单/事件执行结果。只读，不下单。"""
        market = str(symbol or self._market).strip().upper()
        ok, position, error = self._fresh_position_snapshot(market)
        with self._lock:
            episode = dict(self._state.get("episodes", {}).get(episode_id) or {})
            events = [
                dict(event) for event in self._state.get("events", {}).values()
                if isinstance(event, dict) and event.get("episode_id") == episode_id
            ]
        events.sort(key=lambda item: float(item.get("created_at") or 0))
        entry_events = [
            event for event in events if event.get("action") in {"entry", "add"}
        ]
        latest_entry = entry_events[-1] if entry_events else None
        exit_events = [
            event for event in events
            if event.get("action") in {"close", "half"}
            or (
                event.get("action") == "cancel_entry"
                and str((event.get("result") or {}).get("status") or "")
                == "closed_filled_entry"
            )
        ]
        latest_exit = exit_events[-1] if exit_events else None
        pending_events = [
            event for event in events if event.get("status") not in _TERMINAL
        ]
        rejected = False
        reject_reason = ""
        entry_in_flight = False
        entry_closed = False
        entry_close_reason = ""
        entry_close_price = None

        def _avg_price(value) -> float | None:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return None
            return parsed if math.isfinite(parsed) and parsed > 0 else None

        if position is None and latest_entry is not None:
            event_status = str(latest_entry.get("status") or "")
            if event_status == "failed":
                rejected = True
                reject_reason = str(
                    latest_entry.get("last_error") or "币安入场挂单失败"
                )
            elif event_status == "done":
                result = latest_entry.get("result") or {}
                result_status = str(result.get("status") or "").lower()
                if result_status == "pending":
                    if check_entry_order and self._client is not None and ok:
                        row = None
                        try:
                            row = self._client.get_order(
                                market,
                                order_id=str(latest_entry.get("orderId") or ""),
                                clid=str(latest_entry.get("clOrdId") or ""),
                            )
                        except Exception:
                            row = None
                        if isinstance(row, dict):
                            order_status = str(
                                row.get("algoStatus") or row.get("status") or ""
                            ).upper()
                            if order_status in {
                                "CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH",
                            }:
                                rejected = True
                                reject_reason = f"币安入场挂单状态 {order_status}"
                            elif order_status == "FILLED":
                                if episode.get("flat"):
                                    entry_closed = True
                                    entry_close_reason = str(
                                        episode.get("close_reason") or "交易所已平仓"
                                    )
                                    entry_close_price = _avg_price(
                                        row.get("avgPrice") or row.get("price")
                                    )
                                else:
                                    rejected = True
                                    reject_reason = "币安入场订单已成交但当前无持仓"
                            else:
                                entry_in_flight = True
                        else:
                            entry_in_flight = True
                    else:
                        entry_in_flight = True
                elif result_status in {
                    "already_open", "filled", "already_added", "added",
                    "already_filled_entry",
                }:
                    if episode.get("flat"):
                        entry_closed = True
                        entry_close_reason = str(
                            episode.get("close_reason") or "交易所已平仓"
                        )
                        entry_close_price = _avg_price(
                            result.get("avg_px") or result.get("avgPrice")
                            or result.get("price")
                        )
                    else:
                        rejected = True
                        reject_reason = "币安入场订单已成交但当前无持仓"
                else:
                    entry_in_flight = event_status not in _TERMINAL
            elif event_status in _REPLAYABLE:
                entry_in_flight = True
        if (position is None and episode.get("flat")
                and latest_entry is not None
                and not rejected and not entry_closed):
            entry_closed = True
            entry_close_reason = str(episode.get("close_reason") or "币安本局已结束")
        if entry_closed and entry_close_price is None:
            for event in reversed(events):
                result = event.get("result") or {}
                if str(result.get("status") or "") != "closed_filled_entry":
                    continue
                entry_close_price = _avg_price(
                    result.get("avg_px") or result.get("avgPrice")
                )
                if entry_close_price is not None:
                    break
        entry_base_quantity = None
        if episode.get("entry_base_quantity") not in (None, ""):
            try:
                entry_base_quantity = float(episode.get("entry_base_quantity"))
            except (TypeError, ValueError):
                entry_base_quantity = None
        return {
            "ok": ok,
            "error": error,
            "enabled": self.enabled,
            "symbol": market,
            "position": position,
            "episode": episode,
            "latest_entry": latest_entry,
            "latest_exit": latest_exit,
            "pending_events": len(pending_events),
            "entry_in_flight": entry_in_flight,
            "entry_rejected": rejected,
            "reject_reason": reject_reason,
            "entry_closed": entry_closed,
            "entry_close_reason": entry_close_reason,
            "entry_close_price": entry_close_price,
            "entry_base_quantity": entry_base_quantity,
            "entry_target_units": episode.get("entry_target_units"),
            "entry_is_add": bool(episode.get("entry_is_add")),
            "episode_units": episode.get("units"),
            "episode_half_closed": bool(episode.get("half_closed")),
            "open_quantity": episode.get("open_quantity"),
        }

    def _persist_config_updates(self, updates: dict) -> None:
        path = Path(self.config_file)
        cleaned = {str(k): int(v) if k in {"leverage", "next_leverage"} else v
                   for k, v in updates.items()}
        with self._config_lock:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            if not isinstance(raw, dict):
                raw = {}
            raw.update(cleaned)
            try:
                mode = path.stat().st_mode & 0o777
            except OSError:
                mode = 0o600
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
            )
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps(raw, ensure_ascii=False, indent=2))
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.chmod(tmp, mode)
                except OSError:
                    pass
                os.replace(tmp, path)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        with self._lock:
            self.config.update(cleaned)

    def _symbol_settings(self, symbol: str | None = None) -> dict:
        market = str(symbol or self._market).strip().upper()
        with self._lock:
            rows = self.config.get("symbol_settings")
            row = dict(rows.get(market) or {}) if isinstance(rows, dict) else {}
            try:
                leverage = int(row.get("leverage", self.config.get("leverage", 5)))
            except (TypeError, ValueError):
                leverage = int(self.config.get("leverage", 5) or 5)
            try:
                next_leverage = int(row.get(
                    "next_leverage",
                    self.config.get("next_leverage", leverage),
                ))
            except (TypeError, ValueError):
                next_leverage = leverage
            try:
                margin = float(row.get("margin_usdt", self.config.get("margin_usdt", 10.0)))
            except (TypeError, ValueError):
                margin = float(self.config.get("margin_usdt", 10.0) or 10.0)
        return {
            "leverage": min(max(leverage, 1), 125),
            "next_leverage": min(max(next_leverage, 1), 125),
            "margin_usdt": min(max(margin, 1.0), 10000.0),
        }

    def _persist_symbol_config_updates(self, symbol: str, **updates) -> dict:
        market = str(symbol or self._market).strip().upper()
        with self._settings_lock:
            with self._lock:
                current = self.config.get("symbol_settings")
                rows = dict(current) if isinstance(current, dict) else {}
                row = dict(rows.get(market) or {})
                row.update(updates)
                rows[market] = row
            self._persist_config_updates({"symbol_settings": rows})
        return self._symbol_settings(market)

    def _rollover_state(self, symbol: str) -> dict:
        market = str(symbol or self._market).strip().upper()
        with self._lock:
            rows = self._state.get("rollovers")
            if isinstance(rows, dict) and isinstance(rows.get(market), dict):
                return dict(rows[market])
            legacy = self._state.get("rollover")
            legacy_market = str(self.config.get("symbol") or "").strip().upper()
            if market == legacy_market and isinstance(legacy, dict) and legacy:
                return dict(legacy)
        return {}

    def _desired_next_leverage(self, symbol: str | None = None) -> int:
        try:
            value = int(self._symbol_settings(symbol).get("next_leverage", 5))
        except (TypeError, ValueError):
            value = 5
        return min(max(value, 1), 125)

    def _episode_leverage(self, episode_id: str, *, position: dict | None = None,
                          prefer_next: bool = False, symbol: str | None = None) -> int:
        episode = self._episode_state(episode_id)
        try:
            recorded = int(episode.get("leverage"))
        except (TypeError, ValueError):
            recorded = 0
        if recorded > 0:
            return recorded
        if position is not None and position.get("leverage") is not None:
            try:
                actual = int(round(float(position["leverage"])))
                if actual > 0:
                    return actual
            except (TypeError, ValueError):
                pass
        if prefer_next:
            return self._desired_next_leverage(symbol)
        return int(self._symbol_settings(symbol).get("leverage", 5) or 5)

    def _sync_active_leverage_to_status(self, leverage: int, *,
                                        symbol: str | None = None,
                                        account_leverage: int | None = None) -> None:
        market = str(symbol or self._market).strip().upper()
        update = {
            "leverage": int(leverage),
            "next_leverage": self._desired_next_leverage(market),
            "leverage_sync_error": "",
        }
        if account_leverage is not None:
            update["account_leverage"] = float(account_leverage)
        self._update_symbol_status(market, **update)

    def set_next_leverage(self, leverage: object, symbol: str | None = None) -> dict:
        try:
            parsed = Decimal(str(leverage))
            if not parsed.is_finite() or parsed != parsed.to_integral_value():
                raise ValueError
            target = int(parsed)
        except (InvalidOperation, TypeError, ValueError):
            return {"ok": False, "error": "杠杆倍数必须是 1 到 125 的整数"}
        if target < 1 or target > 125:
            return {"ok": False, "error": "杠杆倍数必须是 1 到 125 的整数"}
        if self._client is None:
            return {"ok": False, "error": self.config_error or "币安合约未配置"}
        market = str(symbol or self._market).strip().upper()
        if not market:
            return {"ok": False, "error": "缺少币安合约代码"}
        with self._leverage_lock:
            try:
                position, account_lev = self._client.position_snapshot(market)
                bridge_orders = self._bridge_orders(market)
                entry_orders = [
                    row for row in bridge_orders
                    if _is_entry_clid(row.get("clientOrderId"))
                ]
                with self._lock:
                    events = self._state.get("events", {})
                    market_episode_ids = {
                        str(event.get("episode_id") or "")
                        for event in events.values()
                        if isinstance(event, dict)
                        and str(event.get("symbol") or "").upper() == market
                    }
                    active_events = any(
                        isinstance(event, dict)
                        and str(event.get("symbol") or "").upper() == market
                        and event.get("action") in {"entry", "open"}
                        and event.get("status") not in _TERMINAL
                        for event in events.values()
                    )
                    open_episodes = any(
                        episode_id in market_episode_ids
                        and isinstance(episode, dict)
                        and episode.get("opened") and not episode.get("flat")
                        for episode_id, episode in self._state.get("episodes", {}).items()
                    )
                can_apply_now = (
                    position is None
                    and not entry_orders
                    and not active_events
                    and not open_episodes
                )
                if can_apply_now:
                    actual = self._client.ensure_leverage(market, target)
                    self._persist_symbol_config_updates(
                        market, leverage=target, next_leverage=target
                    )
                    self._sync_active_leverage_to_status(
                        target, symbol=market, account_leverage=int(actual)
                    )
                    _LOG.info("币安合约 %s 杠杆已立即切换为 %sx", market, target)
                    return {
                        "ok": True,
                        "applied": True,
                        "symbol": market,
                        "leverage": target,
                        "next_leverage": target,
                        "account_leverage": int(actual),
                        "message": f"{market} 杠杆已切换为 {target}x，下次开仓生效",
                    }
                settings = self._persist_symbol_config_updates(
                    market, next_leverage=target
                )
                entry = self._update_symbol_status(
                    market,
                    leverage=settings["leverage"],
                    next_leverage=target,
                    leverage_sync_error="",
                )
                _LOG.info("币安合约 %s 下次杠杆已保存为 %sx，等待当前持仓/挂单结束", market, target)
                return {
                    "ok": True,
                    "applied": False,
                    "symbol": market,
                    "leverage": settings["leverage"],
                    "next_leverage": target,
                    "account_leverage": (
                        int(round(float(account_lev)))
                        if account_lev is not None else entry.get("account_leverage")
                    ),
                    "message": (
                        f"已保存 {market} 下次杠杆 {target}x；当前持仓或挂单结束后"
                        "自动切换并应用到下一笔交易"
                    ),
                }
            except Exception as exc:
                return {"ok": False, "error": _safe_error(exc)}

    def set_next_margin(self, margin: object, symbol: str | None = None) -> dict:
        try:
            target = Decimal(str(margin)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        except (InvalidOperation, TypeError, ValueError):
            return {"ok": False, "error": "保证金必须是 1 到 10000 的数字"}
        if not target.is_finite() or target < Decimal("1"):
            return {"ok": False, "error": "保证金必须是 1 到 10000 的数字"}
        if target > Decimal("10000"):
            return {"ok": False, "error": "保证金必须是 1 到 10000 的数字"}
        value = float(target)
        market = str(symbol or self._market).strip().upper()
        if not market:
            return {"ok": False, "error": "缺少币安合约代码"}
        settings = self._persist_symbol_config_updates(market, margin_usdt=value)
        plan = self._margin_plan(market, account=None, allow_fetch=False)
        self._update_symbol_status(
            market,
            symbol=market,
            leverage=settings["leverage"],
            next_leverage=settings["next_leverage"],
            **self._margin_status_fields(plan, market),
        )
        return {
            "ok": True,
            "applied": True,
            "symbol": market,
            "margin_usdt": value,
            "leverage": settings["leverage"],
            "next_leverage": settings["next_leverage"],
            "message": f"{market} 下次开仓保证金已设为 {value:.2f} USDT",
        }

    def _maybe_promote_next_leverage(self, symbol: str, position: dict | None,
                                     entry_orders: list[dict]) -> int | None:
        with self._leverage_lock:
            settings = self._symbol_settings(symbol)
            target = settings["next_leverage"]
            active = settings["leverage"]
            if target == active or position is not None or entry_orders:
                return None
            with self._lock:
                events = self._state.get("events", {})
                market_episode_ids = {
                    str(event.get("episode_id") or "")
                    for event in events.values()
                    if isinstance(event, dict)
                    and str(event.get("symbol") or "").upper() == symbol
                }
                active_events = any(
                    isinstance(event, dict)
                    and str(event.get("symbol") or "").upper() == symbol
                    and event.get("action") in {"entry", "open"}
                    and event.get("status") not in _TERMINAL
                    for event in events.values()
                )
                open_episodes = any(
                    episode_id in market_episode_ids
                    and isinstance(episode, dict)
                    and episode.get("opened")
                    and not episode.get("flat")
                    for episode_id, episode in self._state.get("episodes", {}).items()
                )
            if active_events or open_episodes:
                return None
            try:
                actual = int(self._client.ensure_leverage(symbol, target))
                self._persist_symbol_config_updates(
                    symbol, leverage=target, next_leverage=target
                )
                self._sync_active_leverage_to_status(
                    target, symbol=symbol, account_leverage=actual
                )
                self._last_leverage_promote_error = 0.0
                _LOG.info("币安合约 %s 空仓，已自动切换下次杠杆为 %sx", symbol, target)
                return actual
            except Exception as exc:
                now = time.monotonic()
                if now - self._last_leverage_promote_error > 60:
                    _LOG.warning("币安合约自动切换下次杠杆失败：%s", _safe_error(exc))
                    self._last_leverage_promote_error = now
                self._update_symbol_status(
                    symbol, leverage_sync_error=_safe_error(exc),
                )
                return None

    def _symbol_trading_income(self, symbol: str) -> Decimal | None:
        income_history = getattr(self._client, "income_history", None)
        if income_history is None:
            return None
        rows = income_history()
        total = Decimal("0")
        wanted = str(symbol or "").upper()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("asset") or "USDT").upper() != "USDT":
                continue
            kind = str(row.get("incomeType") or "").upper()
            if "TRANSFER" in kind or kind in _TRANSFER_TYPES:
                continue
            if str(row.get("symbol") or "").upper() != wanted:
                continue
            total += _decimal(row.get("income"), "0")
        return total

    def _ensure_episode_income_baseline(self, episode_id: str, symbol: str) -> None:
        episode = self._episode_state(episode_id)
        if episode.get("income_baseline_usdt") not in (None, ""):
            return
        try:
            current = self._symbol_trading_income(symbol)
        except Exception as exc:
            _LOG.warning("币安合约读取收益基线失败：%s", _safe_error(exc))
            return
        if current is None:
            return
        self._set_episode_state(
            episode_id,
            income_baseline_usdt=str(current),
            income_baseline_at=time.time(),
        )

    def _finalize_episode(self, episode_id: str, symbol: str, *,
                          reason: str = "") -> dict:
        episode = self._episode_state(episode_id)
        if not episode or episode.get("pnl_finalized"):
            return episode
        baseline_raw = episode.get("income_baseline_usdt")
        net = None
        if baseline_raw not in (None, ""):
            try:
                current = self._symbol_trading_income(symbol)
            except Exception as exc:
                _LOG.warning("币安合约读取平仓收益失败：%s", _safe_error(exc))
                current = None
            if current is not None:
                net = current - _decimal(baseline_raw, "0")
        now = time.time()
        if net is None:
            return self._set_episode_state(
                episode_id,
                flat=True,
                half_closed=True,
                protection=None,
                closed_at=episode.get("closed_at") or now,
                close_reason=reason,
                pnl_finalized=False,
                pnl_error="income_history_unavailable",
            )
        positive = max(net, Decimal("0"))
        rollover = positive * ROLLOVER_PROFIT_RATIO
        rollover_payload = {
            "last_closed_episode_id": episode_id,
            "last_closed_net_pnl": float(net),
            "last_closed_at": now,
            "rollover_profit_usdt": float(rollover),
            "profit_ratio": float(ROLLOVER_PROFIT_RATIO),
            "updated_at": now,
        }
        with self._lock:
            rollovers = self._state.setdefault("rollovers", {})
            rollovers[str(symbol or "").upper()] = rollover_payload
            if str(symbol or "").upper() == self._market:
                self._state["rollover"] = rollover_payload
            episodes = self._state.setdefault("episodes", {})
            current = dict(episodes.get(episode_id) or episode)
            current.update({
                "flat": True,
                "half_closed": True,
                "protection": None,
                "closed_at": episode.get("closed_at") or now,
                "close_reason": reason,
                "closed_net_pnl": float(net),
                "pnl_finalized": True,
                "pnl_error": "",
                "updated_at": now,
            })
            episodes[episode_id] = current
            self._save_state()
        _LOG.info(
            "币安合约本局结算 %s 净收益 %.8f USDT，下次追加保证金 %.8f USDT",
            episode_id, float(net), float(rollover),
        )
        return self._episode_state(episode_id)

    def _finalize_flat_episodes(self, symbol: str, *,
                                exchange_flat: bool = False) -> None:
        with self._lock:
            candidates = []
            market_episode_ids = {
                str(event.get("episode_id") or "")
                for event in self._state.get("events", {}).values()
                if isinstance(event, dict)
                and str(event.get("symbol") or "").upper() == str(symbol or "").upper()
            }
            for episode_id, episode in self._state.get("episodes", {}).items():
                if not isinstance(episode, dict) or episode.get("pnl_finalized"):
                    continue
                if episode_id not in market_episode_ids:
                    continue
                if episode.get("flat") and episode.get("income_baseline_usdt") not in (None, ""):
                    candidates.append((float(episode.get("updated_at") or 0), episode_id))
                elif exchange_flat and episode.get("opened") and not episode.get("flat"):
                    candidates.append((float(episode.get("updated_at") or 0), episode_id))
        for _, episode_id in sorted(candidates):
            self._finalize_episode(
                episode_id, symbol,
                reason="exchange_flat" if exchange_flat else "retry",
            )

    def _margin_plan(self, symbol: str, *, account: dict | None = None,
                     allow_fetch: bool = True) -> dict:
        rollover_state = self._rollover_state(symbol)
        base = _decimal(self._symbol_settings(symbol).get("margin_usdt"), "0")
        if base <= 0:
            base = Decimal("0")
        rollover = max(
            _decimal(rollover_state.get("rollover_profit_usdt"), "0"),
            Decimal("0"),
        )
        planned = base + rollover
        if account is None and allow_fetch and self._client is not None:
            account_fn = getattr(self._client, "account", None)
            if account_fn is not None:
                account = account_fn()
        available = None
        equity = None
        if isinstance(account, dict):
            if account.get("usdt_avail") is not None:
                available = _decimal(account.get("usdt_avail"), "0")
            if account.get("usdt_eq") is not None:
                equity = _decimal(account.get("usdt_eq"), "0")
        capped = False
        effective = planned
        reserve = Decimal("0")
        if available is not None and equity is not None and equity > 0:
            reserve = max(Decimal("0.05"), equity * Decimal("0.005"))
            usable = max(Decimal("0"), available - reserve)
            if usable < effective:
                effective = usable
                capped = True
        effective = max(Decimal("0"), effective).quantize(
            Decimal("0.01"), rounding=ROUND_FLOOR
        )
        return {
            "base_margin_usdt": float(base),
            "planned_margin_usdt": float(planned),
            "effective_margin_usdt": float(effective),
            "rollover_profit_usdt": float(rollover),
            "last_closed_net_pnl": rollover_state.get("last_closed_net_pnl"),
            "last_closed_episode_id": str(
                rollover_state.get("last_closed_episode_id") or ""
            ),
            "margin_capped_by_available": capped,
            "margin_fee_reserve_usdt": float(reserve),
            "available_usdt": None if available is None else float(available),
        }

    def _margin_status_fields(self, plan: dict, symbol: str | None = None) -> dict:
        leverage = float(self._symbol_settings(symbol).get("leverage", 1) or 1)
        effective = float(plan.get("effective_margin_usdt") or 0)
        max_stop_pct = float(self.config.get("max_stop_pct") or 0)
        return {
            "margin_usdt": plan.get("base_margin_usdt"),
            "base_margin_usdt": plan.get("base_margin_usdt"),
            "planned_margin_usdt": plan.get("planned_margin_usdt"),
            "effective_margin_usdt": effective,
            "rollover_profit_usdt": plan.get("rollover_profit_usdt"),
            "last_closed_net_pnl": plan.get("last_closed_net_pnl"),
            "last_closed_episode_id": plan.get("last_closed_episode_id"),
            "margin_capped_by_available": bool(plan.get("margin_capped_by_available")),
            "margin_fee_reserve_usdt": plan.get("margin_fee_reserve_usdt"),
            "order_notional_usdt": effective * leverage,
            "max_stop_loss_usdt": effective * leverage * max_stop_pct,
        }

    def _build_pnl_summary(self) -> dict:
        account = self._client.account()
        rows = self._client.income_history()
        def amount(row: dict) -> Decimal:
            return _decimal(row.get("income"), "0")

        def kind(row: dict) -> str:
            return str(row.get("incomeType") or "").upper()

        def is_transfer(row: dict) -> bool:
            value = kind(row)
            return "TRANSFER" in value or value in _TRANSFER_TYPES

        usdt_rows = [
            row for row in rows
            if str(row.get("asset") or "USDT").upper() == "USDT"
        ]
        baseline = self._state.get("pnl_baseline")
        if not isinstance(baseline, dict):
            baseline = {}
        try:
            baseline_at_ms = int(baseline.get("reset_at_ms") or 0)
        except (TypeError, ValueError):
            baseline_at_ms = 0
        try:
            baseline_equity = Decimal(str(baseline.get("equity") or "0"))
        except Exception:
            baseline_equity = Decimal("0")
        if baseline_at_ms > 0:
            usdt_rows = [
                row for row in usdt_rows
                if int(row.get("time") or 0) >= baseline_at_ms
            ]
        transfers = [row for row in usdt_rows if is_transfer(row)]
        trading_rows = [row for row in usdt_rows if not is_transfer(row)]
        net_deposits = sum((amount(row) for row in transfers), Decimal("0"))
        trading_income = sum((amount(row) for row in trading_rows), Decimal("0"))
        realized_pnl = sum(
            (amount(row) for row in trading_rows if kind(row) == "REALIZED_PNL"),
            Decimal("0"),
        )
        commission = sum(
            (amount(row) for row in trading_rows if kind(row) == "COMMISSION"),
            Decimal("0"),
        )
        funding_fee = sum(
            (amount(row) for row in trading_rows if kind(row) == "FUNDING_FEE"),
            Decimal("0"),
        )
        other_income = trading_income - realized_pnl - commission - funding_fee
        equity = _decimal(account.get("usdt_eq"), "0")
        wallet = _decimal(account.get("usdt_wallet"), "0")
        available = _decimal(account.get("usdt_avail"), "0")
        unrealized = _decimal(account.get("upl"), "0")
        if baseline_at_ms > 0 and baseline_equity > 0:
            cumulative = equity - baseline_equity - net_deposits
        elif net_deposits != 0:
            cumulative = equity - net_deposits
        else:
            cumulative = trading_income + unrealized
        if baseline_at_ms > 0 and baseline_equity > 0:
            return_pct = float(cumulative / baseline_equity * Decimal("100"))
        else:
            return_pct = (
                float(cumulative / net_deposits * Decimal("100"))
                if net_deposits > 0 else None
            )
        recent = []
        for row in reversed(usdt_rows[-12:]):
            recent.append({
                "time": int(row.get("time") or 0),
                "income_type": kind(row),
                "income": float(amount(row)),
                "asset": str(row.get("asset") or "USDT").upper(),
                "symbol": str(row.get("symbol") or ""),
                "info": str(row.get("info") or ""),
            })
        return {
            "ok": True,
            "mode": self.config.get("mode"),
            "live": bool(self.config.get("live")),
            "demo": bool(self.config.get("demo")),
            "testnet": bool(self.config.get("testnet")),
            "source": "binance_live" if self.config.get("live") else "binance_testnet",
            "symbol": self._market,
            "cumulative_pnl": float(cumulative),
            "return_pct": return_pct,
            "realized_pnl": float(realized_pnl),
            "unrealized_pnl": float(unrealized),
            "trading_income": float(trading_income),
            "commission": float(commission),
            "funding_fee": float(funding_fee),
            "other_income": float(other_income),
            "net_deposits": float(net_deposits),
            "wallet_balance": float(wallet),
            "equity": float(equity),
            "available": float(available),
            "income_count": len(usdt_rows),
            "first_income_ts": int(usdt_rows[0].get("time") or 0) if usdt_rows else 0,
            "last_income_ts": int(usdt_rows[-1].get("time") or 0) if usdt_rows else 0,
            "recent_income": recent,
            "updated_at": int(time.time() * 1000),
            "stale": False,
            "cached": False,
            "note": (
                "累计收益自最近一次重置起，按账户权益变化减去重置后净转入计算，"
                "包含已实现盈亏、手续费、资金费和当前浮动盈亏。"
                if baseline_at_ms > 0 else
                (
                    "累计收益按币安实盘合约账户权益减净转入计算，"
                    "包含已实现盈亏、手续费、资金费和当前浮动盈亏。"
                    if self.config.get("live") else
                    "累计收益按币安模拟盘账户权益减净转入计算，"
                    "包含已实现盈亏、手续费、资金费和当前浮动盈亏。"
                )
            ),
            "pnl_baseline_at": baseline_at_ms or None,
            "pnl_baseline_equity": (
                float(baseline_equity) if baseline_at_ms > 0 and baseline_equity > 0 else None
            ),
        }

    def pnl_summary(self, *, force: bool = False, max_age: float = 10.0) -> dict:
        if self._client is None or not self.configured:
            return {
                "ok": False,
                "mode": self.config.get("mode"),
                "live": bool(self.config.get("live")),
                "demo": bool(self.config.get("demo")),
                "testnet": bool(self.config.get("testnet")),
                "error": self.config_error or "币安合约未配置",
            }
        with self._pnl_lock:
            now = time.monotonic()
            if (not force and self._pnl_cache is not None
                    and now - self._pnl_cache_ts < max_age):
                cached = dict(self._pnl_cache)
                cached["cached"] = True
                return cached
            try:
                payload = self._build_pnl_summary()
            except Exception as exc:
                if self._pnl_cache is not None:
                    stale = dict(self._pnl_cache)
                    stale.update(stale=True, cached=True, error=_safe_error(exc))
                    return stale
                return {
                    "ok": False,
                    "mode": self.config.get("mode"),
                    "live": bool(self.config.get("live")),
                    "demo": bool(self.config.get("demo")),
                    "testnet": bool(self.config.get("testnet")),
                    "error": _safe_error(exc),
                }
            self._pnl_cache = payload
            self._pnl_cache_ts = now
            return dict(payload)

    def enqueue(self, action: str, episode_id: str, *, side: str = "",
                symbol: str | None = None, price: float | None = None,
                entry: float | None = None, kind: str = "",
                sl: float | None = None, tp1: float | None = None,
                tp2: float | None = None, half_closed: bool = False,
                ai_tp: float | None = None,
                units: int | None = None,
                margin_usdt: float | None = None,
                wait_only: bool = False,
                ai_managed_exit: bool | None = None) -> bool:
        if action not in {"entry", "cancel_entry", "open", "add",
                          "half", "close", "protect"}:
            raise ValueError("不支持的币安合约同步动作")
        market = str(symbol or self._market).strip().upper()
        with self._lock:
            self._tracked_markets.add(market)
        if not self.enabled:
            self._update_symbol_status(
                market, order_error=self.config_error or "币安合约执行未启用",
            )
            return False
        if action == "protect":
            spec = (
                f"{float(sl or 0):.10f}|{float(tp1 or 0):.10f}|"
                f"{float(tp2 or 0):.10f}|{int(bool(half_closed))}|"
                f"{int(bool(ai_managed_exit))}|{float(ai_tp or 0):.10f}"
            )
            digest = hashlib.sha256(spec.encode("utf-8")).hexdigest()[:12]
            key = f"{episode_id}:protect:{digest}:{market}"
        elif action == "entry":
            spec = (
                f"{side}|{str(kind).lower()}|{float(entry or 0):.10f}|"
                f"{float(sl or 0):.10f}|{float(tp1 or 0):.10f}|"
                f"{float(tp2 or 0):.10f}|{int(units or 1)}"
            )
            digest = hashlib.sha256(spec.encode("utf-8")).hexdigest()[:12]
            key = f"{episode_id}:entry:{digest}:{market}"
        elif action == "cancel_entry":
            spec = (
                f"{side}|{str(kind).lower()}|{float(entry or 0):.10f}|"
                f"{float(sl or 0):.10f}|{float(tp1 or 0):.10f}|"
                f"{float(tp2 or 0):.10f}|{int(units or 1)}"
            )
            digest = hashlib.sha256(spec.encode("utf-8")).hexdigest()[:12]
            key = f"{episode_id}:cancel_entry:{digest}:{market}"
        elif action == "add":
            key = f"{episode_id}:add:{int(units or 0)}:{market}"
        else:
            key = f"{episode_id}:{action}:{market}"
        self._ensure_worker()
        with self._lock:
            existing = self._state["events"].get(key)
            if existing and existing.get("status") not in {"retry", "failed"}:
                if not (action == "protect" and existing.get("status") == "done"):
                    return False
            event = {
                "key": key,
                "action": action,
                "episode_id": episode_id,
                "symbol": market,
                "side": side,
                "signal_price": float(price) if price else None,
                "entry": float(entry) if entry else None,
                "kind": str(kind or "").lower(),
                "sl": float(sl) if sl else None,
                "tp1": float(tp1) if tp1 else None,
                "tp2": float(tp2) if tp2 else None,
                "ai_tp": float(ai_tp) if ai_tp is not None else None,
                "half_closed": bool(half_closed),
                "units": int(units) if units else None,
                "margin_override_usdt": float(margin_usdt) if margin_usdt else None,
                "wait_only": bool(wait_only),
                "ai_managed_exit": (None if ai_managed_exit is None
                                    else bool(ai_managed_exit)),
                "clOrdId": self._clord_id(
                    key, prefix="bntE" if action == "entry" else "bnt"
                ),
                "status": "queued",
                "attempts": 0,
                "attempted": False,
                "created_at": time.time(),
            }
            self._persist_event(event)
            self._queue.put(event)
        return True

    def failed_entry(self, episode_id: str, symbol: str) -> dict | None:
        """返回指定持仓局最近一次被本地风控拒绝的入场参数。"""
        market = str(symbol or "").strip().upper()
        with self._lock:
            rows = [
                dict(item)
                for item in self._state.get("events", {}).values()
                if isinstance(item, dict)
                and item.get("action") == "entry"
                and item.get("status") == "failed"
                and item.get("episode_id") == episode_id
                and str(item.get("symbol") or "").upper() == market
            ]
        if not rows:
            return None
        return max(rows, key=lambda item: float(item.get("created_at") or 0))

    @staticmethod
    def _clord_id(key: str, prefix: str = "bnt") -> str:
        return prefix + hashlib.sha256(key.encode("utf-8")).hexdigest()[:28]

    def _worker_loop(self) -> None:
        next_refresh = 0.0
        while True:
            now = time.monotonic()
            if now >= next_refresh:
                with self._lock:
                    markets = sorted(self._tracked_markets)
                for market in markets:
                    self._refresh_status(market)
                next_refresh = time.monotonic() + 3.0
            self._requeue_pending_fills()
            wait = max(0.05, min(1.0, next_refresh - time.monotonic()))
            try:
                event = self._queue.get(timeout=wait)
            except queue.Empty:
                continue
            self._process_event(event)

    def _requeue_pending_fills(self) -> None:
        now = time.time()
        ready = []
        with self._lock:
            for key, item in list(self._state.get("events", {}).items()):
                if not isinstance(item, dict) or item.get("status") != "pending_fill":
                    continue
                if float(item.get("next_retry_at") or 0) > now:
                    continue
                event = dict(item)
                event["status"] = "queued"
                event["next_retry_at"] = 0
                ready.append(event)
        for event in ready:
            self._persist_event(event)
            self._queue.put(event)

    def _refresh_status(self, symbol: str | None = None) -> None:
        if self._client is None:
            return
        symbol = str(symbol or self._market).strip().upper()
        try:
            balance = self._client.account()
            position, leverage = self._client.position_snapshot(symbol)
            bridge_orders = self._client.bridge_orders(symbol)
            if position is None:
                stale_protection = [
                    row for row in bridge_orders
                    if str(row.get("clientOrderId") or "").startswith(
                        ("bnts", "bnt1", "bnt2")
                    )
                ]
                if stale_protection:
                    try:
                        canceled = self._client.cancel_bridge_orders(
                            symbol, prefixes=("bnts", "bnt1", "bnt2"),
                        )
                        if canceled:
                            _LOG.info(
                                "币安合约 %s 已空仓，清理残留保护单 %s 笔",
                                symbol, len(canceled),
                            )
                            bridge_orders = self._client.bridge_orders(symbol)
                    except Exception as exc:
                        _LOG.warning(
                            "币安合约 %s 空仓残留保护单清理失败：%s",
                            symbol, _safe_error(exc),
                        )
            entry_orders = [
                row for row in bridge_orders
                if _is_entry_clid(row.get("clientOrderId"))
            ]
            if position is None:
                protection_state = "entry_pending" if entry_orders else "flat"
                protection_ok = True
            else:
                prefixes = {
                    str(row.get("clientOrderId") or "")[:4]
                    for row in bridge_orders
                }
                has_sl = "bnts" in prefixes
                has_tp_full = "bnt2" in prefixes
                ai_exit = self._symbol_ai_managed_exit(symbol)
                if ai_exit:
                    if has_sl and has_tp_full:
                        protection_state = "active"
                    elif has_sl:
                        protection_state = "sl_only"
                    else:
                        protection_state = "missing"
                    protection_ok = has_sl
                elif has_sl and has_tp_full:
                    protection_state = "active"
                elif has_sl:
                    protection_state = "sl_only"
                else:
                    protection_state = "missing"
                if not ai_exit:
                    protection_ok = protection_state == "active"
            if (position is not None and protection_state == "missing"
                    and not entry_orders):
                self._maybe_recover_missing_protection(symbol, position)
            if position is None:
                self._finalize_flat_episodes(symbol, exchange_flat=True)
            else:
                self._finalize_flat_episodes(symbol, exchange_flat=False)
            promoted = self._maybe_promote_next_leverage(
                symbol, position, entry_orders
            )
            if promoted is not None:
                leverage = promoted
            now = time.time()
            plan = self._margin_plan(symbol, account=balance, allow_fetch=False)
            settings = self._symbol_settings(symbol)
            self._update_symbol_status(
                symbol,
                connected=True,
                symbol=symbol,
                account_equity=balance.get("total_eq"),
                usdt_equity=balance.get("usdt_eq"),
                usdt_available=balance.get("usdt_avail"),
                position_side=position["side"] if position else "",
                position_contracts=float(position["quantity"]) if position else 0.0,
                position_avg_px=position["avg_px"] if position else None,
                position_upl=position["upl"] if position else None,
                liquidation_price=(
                    position.get("liquidation_price") if position else None
                ),
                margin_type=(
                    position.get("margin_type")
                    if position else getattr(self._client, "last_margin_type", None)
                ),
                protection_state=protection_state,
                protection_ok=protection_ok,
                entry_orders=len(entry_orders),
                entry_order_id=_order_ref(entry_orders[0]) if entry_orders else "",
                entry_price=(
                    float(entry_orders[0].get("price") or entry_orders[0].get("stopPrice"))
                    if entry_orders and (
                        entry_orders[0].get("price") is not None
                        or entry_orders[0].get("stopPrice") is not None
                    ) else None
                ),
                bridge_open_orders=len(bridge_orders),
                leverage=settings["leverage"],
                next_leverage=settings["next_leverage"],
                account_leverage=leverage,
                **self._margin_status_fields(plan, symbol),
                last_refresh_ts=now,
                refresh_error="",
            )
            self._last_refresh_log = 0.0
        except Exception as exc:
            text = _safe_error(exc)
            self._update_symbol_status(
                symbol,
                connected=False,
                refresh_error=text,
                last_refresh_ts=time.time(),
            )
            if self._last_refresh_log == 0.0 or time.monotonic() - self._last_refresh_log > 60:
                _LOG.warning("币安合约状态刷新失败：%s", text)
                self._last_refresh_log = time.monotonic()

    def _maybe_recover_missing_protection(self, symbol: str, position: dict) -> bool:
        side = str(position.get("side") or "")
        if side not in {"buy", "sell"}:
            return False
        candidates = []
        with self._lock:
            market = str(symbol or "").upper()
            event_symbols = {
                str(event.get("episode_id") or ""): str(
                    event.get("symbol") or ""
                ).upper()
                for event in self._state.get("events", {}).values()
                if isinstance(event, dict) and event.get("episode_id")
            }
            for episode_id, episode in self._state.get("episodes", {}).items():
                if not isinstance(episode, dict) or episode.get("flat"):
                    continue
                known_symbol = (
                    str(episode.get("symbol") or "").upper()
                    or event_symbols.get(episode_id, "")
                )
                if known_symbol and known_symbol != market:
                    continue
                if str(episode.get("side") or "") != side:
                    continue
                try:
                    spec = self._event_spec({"episode_id": episode_id})
                except BinanceBridgeError:
                    continue
                candidates.append((
                    float(episode.get("updated_at") or 0),
                    episode_id, episode, spec,
                ))
        if not candidates:
            return False
        _, episode_id, episode, spec = max(candidates, key=lambda item: item[0])
        now = time.monotonic()
        if (self._last_protect_recovery[1] == episode_id
                and now - self._last_protect_recovery[0] < 15):
            return False
        with self._lock:
            for event in self._state.get("events", {}).values():
                if (isinstance(event, dict)
                        and event.get("episode_id") == episode_id
                        and event.get("action") == "protect"
                        and event.get("status") not in _TERMINAL):
                    return False
        self._last_protect_recovery = (now, episode_id)
        self.enqueue(
            "protect", episode_id, side=side, symbol=symbol,
            price=position.get("avg_px"), sl=spec["sl"],
            tp1=spec["tp1"], tp2=spec["tp2"],
            ai_tp=spec.get("ai_tp") or 0.0,
            half_closed=bool(episode.get("half_closed")),
            ai_managed_exit=bool(episode.get("ai_managed_exit")),
        )
        _LOG.warning("币安合约检测到持仓缺少保护单，已排队补挂 %s", episode_id)
        return True

    def _process_event(self, event: dict) -> None:
        for attempt in range(1, 4):
            event["attempts"] = int(event.get("attempts") or 0) + 1
            event["status"] = "submitting"
            event["started_at"] = time.time()
            self._persist_event(event)
            try:
                result = self._dispatch_event(event)
            except Exception as exc:
                text = _safe_error(exc)
                retryable = isinstance(exc, httpx.HTTPError) or (
                    isinstance(exc, BinanceApiError) and exc.transient
                )
                event["last_error"] = text
                if retryable and attempt < 3:
                    event["status"] = "retry"
                    self._persist_event(event)
                    self._update_symbol_status(
                        str(event.get("symbol") or ""), order_error=text,
                    )
                    time.sleep(1.5 * attempt)
                    continue
                event["status"] = "failed"
                event["finished_at"] = time.time()
                self._persist_event(event)
                self._update_symbol_status(
                    str(event.get("symbol") or ""), order_error=text,
                )
                _LOG.warning(
                    "币安合约同步失败 %s %s：%s",
                    event.get("episode_id"), event.get("action"), text,
                )
                return
            if isinstance(result, dict) and result.get("status") == "pending_fill":
                event["status"] = "pending_fill"
                event["result"] = result
                event["next_retry_at"] = time.time() + 3.0
                event["finished_at"] = 0
                event["last_error"] = ""
                self._persist_event(event)
                self._update_symbol_status(
                    str(event.get("symbol") or ""),
                    order_error="",
                    last_order_action=event.get("action") or "",
                    last_sync_ts=time.time(),
                )
                _LOG.info(
                    "币安合约等待入场挂单成交 %s %s",
                    event.get("episode_id"), event.get("action"),
                )
                return
            event["status"] = "done"
            event["result"] = result
            event["finished_at"] = time.time()
            self._persist_event(event)
            self._update_symbol_status(
                str(event.get("symbol") or ""),
                last_order_id=str(event.get("orderId") or ""),
                last_order_action=event.get("action") or "",
                last_sync_ts=time.time(),
                order_error="",
            )
            _LOG.info(
                "币安合约同步完成 %s %s",
                event.get("episode_id"), event.get("action"),
            )
            return

    def _dispatch_event(self, event: dict) -> dict:
        action = event["action"]
        if action == "entry":
            return self._sync_entry(event)
        if action == "cancel_entry":
            return self._sync_cancel_entry(event)
        if action == "open":
            return self._sync_open(event)
        if action == "add":
            return self._sync_add(event)
        if action == "half":
            return self._sync_half(event)
        if action == "close":
            return self._sync_close(event)
        if action == "protect":
            return self._sync_protect(event)
        raise BinanceBridgeError(f"未知同步动作 {action}")

    def _instrument(self, symbol: str) -> dict:
        cached = self._instruments.get(symbol)
        if cached is None:
            cached = self._client.instrument(symbol)
            self._instruments[symbol] = cached
        return cached

    def _episode_state(self, episode_id: str) -> dict:
        with self._lock:
            value = self._state.get("episodes", {}).get(episode_id)
            return dict(value) if isinstance(value, dict) else {}

    def _set_episode_state(self, episode_id: str, **fields) -> dict:
        with self._lock:
            episodes = self._state.setdefault("episodes", {})
            current = dict(episodes.get(episode_id) or {})
            current.update(fields)
            current["updated_at"] = time.time()
            episodes[episode_id] = current
            self._save_state()
            return current

    def _event_spec(self, event: dict) -> dict[str, float]:
        episode = self._episode_state(str(event.get("episode_id") or ""))
        out = {}
        for field in ("sl", "tp1", "tp2", "ai_tp"):
            value = event.get(field)
            if value is None:
                value = episode.get(field)
            try:
                number = float(value)
            except (TypeError, ValueError):
                number = 0.0
            out[field] = number
        ai_exit = self._event_ai_managed_exit(event)
        required = ("sl",) if ai_exit else ("sl", "tp1", "tp2")
        if not all(math.isfinite(out[field]) and out[field] > 0 for field in required):
            raise BinanceBridgeError("币安合约保护单缺少完整的止损/止盈价格")
        if out["ai_tp"] < 0 or not math.isfinite(out["ai_tp"]):
            raise BinanceBridgeError("币安合约保护单的动态止盈价格无效")
        return out

    def _verify_stop_risk(self, entry: float, sl: float, *,
                          context: str = "开仓") -> None:
        limit = float(self.config.get("max_stop_pct") or 0)
        if limit <= 0:
            return
        try:
            entry = float(entry)
            sl = float(sl)
        except (TypeError, ValueError):
            raise BinanceBridgeError("止损风控检查缺少有效入场价或止损价") from None
        if not (math.isfinite(entry) and math.isfinite(sl) and entry > 0 and sl > 0):
            raise BinanceBridgeError("止损风控检查缺少有效入场价或止损价")
        distance = abs(entry - sl) / entry
        if distance > limit + 1e-12:
            raise BinanceBridgeError(
                f"{context}止损距入场 {distance * 100:.2f}% 超过 "
                f"{int(self.config.get('leverage', 1))}x 风控上限 "
                f"{limit * 100:.2f}%，拒绝下单"
            )

    def _clamp_stop_risk(self, entry: float, sl: float, side: str) -> float:
        """市价入场偏离计划价时，把止损收紧到风控上限内。"""
        limit = float(self.config.get("max_stop_pct") or 0)
        if limit <= 0 or entry <= 0:
            return sl
        max_distance = entry * limit
        if side == "buy" and entry - sl > max_distance:
            return entry - max_distance
        if side == "sell" and sl - entry > max_distance:
            return entry + max_distance
        return sl

    def _next_protection_batch(self, event: dict) -> str:
        batch = str(event.get("protection_batch") or "")
        if batch:
            return batch
        seed = f"{event.get('key')}:{time.time_ns()}"
        batch = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:10]
        event["protection_batch"] = batch
        self._persist_event(event)
        return batch

    def _bridge_orders(self, symbol: str) -> list[dict]:
        if hasattr(self._client, "bridge_orders"):
            return self._client.bridge_orders(symbol)
        rows = []
        for row in self._client.open_orders(symbol):
            if not isinstance(row, dict):
                continue
            clid = str(row.get("clientOrderId") or row.get("clientAlgoId") or "")
            if clid.startswith("bnt"):
                item = dict(row)
                item["clientOrderId"] = clid
                item["orderId"] = _order_ref(row)
                rows.append(item)
        return rows

    def _has_full_protection(self, symbol: str) -> bool:
        prefixes = {
            str(row.get("clientOrderId") or "")[:4]
            for row in self._bridge_orders(symbol)
        }
        if "bnts" not in prefixes:
            return False
        if self._symbol_ai_managed_exit(symbol):
            return True
        return "bnt2" in prefixes

    def _verify_open_settings(self, position: dict,
                              event: dict | None = None) -> None:
        episode_id = str((event or {}).get("episode_id") or "")
        symbol = str((event or {}).get("symbol") or self._market).strip().upper()
        target_leverage = int(self._symbol_settings(symbol)["leverage"])
        if episode_id:
            episode = self._episode_state(episode_id)
            try:
                recorded = int(episode.get("leverage"))
            except (TypeError, ValueError):
                recorded = 0
            if recorded > 0:
                target_leverage = recorded
        actual_leverage = position.get("leverage")
        if (actual_leverage is not None
                and abs(float(actual_leverage) - target_leverage) > 1e-9):
            raise BinanceBridgeError(
                f"币安合约实际杠杆 {actual_leverage}x 与目标 {target_leverage}x 不一致"
            )
        margin_type = str(position.get("margin_type") or "").lower()
        if margin_type and margin_type != "cross":
            raise BinanceBridgeError(
                f"币安合约保证金模式 {margin_type} 与目标 cross 不一致"
            )

    def _protect_open_or_close(self, event: dict, position: dict, *,
                               half_closed: bool) -> dict:
        symbol = event["symbol"]
        episode_id = str(event.get("episode_id") or "")
        try:
            self._verify_open_settings(position, event)
            return self._ensure_protection(
                event, position, half_closed=half_closed
            )
        except Exception as exc:
            if not self._has_full_protection(symbol):
                latest = self._client.position(symbol)
                if latest is not None:
                    self._emergency_close(event, latest)
                    self._set_episode_state(
                        episode_id,
                        opened=True,
                        flat=True,
                        protection=None,
                        protection_abort=True,
                    )
            raise BinanceBridgeError(
                f"开仓保护设置失败，已避免继续裸仓：{_safe_error(exc)}"
            ) from exc

    def _wait_position(self, symbol: str, *, expect_side: str | None = None,
                       expect_flat: bool = False, timeout: float = 3.0) -> tuple[dict | None, float | None]:
        deadline = time.monotonic() + timeout
        snapshot = None
        leverage = None
        while True:
            snapshot, leverage = self._client.position_snapshot(symbol)
            if expect_flat and snapshot is None:
                return None, leverage
            if expect_side and snapshot is not None and snapshot["side"] == expect_side:
                return snapshot, leverage
            if time.monotonic() >= deadline:
                return snapshot, leverage
            time.sleep(0.2)

    def _emergency_close(self, event: dict, position: dict) -> None:
        symbol = event["symbol"]
        info = self._instrument(symbol)
        step = info["step_size"]
        quantity = _floor_step(position["quantity"], step)
        if quantity <= 0:
            quantity = position["quantity"]
        size = _fmt_qty(quantity, step)
        exit_side = "sell" if position["side"] == "buy" else "buy"
        hedge = self._client.is_hedge_mode()
        pos_side = None
        if hedge:
            pos_side = position.get("position_side")
            if pos_side not in {"LONG", "SHORT"}:
                pos_side = "LONG" if position["side"] == "buy" else "SHORT"
        clid = (str(event.get("clOrdId") or "bnt")[:30] + "x")
        order = None
        if event.get("liquidation_abort_attempted"):
            order = self._client.get_order(symbol, clid=clid)
        if order is None:
            event["liquidation_abort_attempted"] = True
            self._persist_event(event)
            try:
                order = self._client.place_market_order(
                    symbol, exit_side, size, clid,
                    reduce_only=not hedge, position_side=pos_side,
                )
            except BinanceApiError as exc:
                if "duplicate" in exc.message.lower():
                    order = self._client.get_order(symbol, clid=clid)
                if order is None:
                    raise
        if not order.get("orderId"):
            raise BinanceBridgeError("强平保护平仓单缺少 orderId")
        result = self._client.await_order(
            symbol, order_id=str(order["orderId"]), clid=clid, timeout=6.0
        )
        self._client.cancel_bridge_orders(symbol)
        self._finalize_episode(
            str(event.get("episode_id") or ""), symbol,
            reason="emergency_close",
        )
        return result

    def _verify_liquidation_safety(self, event: dict, position: dict,
                                   sl: float | None = None) -> None:
        if sl in (None, 0):
            sl = self._event_spec(event)["sl"]
        liquidation = position.get("liquidation_price")
        if liquidation is None or float(liquidation) <= 0:
            return
        side = position["side"]
        unsafe = (
            (side == "buy" and float(liquidation) >= float(sl))
            or (side == "sell" and float(liquidation) <= float(sl))
        )
        if not unsafe:
            return
        self._emergency_close(event, position)
        self._set_episode_state(
            str(event.get("episode_id") or ""),
            opened=True,
            open_quantity=str(position["quantity"]),
            flat=True,
            liquidation_abort=True,
            protection=None,
        )
        raise BinanceBridgeError(
            f"币安合约强平价 {liquidation} 位于策略止损 {sl} 之前，已紧急平仓"
        )

    def _place_protection_idempotent(self, event: dict, kind: str, *, side: str,
                                     stop_price: str, clid: str,
                                     close_position: bool,
                                     quantity: str | None = None,
                                     reduce_only: bool = False,
                                     position_side: str | None = None) -> dict:
        symbol = event["symbol"]
        existing = self._client.get_algo_order(symbol, clid=clid)
        if existing is not None:
            status = str(
                existing.get("algoStatus") or existing.get("status") or ""
            ).upper()
            if status in {"NEW", "TRIGGERED"}:
                return existing
            raise BinanceBridgeError(f"保护单 {clid} 已处于 {status or 'unknown'} 状态")
        try:
            if kind == "sl":
                return self._client.place_stop_market(
                    symbol, side, stop_price, clid,
                    close_position=close_position, quantity=quantity,
                    reduce_only=reduce_only, position_side=position_side,
                )
            return self._client.place_take_profit_market(
                symbol, side, stop_price, clid,
                close_position=close_position, quantity=quantity,
                reduce_only=reduce_only, position_side=position_side,
            )
        except BinanceApiError as exc:
            if "duplicate" in exc.message.lower():
                found = self._client.get_algo_order(symbol, clid=clid)
                if found is not None:
                    return found
            raise

    def _episode_ai_managed_exit(self, episode_id: str) -> bool:
        if not episode_id:
            return False
        return bool(self._episode_state(episode_id).get("ai_managed_exit"))

    def _symbol_ai_managed_exit(self, symbol: str) -> bool:
        episodes = self._state.get("episodes") or {}
        target = str(symbol or "").upper()
        for episode in episodes.values():
            if not isinstance(episode, dict) or episode.get("flat"):
                continue
            ep_symbol = str(episode.get("symbol") or "").upper()
            if ep_symbol and target and ep_symbol != target:
                continue
            if episode.get("ai_managed_exit"):
                return True
        return False

    def _event_ai_managed_exit(self, event: dict | None) -> bool:
        if event is not None and event.get("ai_managed_exit") is not None:
            return bool(event.get("ai_managed_exit"))
        return self._episode_ai_managed_exit(str((event or {}).get("episode_id") or ""))

    def _ensure_protection(self, event: dict, position: dict, *,
                           half_closed: bool) -> dict:
        symbol = event["symbol"]
        spec = self._event_spec(event)
        ai_exit = self._event_ai_managed_exit(event)
        info = self._instrument(symbol)
        tick = info["tick_size"]
        step = info["step_size"]
        minimum = info["min_qty"]
        side = position["side"]
        avg_px = float(position["avg_px"])
        sl, tp1, tp2, ai_tp = spec["sl"], spec["tp1"], spec["tp2"], spec["ai_tp"]
        if ai_exit:
            valid = (sl < avg_px) if side == "buy" else (sl > avg_px)
            if ai_tp > 0:
                valid = valid and (
                    ai_tp > avg_px if side == "buy" else ai_tp < avg_px
                )
        else:
            if side == "buy":
                valid = sl < avg_px < tp1 <= tp2
            else:
                valid = sl > avg_px > tp1 >= tp2
        if not valid:
            raise BinanceBridgeError(
                f"止损/止盈方向与持仓不一致：side={side} avg={avg_px} sl={sl} tp1={tp1} tp2={tp2}"
            )
        batch = self._next_protection_batch(event)
        hedge = self._client.is_hedge_mode()
        pos_side = None
        if hedge:
            pos_side = position.get("position_side")
            if pos_side not in {"LONG", "SHORT"}:
                pos_side = "LONG" if side == "buy" else "SHORT"
        exit_side = "sell" if side == "buy" else "buy"
        existing_orders = self._bridge_orders(symbol)

        def active_rows(prefix: str) -> list[dict]:
            return [
                row for row in existing_orders
                if str(row.get("clientOrderId") or "").startswith(prefix)
                and str(
                    row.get("algoStatus") or row.get("status") or ""
                ).upper() == "NEW"
            ]

        def matches(row: dict, order_type: str, price_text: str,
                    close_position: bool, qty_text: str | None = None) -> bool:
            row_type = str(row.get("orderType") or row.get("type") or "").upper()
            if row_type != order_type:
                return False
            if str(row.get("side") or "").upper() != exit_side.upper():
                return False
            trigger = (
                row.get("triggerPrice")
                if row.get("triggerPrice") is not None
                else row.get("stopPrice")
            )
            if _fmt_price(trigger, tick) != price_text:
                return False
            if bool(row.get("closePosition")) != bool(close_position):
                return False
            if not close_position and qty_text is not None:
                if _fmt_qty(_decimal(row.get("quantity")), step) != qty_text:
                    return False
            return True

        def choose(prefix: str, order_type: str, price_text: str,
                   close_position: bool, qty_text: str | None = None) -> dict | None:
            rows = [
                row for row in active_rows(prefix)
                if matches(row, order_type, price_text, close_position, qty_text)
            ]
            if not rows:
                return None
            return max(rows, key=lambda row: float(row.get("createTime") or 0))

        def latest(prefix: str) -> dict | None:
            rows = active_rows(prefix)
            if not rows:
                return None
            return max(rows, key=lambda row: float(row.get("createTime") or 0))

        def restore(row: dict) -> dict:
            old_clid = str(row.get("clientOrderId") or "")
            old_type = str(row.get("orderType") or row.get("type") or "").upper()
            old_trigger = (
                row.get("triggerPrice")
                if row.get("triggerPrice") is not None
                else row.get("stopPrice")
            )
            old_side = str(row.get("side") or exit_side)
            old_close = bool(row.get("closePosition"))
            old_qty = str(row.get("quantity") or "") or None
            old_reduce = bool(row.get("reduceOnly"))
            old_pos_side = row.get("positionSide")
            if old_type == "STOP_MARKET":
                return self._client.place_stop_market(
                    symbol, old_side, str(old_trigger), old_clid,
                    close_position=old_close,
                    quantity=None if old_close else old_qty,
                    reduce_only=old_reduce and not old_close,
                    position_side=old_pos_side,
                )
            return self._client.place_take_profit_market(
                symbol, old_side, str(old_trigger), old_clid,
                close_position=old_close,
                quantity=None if old_close else old_qty,
                reduce_only=old_reduce and not old_close,
                position_side=old_pos_side,
            )

        def ensure_one(kind: str, prefix: str, order_type: str, price_text: str,
                       close_position: bool, qty_text: str | None = None,
                       quantity_arg: str | None = None,
                       reduce_only: bool = False) -> dict:
            reused = choose(
                prefix, order_type, price_text, close_position, qty_text
            )
            if reused is not None:
                return reused
            old = latest(prefix)
            if old is not None:
                self._client.cancel_bridge_orders(symbol, prefixes=(prefix,))
            try:
                return self._place_protection_idempotent(
                    event, kind, side=exit_side, stop_price=price_text,
                    clid=prefix + batch, close_position=close_position,
                    quantity=quantity_arg, reduce_only=reduce_only,
                    position_side=pos_side,
                )
            except Exception as exc:
                new_clid = prefix + batch
                try:
                    found = self._client.get_algo_order(symbol, clid=new_clid)
                except Exception:
                    found = None
                if found is not None and str(
                        found.get("algoStatus") or found.get("status") or ""
                ).upper() in {"NEW", "TRIGGERED"}:
                    return found
                if old is not None:
                    try:
                        restore(old)
                    except Exception as restore_exc:
                        raise BinanceBridgeError(
                            f"新保护单失败且旧保护单恢复失败："
                            f"{_safe_error(exc)} / {_safe_error(restore_exc)}"
                        ) from exc
                raise

        sl_order = ensure_one(
            "sl", "bnts", "STOP_MARKET", _fmt_price(sl, tick),
            close_position=True,
        )
        tp2_order = None
        if ai_exit:
            if ai_tp > 0:
                tp2_order = ensure_one(
                    "tp", "bnt2", "TAKE_PROFIT_MARKET",
                    _fmt_price(ai_tp, tick), close_position=True,
                )
        else:
            # 兼容旧模式：TP1 命中即全平，只保留一张覆盖全仓的止盈保护单。
            tp2_price_text = _fmt_price(tp1, tick)
            tp2_order = ensure_one(
                "tp", "bnt2", "TAKE_PROFIT_MARKET", tp2_price_text,
                close_position=True,
            )
        tp1_order = None
        protection = {
            "batch": batch,
            "sl_order_id": _order_ref(sl_order),
            "tp1_order_id": _order_ref(tp1_order) if tp1_order else "",
            "tp2_order_id": _order_ref(tp2_order),
            "sl": sl,
            "tp1": tp1,
            "tp2": tp1,
            "ai_tp": ai_tp,
            "half_closed": False,
        }
        keep_ids = {
            protection["sl_order_id"],
            protection["tp1_order_id"],
            protection["tp2_order_id"],
        }
        self._client.cancel_bridge_orders(
            symbol,
            keep_order_ids=keep_ids,
            prefixes=("bnts", "bnt1", "bnt2"),
        )
        self._update_symbol_status(
            symbol,
            sl_order_id=protection["sl_order_id"],
            tp1_order_id=protection["tp1_order_id"],
            tp2_order_id=protection["tp2_order_id"],
            protection_state=(
                ("active" if tp2_order else "sl_only")
                if ai_exit
                else ("active" if (tp1_order or tp2_order) else "sl_only")
            ),
            protection_ok=(bool(sl_order) if ai_exit
                           else bool(sl_order and (tp1_order or tp2_order))),
        )
        episode_id = str(event.get("episode_id") or "")
        episode = self._episode_state(episode_id)
        episode_fields = {
            "opened": True,
            "symbol": symbol,
            "side": position["side"],
            "sl": sl,
            "tp1": tp1,
            "tp2": tp1,
            "ai_tp": ai_tp,
            "half_closed": False,
            "ai_managed_exit": ai_exit,
            "protection": protection,
        }
        if not half_closed and not episode.get("open_quantity"):
            episode_fields["open_quantity"] = str(position["quantity"])
        self._set_episode_state(episode_id, **episode_fields)
        return protection

    def _target_quantity(self, symbol: str, price: float,
                         plan: dict | None = None) -> tuple[Decimal, Decimal]:
        info = self._instrument(symbol)
        step = info["step_size"]
        minimum = info["min_qty"]
        min_notional = info["min_notional"]
        if price <= 0 or step <= 0:
            raise BinanceBridgeError("币安合约规格或价格无效")
        plan = plan or self._margin_plan(symbol)
        margin = Decimal(str(plan.get("effective_margin_usdt") or 0))
        if margin <= 0:
            raise BinanceBridgeError("可用余额不足以覆盖手续费预留和单笔保证金")
        leverage = self._symbol_settings(symbol)["leverage"]
        target_notional = margin * Decimal(str(leverage))
        order_price = Decimal(str(price))
        raw = target_notional / order_price
        quantity = _floor_step(raw, step)

        # 数量向下取整可能把 21 USDT 的目标压到交易所最小名义价值以下。
        # 此时向上补到同时满足最小数量和最小名义价值的最小步长，不取消信号。
        required_quantity = max(
            _ceil_step(minimum, step),
            _ceil_step(min_notional / order_price, step),
        )
        if quantity <= 0 and required_quantity <= 0:
            raise BinanceBridgeError(
                f"目标名义价值 {target_notional} USDT 无法生成有效下单数量"
            )
        quantity = max(quantity, required_quantity)
        info_max = info.get("max_qty")
        if info_max is not None and quantity > info_max:
            raise BinanceBridgeError(
                f"满足最小名义价值 {min_notional} USDT 所需数量 {quantity} 超过最大下单量 {info_max}"
            )

        actual_notional = quantity * order_price
        available = plan.get("available_usdt")
        if available is not None:
            reserve = _decimal(plan.get("margin_fee_reserve_usdt"), "0")
            usable = max(Decimal("0"), _decimal(available, "0") - reserve)
            required_margin = actual_notional / Decimal(str(leverage))
            if required_margin > usable:
                raise BinanceBridgeError(
                    f"按最小名义价值取整后需保证金 {required_margin:.2f} USDT，"
                    f"超过可用余额扣除手续费预留后的 {usable:.2f} USDT"
                )
        return quantity, target_notional

    def _submit_and_wait(self, event: dict, *, side: str, quantity: str,
                         reduce_only: bool, position_side: str | None) -> dict:
        symbol = event["symbol"]
        clid = event["clOrdId"]
        order = None
        if event.get("attempted"):
            order = self._client.get_order(symbol, clid=clid)
        if order is None:
            event["attempted"] = True
            self._persist_event(event)
            try:
                order = self._client.place_market_order(
                    symbol, side, quantity, clid,
                    reduce_only=reduce_only, position_side=position_side,
                )
            except BinanceApiError as exc:
                if "duplicate" in exc.message.lower():
                    order = self._client.get_order(symbol, clid=clid)
                if order is None:
                    raise
        order_id = str(order.get("orderId") or event.get("orderId") or "")
        if not order_id:
            raise BinanceBridgeError("币安合约订单缺少 orderId")
        event["orderId"] = order_id
        event["order_side"] = side
        event["order_size"] = quantity
        event["reduce_only"] = bool(reduce_only)
        event["status"] = "submitted"
        self._persist_event(event)
        return self._client.await_order(symbol, order_id=order_id, clid=clid, timeout=10.0)

    def _sync_entry(self, event: dict) -> dict:
        symbol = event["symbol"]
        side = event.get("side")
        kind = str(event.get("kind") or "").lower()
        if side not in {"buy", "sell"}:
            raise BinanceBridgeError("入场挂单方向无效")
        if kind not in {"limit", "stop", "market"}:
            raise BinanceBridgeError("入场挂单类型无效")
        try:
            raw_entry = event.get("signal_price") if kind == "market" else event.get("entry")
            entry = float(raw_entry or 0)
        except (TypeError, ValueError):
            entry = 0.0
        if not math.isfinite(entry) or entry <= 0:
            raise BinanceBridgeError("入场挂单缺少有效触发价")
        spec = self._event_spec(event)
        episode_id = str(event.get("episode_id") or "")
        episode = self._episode_state(episode_id)
        self._ensure_episode_income_baseline(episode_id, symbol)
        if episode.get("flat"):
            self._client.cancel_bridge_orders(symbol, prefixes=("bntE",))
            return {
                "status": "already_flat",
                "note": "该局在币安合约已结束，未重复提交入场挂单",
            }
        bridge_units = int(episode.get("bridge_units") or 0)
        clid = event["clOrdId"]
        existing = self._client.get_order(symbol, clid=clid)
        if existing is not None:
            status = str(existing.get("status") or "").upper()
            if status in _ORDER_TERMINAL:
                raise BinanceBridgeError(
                    f"币安合约入场挂单已处于 {status} 状态，不能重复提交"
                )
            return {
                "status": "pending",
                "order_id": str(existing.get("orderId") or ""),
                "quantity": str(existing.get("origQty") or ""),
                "entry": entry,
                "note": "入场挂单已在币安合约等待成交",
            }
        position = self._client.position(symbol)
        requested_units = int(event.get("units") or 0)
        is_add = False
        if position is not None:
            if position["side"] != side:
                raise BinanceBridgeError("币安合约已有反向持仓，拒绝叠加反向入场单")
            if not bridge_units:
                bridge_units = 1
            if not requested_units:
                requested_units = bridge_units + 1
            if requested_units <= bridge_units:
                protection = self._protect_open_or_close(
                    event, position, half_closed=False
                )
                return {
                    "status": "already_open",
                    "quantity": float(position["quantity"]),
                    "note": "币安合约已有同向持仓，未重复挂入场单",
                    "protection": protection,
                }
            is_add = True
        else:
            requested_units = 1
        if kind == "stop" and not event.get("wait_only"):
            try:
                live_px = float(self._client.price(symbol) or 0)
            except Exception:
                live_px = 0.0
            if live_px > 0 and (
                (side == "buy" and live_px >= entry)
                or (side == "sell" and live_px <= entry)
            ):
                kind = "market"
                entry = live_px
                event["kind"] = kind
                event["entry"] = entry
                event["market_fallback_reason"] = "突破价已到，转为立即市价入场"
        clamped_sl = self._clamp_stop_risk(entry, spec["sl"], side)
        if abs(clamped_sl - spec["sl"]) > 1e-12:
            spec["sl"] = clamped_sl
            event["sl"] = clamped_sl
            event["stop_risk_clamped_reason"] = "市价入场价变化，止损已收紧至风控上限内"
        self._verify_stop_risk(
            entry, spec["sl"],
            context="同向加仓挂单" if is_add else "入场挂单",
        )
        if is_add:
            target_leverage = self._episode_leverage(
                episode_id, position=position, symbol=symbol
            )
        else:
            target_leverage = self._desired_next_leverage(symbol)
        self._client.set_cross_margin(symbol)
        actual_leverage = self._client.ensure_leverage(symbol, target_leverage)
        if (not is_add
                and self._symbol_settings(symbol)["leverage"] != target_leverage):
            self._persist_symbol_config_updates(
                symbol, leverage=target_leverage, next_leverage=target_leverage
            )
            self._sync_active_leverage_to_status(
                target_leverage, symbol=symbol,
                account_leverage=int(actual_leverage),
            )
        plan = self._margin_plan(symbol)
        fixed_margin = event.get("margin_override_usdt")
        if fixed_margin:
            try:
                fixed = _decimal(fixed_margin, "0")
                available = _decimal(plan.get("available_usdt"), "0")
                reserve = _decimal(plan.get("margin_fee_reserve_usdt"), "0")
                effective = max(Decimal("0"), fixed)
                capped = False
                if plan.get("available_usdt") is not None:
                    usable = max(Decimal("0"), available - reserve)
                    if usable < effective:
                        effective = usable
                        capped = True
                effective = effective.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
                plan = dict(plan)
                plan["planned_margin_usdt"] = float(fixed)
                plan["effective_margin_usdt"] = float(effective)
                plan["margin_capped_by_available"] = capped
            except Exception:
                pass
        info = self._instrument(symbol)
        tick = info["tick_size"]
        quantity, target_notional = self._target_quantity(symbol, entry, plan=plan)
        size = _fmt_qty(quantity, info["step_size"])
        price_text = _fmt_price(entry, tick)
        self._client.cancel_bridge_orders(symbol, prefixes=("bntE",))
        hedge = self._client.is_hedge_mode()
        position_side = (
            ("LONG" if side == "buy" else "SHORT") if hedge else None
        )
        try:
            if kind == "market":
                order = self._client.place_market_order(
                    symbol, side, size, clid,
                    reduce_only=False, position_side=position_side,
                )
            else:
                order = self._client.place_entry_order(
                    symbol, side, size, price_text, kind, clid,
                    position_side=position_side,
                )
        except BinanceApiError as exc:
            if kind != "stop" or str(exc.code) != "-2021":
                raise
            if event.get("wait_only"):
                raise BinanceBridgeError(
                    "复投挂单价在提交前已被行情越过；不会转为市价，等待下一次 AI 判断"
                ) from exc
            live_px = float(self._client.price(symbol) or 0)
            if live_px <= 0:
                raise
            kind = "market"
            entry = live_px
            clamped_sl = self._clamp_stop_risk(entry, spec["sl"], side)
            if abs(clamped_sl - spec["sl"]) > 1e-12:
                spec["sl"] = clamped_sl
                event["sl"] = clamped_sl
                event["stop_risk_clamped_reason"] = "市价兜底价变化，止损已收紧至风控上限内"
            self._verify_stop_risk(
                entry, spec["sl"],
                context="同向加仓挂单" if is_add else "入场挂单",
            )
            quantity, target_notional = self._target_quantity(symbol, entry, plan=plan)
            size = _fmt_qty(quantity, info["step_size"])
            price_text = _fmt_price(entry, tick)
            event["kind"] = kind
            event["entry"] = entry
            event["market_fallback_reason"] = "币安 -2021：突破价已触发，改为立即市价入场"
            order = self._client.place_market_order(
                symbol, side, size, clid,
                reduce_only=False, position_side=position_side,
            )
        order_id = str(_order_ref(order) or "")
        event["orderId"] = order_id
        event["order_side"] = side
        event["order_size"] = size
        event["entry_price"] = float(price_text)
        event["margin_usdt"] = float(plan["effective_margin_usdt"])
        event["target_notional_usdt"] = float(target_notional)
        event["order_kind"] = kind
        self._persist_event(event)
        self._set_episode_state(
            episode_id,
            symbol=symbol,
            side=side,
            leverage=target_leverage,
            sl=spec["sl"],
            tp1=spec["tp1"],
            tp2=spec["tp2"],
            ai_managed_exit=bool(event.get("ai_managed_exit")),
            entry_order_id=order_id,
            entry_order_clid=clid,
            entry_order_price=float(price_text),
            entry_order_kind=kind,
            entry_order_status="NEW",
            entry_is_add=is_add,
            entry_target_units=requested_units,
            entry_base_quantity=(
                str(position["quantity"]) if is_add and position is not None else "0"
            ),
            open_quantity=(
                str(position["quantity"])
                if is_add and position is not None
                else str(episode.get("open_quantity") or "")
            ),
            opened=bool(episode.get("opened") or is_add),
        )
        return {
            "status": "pending",
            "order_id": order_id,
            "quantity": size,
            "entry": float(price_text),
            "margin_usdt": float(plan["effective_margin_usdt"]),
            "target_notional_usdt": float(target_notional),
            "units": requested_units,
            "note": (
                "同向加仓挂单已提交币安合约，等待触价成交"
                if is_add else "入场挂单已提交币安合约，等待触价成交"
            ),
        }

    def _sync_cancel_entry(self, event: dict) -> dict:
        symbol = event["symbol"]
        episode_id = str(event.get("episode_id") or "")
        episode = self._episode_state(episode_id)
        requested_units = int(event.get("units") or 1)
        canceled = self._client.cancel_bridge_orders(symbol, prefixes=("bntE",))
        position = self._client.position(symbol)
        expected_side = event.get("side")
        if (position is not None and requested_units > 1
                and bool(episode.get("entry_is_add"))
                and (not expected_side or position["side"] == expected_side)):
            base_qty = _decimal(episode.get("entry_base_quantity"), "0")
            current_qty = _decimal(position["quantity"], "0")
            if base_qty > 0 and current_qty > base_qty:
                info = self._instrument(symbol)
                reduce_qty = _floor_step(current_qty - base_qty, info["step_size"])
                if reduce_qty <= 0:
                    raise BinanceBridgeError("取消加仓时待减数量低于合约最小步长")
                exit_side = "sell" if position["side"] == "buy" else "buy"
                hedge = self._client.is_hedge_mode()
                position_side = position.get("position_side") if hedge else None
                if hedge and position_side not in {"LONG", "SHORT"}:
                    position_side = "LONG" if position["side"] == "buy" else "SHORT"
                order = self._client.place_market_order(
                    symbol, exit_side, _fmt_qty(reduce_qty, info["step_size"]),
                    event["clOrdId"],
                    reduce_only=not hedge, position_side=position_side,
                )
                self._client.await_order(
                    symbol, order_id=str(order.get("orderId") or ""),
                    clid=event["clOrdId"], timeout=10.0,
                )
                remaining = self._client.position(symbol)
                if remaining is None:
                    self._set_episode_state(
                        episode_id, opened=True, flat=True, protection=None,
                        entry_is_add=False, entry_order_status="CANCELED_AFTER_FILL",
                    )
                    return {
                        "status": "closed_filled_entry",
                        "canceled": canceled,
                        "note": "取消加仓单时已成交部分超过原仓位，剩余仓位已平",
                    }
                protection = self._protect_open_or_close(
                    event, remaining, half_closed=bool(event.get("half_closed"))
                )
                self._set_episode_state(
                    episode_id,
                    opened=True,
                    open_quantity=str(remaining["quantity"]),
                    entry_is_add=False,
                    entry_order_status="CANCELED_AFTER_FILL",
                    entry_order_id="",
                    entry_order_clid="",
                    protection=protection,
                )
                return {
                    "status": "reduced_filled_entry",
                    "canceled": canceled,
                    "closed_quantity": float(reduce_qty),
                    "remaining_quantity": float(remaining["quantity"]),
                    "protection": protection,
                    "note": "取消加仓信号前挂单已成交，已只减掉新增批次并恢复原仓位保护单",
                }
            self._set_episode_state(
                episode_id, entry_is_add=False, entry_order_status="CANCELED",
                entry_order_id="", entry_order_clid="",
            )
            return {
                "status": "canceled",
                "canceled": canceled,
                "note": "币安合约同向加仓挂单已撤销",
            }
        if position is not None and (
                not expected_side or position["side"] == expected_side):
            closed_order = self._emergency_close(event, position)
            avg_px = None
            if isinstance(closed_order, dict):
                try:
                    parsed = float(closed_order.get("avgPrice") or 0)
                    if math.isfinite(parsed) and parsed > 0:
                        avg_px = parsed
                except (TypeError, ValueError):
                    pass
            self._set_episode_state(
                episode_id,
                opened=True,
                flat=True,
                protection=None,
                entry_order_status="CANCELED_AFTER_FILL",
            )
            return {
                "status": "closed_filled_entry",
                "canceled": canceled,
                "avg_px": avg_px,
                "note": "取消信号前入场挂单已成交，已同步市价平仓",
            }
        self._set_episode_state(
            episode_id,
            entry_order_status="CANCELED",
            entry_order_id="",
            entry_order_clid="",
        )
        return {
            "status": "canceled",
            "canceled": canceled,
            "note": "币安合约入场挂单已撤销",
        }

    def _sync_open(self, event: dict) -> dict:
        symbol = event["symbol"]
        episode_id = str(event.get("episode_id") or "")
        expected_side = event.get("side")
        if expected_side not in {"buy", "sell"}:
            raise BinanceBridgeError("开仓方向无效")
        spec = self._event_spec(event)
        self._ensure_episode_income_baseline(episode_id, symbol)
        position = self._client.position(symbol)
        if position is not None:
            if position["side"] == expected_side:
                episode = self._episode_state(episode_id)
                if not episode.get("leverage"):
                    self._set_episode_state(
                        episode_id,
                        leverage=self._symbol_settings(symbol)["leverage"],
                    )
                self._verify_liquidation_safety(event, position, spec["sl"])
                protection = self._protect_open_or_close(
                    event, position, half_closed=bool(event.get("half_closed"))
                )
                episode = self._episode_state(episode_id)
                if not episode.get("bridge_units"):
                    self._set_episode_state(
                        episode_id, bridge_units=1, units=1,
                        leverage=episode.get("leverage"),
                    )
                return {
                    "status": "already_open",
                    "quantity": float(position["quantity"]),
                    "note": "币安合约已有同向持仓，未重复开仓",
                    "protection": protection,
                }
            raise BinanceBridgeError("币安合约已有反向持仓，拒绝重复/反向叠加")
        episode = self._episode_state(episode_id)
        if episode.get("opened"):
            self._client.cancel_bridge_orders(symbol)
            return {
                "status": "already_managed_flat",
                "note": "该局已在币安合约开过仓，当前为空仓，未自动重开",
            }
        if episode.get("flat"):
            self._client.cancel_bridge_orders(symbol, prefixes=("bntE",))
            return {
                "status": "already_flat",
                "note": "该局在币安合约已结束，未追补开仓",
            }
        entry_status = self._pending_entry_status(symbol, episode, expected_side)
        if entry_status:
            self._set_episode_state(episode_id, entry_order_status=entry_status)
            return {
                "status": "pending_fill",
                "entry_order_status": entry_status,
                "note": "币安入场挂单尚未成交，等待成交后自动补挂止损/止盈",
            }
        self._client.cancel_bridge_orders(symbol, prefixes=("bntE",))
        target_leverage = self._desired_next_leverage(symbol)
        self._client.set_cross_margin(symbol)
        actual_leverage = self._client.ensure_leverage(symbol, target_leverage)
        if self._symbol_settings(symbol)["leverage"] != target_leverage:
            self._persist_symbol_config_updates(
                symbol, leverage=target_leverage, next_leverage=target_leverage
            )
            self._sync_active_leverage_to_status(
                target_leverage, symbol=symbol,
                account_leverage=int(actual_leverage),
            )
        price = self._client.price(symbol)
        self._verify_stop_risk(price, spec["sl"], context="开仓")
        plan = self._margin_plan(symbol)
        quantity, target_notional = self._target_quantity(symbol, price, plan=plan)
        info = self._instrument(symbol)
        size = _fmt_qty(quantity, info["step_size"])
        event["quantity"] = size
        event["margin_usdt"] = float(plan["effective_margin_usdt"])
        event["target_notional_usdt"] = float(target_notional)
        event["price_at_submit"] = price
        hedge = self._client.is_hedge_mode()
        position_side = ("LONG" if expected_side == "buy" else "SHORT") if hedge else None
        order = self._submit_and_wait(
            event, side=expected_side, quantity=size,
            reduce_only=False, position_side=position_side,
        )
        filled, _ = self._wait_position(symbol, expect_side=expected_side, timeout=3.0)
        if filled is None:
            raise BinanceBridgeError("开仓订单成交后币安合约未显示持仓")
        self._set_episode_state(
            episode_id,
            opened=True,
            symbol=symbol,
            open_quantity=str(filled["quantity"]),
            side=filled["side"],
            leverage=target_leverage,
            entry_price=filled["avg_px"],
            bridge_units=1,
            units=1,
            ai_managed_exit=bool(event.get("ai_managed_exit")),
        )
        self._verify_liquidation_safety(event, filled, spec["sl"])
        protection = self._protect_open_or_close(
            event, filled, half_closed=False
        )
        return {
            "status": "filled",
            "quantity": size,
            "filled_quantity": float(filled["quantity"]),
            "margin_usdt": float(plan["effective_margin_usdt"]),
            "target_notional_usdt": float(target_notional),
            "avg_px": filled.get("avg_px") or order.get("avgPrice"),
            "liquidation_price": filled.get("liquidation_price"),
            "protection": protection,
        }

    def _pending_entry_status(self, symbol: str, episode: dict,
                              expected_side: str) -> str:
        """检查本局币安入场挂单是否仍未成交。

        策略本地按 K 线模拟成交，币安测试网撮合可能稍晚。此时不能撤掉
        入场单并改成市价重开，否则容易产生重复仓位/仓位模式冲突且缺失保护单。
        """
        clid = str(episode.get("entry_order_clid") or "")
        if clid:
            try:
                row = self._client.get_order(symbol, clid=clid)
            except BinanceApiError:
                row = None
            if isinstance(row, dict):
                status = str(row.get("algoStatus") or row.get("status") or "").upper()
                if status in {"NEW", "TRIGGERED", "PARTIALLY_FILLED",
                              "FINISHED", "FILLED"}:
                    return status
        expected = (expected_side or "").upper()
        for row in self._bridge_orders(symbol):
            row_clid = str(row.get("clientOrderId") or "")
            if not _is_entry_clid(row_clid):
                continue
            row_side = str(row.get("side") or "").upper()
            if expected and row_side and row_side != expected:
                continue
            status = str(row.get("algoStatus") or row.get("status") or "").upper()
            if status in {"NEW", "TRIGGERED", "PARTIALLY_FILLED"}:
                return status
        return ""

    def _sync_add(self, event: dict) -> dict:
        symbol = event["symbol"]
        episode_id = str(event.get("episode_id") or "")
        expected_side = event.get("side")
        if expected_side not in {"buy", "sell"}:
            raise BinanceBridgeError("加仓方向无效")
        spec = self._event_spec(event)
        self._ensure_episode_income_baseline(episode_id, symbol)
        episode = self._episode_state(episode_id)
        bridge_units = int(episode.get("bridge_units") or (1 if episode.get("opened") else 0))
        target_units = int(event.get("units") or (bridge_units + 1))
        if bridge_units >= target_units:
            return {
                "status": "already_added",
                "units": bridge_units,
                "note": "该同向加仓已在币安合约同步",
            }
        position = self._client.position(symbol)
        if position is None:
            raise BinanceBridgeError("同向加仓失败：币安合约当前无持仓")
        if position["side"] != expected_side:
            raise BinanceBridgeError(
                f"本地加仓方向 {expected_side} 与币安持仓方向 {position['side']} 不一致"
            )
        current_leverage = self._episode_leverage(
            episode_id, position=position, symbol=symbol
        )
        recorded_qty = _decimal(episode.get("open_quantity"), "0")
        before_qty = _decimal(position["quantity"], "0")
        if recorded_qty > 0 and before_qty > recorded_qty:
            self._client.cancel_bridge_orders(symbol, prefixes=("bntE",))
            self._set_episode_state(
                episode_id,
                opened=True,
                open_quantity=str(before_qty),
                bridge_units=target_units,
                units=target_units,
                side=position["side"],
                leverage=current_leverage,
                entry_price=position["avg_px"],
            )
            self._verify_liquidation_safety(event, position, spec["sl"])
            protection = self._protect_open_or_close(
                event, position, half_closed=bool(event.get("half_closed"))
            )
            return {
                "status": "already_filled_entry",
                "units": target_units,
                "filled_quantity": float(before_qty),
                "avg_px": position["avg_px"],
                "protection": protection,
                "note": "币安入场挂单已成交，未重复市价加仓",
            }
        self._client.set_cross_margin(symbol)
        target_leverage = current_leverage
        self._client.ensure_leverage(symbol, target_leverage)
        self._client.cancel_bridge_orders(symbol, prefixes=("bntE",))
        latest_position = self._client.position(symbol)
        if latest_position is not None and latest_position["side"] == expected_side:
            latest_qty = _decimal(latest_position["quantity"], "0")
            if recorded_qty > 0 and latest_qty > recorded_qty:
                self._set_episode_state(
                    episode_id,
                    opened=True,
                    open_quantity=str(latest_qty),
                    bridge_units=target_units,
                    units=target_units,
                    side=latest_position["side"],
                    leverage=target_leverage,
                    entry_price=latest_position["avg_px"],
                )
                self._verify_liquidation_safety(event, latest_position, spec["sl"])
                protection = self._protect_open_or_close(
                    event, latest_position,
                    half_closed=bool(event.get("half_closed")),
                )
                return {
                    "status": "already_filled_entry",
                    "units": target_units,
                    "filled_quantity": float(latest_qty),
                    "avg_px": latest_position["avg_px"],
                    "protection": protection,
                    "note": "撤掉未成交挂单前已检测到加仓成交，未重复市价加仓",
                }
            before_qty = latest_qty
        price = self._client.price(symbol)
        self._verify_stop_risk(price, spec["sl"], context="同向加仓")
        plan = self._margin_plan(symbol)
        quantity, target_notional = self._target_quantity(symbol, price, plan=plan)
        info = self._instrument(symbol)
        size = _fmt_qty(quantity, info["step_size"])
        event["quantity"] = size
        event["margin_usdt"] = float(plan["effective_margin_usdt"])
        event["target_notional_usdt"] = float(target_notional)
        event["price_at_submit"] = price
        hedge = self._client.is_hedge_mode()
        position_side = (
            ("LONG" if expected_side == "buy" else "SHORT") if hedge else None
        )
        order = self._submit_and_wait(
            event, side=expected_side, quantity=size,
            reduce_only=False, position_side=position_side,
        )
        filled = None
        deadline = time.monotonic() + 3.0
        while True:
            filled, _ = self._client.position_snapshot(symbol)
            if (filled is not None and filled["side"] == expected_side
                    and _decimal(filled["quantity"], "0") > before_qty):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if filled is None:
            raise BinanceBridgeError("加仓订单成交后币安合约未显示持仓")
        after_qty = _decimal(filled["quantity"], "0")
        if after_qty <= before_qty and recorded_qty > 0 and after_qty > recorded_qty:
            filled = dict(filled, quantity=after_qty)
        elif after_qty <= before_qty:
            raise BinanceBridgeError("加仓订单成交后币安合约持仓数量未增加")
        self._set_episode_state(
            episode_id,
            opened=True,
            open_quantity=str(after_qty),
            bridge_units=target_units,
            units=target_units,
            side=filled["side"],
            leverage=target_leverage,
            entry_price=filled["avg_px"],
        )
        self._verify_liquidation_safety(event, filled, spec["sl"])
        protection = self._protect_open_or_close(
            event, filled, half_closed=bool(event.get("half_closed"))
        )
        return {
            "status": "added",
            "quantity": size,
            "filled_quantity": float(after_qty),
            "margin_usdt": float(plan["effective_margin_usdt"]),
            "target_notional_usdt": float(target_notional),
            "units": target_units,
            "avg_px": filled.get("avg_px") or order.get("avgPrice"),
            "liquidation_price": filled.get("liquidation_price"),
            "protection": protection,
        }

    def _sync_protect(self, event: dict) -> dict:
        symbol = event["symbol"]
        episode_id = str(event.get("episode_id") or "")
        position, _ = self._client.position_snapshot(symbol)
        if position is None:
            episode = self._episode_state(episode_id)
            if not episode.get("flat"):
                entry_status = self._pending_entry_status(
                    symbol, episode, str(event.get("side") or "")
                )
                if entry_status:
                    return {
                        "status": "pending_fill",
                        "entry_order_status": entry_status,
                        "note": "币安入场挂单尚未成交，等待成交后更新保护单",
                    }
            self._client.cancel_bridge_orders(symbol)
            self._finalize_episode(episode_id, symbol, reason="protect_flat")
            self._set_episode_state(episode_id, flat=True, protection=None)
            return {"status": "already_flat", "note": "币安合约当前无持仓"}
        expected_side = event.get("side")
        if expected_side and position["side"] != expected_side:
            raise BinanceBridgeError(
                f"本地持仓方向 {expected_side} 与币安合约持仓方向 {position['side']} 不一致"
            )
        self._verify_liquidation_safety(event, position)
        half_closed = bool(event.get("half_closed"))
        episode = self._episode_state(episode_id)
        try:
            open_qty = Decimal(str(episode.get("open_quantity") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            open_qty = Decimal("0")
        if (not half_closed and open_qty > 0
                and position["quantity"] <= open_qty * Decimal("0.6")):
            half_closed = True
        protection = self._ensure_protection(event, position, half_closed=half_closed)
        self._set_episode_state(episode_id, half_closed=half_closed)
        return {
            "status": "protected",
            "half_closed": half_closed,
            "protection": protection,
        }

    def _sync_half(self, event: dict) -> dict:
        symbol = event["symbol"]
        episode_id = str(event.get("episode_id") or "")
        position, _ = self._client.position_snapshot(symbol)
        if position is None:
            episode = self._episode_state(episode_id)
            if not episode.get("flat"):
                entry_status = self._pending_entry_status(
                    symbol, episode, str(event.get("side") or "")
                )
                if entry_status:
                    return {
                        "status": "pending_fill",
                        "entry_order_status": entry_status,
                        "note": "币安入场挂单尚未成交，等待成交后再处理半仓",
                    }
            self._client.cancel_bridge_orders(symbol)
            self._finalize_episode(episode_id, symbol, reason="half_flat")
            self._set_episode_state(episode_id, flat=True, protection=None)
            return {"status": "already_flat", "note": "币安合约当前无持仓"}
        expected_side = event.get("side")
        if expected_side and position["side"] != expected_side:
            raise BinanceBridgeError(
                f"本地持仓方向 {expected_side} 与币安合约持仓方向 {position['side']} 不一致"
            )
        episode = self._episode_state(episode_id)
        try:
            open_qty = Decimal(str(episode.get("open_quantity") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            open_qty = Decimal("0")
        if open_qty > 0 and position["quantity"] <= open_qty * Decimal("0.6"):
            self._verify_liquidation_safety(event, position)
            protection = self._ensure_protection(event, position, half_closed=True)
            self._set_episode_state(episode_id, half_closed=True)
            return {
                "status": "already_half",
                "note": "币安合约 TP1 已成交半仓，未重复减仓",
                "position_quantity": float(position["quantity"]),
                "protection": protection,
            }
        info = self._instrument(symbol)
        step = info["step_size"]
        minimum = info["min_qty"]
        target = _floor_step(position["quantity"] * Decimal("0.5"), step)
        if target <= 0 or target < minimum:
            protection = self._ensure_protection(event, position, half_closed=True)
            self._set_episode_state(episode_id, half_closed=True)
            return {
                "status": "skipped",
                "note": f"半仓数量 {target} 小于最小下单量 {minimum}，将在最终平仓时全部平掉",
                "position_quantity": float(position["quantity"]),
                "protection": protection,
            }
        size = _fmt_qty(target, step)
        exit_side = "sell" if position["side"] == "buy" else "buy"
        hedge = self._client.is_hedge_mode()
        pos_side = None
        if hedge:
            pos_side = position.get("position_side")
            if pos_side not in {"LONG", "SHORT"}:
                pos_side = "LONG" if position["side"] == "buy" else "SHORT"
        # 先撤止盈单，保留交易所硬止损；若半仓市价单提交失败则恢复完整保护。
        try:
            self._client.cancel_bridge_orders(symbol, prefixes=("bnt1", "bnt2"))
            order = self._submit_and_wait(
                event, side=exit_side, quantity=size,
                reduce_only=not hedge, position_side=pos_side,
            )
        except Exception as exc:
            current = self._client.position(symbol)
            if current is None:
                self._client.cancel_bridge_orders(symbol)
                self._finalize_episode(episode_id, symbol, reason="half_already_flat")
                self._set_episode_state(
                    episode_id, flat=True, half_closed=True, protection=None
                )
                return {
                    "status": "already_flat",
                    "note": "半仓处理时币安合约已无持仓，未重复下单",
                }
            try:
                self._ensure_protection(event, current, half_closed=False)
            except Exception as restore_exc:
                raise BinanceBridgeError(
                    f"半仓下单失败且保护单恢复失败：{_safe_error(restore_exc)}"
                ) from exc
            raise
        deadline = time.monotonic() + 3.0
        remaining = position
        while True:
            remaining, _ = self._client.position_snapshot(symbol)
            if remaining is None or remaining["quantity"] < position["quantity"]:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if remaining is None:
            self._client.cancel_bridge_orders(symbol)
            self._finalize_episode(episode_id, symbol, reason="half_filled_flat")
            self._set_episode_state(episode_id, flat=True, half_closed=True, protection=None)
            return {
                "status": "filled",
                "side": exit_side,
                "quantity": size,
                "avg_px": order.get("avgPrice"),
                "remaining_quantity": 0.0,
            }
        self._verify_liquidation_safety(event, remaining)
        protection = self._ensure_protection(event, remaining, half_closed=True)
        self._set_episode_state(episode_id, half_closed=True)
        return {
            "status": "filled",
            "side": exit_side,
            "quantity": size,
            "avg_px": order.get("avgPrice"),
            "remaining_quantity": float(remaining["quantity"]),
            "protection": protection,
        }

    def _sync_close(self, event: dict) -> dict:
        symbol = event["symbol"]
        episode_id = str(event.get("episode_id") or "")
        position, _ = self._client.position_snapshot(symbol)
        if position is None:
            self._client.cancel_bridge_orders(symbol)
            self._finalize_episode(episode_id, symbol, reason="close_already_flat")
            self._set_episode_state(episode_id, flat=True, half_closed=True, protection=None)
            return {"status": "already_flat", "note": "币安合约当前无持仓"}
        expected_side = event.get("side")
        if expected_side and position["side"] != expected_side:
            raise BinanceBridgeError(
                f"本地持仓方向 {expected_side} 与币安合约持仓方向 {position['side']} 不一致"
            )
        info = self._instrument(symbol)
        step = info["step_size"]
        target = _floor_step(position["quantity"], step)
        if target <= 0:
            target = position["quantity"]
        size = _fmt_qty(target, step)
        exit_side = "sell" if position["side"] == "buy" else "buy"
        hedge = self._client.is_hedge_mode()
        pos_side = None
        if hedge:
            pos_side = position.get("position_side")
            if pos_side not in {"LONG", "SHORT"}:
                pos_side = "LONG" if position["side"] == "buy" else "SHORT"
        # 先平仓、后撤保护单，避免平仓失败时把交易所硬止损也撤掉。
        try:
            order = self._submit_and_wait(
                event, side=exit_side, quantity=size,
                reduce_only=not hedge, position_side=pos_side,
            )
        except Exception:
            current = self._client.position(symbol)
            if current is None:
                self._client.cancel_bridge_orders(symbol)
                self._finalize_episode(episode_id, symbol, reason="close_exchange_flat")
                self._set_episode_state(
                    episode_id, flat=True, half_closed=True, protection=None
                )
                return {
                    "status": "already_flat",
                    "note": "平仓提交时保护单已触发并清空持仓",
                }
            raise
        remaining, _ = self._wait_position(symbol, expect_flat=True, timeout=3.0)
        if remaining is not None:
            raise BinanceBridgeError(
                f"平仓后币安合约仍有剩余持仓 {remaining['quantity']}"
            )
        self._client.cancel_bridge_orders(symbol)
        self._finalize_episode(episode_id, symbol, reason="close_filled")
        self._set_episode_state(episode_id, flat=True, half_closed=True, protection=None)
        return {
            "status": "filled",
            "side": exit_side,
            "quantity": size,
            "avg_px": order.get("avgPrice"),
        }


BRIDGE = BinanceExecutionBridge()


def check_connection(config_file: Path | None = None) -> dict:
    """只读健康检查：验证签名、余额、持仓、合约规格，不下单。"""
    config = load_config(config_file)
    configured = bool(
        config.get("api_key") and config.get("secret_key") and not config.get("base_error")
    )
    result = {
        "ok": False,
        "configured": configured,
        "mode": config.get("mode"),
        "live": bool(config.get("live")),
        "demo": bool(config.get("demo")),
        "testnet": bool(config.get("testnet")),
        "base": config.get("base"),
        "margin_usdt": config.get("margin_usdt"),
        "leverage": config.get("leverage"),
        "symbol": config.get("symbol"),
    }
    if not configured:
        result["error"] = config.get("base_error") or "未配置币安合约凭据"
        return result
    client = BinanceClient(config)
    try:
        symbol = config["symbol"]
        instrument = client.instrument(symbol)
        balance = client.account()
        position, leverage = client.position_snapshot(symbol)
        pending_orders = client.open_orders(symbol) + client.open_algo_orders(symbol)
        price = client.price(symbol)
        target_notional = Decimal(str(config["margin_usdt"])) * Decimal(str(config["leverage"]))
        order_price = Decimal(str(price))
        quantity = max(
            _floor_step(target_notional / order_price, instrument["step_size"]),
            _ceil_step(instrument["min_qty"], instrument["step_size"]),
            _ceil_step(instrument["min_notional"] / order_price, instrument["step_size"]),
        )
        usdt_available = float(balance.get("usdt_avail") or 0)
        required_margin = float(config.get("margin_usdt") or 0)
        warnings = []
        permissions = None
        if config.get("live"):
            try:
                permissions = client.api_restrictions()
                if not permissions.get("enable_futures"):
                    warnings.append("API 密钥未开启“允许合约交易”权限")
                if not permissions.get("ip_restrict"):
                    warnings.append("API 密钥未设置服务器 IP 白名单")
            except Exception as exc:
                permissions = {"available": False, "error": _safe_error(exc)}
        if usdt_available + 1e-9 < required_margin:
            warnings.append(
                f"U 本位合约可用余额 {usdt_available:.8f} USDT 低于单笔保证金 "
                f"{required_margin:.2f} USDT"
            )
        result.update({
            "ok": True,
            "trading_ready": not warnings,
            "warnings": warnings,
            "api_permissions": permissions,
            "price": price,
            "quantity_for_target": _fmt_qty(quantity, instrument["step_size"]),
            "target_notional_usdt": float(target_notional),
            "instrument": {
                "step_size": str(instrument["step_size"]),
                "min_qty": str(instrument["min_qty"]),
                "max_qty": str(instrument["max_qty"]),
                "min_notional": str(instrument["min_notional"]),
                "quantity_precision": instrument["quantity_precision"],
            },
            "account_equity": balance.get("total_eq"),
            "usdt_equity": balance.get("usdt_eq"),
            "usdt_available": usdt_available,
            "required_margin_usdt": required_margin,
            "account_leverage": leverage,
            "position": None if position is None else {
                "side": position["side"],
                "quantity": float(position["quantity"]),
                "avg_px": position["avg_px"],
                "upl": position["upl"],
            },
            "open_orders": len(pending_orders),
        })
    except Exception as exc:
        result["error"] = _safe_error(exc)
    return result


if __name__ == "__main__":
    print(json.dumps(check_connection(), ensure_ascii=False, indent=2))
