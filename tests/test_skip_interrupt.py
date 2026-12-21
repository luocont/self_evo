import pandas as pd

from sim import engine as E


class _SkipDecider:
    def __init__(self, plans):
        self.plans = list(plans)
        self.calls = 0

    def plan(self, _warmup):
        plan = self.plans[min(self.calls, len(self.plans) - 1)]
        self.calls += 1
        return plan


def _prepared_runner(plans, *, j=210):
    rows = 220
    df = pd.DataFrame({
        "open": [95.0] * rows,
        "high": [95.5] * rows,
        "low": [94.5] * rows,
        "close": [95.0] * rows,
        "time": [i * 900 for i in range(rows)],
        "atr": [1.0] * rows,
    })
    decider = _SkipDecider(plans)
    runner = E.EpisodeRunner(decider, "skip-shock-test", use_ticks=False)
    runner.begin(df, j - 1)
    assert runner.skip_left == plans[0].skip
    return df, decider, runner, j


def _set_bar(df, j, *, open_, high, low, close, atr=1.0):
    df.loc[j, ["open", "high", "low", "close", "atr"]] = [open_, high, low, close, atr]


def test_quiet_bar_only_decrements_skip_counter():
    df, decider, runner, j = _prepared_runner([
        E.ZonePlan("震荡区间", 100, 90, "铁丝网", skip=10),
        E.ZonePlan("震荡区间", 100, 90),
    ])
    _set_bar(df, j, open_=95, high=96, low=94, close=95)  # 振幅=2ATR，不算“超过”
    runner.feed(df, j)
    assert decider.calls == 1
    assert runner.skip_left == 9
    assert not runner.active
    assert [e["event"] for e in runner.skip_events] == ["skip"]


def test_wide_bar_interrupts_skip_and_replans_immediately():
    df, decider, runner, j = _prepared_runner([
        E.ZonePlan("震荡区间", 100, 90, "铁丝网", skip=10),
        E.ZonePlan("上涨通道", 100, 90),
    ])
    _set_bar(df, j, open_=95, high=97.1, low=94.9, close=96)
    runner.feed(df, j)
    assert decider.calls == 2
    assert runner.skip_left == 0
    assert runner.active is True
    assert runner.skip_events[-1]["event"] == "skip_interrupt"
    assert "单根振幅" in runner.skip_events[-1]["reason"]


def test_close_breakout_above_original_zone_interrupts_skip():
    df, decider, runner, j = _prepared_runner([
        E.ZonePlan("震荡区间", 100, 90, "铁丝网", skip=10),
        E.ZonePlan("上涨通道", 105, 95),
    ])
    _set_bar(df, j, open_=102.6, high=103.3, low=102.5, close=103.2)
    runner.feed(df, j)
    assert decider.calls == 2
    assert runner.active is True
    assert runner.skip_events[-1]["event"] == "skip_interrupt"
    assert "上破原阻力" in runner.skip_events[-1]["reason"]


def test_close_breakout_below_original_zone_interrupts_skip():
    df, decider, runner, j = _prepared_runner([
        E.ZonePlan("震荡区间", 100, 90, "铁丝网", skip=10),
        E.ZonePlan("下跌通道", 95, 85),
    ])
    _set_bar(df, j, open_=87.2, high=87.5, low=86.7, close=86.8)
    runner.feed(df, j)
    assert decider.calls == 2
    assert runner.active is True
    assert runner.skip_events[-1]["event"] == "skip_interrupt"
    assert "下破原支撑" in runner.skip_events[-1]["reason"]


def test_passive_shock_waits_until_online_before_replanning():
    df, decider, runner, j = _prepared_runner([
        E.ZonePlan("震荡区间", 100, 90, "铁丝网", skip=10),
        E.ZonePlan("上涨通道", 105, 95),
    ])
    _set_bar(df, j, open_=95, high=97.5, low=94.9, close=96)
    runner.feed(df, j, passive=True)
    assert decider.calls == 1
    assert runner.skip_left == 1
    assert runner.skip_events[-1]["event"] == "skip_interrupt"

    _set_bar(df, j + 1, open_=96, high=96.5, low=95.5, close=96)
    runner.feed(df, j + 1, passive=False)
    assert decider.calls == 2
    assert runner.active is True
