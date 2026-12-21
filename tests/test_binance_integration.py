import hashlib
import hmac
import json
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from sim.engine import Order, Position
from web import binance_broker, live


def _query(request):
    query = urlsplit(str(request.url)).query
    canonical, signature = query.rsplit("&signature=", 1)
    expected = hmac.new(
        b"test-secret", canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    assert signature == expected
    return dict(parse_qsl(canonical))


def test_binance_signing_and_market_order_params():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={
            "orderId": 12345,
            "status": "FILLED",
            "executedQty": "0.81",
            "avgPrice": "61.35",
        })

    config = {
        "api_key": "test-key",
        "secret_key": "test-secret",
        "enabled": True,
        "demo": True,
        "margin_usdt": 10.0,
        "leverage": 5,
        "symbol": "SOLUSDT",
        "base": "https://testnet.binancefuture.com",
        "config_path": "",
    }
    client = binance_broker.BinanceClient(config, transport=httpx.MockTransport(handler))
    result = client.place_market_order(
        "SOLUSDT", "sell", "0.81", "bnt123abc", reduce_only=True
    )
    assert result["orderId"] == 12345
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == "/fapi/v1/order"
    assert request.headers["X-MBX-APIKEY"] == "test-key"
    params = _query(request)
    assert params["symbol"] == "SOLUSDT"
    assert params["side"] == "SELL"
    assert params["type"] == "MARKET"
    assert params["quantity"] == "0.81"
    assert params["newClientOrderId"] == "bnt123abc"
    assert params["reduceOnly"] == "true"
    assert "positionSide" not in params


def test_binance_entry_limit_and_stop_order_params():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/algoOrder"):
            return httpx.Response(200, json={"algoId": 12346, "algoStatus": "NEW"})
        return httpx.Response(200, json={"orderId": 12346, "status": "NEW"})

    config = {
        "api_key": "test-key", "secret_key": "test-secret", "enabled": True,
        "demo": True, "margin_usdt": 10.0, "leverage": 5, "symbol": "SOLUSDT",
        "base": "https://testnet.binancefuture.com", "config_path": "",
    }
    client = binance_broker.BinanceClient(config, transport=httpx.MockTransport(handler))
    client.place_entry_order("SOLUSDT", "buy", "0.83", "60.00", "limit", "bntElimit")
    limit_params = _query(seen[-1])
    assert limit_params["type"] == "LIMIT"
    assert limit_params["timeInForce"] == "GTC"
    assert limit_params["price"] == "60.00"
    assert limit_params["quantity"] == "0.83"
    assert "reduceOnly" not in limit_params

    client.place_entry_order("SOLUSDT", "sell", "0.83", "60.00", "stop", "bntEstop")
    stop_params = _query(seen[-1])
    assert seen[-1].url.path == "/fapi/v1/algoOrder"
    assert stop_params["algoType"] == "CONDITIONAL"
    assert stop_params["type"] == "STOP_MARKET"
    assert stop_params["triggerPrice"] == "60.00"
    assert stop_params["workingType"] == "CONTRACT_PRICE"
    assert stop_params["clientAlgoId"] == "bntEstop"
    assert stop_params["quantity"] == "0.83"
    assert "price" not in stop_params


def test_binance_conditional_orders_and_cancel_signature():
    seen = []

    def handler(request):
        seen.append(request)
        if request.method == "DELETE":
            return httpx.Response(200, json={"algoId": 123, "code": "200"})
        if "algoId" in str(request.url) or b"algoOrder" in request.content or "algoOrder" in str(request.url):
            return httpx.Response(200, json={
                "algoId": 123,
                "clientAlgoId": "bntsabc",
                "algoStatus": "NEW",
            })
        if request.method == "DELETE":
            return httpx.Response(200, json={"orderId": 123, "status": "CANCELED"})
        return httpx.Response(200, json={"orderId": 123, "status": "NEW"})

    config = {
        "api_key": "test-key", "secret_key": "test-secret", "enabled": True,
        "demo": True, "margin_usdt": 10.0, "leverage": 5, "symbol": "SOLUSDT",
        "base": "https://testnet.binancefuture.com", "config_path": "",
    }
    client = binance_broker.BinanceClient(config, transport=httpx.MockTransport(handler))
    client.place_stop_market(
        "SOLUSDT", "sell", "60.72", "bntsabc", close_position=True
    )
    stop_params = _query(seen[-1])
    assert seen[-1].url.path == "/fapi/v1/algoOrder"
    assert stop_params["algoType"] == "CONDITIONAL"
    assert stop_params["type"] == "STOP_MARKET"
    assert stop_params["triggerPrice"] == "60.72"
    assert stop_params["closePosition"] == "true"
    assert stop_params["workingType"] == "CONTRACT_PRICE"
    assert stop_params["clientAlgoId"] == "bntsabc"
    assert "quantity" not in stop_params
    assert "reduceOnly" not in stop_params

    client.place_take_profit_market(
        "SOLUSDT", "sell", "62.30", "bnt1abc",
        close_position=False, quantity="0.40", reduce_only=True,
    )
    tp_params = _query(seen[-1])
    assert tp_params["type"] == "TAKE_PROFIT_MARKET"
    assert tp_params["triggerPrice"] == "62.30"
    assert tp_params["quantity"] == "0.40"
    assert tp_params["reduceOnly"] == "true"
    assert "closePosition" not in tp_params

    canceled = client.cancel_algo_order(clid="bntsabc")
    assert canceled["code"] == "200"
    assert seen[-1].method == "DELETE"
    assert seen[-1].url.path == "/fapi/v1/algoOrder"
    assert _query(seen[-1])["clientAlgoId"] == "bntsabc"


def test_binance_position_snapshot_net_mode():
    def handler(request):
        return httpx.Response(200, json=[{
            "symbol": "SOLUSDT",
            "positionAmt": "-0.41",
            "entryPrice": "61.25",
            "unRealizedProfit": "0.12",
            "leverage": "5",
            "positionSide": "BOTH",
            "liquidationPrice": "6200.5",
            "marginType": "cross",
        }])

    config = {
        "api_key": "a", "secret_key": "b", "enabled": True, "demo": True,
        "margin_usdt": 10.0, "leverage": 5, "symbol": "SOLUSDT",
        "base": "https://testnet.binancefuture.com", "config_path": "",
    }
    client = binance_broker.BinanceClient(config, transport=httpx.MockTransport(handler))
    position, leverage = client.position_snapshot("SOLUSDT")
    assert position["side"] == "sell"
    assert position["quantity"] == Decimal("0.41")
    assert position["avg_px"] == pytest.approx(61.25)
    assert position["upl"] == pytest.approx(0.12)
    assert position["liquidation_price"] == pytest.approx(6200.5)
    assert position["margin_type"] == "cross"
    assert leverage == 5.0


