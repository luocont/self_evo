import json
import threading
from decimal import Decimal
from types import SimpleNamespace

from sim.engine import Episode, EpisodeRunner, EpisodeState, Order, Position
from web import binance_broker, live


def _runner():
    runner = EpisodeRunner(SimpleNamespace(), "live_sync", use_ticks=False)
    runner.ep = Episode(
        episode_id="live_sync", start_index=0, real_time_start=100,
        cycle="震荡区间", upper=105.0, lower=95.0, atr=1.0, steps=[],
    )
    runner.active = True
    return runner


def test_entry_fill_gate_blocks_local_fill_until_exchange_confirms():
    runner = _runner()
    runner.state = EpisodeState(
        pending=Order("stop", "buy", 100.0, 95.0, 110.0, 115.0),
    )
    runner.entry_fill_gate = lambda order, is_add: False
    bar = {"time": 100, "open": 99.8, "high": 100.6, "low": 99.5, "close": 100.2}
    assert runner.fill_live_pending(0, bar) is False
    assert runner.state.pending is not None
    assert runner.state.position is None
    runner.entry_fill_gate = lambda order, is_add: True
    assert runner.fill_live_pending(0, bar) is True
    assert runner.state.position is not None
    assert runner.state.position.entry == 100.0


def test_adopt_and_rollback_and_phantom_methods():
    runner = _runner()
    runner.state = EpisodeState(
        pending=Order("limit", "buy", 57.26, 57.10, 57.60, 57.90),
    )
    bar = {"time": 101, "open": 57.30, "high": 57.40, "low": 57.20, "close": 57.32}
    assert runner.adopt_live_position(
        side="buy", entry=57.28, sl=57.10, tp1=57.60, tp2=57.90,
        units=1.0, j=1, bar=bar,
    )
    assert runner.state.position is not None
    assert runner.state.position.entry == 57.28
    assert runner.state.pending is None
    assert runner.ep.steps[-1]["extra"]["exchange_sync"] is True

    add_runner = _runner()
    add_runner.state = EpisodeState(
        position=Position("buy", 57.30, 57.10, 57.60, 57.90),
        pending=Order("stop", "buy", 57.60, 57.10, 57.60, 57.90),
    )
    assert add_runner.adopt_live_position(
        side="buy", entry=57.45, sl=57.10, tp1=57.60, tp2=57.90,
        units=2.0, j=1, bar=bar,
    )
    assert add_runner.state.position.entry == 57.45
    assert add_runner.state.position.units == 2.0
    assert add_runner.state.pending is None

    rollback = _runner()
    rollback.state = EpisodeState(
        pending=Order("stop", "buy", 57.54, 57.40, 57.70, 58.18),
    )
    assert rollback.rollback_live_pending(1, bar, reason="-2021 拒单，已回滚")
    assert rollback.state.pending is None
    assert rollback.ep.steps[-1]["decision"]["action"] == "cancel"
    assert rollback.ep.steps[-1]["extra"]["rejected_rollback"] is True

    phantom = _runner()
    phantom.state = EpisodeState(
        position=Position("buy", 57.54, 57.40, 57.70, 58.18, half_closed=True),
    )
    phantom._reviews.append((0, {}, None, None))
    assert phantom.abort_live_phantom(1, bar, reason="币安无持仓")
    assert phantom.done is True
    assert phantom.state.position is None
    assert phantom.ep.result_R is None
    assert phantom.ep.outcome == "币安无持仓"
    assert phantom._reviews == []

    closed = _runner()
    closed.state = EpisodeState(
        position=Position("buy", 57.54, 57.40, 57.70, 58.18),
    )
    exit_bar = {"time": 102, "open": 57.45, "high": 57.50, "low": 57.35, "close": 57.40}
    assert closed.finish_live_exchange(2, exit_bar, 57.40, outcome="止损")
    assert closed.done is True
    assert closed.ep.outcome == "止损"
    assert closed.ep.result_R is not None


class FakeSyncClient:
    def __init__(self, position=None, order_row=None):
        self.position_state = position
        self.order_row = order_row

    def position_snapshot(self, symbol):
        return self.position_state, 5.0

    def get_order(self, symbol, *, order_id="", clid=""):
        return self.order_row


