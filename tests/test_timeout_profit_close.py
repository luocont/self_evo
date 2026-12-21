from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from sim import ai_decider
from sim import engine as E
from sim import prompt as P


class HoldDecider:
    def plan(self, _):
        return E.ZonePlan("震荡区间", 110, 90)

    def decide(self, ctx, state):
        return E.BarDecision("hold")


def make_runner(bars=None):
    bars = bars or [
        (99, 101, 98, 100),
        (100, 104, 99, 102),
        (102, 105, 100, 103),
        (103, 104, 98, 99),
    ]
    df = pd.DataFrame(bars, columns=["open", "high", "low", "close"])
    df["time"] = df.index * 900
    df["atr"] = 1.0
    runner = E.EpisodeRunner(HoldDecider(), "timeout-profit", use_ticks=False)
    runner.begin(df, 0)
    runner.feed(df, 1)
    runner.state.position = E.Position("buy", 100, 95, 110, 120, initial_risk=5)
    runner.state.risk = 5
    return runner, df


def test_close_is_rejected_before_round_70():
    runner, df = make_runner()
    runner.step = 68  # 下一根是第 69 轮
    runner.commit_decision(df, 2, E.BarDecision("close", reason="想提前锁利"))
    assert not runner.done
    assert runner.state.position is not None
    step = runner.ep.steps[-1]
    assert step["decision"]["action"] == "close"
    assert step["extra"]["applied"] is False
    assert "70" in step["decision"]["reason"]


def test_close_executes_on_profitable_bar_from_round_70():
    runner, df = make_runner()
    runner.step = 69  # 这一根是第 70 轮
    runner.commit_decision(df, 2, E.BarDecision("close", reason="浮盈锁利"))
    assert runner.done
    assert runner.state.position is not None
    assert runner.ep.outcome == "尾段浮盈平仓"
    assert runner.ep.gross_R == 0.6
    assert runner.ep.net_R == 0.6
    step = runner.ep.steps[-1]
    assert step["decision"]["action"] == "close"
    assert step["extra"]["applied"] is True
    assert step["extra"]["exit"] == 103.0
    assert step["extra"]["outcome"] == "尾段浮盈平仓"


def test_close_is_rejected_when_mark_to_market_is_losing():
    runner, df = make_runner(bars=[
        (99, 101, 98, 100),
        (100, 102, 97, 98),
        (98, 99, 96, 97),
    ])
    runner.step = 74  # 第 75 轮
    runner.commit_decision(df, 2, E.BarDecision("close", reason="止损前想跑"))
    assert not runner.done
    assert runner.state.position is not None
    step = runner.ep.steps[-1]
    assert step["extra"]["applied"] is False
    assert "不满足浮盈锁利条件" in step["decision"]["reason"]


def test_close_is_rejected_when_profit_does_not_cover_costs():
    runner, df = make_runner(bars=[
        (99, 101, 98, 100),
        (100, 100.2, 99, 100.1),
        (100.1, 100.2, 100, 100.1),
    ])
    runner.costs = E.ExecutionCosts(commission=10)
    runner.step = 69
    runner.commit_decision(df, 2, E.BarDecision("close", reason="覆盖手续费"))
    assert not runner.done
    step = runner.ep.steps[-1]
    assert step["extra"]["applied"] is False
    assert "预计本局净收益" in step["decision"]["reason"]


def test_profitable_close_takes_precedence_over_final_timeout():
    runner, df = make_runner()
    runner.step = 79  # 第 80 轮
    runner.commit_decision(df, 2, E.BarDecision("close", reason="最后一轮先锁利"))
    assert runner.done
    assert runner.ep.outcome == "尾段浮盈平仓"
    assert runner.ep.outcome != "超时平仓"