def test_binance_bridge_requires_explicit_live_mode_and_confirmation(tmp_path):
    implicit_live = tmp_path / "implicit-live.json"
    implicit_live.write_text(json.dumps({
        "api_key": "very-secret-key",
        "secret_key": "very-secret-value",
        "enabled": True,
        "base": "https://fapi.binance.com",
        "margin_usdt": 10,
        "leverage": 5,
    }), encoding="utf-8")
    blocked = binance_broker.BinanceExecutionBridge(config_file=implicit_live)
    assert not blocked.enabled
    assert "mode=live" in blocked.status()["last_error"]

    unconfirmed = tmp_path / "unconfirmed-live.json"
    unconfirmed.write_text(json.dumps({
        "api_key": "very-secret-key",
        "secret_key": "very-secret-value",
        "enabled": True,
        "mode": "live",
        "base": "https://fapi.binance.com",
        "margin_usdt": 10,
        "leverage": 5,
    }), encoding="utf-8")
    pending = binance_broker.BinanceExecutionBridge(config_file=unconfirmed)
    assert not pending.enabled
    assert "confirm_live" in pending.status()["last_error"]

    live_config = tmp_path / "live.json"
    live_config.write_text(json.dumps({
        "api_key": "very-secret-key",
        "secret_key": "very-secret-value",
        "enabled": True,
        "mode": "live",
        "confirm_live": True,
        "base": "https://fapi.binance.com",
        "margin_usdt": 10,
        "leverage": 5,
    }), encoding="utf-8")
    live = binance_broker.BinanceExecutionBridge(config_file=live_config)
    assert live.enabled and live.configured
    assert live.status()["live"] is True
    assert live.status()["demo"] is False
    assert live.state_file.name == "binance_live_bridge_state.json"

    demo_config = tmp_path / "binance.json"
    demo_config.write_text(json.dumps({
        "api_key": "very-secret-key",
        "secret_key": "very-secret-value",
        "enabled": True,
        "base": "https://testnet.binancefuture.com",
        "margin_usdt": 10,
        "leverage": 5,
    }), encoding="utf-8")
    bridge = binance_broker.BinanceExecutionBridge(config_file=demo_config)
    output = json.dumps(bridge.status(), ensure_ascii=False)
    assert "very-secret" not in output
    assert bridge.enabled and bridge.configured
    assert bridge.status()["live"] is False
    assert bridge.state_file.name == "binance_bridge_state.json"
    assert bridge.status()["margin_usdt"] == 10.0
    assert bridge.status()["leverage"] == 5


def test_binance_live_permissions_are_read_from_spot_api():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={
            "ipRestrict": True,
            "enableReading": True,
            "enableFutures": True,
            "enableWithdrawals": False,
        })

    config = {
        "api_key": "test-key", "secret_key": "test-secret", "enabled": True,
        "mode": "live", "live": True, "demo": False, "testnet": False,
        "margin_usdt": 10.0, "leverage": 5, "symbol": "SOLUSDT",
        "base": "https://fapi.binance.com", "config_path": "",
    }
    client = binance_broker.BinanceClient(config, transport=httpx.MockTransport(handler))
    permissions = client.api_restrictions()
    assert permissions["enable_futures"] is True
    assert permissions["enable_withdrawals"] is False
    assert permissions["ip_restrict"] is True
    request_url = urlsplit(str(seen[0].url))
    assert request_url.scheme == "https"
    assert request_url.netloc == "api.binance.com"
    assert request_url.path == "/sapi/v1/account/apiRestrictions"
    assert _query(seen[0])["recvWindow"] == "5000"


def test_binance_cross_margin_accepts_multi_assets_mode():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(400, json={
            "code": -4168,
            "msg": "Margin type cannot be changed if multi-assets mode is enabled.",
        })

    config = {
        "api_key": "test-key", "secret_key": "test-secret", "enabled": True,
        "mode": "live", "live": True, "demo": False, "testnet": False,
        "margin_usdt": 10.0, "leverage": 5, "symbol": "SOLUSDT",
        "base": "https://fapi.binance.com", "config_path": "",
    }
    client = binance_broker.BinanceClient(config, transport=httpx.MockTransport(handler))
    assert client.set_cross_margin("SOLUSDT") == "cross"
    assert seen[0].url.path == "/fapi/v1/marginType"


def test_binance_signal_transitions_mirror_to_demo(monkeypatch):
    calls = []
    monkeypatch.setattr(
        binance_broker.BRIDGE, "enqueue",
        lambda *args, **kwargs: calls.append((args, kwargs)) or True,
    )

    engine = object.__new__(live.LiveEngine)
    engine.source = "binance"
    engine.symbol = "SOLUSDT"
    engine.price = 61.2
    engine.runner = SimpleNamespace(
        episode_id="unused",
        ep=SimpleNamespace(episode_id="live_0001"),
        state=SimpleNamespace(position=None, pending=None),
        done=False,
    )
    engine._sync_binance_transition(None, False)
    assert calls == []

    pending = Order("limit", "buy", 60.8, 60.3, 61.5, 62.0)
    engine.runner.state.pending = pending
    engine._sync_binance_transition(None, False)
    assert calls[-1][0][0] == "entry"
    assert calls[-1][0][1] == "live_0001"
    assert calls[-1][1]["entry"] == 60.8
    assert calls[-1][1]["kind"] == "limit"
    assert calls[-1][1]["sl"] == 60.3

    engine.runner.state.pending = None
    engine._sync_binance_transition(None, False, pending)
    assert calls[-1][0][0] == "cancel_entry"
    assert calls[-1][1]["entry"] == 60.8

    position = Position("buy", 61.0, 60.5, 62.0, 63.0)
    engine.runner.state.position = position
    engine._sync_binance_transition(None, False)
    assert calls[-1][0][0] == "open"
    assert calls[-1][0][1] == "live_0001"
    assert calls[-1][1]["side"] == "buy"
    assert calls[-1][1]["symbol"] == "SOLUSDT"
    assert calls[-1][1]["sl"] == 60.5
    assert calls[-1][1]["tp1"] == 62.0
    assert calls[-1][1]["tp2"] == 63.0

    previous = Position("buy", 61.0, 60.5, 62.0, 63.0)
    position.half_closed = True
    engine._sync_binance_transition(previous, False)
    assert calls[-1][0][0] == "half"
    assert calls[-1][1]["half_closed"] is True

    previous = Position("buy", 61.0, 60.5, 62.0, 63.0, half_closed=True)
    position.tp2 = 64.0
    engine._sync_binance_transition(previous, False)
    assert calls[-1][0][0] == "protect"
    assert calls[-1][1]["tp2"] == 64.0
    assert calls[-1][1]["half_closed"] is True

    previous = Position("buy", 61.0, 60.5, 62.0, 64.0, half_closed=True)
    engine.runner.done = True
    engine._sync_binance_transition(previous, False)
    assert calls[-1][0][0] == "close"

    calls.clear()
    engine.symbol = "XAUUSDT"
    engine._sync_binance_transition(None, False)
    assert calls == []