def _bridge(tmp_path, client):
    config_file = tmp_path / "binance.json"
    config_file.write_text(json.dumps({
        "api_key": "k", "secret_key": "s", "enabled": True,
        "base": "https://testnet.binancefuture.com",
        "margin_usdt": 10, "leverage": 5, "symbol": "SOLUSDT",
    }), encoding="utf-8")
    bridge = binance_broker.BinanceExecutionBridge(config_file=config_file)
    bridge._client = client
    bridge._state["episodes"]["live_1"] = {"opened": False, "flat": False}
    bridge._state["events"]["live_1:entry:a:SOLUSDT"] = {
        "key": "live_1:entry:a:SOLUSDT", "action": "entry",
        "episode_id": "live_1", "symbol": "SOLUSDT", "status": "failed",
        "last_error": "币安合约 -2021: Order would immediately trigger.",
        "created_at": 1.0,
    }
    return bridge


def test_execution_snapshot_marks_failed_entry_rejected(tmp_path):
    bridge = _bridge(tmp_path, FakeSyncClient())
    snap = bridge.execution_snapshot("live_1", "SOLUSDT")
    assert snap["ok"] is True
    assert snap["position"] is None
    assert snap["entry_rejected"] is True
    assert "-2021" in snap["reject_reason"]


def test_execution_snapshot_marks_canceled_entry_order_rejected(tmp_path):
    client = FakeSyncClient(order_row={"status": "CANCELED"})
    bridge = _bridge(tmp_path, client)
    bridge._state["events"]["live_1:entry:a:SOLUSDT"] = {
        "key": "live_1:entry:a:SOLUSDT", "action": "entry",
        "episode_id": "live_1", "symbol": "SOLUSDT", "status": "done",
        "result": {"status": "pending", "order_id": "123"},
        "orderId": "123", "clOrdId": "bntE123",
        "created_at": 1.0,
    }
    snap = bridge.execution_snapshot("live_1", "SOLUSDT")
    assert snap["entry_rejected"] is True
    assert "CANCELED" in snap["reject_reason"]


def test_execution_snapshot_returns_real_exchange_position(tmp_path):
    client = FakeSyncClient(position={
        "side": "buy", "quantity": Decimal("0.81"), "avg_px": 57.65,
        "upl": 0.12, "liquidation_price": 45.0,
    })
    bridge = _bridge(tmp_path, client)
    snap = bridge.execution_snapshot("live_1", "SOLUSDT")
    assert snap["ok"] is True
    assert snap["entry_rejected"] is False
    assert snap["position"]["side"] == "buy"
    assert snap["position"]["quantity"] == 0.81
    assert snap["position"]["avg_px"] == 57.65
    assert bridge._status["position_contracts"] == 0.81


def _engine(runner):
    engine = object.__new__(live.LiveEngine)
    engine.source = "binance"
    engine.symbol = "SOLUSDT"
    engine.interval = "1m"
    engine.price = 57.8
    engine.runner = runner
    engine.lock = threading.RLock()
    engine.m15 = None
    engine.forming = None
    engine._binance_sync_ts = 0.0
    engine._binance_last_snapshot = None
    engine._last_binance_sync_error = ""
    engine._binance_close_pending = False
    engine.error = ""
    engine.feishu_webhook_url = ""
    engine._checkpoint_path = None
    engine._notify_step_events = lambda **kwargs: None
    return engine


def _patch_bridge(monkeypatch, snapshot):
    monkeypatch.setattr(binance_broker.BRIDGE, "enabled", True)
    monkeypatch.setattr(binance_broker.BRIDGE, "configured", True)
    monkeypatch.setattr(binance_broker.BRIDGE, "enqueue", lambda *a, **k: True)
    monkeypatch.setattr(
        binance_broker.BRIDGE, "execution_snapshot",
        lambda *args, **kwargs: snapshot,
    )


def test_reconcile_adopts_confirmed_exchange_fill(monkeypatch):
    runner = _runner()
    runner.state = EpisodeState(
        pending=Order("limit", "buy", 57.26, 57.15, 57.42, 57.55),
    )
    engine = _engine(runner)
    _patch_bridge(monkeypatch, {
        "ok": True, "position": {"side": "buy", "quantity": 0.76, "avg_px": 57.28},
        "episode": {"opened": False, "flat": False, "sl": 57.15, "tp1": 57.42, "tp2": 57.55},
        "entry_rejected": False, "entry_target_units": 1, "entry_base_quantity": None,
    })
    assert engine._reconcile_binance_execution(force=True) is True
    assert runner.state.pending is None
    assert runner.state.position is not None
    assert runner.state.position.entry == 57.28
    assert runner.state.position.side == "buy"


def test_reconcile_rolls_back_rejected_local_pending(monkeypatch):
    runner = _runner()
    runner.state = EpisodeState(
        pending=Order("stop", "buy", 57.54, 57.40, 57.70, 58.05),
    )
    engine = _engine(runner)
    _patch_bridge(monkeypatch, {
        "ok": True, "position": None,
        "episode": {"opened": False, "flat": False},
        "entry_rejected": True,
        "reject_reason": "币安合约 -2021: Order would immediately trigger.",
    })
    assert engine._reconcile_binance_execution(force=True) is True
    assert runner.state.pending is None
    assert runner.state.position is None