def test_losing_position_still_times_out_at_max_bars():
    df = pd.DataFrame([
        (99, 101, 98, 100),
        (100, 101, 97, 98),
        (98, 99, 96, 97),
        (97, 98, 95.5, 96),
    ], columns=["open", "high", "low", "close"])
    df["time"] = df.index * 900
    df["atr"] = 1.0
    decider = SimpleNamespace(
        plan=lambda _: E.ZonePlan("震荡区间", 110, 90),
        decide=lambda ctx, state: E.BarDecision("close"),
    )
    with patch.object(E.C, "MAX_BARS", 3), patch.object(E.C, "TIMEOUT_CLOSE_FROM_BAR", 2):
        runner = E.EpisodeRunner(decider, "timeout-final", use_ticks=False)
        runner.begin(df, 0)
        runner.feed(df, 1)
        runner.state.position = E.Position("buy", 100, 90, 110, 120, initial_risk=10)
        runner.state.risk = 10
        runner.feed(df, 2)  # 第 2 轮：浮亏，close 被拒绝
        assert not runner.done
        runner.feed(df, 3)  # 第 3 轮：仍浮亏，close 被拒绝后触发最终超时
    assert runner.done
    assert runner.ep.outcome == "超时平仓"
    assert runner.ep.gross_R < 0


def test_prompt_exposes_round_pnl_and_profit_close_permission():
    df = pd.DataFrame([
        {"time": 0, "open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0,
         "ema20": 100.0, "atr": 1.0, "tick_volume": 10.0},
    ])
    ctx = {
        "round_no": 72,
        "max_bars": 80,
        "close_from_bar": 70,
        "mark_price": 103.0,
        "has_position": True,
        "side": "buy",
        "entry": 100.0,
        "unrealized_R": 0.6,
        "realized_R": 0.0,
        "net_R": 0.58,
        "close_allowed": True,
    }
    with patch.object(P.D, "h1_closed_before", return_value=pd.DataFrame()):
        system, user = P.build_decide_prompt(
            df, "持仓: buy 入场100.00", "震荡区间", "",
            timeout_context=ctx,
        )
    assert "close" in system
    assert "第 70 轮起" in system
    assert "当前第 72/80 轮" in user
    assert "当前持仓浮动 +0.600R" in user
    assert "预计本局净收益 +0.580R" in user
    assert "优先输出" in user


def test_prompt_does_not_allow_close_when_still_losing():
    df = pd.DataFrame([
        {"time": 0, "open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0,
         "ema20": 100.0, "atr": 1.0, "tick_volume": 10.0},
    ])
    ctx = {
        "round_no": 75,
        "max_bars": 80,
        "close_from_bar": 70,
        "mark_price": 97.0,
        "has_position": True,
        "side": "buy",
        "entry": 100.0,
        "unrealized_R": -0.6,
        "realized_R": 0.0,
        "net_R": -0.62,
        "close_allowed": False,
    }
    with patch.object(P.D, "h1_closed_before", return_value=pd.DataFrame()):
        _, user = P.build_decide_prompt(
            df, "持仓: buy 入场100.00", "震荡区间", "",
            timeout_context=ctx,
        )
    assert "不能 close" in user


def test_ai_decider_accepts_close_and_receives_timeout_context(monkeypatch):
    ai = ai_decider.AIDecider()
    ai.set_timeout_context({"round_no": 72, "close_allowed": True})
    captured = {}

    def fake_prompt(*args, timeout_context=None, **kwargs):
        captured["timeout_context"] = timeout_context
        return "system", "user"

    monkeypatch.setattr(ai_decider.P, "state_to_text", lambda state: "")
    monkeypatch.setattr(ai_decider.P, "build_decide_prompt", fake_prompt)
    ai._chat = Mock(return_value=('{"action":"close","reason":"浮盈锁利"}', {}))
    frame = pd.DataFrame([{"time": 0, "atr": 1.0}])
    decision = ai.decide(frame, SimpleNamespace(position=True))
    assert decision.action == "close"
    assert captured["timeout_context"]["round_no"] == 72