def test_binance_signal_transitions_mirror_same_side_add(monkeypatch):
    calls = []
    monkeypatch.setattr(
        binance_broker.BRIDGE, "enqueue",
        lambda *args, **kwargs: calls.append((args, kwargs)) or True,
    )
    position = Position("buy", 61.0, 60.5, 62.0, 63.0)
    engine = object.__new__(live.LiveEngine)
    engine.source = "binance"
    engine.symbol = "SOLUSDT"
    engine.price = 61.6
    engine.runner = SimpleNamespace(
        episode_id="unused",
        ep=SimpleNamespace(episode_id="live_0002"),
        state=SimpleNamespace(
            position=position,
            pending=Order("stop", "buy", 61.5, 60.5, 62.0, 63.0),
        ),
        done=False,
    )
    engine._sync_binance_transition(position, False)
    assert calls[-1][0][0] == "entry"
    assert calls[-1][1]["side"] == "buy"
    assert calls[-1][1]["units"] == 2
    assert calls[-1][1]["entry"] == 61.5

    calls.clear()
    previous = Position("buy", 61.0, 60.5, 62.0, 63.0)
    previous_add = Order("stop", "buy", 61.5, 60.5, 62.0, 63.0)
    engine.runner.state.pending = Order("stop", "sell", 60.8, 0.0, 0.0, 0.0)
    engine._sync_binance_transition(previous, False, previous_add)
    assert calls[-1][0][0] == "cancel_entry"
    assert calls[-1][1]["units"] == 2

    calls.clear()
    previous = Position("buy", 61.0, 60.5, 62.0, 63.0)
    position.entry = 61.25
    position.units = 2.0
    position.initial_risk = 0.75
    engine.runner.state.pending = None
    engine._sync_binance_transition(previous, False)
    assert calls == [(
        ("add", "live_0002"),
        {
            "side": "buy", "symbol": "SOLUSDT", "price": 61.6,
            "sl": 60.5, "tp1": 62.0, "tp2": 63.0,
            "half_closed": False, "units": 2,
        },
    )]


class FakeBinanceClient:
    def __init__(self, *, liquidation_price=None, initial_position=None):
        self.position_state = initial_position
        self.liquidation_price = liquidation_price
        self.leverage = 5.0
        self.calls = []
        self.orders = {}
        self._next_id = 100
        self.hedge = False

    def _new_id(self):
        self._next_id += 1
        return str(self._next_id)

    def position_snapshot(self, symbol):
        return self.position_state, self.leverage

    def position(self, symbol):
        return self.position_state

    def set_cross_margin(self, symbol):
        self.calls.append(("margin", symbol))
        return "cross"

    def ensure_leverage(self, symbol, leverage):
        self.calls.append(("leverage", symbol, leverage))
        self.leverage = float(leverage)
        return leverage

    def price(self, symbol):
        return 61.35

    def is_hedge_mode(self):
        return self.hedge

    def place_market_order(self, symbol, side, quantity, clid, *,
                           reduce_only=False, position_side=None):
        self.calls.append(("market", {
            "symbol": symbol, "side": side, "quantity": quantity, "clid": clid,
            "reduce_only": reduce_only, "position_side": position_side,
        }))
        qty = Decimal(str(quantity))
        if side == "buy":
            if self.position_state is not None and self.position_state["side"] == "buy":
                old_qty = Decimal(str(self.position_state["quantity"]))
                total = old_qty + qty
                avg = (
                    Decimal(str(self.position_state["avg_px"])) * old_qty
                    + Decimal("61.35") * qty
                ) / total
                self.position_state = dict(
                    self.position_state, quantity=total, avg_px=float(avg)
                )
            else:
                self.position_state = {
                    "side": "buy", "quantity": qty, "avg_px": 61.35, "upl": 0.0,
                    "position_side": "BOTH", "leverage": self.leverage,
                    "liquidation_price": self.liquidation_price, "margin_type": "cross",
                }
        elif self.position_state is not None:
            remaining = self.position_state["quantity"] - qty
            if remaining <= Decimal("0.0001"):
                self.position_state = None
            else:
                self.position_state = dict(self.position_state, quantity=remaining)
        return {"orderId": self._new_id(), "status": "NEW"}

    def place_entry_order(self, symbol, side, quantity, price, kind, clid,
                          position_side=None):
        order_id = self._new_id()
        row = {
            "orderId": order_id,
            "clientOrderId": clid,
            "status": "NEW",
            "type": "LIMIT" if kind == "limit" else "STOP_MARKET",
            "side": side.upper(),
            "origQty": quantity,
            "price": price if kind == "limit" else "0",
            "stopPrice": price if kind == "stop" else "0",
            "positionSide": position_side or "BOTH",
        }
        self.orders[clid] = row
        self.calls.append(("entry", {
            "symbol": symbol, "side": side, "quantity": quantity,
            "price": price, "kind": kind, "clid": clid,
            "position_side": position_side,
        }))
        return row

    def await_order(self, symbol, *, order_id="", clid="", timeout=10.0):
        return {
            "orderId": order_id, "status": "FILLED",
            "executedQty": "0.81", "avgPrice": "61.35",
        }

    def get_order(self, symbol, *, order_id="", clid=""):
        if clid and clid in self.orders:
            return self.orders[clid]
        return None

    def get_algo_order(self, symbol, *, algo_id="", clid=""):
        if clid and clid in self.orders:
            return self.orders[clid]
        if algo_id:
            for row in self.orders.values():
                if str(row.get("algoId") or row.get("orderId") or "") == str(algo_id):
                    return row
        return None

    def place_stop_market(self, symbol, side, stop_price, clid, *,
                          close_position=True, quantity=None,
                          reduce_only=False, position_side=None):
        order_id = self._new_id()
        row = {
            "algoId": order_id, "algoStatus": "NEW", "clientAlgoId": clid,
            "orderType": "STOP_MARKET", "triggerPrice": stop_price,
            "side": side.upper(), "quantity": quantity or "0.0",
            "closePosition": close_position, "reduceOnly": reduce_only,
            "positionSide": position_side or "BOTH",
        }
        self.orders[clid] = row
        self.calls.append(("stop", {
            "symbol": symbol, "side": side, "stop_price": stop_price,
            "clid": clid, "close_position": close_position,
            "quantity": quantity, "reduce_only": reduce_only,
            "position_side": position_side,
        }))
        return row

    def place_take_profit_market(self, symbol, side, stop_price, clid, *,
                                 close_position=False, quantity=None,
                                 reduce_only=True, position_side=None):
        order_id = self._new_id()
        row = {
            "algoId": order_id, "algoStatus": "NEW", "clientAlgoId": clid,
            "orderType": "TAKE_PROFIT_MARKET", "triggerPrice": stop_price,
            "side": side.upper(), "quantity": quantity or "0.0",
            "closePosition": close_position, "reduceOnly": reduce_only,
            "positionSide": position_side or "BOTH",
        }
        self.orders[clid] = row
        self.calls.append(("take_profit", {
            "symbol": symbol, "side": side, "stop_price": stop_price,
            "clid": clid, "close_position": close_position,
            "quantity": quantity, "reduce_only": reduce_only,
            "position_side": position_side,
        }))
        return row

    def cancel_bridge_orders(self, symbol, *, keep_order_ids=None, prefixes=None):
        keep = {str(item) for item in (keep_order_ids or ()) if str(item)}
        self.calls.append(("cancel_bridge", symbol, tuple(prefixes or ())))
        canceled = []
        for clid, row in list(self.orders.items()):
            if prefixes is not None and not clid.startswith(prefixes):
                continue
            if str(row.get("algoId") or row.get("orderId") or "") in keep:
                continue
            self.orders.pop(clid, None)
            canceled.append(row.get("algoId") or row.get("orderId"))
        return canceled

    def open_orders(self, symbol):
        return list(self.orders.values())

    def open_algo_orders(self, symbol):
        return list(self.orders.values())

    def bridge_orders(self, symbol):
        rows = []
        for row in self.orders.values():
            item = dict(row)
            item["clientOrderId"] = str(
                row.get("clientAlgoId") or row.get("clientOrderId") or ""
            )
            item["orderId"] = str(row.get("algoId") or row.get("orderId") or "")
            item["status"] = str(row.get("algoStatus") or row.get("status") or "")
            rows.append(item)
        return rows