def test_reconcile_aborts_unconfirmed_phantom_position(monkeypatch):
    runner = _runner()
    runner.state = EpisodeState(
        position=Position("buy", 57.54, 57.40, 57.70, 58.18, half_closed=True),
    )
    engine = _engine(runner)
    _patch_bridge(monkeypatch, {
        "ok": True, "position": None,
        "episode": {"opened": False, "flat": True, "close_reason": "half_flat"},
        "entry_rejected": True, "reject_reason": "half_flat",
    })
    assert engine._reconcile_binance_execution(force=True) is True
    assert runner.done is True
    assert runner.state.position is None
    assert runner.ep.outcome.startswith("币安无持仓")


def test_reconcile_closes_local_position_when_exchange_flat(monkeypatch):
    runner = _runner()
    runner.state = EpisodeState(
        position=Position("buy", 57.54, 57.40, 57.70, 58.18),
    )
    engine = _engine(runner)
    engine.forming = {"time": 102, "open": 57.45, "high": 57.50, "low": 57.35, "close": 57.40}
    _patch_bridge(monkeypatch, {
        "ok": True, "position": None,
        "episode": {"opened": True, "flat": True, "close_reason": "exchange_flat"},
        "entry_rejected": False,
    })
    assert engine._reconcile_binance_execution(force=True) is True
    assert runner.done is True
    assert runner.ep.outcome == "止损"
    assert runner.ep.result_R is not None


def test_snapshot_unavailable_does_not_change_local_state(monkeypatch):
    runner = _runner()
    runner.state = EpisodeState(
        position=Position("buy", 57.54, 57.40, 57.70, 58.18),
    )
    engine = _engine(runner)
    _patch_bridge(monkeypatch, {"ok": False, "error": "币安合约请求超时", "position": None})
    assert engine._reconcile_binance_execution(force=True) is False
    assert runner.state.position is not None
    assert runner.done is False


def test_sync_live_half_closed_updates_engine_state():
    runner = _runner()
    runner.state = EpisodeState(
        position=Position("buy", 57.54, 57.40, 57.70, 58.18),
        pending=Order("stop", "buy", 57.80, 57.40, 57.70, 58.18),
    )
    assert runner.sync_live_half_closed(
        bar={"time": 103, "open": 57.7, "high": 57.8, "low": 57.6, "close": 57.75}
    ) is True
    assert runner.state.position.half_closed is True
    assert runner.state.position.realized_R > 0
    assert runner.state.pending is None
    assert runner.sync_live_half_closed() is False


def test_reconcile_adopts_exchange_position_when_local_flat(monkeypatch):
    runner = _runner()
    runner.state = EpisodeState()
    engine = _engine(runner)
    _patch_bridge(monkeypatch, {
        "ok": True,
        "position": {"side": "buy", "quantity": 0.76, "avg_px": 57.28},
        "episode": {
            "opened": True, "flat": False,
            "sl": 57.15, "tp1": 57.42, "tp2": 57.55, "units": 1,
        },
        "entry_rejected": False, "episode_units": 1,
        "open_quantity": "0.76",
    })
    assert engine._reconcile_binance_execution(force=True) is True
    assert runner.state.position is not None
    assert runner.state.position.entry == 57.28
    assert runner.state.position.side == "buy"


def test_reconcile_syncs_exchange_half_close(monkeypatch):
    runner = _runner()
    runner.state = EpisodeState(
        position=Position("buy", 57.54, 57.40, 57.70, 58.18),
    )
    engine = _engine(runner)
    _patch_bridge(monkeypatch, {
        "ok": True,
        "position": {"side": "buy", "quantity": 0.40, "avg_px": 57.54},
        "episode": {
            "opened": True, "flat": False,
            "sl": 57.40, "tp1": 57.70, "tp2": 58.18,
            "units": 1, "half_closed": True,
        },
        "entry_rejected": False, "episode_units": 1,
        "open_quantity": "0.80",
    })
    assert engine._reconcile_binance_execution(force=True) is True
    assert runner.state.position.half_closed is True
    assert runner.state.position.realized_R > 0


def test_xauusdt_is_mapped_to_binance_execution():
    engine = object.__new__(live.LiveEngine)
    engine.source = "binance"
    engine.symbol = "XAUUSDT"
    assert engine._binance_execution_symbol() == "XAUUSDT"

    engine.symbol = "SOLUSDT"
    assert engine._binance_execution_symbol() == "SOLUSDT"
