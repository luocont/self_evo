import threading
from types import SimpleNamespace

import pandas as pd

from sim import prompt as prompt_module
from sim.ai_decider import AIDecider
from sim.engine import EpisodeRunner, ExecutionCosts, Position, _exit_hit
from web import binance_broker, live


def _bars():
    return pd.DataFrame([
        {
            "time": 2, "open": 99.8, "high": 100.2, "low": 99.7,
            "close": 100.1, "atr": 0.4, "ema20": 99.9, "volume": 10.0,
        }
    ])


def test_ai_dynamic_take_profit_hits_only_configured_line():
    position = Position("buy", 100.0, 99.0, 0.0, 0.0, ai_tp=101.2)
    done, price, outcome = _exit_hit(
        position,
        {"open": 100.5, "high": 101.1, "low": 100.4, "close": 100.9},
        1,
        use_ticks=False,
        ai_managed_exit=True,
    )
    assert done is False
    assert price is None

    done, price, outcome = _exit_hit(
        position,
        {"open": 100.8, "high": 101.3, "low": 100.7, "close": 101.2},
        2,
        use_ticks=False,
        ai_managed_exit=True,
    )
    assert done is True
    assert price == 101.2
    assert outcome == "AI动态止盈"


def test_ai_dynamic_tp_mode_forbids_automatic_close_but_allows_manual_close():
    runner = object.__new__(EpisodeRunner)
    runner.ai_managed_exit = True
    runner.state = SimpleNamespace(
        position=Position("buy", 100.0, 99.0, 0.0, 0.0),
        risk=1.0,
    )
    runner.costs = ExecutionCosts(commission=5.0)
    automatic_ok, automatic_reason = runner._validate_close(71, 101.2)
    manual_ok, _ = runner._validate_close(71, 101.2, manual=True)
    assert automatic_ok is False
    assert "动态止盈线" in automatic_reason
    assert manual_ok is True


def test_ai_take_profit_retries_invalid_line_and_uses_previous_snapshot(monkeypatch):
    ai = AIDecider()
    monkeypatch.setattr(ai, "_observe", lambda ctx: setattr(ai, "market_context", {}))
    monkeypatch.setattr(ai, "_extra", lambda phase: "")
    monkeypatch.setattr(ai, "_include_flow", lambda: False)
    seen = []
    responses = iter([
        ({"tp_line": 100.1, "reason": "太近"}, "first"),
        ({"tp_line": 101.2, "reason": "结构阻力"}, "second"),
    ])

    def fake_ask(system, user, max_tokens, phase):
        seen.append(user)
        return next(responses)

    monkeypatch.setattr(ai, "_ask_json", fake_ask)
    monkeypatch.setattr(prompt_module, "h1_text", lambda *args, **kwargs: "")
    state = SimpleNamespace(
        position=Position("buy", 100.0, 99.0, 0.0, 0.0),
        pending=None,
    )
    result = ai.decide_take_profit(
        _bars(), state, 100.2, 100.10, {"price": 100.2},
        {"price": 100.05}, tick_size=0.01,
    )
    assert result == (101.2, "结构阻力")
    assert "上一次越过含费保本线" in seen[0]
    assert "止盈线被打回" in seen[1]


def test_ai_take_profit_redraws_after_retreat_and_passes_prior_cross(monkeypatch):
    class FakeAI:
        def __init__(self):
            self.calls = []

        def decide_take_profit(self, ctx, state, current_price, breakeven,
                               current_snapshot, previous_snapshot, **kwargs):
            self.calls.append((current_price, dict(current_snapshot), dict(previous_snapshot)))
            return (101.0 if len(self.calls) == 1 else 100.8), "重画"

    fake_ai = FakeAI()
    position = Position("buy", 100.0, 99.0, 0.0, 0.0)
    runner = SimpleNamespace(
        done=False,
        active=True,
        skip_left=0,
        ep=object(),
        ai_managed_exit=True,
        state=SimpleNamespace(position=position, pending=None),
        plan=SimpleNamespace(cycle="上涨通道", upper=102.0, lower=99.5),
    )
    engine = object.__new__(live.LiveEngine)
    engine.lock = threading.RLock()
    engine.runner = runner
    engine.ai = fake_ai
    engine.price = 100.2
    engine.forming = {"time": 3, "open": 100.0, "high": 100.3, "low": 99.9, "close": 100.2}
    engine.h1 = pd.DataFrame()
    engine.interval = "5m"
    engine._ai_tp_retry_after = 0.0
    engine._save_active = lambda: None
    engine._set_busy = lambda *args, **kwargs: None
    engine._sync_binance_transition = lambda *args, **kwargs: None
    monkeypatch.setattr(binance_broker.BRIDGE, "_instrument", lambda symbol: {"tick_size": 0.01})

    assert engine._check_ai_tp_crossing(_bars()) == 0.0
    assert position.ai_tp == 101.0
    engine.price = 100.25
    assert engine._check_ai_tp_crossing(_bars()) is None
    assert len(fake_ai.calls) == 1

    engine.price = 100.0
    assert engine._check_ai_tp_crossing(_bars()) == 0.0
    assert position.ai_tp == 0.0
    assert position.ai_tp_last_cross_snapshot["price"] == 100.2

    engine.price = 100.3
    assert engine._check_ai_tp_crossing(_bars()) == 0.0
    assert len(fake_ai.calls) == 2
    assert fake_ai.calls[1][1]["price"] == 100.3
    assert fake_ai.calls[1][2]["price"] == 100.2
    assert position.ai_tp == 100.8
    assert position.ai_tp_cross_count == 2