def _bridge(tmp_path, client):
    config_file = tmp_path / "binance.json"
    config_file.write_text(json.dumps({
        "api_key": "k", "secret_key": "s", "enabled": True,
        "base": "https://testnet.binancefuture.com",
        "margin_usdt": 10, "leverage": 5, "symbol": "SOLUSDT",
    }), encoding="utf-8")
    bridge = binance_broker.BinanceExecutionBridge(config_file=config_file)
    bridge._client = client
    bridge._instruments["SOLUSDT"] = {
        "symbol": "SOLUSDT",
        "step_size": Decimal("0.01"),
        "min_qty": Decimal("0.01"),
        "max_qty": Decimal("1000000"),
        "min_notional": Decimal("5"),
        "tick_size": Decimal("0.01"),
        "quantity_precision": 2,
        "price_precision": 4,
    }
    return bridge


class FakePnlClient:
    def __init__(self):
        self.calls = 0

    def account(self):
        return {
            "total_eq": 5000.75,
            "usdt_eq": 5000.75,
            "usdt_avail": 4990.75,
            "usdt_wallet": 5001.15,
            "upl": -0.40,
        }

    def income_history(self):
        self.calls += 1
        return [
            {"asset": "USDT", "income": "5000", "incomeType": "TRANSFER",
             "time": 1000, "symbol": "", "info": "TRANSFER"},
            {"asset": "USDT", "income": "1.25", "incomeType": "REALIZED_PNL",
             "time": 2000, "symbol": "SOLUSDT", "info": "trade-1"},
            {"asset": "USDT", "income": "-0.05", "incomeType": "COMMISSION",
             "time": 2000, "symbol": "SOLUSDT", "info": "trade-1"},
            {"asset": "USDT", "income": "-0.02", "incomeType": "FUNDING_FEE",
             "time": 3000, "symbol": "SOLUSDT", "info": "funding"},
            {"asset": "USDT", "income": "-0.03", "incomeType": "COMMISSION",
             "time": 4000, "symbol": "SOLUSDT", "info": "trade-2"},
        ]


def test_binance_pnl_summary_aggregates_income_and_unrealized(tmp_path):
    client = FakePnlClient()
    bridge = _bridge(tmp_path, client)
    summary = bridge.pnl_summary(force=True)
    assert summary["ok"] is True
    assert summary["cumulative_pnl"] == pytest.approx(0.75)
    assert summary["trading_income"] == pytest.approx(1.15)
    assert summary["realized_pnl"] == pytest.approx(1.25)
    assert summary["commission"] == pytest.approx(-0.08)
    assert summary["funding_fee"] == pytest.approx(-0.02)
    assert summary["other_income"] == pytest.approx(0.0)
    assert summary["unrealized_pnl"] == pytest.approx(-0.40)
    assert summary["net_deposits"] == pytest.approx(5000.0)
    assert summary["return_pct"] == pytest.approx(0.015)
    assert summary["income_count"] == 5
    assert summary["recent_income"][0]["time"] == 4000
    assert client.calls == 1
    cached = bridge.pnl_summary()
    assert cached["cached"] is True
    assert client.calls == 1


def _open_event():
    return {
        "key": "live_0001:open:SOLUSDT",
        "action": "open",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "sl": 60.72,
        "tp1": 62.30,
        "tp2": 63.00,
        "half_closed": False,
        "clOrdId": "bntabc123",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }


