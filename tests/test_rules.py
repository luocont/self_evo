import json

import pytest

from sim import config as C
from sim import rules
from web import binance_broker


def test_stop_cap_tightens_wide_long_and_keeps_rr_above_target():
    sl, tp1, tp2 = rules.enforce(
        "buy", entry=100.0, sl=98.0, tp1=102.0, tp2=104.0,
        max_stop_pct=0.005,
    )
    assert sl == pytest.approx(99.5)
    assert (tp1, tp2) == (102.0, 104.0)
    assert rules.rr1_of("buy", 100.0, sl, tp1) == pytest.approx(4.0)


def test_stop_cap_tightens_short_symmetrically():
    sl, _, _ = rules.enforce(
        "sell", entry=100.0, sl=102.0, tp1=98.0, tp2=97.0,
        max_stop_pct=0.005,
    )
    assert sl == pytest.approx(100.5)


def test_rr_widening_never_breaks_stop_cap():
    # reward=0.5, original risk=0.2 -> rr=2.5. 拉远到 rr=1.5 需要 risk=0.3333，
    # 0.3333 <= 0.5 上限，允许拉远。
    sl, _, _ = rules.enforce(
        "buy", entry=100.0, sl=99.8, tp1=100.5, tp2=101.0,
        max_stop_pct=0.005,
    )
    assert sl == pytest.approx(100.0 - 0.5 / 1.5)


def test_rr_min_tightens_inside_stop_cap():
    # risk 0.5% capped; reward 0.2 -> rr<1 -> tighten to risk=0.2
    sl, _, _ = rules.enforce(
        "buy", entry=100.0, sl=99.0, tp1=100.2, tp2=100.4,
        max_stop_pct=0.005,
    )
    assert sl == pytest.approx(99.8)


def test_enforce_reads_runtime_stop_cap(monkeypatch):
    monkeypatch.setattr(C, "MAX_STOP_PCT", 0.005)
    sl, _, _ = rules.enforce("buy", 100.0, 95.0, 101.0, 102.0)
    assert sl == pytest.approx(99.5)


def test_load_config_derives_and_clamps_stop_cap(tmp_path):
    def load(raw):
        path = tmp_path / "binance.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return binance_broker.load_config(path)

    base = {
        "api_key": "k", "secret_key": "s", "enabled": True,
        "base": "https://testnet.binancefuture.com", "symbol": "SOLUSDT",
    }
    cfg20 = load(dict(base, leverage=20))
    assert cfg20["max_stop_pct"] == pytest.approx(0.005)
    cfg5 = load(dict(base, leverage=5))
    assert cfg5["max_stop_pct"] == pytest.approx(0.02)
    override = load(dict(base, leverage=20, max_stop_pct=0.01))
    assert override["max_stop_pct"] == pytest.approx(0.01)
    clamped = load(dict(base, leverage=20, max_stop_pct=9))
    assert clamped["max_stop_pct"] == pytest.approx(0.5)


def test_bridge_rejects_stop_beyond_20x_cap(tmp_path):
    config_file = tmp_path / "binance.json"
    config_file.write_text(json.dumps({
        "api_key": "k", "secret_key": "s", "enabled": True,
        "base": "https://testnet.binancefuture.com",
        "margin_usdt": 9.5, "leverage": 20, "symbol": "SOLUSDT",
    }), encoding="utf-8")
    bridge = binance_broker.BinanceExecutionBridge(config_file=config_file)
    bridge._verify_stop_risk(100.0, 99.5)
    with pytest.raises(binance_broker.BinanceBridgeError, match="超过"):
        bridge._verify_stop_risk(100.0, 99.4)
