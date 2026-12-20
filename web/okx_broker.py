"""OKX v5 模拟盘执行桥。

策略仍由项目内部引擎决策；本模块只把本地状态变化同步到 OKX 模拟盘：
开仓、TP1 半仓减仓、最终平仓。所有请求固定携带模拟盘请求头，
不会读取或发送到真实盘。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import queue
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import Path
from urllib.parse import urlencode

import httpx

from . import okx_feed

_LOG = logging.getLogger(__name__)
BASE = "https://www.okx.com"
DEFAULT_CONFIG_FILE = Path(os.environ.get(
    "OKX_CONFIG_FILE", str(Path.home() / ".config" / "self-evolving-trader" / "okx.json")
))
DEFAULT_STATE_FILE = Path(os.environ.get(
    "OKX_STATE_FILE", str(Path.home() / ".config" / "self-evolving-trader" / "okx_bridge_state.json")
))
_TERMINAL = {"done", "failed", "skipped"}
_REPLAYABLE = {"queued", "submitting", "retry", "submitted"}


class OkxApiError(RuntimeError):
    def __init__(self, code: str, message: str, *, http_status: int = 0):
        super().__init__(f"OKX {code}: {message}")
        self.code = str(code)
        self.message = message or "接口拒绝请求"
        self.http_status = int(http_status or 0)

    @property
    def transient(self) -> bool:
        return (
            self.http_status in (429, 500, 502, 503, 504)
            or self.code in {"50004", "50011", "50013", "50026"}
        )


class OkxBridgeError(RuntimeError):
    pass


def _safe_error(exc: BaseException) -> str:
    if isinstance(exc, OkxApiError):
        text = f"{exc.code}: {exc.message}"
    elif isinstance(exc, httpx.TimeoutException):
        text = "OKX 请求超时"
    elif isinstance(exc, httpx.HTTPError):
        text = f"OKX 网络错误（{type(exc).__name__}）"
    else:
        text = str(exc) or type(exc).__name__
    return text.replace("\n", " ")[:400]


def load_config(path: Path | None = None) -> dict:
    path = Path(path or DEFAULT_CONFIG_FILE)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    api_key = os.environ.get("OKX_API_KEY") or raw.get("api_key") or raw.get("apiKey") or ""
    secret_key = os.environ.get("OKX_SECRET_KEY") or raw.get("secret_key") or raw.get("secretKey") or ""
    passphrase = (os.environ.get("OKX_PASSPHRASE") or raw.get("passphrase")
                  or raw.get("pass") or "")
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
    leverage = min(max(leverage, 1), 100)
    return {
        "api_key": str(api_key).strip(),
        "secret_key": str(secret_key).strip(),
        "passphrase": str(passphrase),
        "enabled": raw.get("enabled", True) is not False,
        "demo": True,
        "margin_usdt": margin,
        "leverage": leverage,
        "inst_id": str(raw.get("inst_id") or "SOL-USDT-SWAP").strip().upper(),
        "base": str(raw.get("base") or BASE).rstrip("/"),
        "config_path": str(path),
    }


class OkxClient:
    def __init__(self, config: dict, *, transport: httpx.BaseTransport | None = None):
        self.config = config
        self.base = config.get("base") or BASE
        self._http = httpx.Client(
            timeout=httpx.Timeout(12.0, connect=5.0, pool=5.0),
            trust_env=False,
            transport=transport,
        )

    def _headers(self, method: str, request_path: str, body_text: str, *, private: bool) -> dict:
        headers = {
            "Accept": "application/json",
            "x-simulated-trading": "1",
        }
        if body_text:
            headers["Content-Type"] = "application/json"
        if not private:
            return headers
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        payload = f"{timestamp}{method}{request_path}{body_text}".encode("utf-8")
        sign = base64.b64encode(
            hmac.new(self.config["secret_key"].encode("utf-8"), payload, hashlib.sha256).digest()
        ).decode("ascii")
        headers.update({
            "OK-ACCESS-KEY": self.config["api_key"],
            "OK-ACCESS-SIGN": sign,
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": self.config["passphrase"],
        })
        return headers

    def request(self, method: str, path: str, *, params: dict | None = None,
                body: dict | None = None, private: bool = True) -> list:
        method = method.upper()
        query = urlencode(params or {}, doseq=True)
        request_path = path + (f"?{query}" if query else "")
        body_text = (
            json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            if body is not None else ""
        )
        headers = self._headers(method, request_path, body_text, private=private)
        try:
            response = self._http.request(
                method,
                self.base + request_path,
                headers=headers,
                content=body_text.encode("utf-8") if body_text else None,
            )
        except httpx.HTTPError as exc:
            raise
        try:
            payload = response.json()
        except ValueError:
            raise OkxApiError("invalid_json", "响应不是 JSON", http_status=response.status_code) from None
        if response.status_code != 200:
            message = payload.get("msg") if isinstance(payload, dict) else ""
            raise OkxApiError(
                str(payload.get("code", response.status_code)) if isinstance(payload, dict) else str(response.status_code),
                message or f"HTTP {response.status_code}", http_status=response.status_code,
            )
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            code = str(payload.get("code", "unknown")) if isinstance(payload, dict) else "unknown"
            message = str(payload.get("msg", "")) if isinstance(payload, dict) else ""
            raise OkxApiError(code, message, http_status=response.status_code)
        return payload.get("data") or []

    def public_get(self, path: str, params: dict) -> list:
        return self.request("GET", path, params=params, private=False)

    def private_get(self, path: str, params: dict | None = None) -> list:
        return self.request("GET", path, params=params, private=True)

    def private_post(self, path: str, body: dict) -> list:
        return self.request("POST", path, body=body, private=True)

    def instrument(self, inst_id: str) -> dict:
        rows = self.public_get("/api/v5/public/instruments", {"instType": "SWAP", "instId": inst_id})
        if not rows:
            raise OkxBridgeError(f"OKX 未找到合约 {inst_id}")
        row = rows[0]
        if row.get("state") != "live":
            raise OkxBridgeError(f"OKX 合约 {inst_id} 当前不可交易")
        return row

    def price(self, inst_id: str) -> float:
        return okx_feed.price(inst_id)

    def balance(self) -> dict:
        rows = self.private_get("/api/v5/account/balance", {"ccy": "USDT"})
        if not rows:
            raise OkxBridgeError("OKX 未返回账户余额")
        row = rows[0]
        details = row.get("details") or []
        usdt = next((d for d in details if d.get("ccy") == "USDT"), details[0] if details else {})
        def _num(value, default=0.0):
            try:
                number = float(value)
                return number if math.isfinite(number) else default
            except (TypeError, ValueError):
                return default
        return {
            "total_eq": _num(row.get("totalEq")),
            "usdt_eq": _num(usdt.get("eq")),
            "usdt_avail": _num(usdt.get("availBal") or usdt.get("availEq")),
            "usdt_cash": _num(usdt.get("cashBal")),
            "upl": _num(row.get("upl")),
        }

    def position(self, inst_id: str) -> dict | None:
        rows = self.private_get("/api/v5/account/positions", {"instType": "SWAP", "instId": inst_id})
        signed = Decimal("0")
        avg_weighted = Decimal("0")
        upl = 0.0
        raw_rows = []
        for row in rows:
            try:
                raw_pos = Decimal(str(row.get("pos") or "0"))
            except (InvalidOperation, TypeError, ValueError):
                continue
            size = abs(raw_pos)
            if size <= 0:
                continue
            pos_side = str(row.get("posSide") or "net").lower()
            if pos_side == "short":
                signed -= size
            elif pos_side == "long":
                signed += size
            else:
                signed += raw_pos
            try:
                avg = Decimal(str(row.get("avgPx") or "0"))
            except (InvalidOperation, TypeError, ValueError):
                avg = Decimal("0")
            avg_weighted += avg * size
            try:
                upl += float(row.get("upl") or 0)
            except (TypeError, ValueError):
                pass
            raw_rows.append(row)
        if signed == 0:
            return None
        contracts = abs(signed)
        side = "buy" if signed > 0 else "sell"
        avg_px = float(avg_weighted / contracts) if contracts else 0.0
        return {
            "side": side,
            "contracts": contracts,
            "avg_px": avg_px,
            "upl": upl,
            "raw": raw_rows,
        }

    def leverage_info(self, inst_id: str) -> dict:
        rows = self.private_get("/api/v5/account/leverage-info", {"instId": inst_id, "mgnMode": "cross"})
        if not rows:
            return {}
        try:
            lever = float(rows[0].get("lever") or 0)
        except (TypeError, ValueError):
            lever = 0.0
        return {"lever": lever}

    def open_orders(self, inst_id: str) -> list:
        return self.private_get("/api/v5/trade/orders-pending", {
            "instType": "SWAP", "instId": inst_id,
        })

    def place_market_order(self, inst_id: str, side: str, size: str,
                           cl_ord_id: str, *, reduce_only: bool) -> dict:
        body = {
            "instId": inst_id,
            "tdMode": "cross",
            "side": side,
            "ordType": "market",
            "sz": size,
            "clOrdId": cl_ord_id,
        }
        if reduce_only:
            body["reduceOnly"] = True
        rows = self.private_post("/api/v5/trade/order", body)
        if not rows:
            raise OkxBridgeError("OKX 下单接口没有返回订单号")
        row = rows[0]
        item_code = str(row.get("sCode", "0"))
        if item_code != "0":
            raise OkxApiError(item_code, str(row.get("sMsg") or "下单失败"))
        if not row.get("ordId"):
            raise OkxBridgeError("OKX 下单接口没有返回 ordId")
        return row

    def get_order(self, inst_id: str, *, ord_id: str = "", cl_ord_id: str = "") -> dict | None:
        params = {"instId": inst_id}
        if ord_id:
            params["ordId"] = ord_id
        elif cl_ord_id:
            params["clOrdId"] = cl_ord_id
        else:
            raise ValueError("需要 ordId 或 clOrdId")
        try:
            rows = self.private_get("/api/v5/trade/order", params)
        except OkxApiError as exc:
            if exc.code == "51603" or "does not exist" in exc.message.lower():
                return None
            raise
        return rows[0] if rows else None

    def await_order(self, inst_id: str, *, ord_id: str = "", cl_ord_id: str = "",
                    timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict | None = None
        while True:
            last = self.get_order(inst_id, ord_id=ord_id, cl_ord_id=cl_ord_id)
            if last is not None:
                state = str(last.get("state") or "").lower()
                if state in {"filled", "canceled", "mmp_canceled"}:
                    return last
            if time.monotonic() >= deadline:
                if last is None:
                    raise OkxBridgeError("OKX 订单查询超时")
                return last
            time.sleep(0.25)


class OkxExecutionBridge:
    def __init__(self, *, config_file: Path | None = None, state_file: Path | None = None):
        self.config_file = Path(config_file or DEFAULT_CONFIG_FILE)
        self.state_file = Path(state_file or DEFAULT_STATE_FILE)
        if state_file is None and config_file is not None:
            self.state_file = self.config_file.with_name("okx_bridge_state.json")
        self.config = load_config(self.config_file)
        self.configured = bool(
            self.config.get("api_key") and self.config.get("secret_key") and self.config.get("passphrase")
        )
        self.enabled = bool(self.configured and self.config.get("enabled", True))
        self.config_error = ""
        if not self.configured:
            self.config_error = f"未配置 OKX 模拟盘凭据：{self.config_file}"
        elif not self.enabled:
            self.config_error = "OKX 模拟盘执行已在配置中关闭"
        self._client = OkxClient(self.config) if self.configured else None
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._queue: queue.Queue[dict] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._started = False
        self._market = self.config.get("inst_id") or "SOL-USDT-SWAP"
        self._instruments: dict[str, dict] = {}
        self._leverage_cache: dict[str, tuple[float, dict]] = {}
        self._last_refresh_log = 0.0
        self._state = self._load_state()
        self._status = {
            "enabled": self.enabled,
            "configured": self.configured,
            "connected": False,
            "demo": True,
            "inst_id": self._market,
            "account_equity": None,
            "usdt_equity": None,
            "usdt_available": None,
            "position_side": "",
            "position_contracts": 0.0,
            "position_avg_px": None,
            "position_upl": None,
            "leverage": self.config.get("leverage"),
            "account_leverage": None,
            "margin_usdt": self.config.get("margin_usdt"),
            "last_order_id": "",
            "last_order_action": "",
            "last_sync_ts": None,
            "last_refresh_ts": None,
            "refresh_error": "",
            "order_error": "",
            "last_error": self.config_error,
        }

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("events"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"version": 1, "events": {}}

    def _save_state(self) -> None:
        with self._lock:
            self._state["updated_at"] = time.time()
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
                self._status["order_error"] = f"桥接状态保存失败：{type(exc).__name__}"

    def _persist_event(self, event: dict) -> None:
        with self._lock:
            self._state["events"][event["key"]] = event
            done = [item for item in self._state["events"].values()
                    if item.get("status") in _TERMINAL]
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
                pending = [
                    dict(event) for event in self._state["events"].values()
                    if event.get("status") in _REPLAYABLE
                ]
            pending.sort(key=lambda item: item.get("created_at") or 0)
            for event in pending:
                self._queue.put(event)
            self._worker = threading.Thread(
                target=self._worker_loop, name="okx-execution-bridge", daemon=True
            )
            self._worker.start()

    def set_market(self, inst_id: str) -> None:
        normalized = okx_feed.normalize_symbol(inst_id) or inst_id.strip().upper()
        with self._lock:
            self._market = normalized
            self._status["inst_id"] = normalized
        if self.enabled:
            self._ensure_worker()

    def status(self, inst_id: str | None = None) -> dict:
        if inst_id:
            self.set_market(inst_id)
        with self._lock:
            pending = sum(
                1 for event in self._state["events"].values()
                if event.get("status") not in _TERMINAL
            )
            out = dict(self._status)
        out["last_error"] = out.get("order_error") or out.get("refresh_error") or ""
        out["events_pending"] = pending
        out["queue_size"] = self._queue.qsize()
        return out

    def enqueue(self, action: str, episode_id: str, *, side: str = "",
                inst_id: str | None = None, price: float | None = None) -> bool:
        if action not in {"open", "half", "close"}:
            raise ValueError("不支持的 OKX 同步动作")
        if not self.enabled:
            with self._lock:
                self._status["order_error"] = self.config_error or "OKX 模拟盘执行未启用"
            return False
        inst = (okx_feed.normalize_symbol(inst_id or self._market)
                or (inst_id or self._market).strip().upper())
        key = f"{episode_id}:{action}:{inst}"
        self._ensure_worker()
        with self._lock:
            existing = self._state["events"].get(key)
            if existing and existing.get("status") not in {"retry"}:
                return False
            event = {
                "key": key,
                "action": action,
                "episode_id": episode_id,
                "inst_id": inst,
                "side": side,
                "signal_price": float(price) if price else None,
                "clOrdId": self._clord_id(key),
                "status": "queued",
                "attempts": 0,
                "attempted": False,
                "created_at": time.time(),
            }
            self._persist_event(event)
            self._queue.put(event)
        return True

    @staticmethod
    def _clord_id(key: str) -> str:
        return "okx" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:28]

    def _worker_loop(self) -> None:
        next_refresh = 0.0
        while True:
            now = time.monotonic()
            if now >= next_refresh:
                self._refresh_status()
                next_refresh = time.monotonic() + 3.0
            wait = max(0.05, min(1.0, next_refresh - time.monotonic()))
            try:
                event = self._queue.get(timeout=wait)
            except queue.Empty:
                continue
            self._process_event(event)

    def _refresh_status(self) -> None:
        if self._client is None:
            return
        inst = self._market
        try:
            balance = self._client.balance()
            position = self._client.position(inst)
            now = time.time()
            cached = self._leverage_cache.get(inst)
            if cached is None or now - cached[0] > 60:
                try:
                    leverage = self._client.leverage_info(inst)
                except Exception:
                    leverage = {}
                self._leverage_cache[inst] = (now, leverage)
            else:
                leverage = cached[1]
            with self._lock:
                self._status.update({
                    "connected": True,
                    "inst_id": inst,
                    "account_equity": balance.get("total_eq"),
                    "usdt_equity": balance.get("usdt_eq"),
                    "usdt_available": balance.get("usdt_avail"),
                    "position_side": position["side"] if position else "",
                    "position_contracts": float(position["contracts"]) if position else 0.0,
                    "position_avg_px": position["avg_px"] if position else None,
                    "position_upl": position["upl"] if position else None,
                    "account_leverage": leverage.get("lever"),
                    "last_refresh_ts": now,
                    "refresh_error": "",
                })
            self._last_refresh_log = 0.0
        except Exception as exc:
            text = _safe_error(exc)
            with self._lock:
                self._status["connected"] = False
                self._status["refresh_error"] = text
                self._status["last_refresh_ts"] = time.time()
            if self._last_refresh_log == 0.0 or time.monotonic() - self._last_refresh_log > 60:
                _LOG.warning("OKX 模拟盘状态刷新失败：%s", text)
                self._last_refresh_log = time.monotonic()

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
                    isinstance(exc, OkxApiError) and exc.transient
                )
                event["last_error"] = text
                if retryable and attempt < 3:
                    event["status"] = "retry"
                    self._persist_event(event)
                    with self._lock:
                        self._status["order_error"] = text
                    time.sleep(1.5 * attempt)
                    continue
                event["status"] = "failed"
                event["finished_at"] = time.time()
                self._persist_event(event)
                with self._lock:
                    self._status["order_error"] = text
                _LOG.warning("OKX 模拟盘同步失败 %s %s：%s", event.get("episode_id"),
                             event.get("action"), text)
                return
            event["status"] = "done"
            event["result"] = result
            event["finished_at"] = time.time()
            self._persist_event(event)
            with self._lock:
                self._status["last_order_id"] = str(event.get("ordId") or "")
                self._status["last_order_action"] = event.get("action") or ""
                self._status["last_sync_ts"] = time.time()
                self._status["order_error"] = ""
            _LOG.info("OKX 模拟盘同步完成 %s %s", event.get("episode_id"), event.get("action"))
            return

    def _dispatch_event(self, event: dict) -> dict:
        action = event["action"]
        inst = event["inst_id"]
        if action == "open":
            return self._sync_open(event)
        if action == "half":
            return self._sync_reduce(event, half=True)
        if action == "close":
            return self._sync_reduce(event, half=False)
        raise OkxBridgeError(f"未知同步动作 {action}")

    def _instrument(self, inst: str) -> dict:
        cached = self._instruments.get(inst)
        if cached is None:
            cached = self._client.instrument(inst)
            self._instruments[inst] = cached
        return cached

    @staticmethod
    def _decimal(value: object, default: str = "0") -> Decimal:
        try:
            number = Decimal(str(value if value not in (None, "") else default))
        except (InvalidOperation, TypeError, ValueError):
            return Decimal(default)
        return number if number.is_finite() else Decimal(default)

    def _floor_size(self, amount: Decimal, lot: Decimal) -> Decimal:
        if amount <= 0 or lot <= 0:
            return Decimal("0")
        return (amount / lot).to_integral_value(rounding=ROUND_FLOOR) * lot

    @staticmethod
    def _fmt_size(size: Decimal) -> str:
        text = format(size, "f").rstrip("0").rstrip(".")
        return text or "0"

    def _target_contracts(self, inst: str, price: float) -> tuple[Decimal, Decimal]:
        info = self._instrument(inst)
        lot = self._decimal(info.get("lotSz"), "0.01")
        minimum = self._decimal(info.get("minSz"), "0.01")
        ct_val = self._decimal(info.get("ctVal"), "1")
        if price <= 0 or lot <= 0 or ct_val <= 0:
            raise OkxBridgeError("OKX 合约规格或价格无效")
        target_notional = Decimal(str(self.config["margin_usdt"])) * Decimal(str(self.config["leverage"]))
        raw = target_notional / (Decimal(str(price)) * ct_val)
        contracts = self._floor_size(raw, lot)
        if contracts < minimum:
            raise OkxBridgeError(
                f"目标名义价值 {target_notional} USDT 计算出的 {contracts} 小于最小下单量 {minimum}"
            )
        return contracts, target_notional

    def _submit_and_wait(self, event: dict, *, side: str, size: str,
                         reduce_only: bool) -> dict:
        inst = event["inst_id"]
        clid = event["clOrdId"]
        order = None
        if event.get("attempted"):
            order = self._client.get_order(inst, cl_ord_id=clid)
        if order is None:
            event["attempted"] = True
            self._persist_event(event)
            try:
                order = self._client.place_market_order(
                    inst, side, size, clid, reduce_only=reduce_only
                )
            except OkxApiError as exc:
                if exc.code == "51016" or "already exists" in exc.message.lower():
                    order = self._client.get_order(inst, cl_ord_id=clid)
                if order is None:
                    raise
        ord_id = str(order.get("ordId") or event.get("ordId") or "")
        if not ord_id:
            raise OkxBridgeError("OKX 订单缺少 ordId")
        event["ordId"] = ord_id
        event["order_side"] = side
        event["order_size"] = size
        event["reduce_only"] = bool(reduce_only)
        event["status"] = "submitted"
        self._persist_event(event)
        last = self._client.await_order(inst, ord_id=ord_id, cl_ord_id=clid, timeout=10.0)
        state = str(last.get("state") or "").lower()
        if state == "filled":
            return last
        filled = self._decimal(last.get("accFillSz"), "0")
        if state in {"canceled", "mmp_canceled"} and filled <= 0:
            raise OkxBridgeError(f"OKX 市价单被取消（state={state}）")
        if state != "filled":
            raise OkxApiError("50004", f"订单尚未完全成交（state={state or 'unknown'}）")
        return last

    def _sync_open(self, event: dict) -> dict:
        inst = event["inst_id"]
        expected_side = event.get("side")
        if expected_side not in {"buy", "sell"}:
            raise OkxBridgeError("开仓方向无效")
        position = self._client.position(inst)
        if position is not None:
            if position["side"] == expected_side:
                return {
                    "status": "already_open",
                    "contracts": float(position["contracts"]),
                    "note": "OKX 已有同向持仓，未重复开仓",
                }
            raise OkxBridgeError("OKX 已有反向持仓，拒绝重复/反向叠加")
        price = self._client.price(inst)
        contracts, target_notional = self._target_contracts(inst, price)
        size = self._fmt_size(contracts)
        event["contracts"] = size
        event["target_notional_usdt"] = float(target_notional)
        event["price_at_submit"] = price
        order = self._submit_and_wait(
            event, side=expected_side, size=size, reduce_only=False
        )
        return {
            "status": "filled",
            "contracts": size,
            "target_notional_usdt": float(target_notional),
            "avg_px": order.get("avgPx"),
        }

    def _sync_reduce(self, event: dict, *, half: bool) -> dict:
        inst = event["inst_id"]
        position = self._client.position(inst)
        if position is None:
            return {"status": "already_flat", "note": "OKX 当前无持仓"}
        expected_side = event.get("side")
        if expected_side and position["side"] != expected_side:
            raise OkxBridgeError(
                f"本地持仓方向 {expected_side} 与 OKX 持仓方向 {position['side']} 不一致"
            )
        info = self._instrument(inst)
        lot = self._decimal(info.get("lotSz"), "0.01")
        minimum = self._decimal(info.get("minSz"), "0.01")
        if half:
            contracts = self._floor_size(position["contracts"] * Decimal("0.5"), lot)
            if contracts <= 0 or contracts < minimum:
                return {
                    "status": "skipped",
                    "note": f"半仓数量 {contracts} 小于最小下单量 {minimum}，将在最终平仓时全部平掉",
                    "position_contracts": float(position["contracts"]),
                }
        else:
            contracts = self._floor_size(position["contracts"], lot)
            if contracts < minimum:
                # 仓位可能因交易所规则留下极小尾数；仍尝试按实际张数平仓。
                contracts = position["contracts"]
        size = self._fmt_size(contracts)
        exit_side = "sell" if position["side"] == "buy" else "buy"
        order = self._submit_and_wait(
            event, side=exit_side, size=size, reduce_only=True
        )
        return {
            "status": "filled",
            "side": exit_side,
            "contracts": size,
            "avg_px": order.get("avgPx"),
        }


BRIDGE = OkxExecutionBridge()


def check_connection(config_file: Path | None = None) -> dict:
    """只读健康检查：验证签名、余额、持仓、杠杆和合约规格，不下单。"""
    config = load_config(config_file)
    configured = bool(config.get("api_key") and config.get("secret_key") and config.get("passphrase"))
    result = {
        "ok": False,
        "configured": configured,
        "demo": True,
        "margin_usdt": config.get("margin_usdt"),
        "leverage": config.get("leverage"),
        "inst_id": config.get("inst_id"),
    }
    if not configured:
        result["error"] = "未配置 OKX 模拟盘凭据"
        return result
    client = OkxClient(config)
    try:
        inst_id = config["inst_id"]
        instrument = client.instrument(inst_id)
        balance = client.balance()
        position = client.position(inst_id)
        leverage = client.leverage_info(inst_id)
        pending_orders = client.open_orders(inst_id)
        price = client.price(inst_id)
        lot = OkxExecutionBridge._decimal(instrument.get("lotSz"), "0.01")
        ct_val = OkxExecutionBridge._decimal(instrument.get("ctVal"), "1")
        target_notional = Decimal(str(config["margin_usdt"])) * Decimal(str(config["leverage"]))
        raw = target_notional / (Decimal(str(price)) * ct_val)
        contracts = (raw / lot).to_integral_value(rounding=ROUND_FLOOR) * lot
        result.update({
            "ok": True,
            "price": price,
            "contracts_for_target": OkxExecutionBridge._fmt_size(contracts),
            "target_notional_usdt": float(target_notional),
            "instrument": {
                "ctVal": instrument.get("ctVal"),
                "ctValCcy": instrument.get("ctValCcy"),
                "lotSz": instrument.get("lotSz"),
                "minSz": instrument.get("minSz"),
                "settleCcy": instrument.get("settleCcy"),
            },
            "account_equity": balance.get("total_eq"),
            "usdt_equity": balance.get("usdt_eq"),
            "usdt_available": balance.get("usdt_avail"),
            "account_leverage": leverage.get("lever"),
            "position": None if position is None else {
                "side": position["side"],
                "contracts": float(position["contracts"]),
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