def test_binance_open_places_aligned_bracket_orders(tmp_path):
    client = FakeBinanceClient()
    bridge = _bridge(tmp_path, client)
    result = bridge._sync_open(_open_event())
    assert result["status"] == "filled"
    assert result["quantity"] == "0.81"
    assert ("margin", "SOLUSDT") in client.calls
    assert ("leverage", "SOLUSDT", 5) in client.calls
    market_calls = [call for call in client.calls if call[0] == "market"]
    assert market_calls[0][1]["side"] == "buy"
    assert market_calls[0][1]["quantity"] == "0.81"
    stop_calls = [call[1] for call in client.calls if call[0] == "stop"]
    assert len(stop_calls) == 1
    assert stop_calls[0]["stop_price"] == "60.72"
    assert stop_calls[0]["side"] == "sell"
    assert stop_calls[0]["close_position"] is True
    tp_calls = [call[1] for call in client.calls if call[0] == "take_profit"]
    assert {call["stop_price"] for call in tp_calls} == {"62.30", "63.00"}
    full_tp = next(call for call in tp_calls if call["stop_price"] == "63.00")
    half_tp = next(call for call in tp_calls if call["stop_price"] == "62.30")
    assert full_tp["close_position"] is True
    assert half_tp["close_position"] is False
    assert half_tp["quantity"] == "0.4"
    assert half_tp["reduce_only"] is True


def test_binance_open_waits_for_pending_entry_then_protects_position(tmp_path):
    client = FakeBinanceClient()
    bridge = _bridge(tmp_path, client)
    entry_event = {
        "key": "live_0001:entry:limit:SOLUSDT",
        "action": "entry",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "kind": "limit",
        "entry": 60.0,
        "sl": 60.72,
        "tp1": 62.30,
        "tp2": 63.00,
        "clOrdId": "bntEtest123",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }
    bridge._sync_entry(entry_event)

    waiting = bridge._sync_open(_open_event())
    assert waiting["status"] == "pending_fill"
    assert "bntEtest123" in client.orders
    assert not any(call[0] == "market" for call in client.calls)

    client.orders.pop("bntEtest123")
    client.position_state = _open_position()
    protected = bridge._sync_open(_open_event())
    assert protected["status"] == "already_open"
    stop_calls = [call[1] for call in client.calls if call[0] == "stop"]
    assert len(stop_calls) == 1
    assert stop_calls[0]["stop_price"] == "60.72"
    tp_calls = [call[1] for call in client.calls if call[0] == "take_profit"]
    assert {call["stop_price"] for call in tp_calls} == {"62.30", "63.00"}


def test_binance_protect_waits_for_pending_entry_instead_of_canceling(tmp_path):
    client = FakeBinanceClient()
    bridge = _bridge(tmp_path, client)
    entry_event = {
        "key": "live_0001:entry:limit:SOLUSDT",
        "action": "entry",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "kind": "limit",
        "entry": 60.0,
        "sl": 60.72,
        "tp1": 62.30,
        "tp2": 63.00,
        "clOrdId": "bntEtest123",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }
    bridge._sync_entry(entry_event)
    protect_event = {
        **_open_event(),
        "key": "live_0001:protect:new:SOLUSDT",
        "action": "protect",
        "clOrdId": "bntprotectnew",
    }

    result = bridge._sync_protect(protect_event)

    assert result["status"] == "pending_fill"
    assert "bntEtest123" in client.orders
    assert bridge._episode_state("live_0001").get("flat") is not True


def test_binance_pending_fill_event_is_requeued_for_retry(tmp_path):
    client = FakeBinanceClient()
    bridge = _bridge(tmp_path, client)
    entry_event = {
        "key": "live_0001:entry:limit:SOLUSDT",
        "action": "entry",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "kind": "limit",
        "entry": 60.0,
        "sl": 60.72,
        "tp1": 62.30,
        "tp2": 63.00,
        "clOrdId": "bntEtest123",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }
    bridge._sync_entry(entry_event)
    event = _open_event()
    bridge._process_event(event)
    stored = bridge._state["events"][event["key"]]
    assert stored["status"] == "pending_fill"
    assert stored["next_retry_at"] > 0

    stored["next_retry_at"] = 0
    bridge._requeue_pending_fills()
    queued = bridge._queue.get_nowait()
    assert queued["status"] == "queued"
    assert queued["key"] == event["key"]


def test_binance_recovers_missing_protection_from_episode_state(tmp_path):
    client = FakeBinanceClient(initial_position=_open_position())
    bridge = _bridge(tmp_path, client)
    bridge._started = True
    bridge._state["episodes"]["live_0001"] = {
        "side": "buy", "sl": 60.72, "tp1": 62.30, "tp2": 63.00,
        "half_closed": False, "updated_at": 10.0,
    }

    queued = bridge._maybe_recover_missing_protection("SOLUSDT", client.position_state)

    assert queued is True
    event = bridge._queue.get_nowait()
    assert event["action"] == "protect"
    assert event["episode_id"] == "live_0001"
    assert event["side"] == "buy"
    assert event["sl"] == 60.72
    assert bridge._maybe_recover_missing_protection(
        "SOLUSDT", client.position_state
    ) is False


def test_binance_entry_order_waits_for_fill_and_can_be_canceled(tmp_path):
    client = FakeBinanceClient()
    bridge = _bridge(tmp_path, client)
    event = {
        "key": "live_0001:entry:limit:SOLUSDT",
        "action": "entry",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "kind": "limit",
        "entry": 60.0,
        "sl": 59.5,
        "tp1": 61.0,
        "tp2": 61.5,
        "clOrdId": "bntEtest123",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }
    result = bridge._sync_entry(event)
    assert result["status"] == "pending"
    entry_calls = [call[1] for call in client.calls if call[0] == "entry"]
    assert len(entry_calls) == 1
    assert entry_calls[0]["kind"] == "limit"
    assert entry_calls[0]["quantity"] == "0.83"
    assert entry_calls[0]["price"] == "60.00"
    assert client.position_state is None
    assert "bntEtest123" in client.orders

    canceled = bridge._sync_cancel_entry({
        **event, "action": "cancel_entry", "key": "live_0001:cancel_entry:SOLUSDT",
    })
    assert canceled["status"] == "canceled"
    assert client.orders == {}


def _open_position(quantity="0.81", avg="61.35"):
    return {
        "side": "buy", "quantity": Decimal(quantity), "avg_px": float(avg),
        "upl": 0.0, "position_side": "BOTH", "leverage": 5.0,
        "liquidation_price": None, "margin_type": "cross",
    }


def _add_entry_event(units=2):
    return {
        "key": f"live_0001:entry:add:{units}:SOLUSDT",
        "action": "entry",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "kind": "limit",
        "entry": 61.0,
        "sl": 60.5,
        "tp1": 62.0,
        "tp2": 63.0,
        "units": units,
        "clOrdId": f"bntEadd{units}",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }


def test_binance_same_side_entry_waits_as_add_order(tmp_path):
    client = FakeBinanceClient(initial_position=_open_position())
    bridge = _bridge(tmp_path, client)
    bridge._state["episodes"]["live_0001"] = {
        "opened": True, "bridge_units": 1, "open_quantity": "0.81",
        "sl": 60.5, "tp1": 62.0, "tp2": 63.0,
    }
    result = bridge._sync_entry(_add_entry_event())
    assert result["status"] == "pending"
    assert result["units"] == 2
    entry = [call[1] for call in client.calls if call[0] == "entry"][0]
    assert entry["quantity"] == "0.81"
    assert entry["price"] == "61.00"
    assert not any(call[0] == "market" for call in client.calls)
    episode = bridge._episode_state("live_0001")
    assert episode["entry_is_add"] is True
    assert episode["entry_base_quantity"] == "0.81"


def test_binance_add_sync_cancels_entry_and_adds_one_equal_tranche(tmp_path):
    client = FakeBinanceClient(initial_position=_open_position())
    bridge = _bridge(tmp_path, client)
    bridge._state["episodes"]["live_0001"] = {
        "opened": True, "bridge_units": 1, "open_quantity": "0.81",
        "sl": 60.5, "tp1": 62.0, "tp2": 63.0,
    }
    bridge._sync_entry(_add_entry_event())
    add_event = {
        **_add_entry_event(),
        "key": "live_0001:add:2:SOLUSDT",
        "action": "add", "clOrdId": "bntaddmarket",
    }
    result = bridge._sync_add(add_event)
    assert result["status"] == "added"
    assert result["units"] == 2
    assert client.position_state["quantity"] == Decimal("1.62")
    assert not any(clid.startswith("bntE") for clid in client.orders)
    episode = bridge._episode_state("live_0001")
    assert episode["bridge_units"] == 2
    assert episode["open_quantity"] == "1.62"


def test_binance_add_sync_reuses_filled_entry_without_second_market_order(tmp_path):
    client = FakeBinanceClient(initial_position=_open_position("1.62", "61.0"))
    bridge = _bridge(tmp_path, client)
    bridge._state["episodes"]["live_0001"] = {
        "opened": True, "bridge_units": 1, "open_quantity": "0.81",
        "entry_is_add": True, "entry_target_units": 2,
        "sl": 60.5, "tp1": 62.0, "tp2": 63.0,
    }
    add_event = {
        **_add_entry_event(),
        "key": "live_0001:add:2:SOLUSDT",
        "action": "add", "clOrdId": "bntaddmarket",
    }
    result = bridge._sync_add(add_event)
    assert result["status"] == "already_filled_entry"
    assert not any(call[0] == "market" for call in client.calls)
    assert bridge._episode_state("live_0001")["bridge_units"] == 2


def test_binance_cancel_add_reduces_only_filled_tranche(tmp_path):
    client = FakeBinanceClient(initial_position=_open_position("1.62", "61.0"))
    bridge = _bridge(tmp_path, client)
    bridge._state["episodes"]["live_0001"] = {
        "opened": True, "bridge_units": 1, "open_quantity": "0.81",
        "entry_is_add": True, "entry_base_quantity": "0.81",
        "sl": 60.5, "tp1": 62.0, "tp2": 63.0,
    }
    event = {
        "key": "live_0001:cancel_entry:add:SOLUSDT",
        "action": "cancel_entry", "episode_id": "live_0001",
        "symbol": "SOLUSDT", "side": "buy", "entry": 61.0,
        "kind": "limit", "sl": 60.5, "tp1": 62.0, "tp2": 63.0,
        "units": 2, "clOrdId": "bntcanceladd",
        "status": "queued", "attempts": 0, "attempted": False,
        "created_at": 1.0,
    }
    result = bridge._sync_cancel_entry(event)
    assert result["status"] == "reduced_filled_entry"
    assert result["remaining_quantity"] == pytest.approx(0.81)
    assert client.position_state["quantity"] == Decimal("0.81")
    episode = bridge._episode_state("live_0001")
    assert episode["bridge_units"] == 1
    assert episode["entry_is_add"] is False


def test_binance_protect_reuses_matching_bracket_orders(tmp_path):
    client = FakeBinanceClient()
    bridge = _bridge(tmp_path, client)
    opened = bridge._sync_open(_open_event())
    before_ids = {
        opened["protection"]["sl_order_id"],
        opened["protection"]["tp1_order_id"],
        opened["protection"]["tp2_order_id"],
    }
    protect_event = {
        **_open_event(),
        "key": "live_0001:protect:same:SOLUSDT",
        "action": "protect",
        "clOrdId": "bntprotect123",
    }
    result = bridge._sync_protect(protect_event)
    after_ids = {
        result["protection"]["sl_order_id"],
        result["protection"]["tp1_order_id"],
        result["protection"]["tp2_order_id"],
    }
    assert after_ids == before_ids
    assert len([call for call in client.calls if call[0] == "stop"]) == 1
    assert len([call for call in client.calls if call[0] == "take_profit"]) == 2


def test_binance_open_aborts_when_liquidation_precedes_stop_loss(tmp_path):
    client = FakeBinanceClient(liquidation_price=60.80)
    bridge = _bridge(tmp_path, client)
    with pytest.raises(binance_broker.BinanceBridgeError, match="强平价"):
        bridge._sync_open(_open_event())
    market_calls = [call for call in client.calls if call[0] == "market"]
    assert len(market_calls) == 2
    assert market_calls[1][1]["side"] == "sell"
    assert market_calls[1][1]["reduce_only"] is True
    assert client.position_state is None
    assert not any(call[0] in {"stop", "take_profit"} for call in client.calls)


def test_binance_open_aborts_when_exchange_leverage_mismatches(tmp_path):
    position = {
        "side": "buy", "quantity": Decimal("0.81"), "avg_px": 61.35, "upl": 0.0,
        "position_side": "BOTH", "leverage": 3.0,
        "liquidation_price": None, "margin_type": "cross",
    }
    client = FakeBinanceClient(initial_position=position)
    bridge = _bridge(tmp_path, client)
    with pytest.raises(binance_broker.BinanceBridgeError, match="杠杆"):
        bridge._sync_open(_open_event())
    market_calls = [call for call in client.calls if call[0] == "market"]
    assert len(market_calls) == 1
    assert market_calls[0][1]["side"] == "sell"
    assert market_calls[0][1]["reduce_only"] is True
    assert client.position_state is None


def test_binance_open_emergency_closes_when_protection_placement_fails(tmp_path):
    client = FakeBinanceClient()

    def fail_stop(*args, **kwargs):
        raise binance_broker.BinanceBridgeError("模拟保护单拒绝")

    client.place_stop_market = fail_stop
    bridge = _bridge(tmp_path, client)
    with pytest.raises(binance_broker.BinanceBridgeError, match="避免继续裸仓"):
        bridge._sync_open(_open_event())
    market_calls = [call for call in client.calls if call[0] == "market"]
    assert len(market_calls) == 2
    assert market_calls[0][1]["side"] == "buy"
    assert market_calls[1][1]["side"] == "sell"
    assert market_calls[1][1]["reduce_only"] is True
    assert client.position_state is None


def test_binance_close_keeps_protection_until_market_close_succeeds(tmp_path):
    position = {
        "side": "buy", "quantity": Decimal("0.81"), "avg_px": 61.35, "upl": 0.0,
        "position_side": "BOTH", "leverage": 5.0,
        "liquidation_price": None, "margin_type": "cross",
    }
    client = FakeBinanceClient(initial_position=position)
    client.orders = {
        "bntsold": {"orderId": "901", "status": "NEW", "clientOrderId": "bntsold"},
        "bnt2old": {"orderId": "902", "status": "NEW", "clientOrderId": "bnt2old"},
    }
    bridge = _bridge(tmp_path, client)
    event = {
        "key": "live_0001:close:SOLUSDT", "action": "close",
        "episode_id": "live_0001", "symbol": "SOLUSDT", "side": "buy",
        "clOrdId": "bntclose123", "status": "queued", "attempts": 0,
        "attempted": False, "created_at": 1.0,
    }
    result = bridge._sync_close(event)
    assert result["status"] == "filled"
    assert client.calls[0][0] == "market"
    assert client.calls[1][0] == "cancel_bridge"
    assert client.position_state is None
    assert client.orders == {}


def test_binance_half_event_skips_duplicate_reduce_when_exchange_tp1_filled(tmp_path):
    position = {
        "side": "buy", "quantity": Decimal("0.40"), "avg_px": 61.35, "upl": 0.0,
        "position_side": "BOTH", "leverage": 5.0,
        "liquidation_price": None, "margin_type": "cross",
    }
    client = FakeBinanceClient(initial_position=position)
    bridge = _bridge(tmp_path, client)
    bridge._state["episodes"]["live_0001"] = {"open_quantity": "0.81"}
    event = {
        "key": "live_0001:half:SOLUSDT",
        "action": "half",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "sl": 60.72,
        "tp1": 62.30,
        "tp2": 63.00,
        "clOrdId": "bnthalf123",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }
    result = bridge._sync_half(event)
    assert result["status"] == "already_half"
    assert not any(call[0] == "market" for call in client.calls)
    tp_calls = [call[1] for call in client.calls if call[0] == "take_profit"]
    assert {call["stop_price"] for call in tp_calls} == {"63.00"}
    stop_calls = [call[1] for call in client.calls if call[0] == "stop"]
    assert len(stop_calls) == 1
    assert stop_calls[0]["stop_price"] == "60.72"


def test_binance_protect_backfills_open_quantity_for_legacy_state(tmp_path):
    position = {
        "side": "buy", "quantity": Decimal("0.82"), "avg_px": 60.28, "upl": 0.0,
        "position_side": "BOTH", "leverage": 5.0,
        "liquidation_price": None, "margin_type": "cross",
    }
    client = FakeBinanceClient(initial_position=position)
    bridge = _bridge(tmp_path, client)
    bridge._state["episodes"]["live_0001"] = {"sl": 59.5, "tp1": 61.55, "tp2": 62.0}
    event = {
        "key": "live_0001:protect:test:SOLUSDT",
        "action": "protect",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "sl": 59.5,
        "tp1": 61.55,
        "tp2": 62.0,
        "half_closed": False,
        "clOrdId": "bntprotect123",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }
    bridge._sync_protect(event)
    episode = bridge._episode_state("live_0001")
    assert episode["open_quantity"] == "0.82"


class FakeRolloverClient(FakeBinanceClient):
    def __init__(self, *, available="100", equity="100", **kwargs):
        super().__init__(**kwargs)
        self.available = Decimal(str(available))
        self.equity = Decimal(str(equity))
        self.income_rows = []

    def account(self):
        return {
            "total_eq": float(self.equity),
            "usdt_eq": float(self.equity),
            "usdt_avail": float(self.available),
            "usdt_wallet": float(self.equity),
            "upl": 0.0,
        }

    def income_history(self):
        return [dict(row) for row in self.income_rows]


def test_binance_margin_plan_adds_half_positive_profit(tmp_path):
    client = FakeRolloverClient(available="100", equity="100")
    bridge = _bridge(tmp_path, client)
    bridge._state["rollover"] = {
        "last_closed_episode_id": "live_0001",
        "last_closed_net_pnl": 2.0,
        "rollover_profit_usdt": 1.0,
    }
    plan = bridge._margin_plan("SOLUSDT")
    assert plan["base_margin_usdt"] == pytest.approx(10.0)
    assert plan["rollover_profit_usdt"] == pytest.approx(1.0)
    assert plan["planned_margin_usdt"] == pytest.approx(11.0)
    assert plan["effective_margin_usdt"] == pytest.approx(11.0)
    assert plan["margin_capped_by_available"] is False
    quantity, notional = bridge._target_quantity("SOLUSDT", 61.35, plan=plan)
    assert notional == pytest.approx(55.0)
    assert quantity == Decimal("0.89")
    assert bridge.status()["order_notional_usdt"] == pytest.approx(55.0)


def test_binance_margin_plan_caps_to_available_balance(tmp_path):
    client = FakeRolloverClient(available="9.45202833", equity="9.4625146")
    bridge = _bridge(tmp_path, client)
    bridge.config["margin_usdt"] = 9.5
    plan = bridge._margin_plan("SOLUSDT")
    assert plan["planned_margin_usdt"] == pytest.approx(9.5)
    assert plan["effective_margin_usdt"] == pytest.approx(9.40)
    assert plan["margin_capped_by_available"] is True
    assert plan["margin_fee_reserve_usdt"] == pytest.approx(0.05)


def test_binance_finalize_episode_rolls_only_half_net_profit_once(tmp_path):
    client = FakeRolloverClient(available="100", equity="100")
    client.income_rows = [
        {"asset": "USDT", "incomeType": "TRANSFER", "symbol": "", "income": "10"},
        {"asset": "USDT", "incomeType": "REALIZED_PNL", "symbol": "SOLUSDT", "income": "1.20"},
        {"asset": "USDT", "incomeType": "COMMISSION", "symbol": "SOLUSDT", "income": "-0.08"},
        {"asset": "USDT", "incomeType": "REALIZED_PNL", "symbol": "BTCUSDT", "income": "50"},
    ]
    bridge = _bridge(tmp_path, client)
    bridge._set_episode_state(
        "live_0001",
        opened=True,
        income_baseline_usdt="0",
    )
    episode = bridge._finalize_episode("live_0001", "SOLUSDT", reason="test")
    assert episode["pnl_finalized"] is True
    assert episode["closed_net_pnl"] == pytest.approx(1.12)
    assert bridge._state["rollover"]["rollover_profit_usdt"] == pytest.approx(0.56)

    client.income_rows.append({
        "asset": "USDT", "incomeType": "REALIZED_PNL",
        "symbol": "SOLUSDT", "income": "9",
    })
    bridge._finalize_episode("live_0001", "SOLUSDT", reason="again")
    assert bridge._state["rollover"]["rollover_profit_usdt"] == pytest.approx(0.56)

    reloaded = binance_broker.BinanceExecutionBridge(config_file=tmp_path / "binance.json")
    assert reloaded._state["rollover"]["last_closed_episode_id"] == "live_0001"
    assert reloaded._state["rollover"]["rollover_profit_usdt"] == pytest.approx(0.56)


def test_binance_finalize_loss_keeps_base_margin_without_negative_rollover(tmp_path):
    client = FakeRolloverClient(available="100", equity="100")
    client.income_rows = [
        {"asset": "USDT", "incomeType": "REALIZED_PNL", "symbol": "SOLUSDT", "income": "-0.4428"},
        {"asset": "USDT", "incomeType": "COMMISSION", "symbol": "SOLUSDT", "income": "-0.0946854"},
    ]
    bridge = _bridge(tmp_path, client)
    bridge._set_episode_state(
        "live_0001",
        opened=True,
        income_baseline_usdt="0",
    )
    episode = bridge._finalize_episode("live_0001", "SOLUSDT", reason="loss")
    assert episode["closed_net_pnl"] == pytest.approx(-0.5374854)
    assert bridge._state["rollover"]["rollover_profit_usdt"] == pytest.approx(0.0)
    plan = bridge._margin_plan("SOLUSDT")
    assert plan["effective_margin_usdt"] == pytest.approx(10.0)


def test_binance_set_next_leverage_flat_applies_immediately(tmp_path):
    client = FakeRolloverClient(available="100", equity="100")
    bridge = _bridge(tmp_path, client)
    result = bridge.set_next_leverage(10)
    assert result["ok"] is True
    assert result["applied"] is True
    assert result["leverage"] == 10
    assert result["next_leverage"] == 10
    assert result["account_leverage"] == 10
    assert ("leverage", "SOLUSDT", 10) in client.calls
    raw = json.loads((tmp_path / "binance.json").read_text(encoding="utf-8"))
    assert raw["leverage"] == 10
    assert raw["next_leverage"] == 10
    assert bridge.config["leverage"] == 10
    assert bridge.status()["next_leverage"] == 10


def test_binance_set_next_leverage_holding_defers_until_flat(tmp_path):
    client = FakeRolloverClient(initial_position=_open_position())
    bridge = _bridge(tmp_path, client)
    result = bridge.set_next_leverage(20)
    assert result["ok"] is True
    assert result["applied"] is False
    assert result["leverage"] == 5
    assert result["next_leverage"] == 20
    assert not any(
        call[0] == "leverage" and call[2] == 20 for call in client.calls
    )
    raw = json.loads((tmp_path / "binance.json").read_text(encoding="utf-8"))
    assert raw["leverage"] == 5
    assert raw["next_leverage"] == 20

    client.position_state = None
    promoted = bridge._maybe_promote_next_leverage("SOLUSDT", None, [])
    assert promoted == 20
    assert ("leverage", "SOLUSDT", 20) in client.calls
    raw = json.loads((tmp_path / "binance.json").read_text(encoding="utf-8"))
    assert raw["leverage"] == 20
    assert raw["next_leverage"] == 20


def test_binance_new_entry_uses_pending_next_leverage(tmp_path):
    client = FakeRolloverClient(available="100", equity="100")
    bridge = _bridge(tmp_path, client)
    bridge.config["leverage"] = 5
    bridge.config["next_leverage"] = 10
    event = {
        "key": "live_0001:entry:SOLUSDT",
        "action": "entry",
        "episode_id": "live_0001",
        "symbol": "SOLUSDT",
        "side": "buy",
        "kind": "limit",
        "entry": 61.35,
        "sl": 60.72,
        "tp1": 62.30,
        "tp2": 63.00,
        "clOrdId": "bntEnextlev",
        "status": "queued",
        "attempts": 0,
        "attempted": False,
        "created_at": 1.0,
    }
    result = bridge._sync_entry(event)
    assert result["status"] == "pending"
    assert result["quantity"] == "1.62"
    assert ("leverage", "SOLUSDT", 10) in client.calls
    assert bridge.config["leverage"] == 10
    assert bridge._episode_state("live_0001")["leverage"] == 10


def test_binance_verify_open_settings_uses_episode_leverage(tmp_path):
    client = FakeRolloverClient(initial_position=_open_position())
    bridge = _bridge(tmp_path, client)
    bridge.config["leverage"] = 5
    bridge.config["next_leverage"] = 20
    bridge._state["episodes"]["live_0001"] = {"leverage": 5}
    bridge._verify_open_settings(
        _open_position(), {"episode_id": "live_0001"}
    )
