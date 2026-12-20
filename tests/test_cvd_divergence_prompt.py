from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from microstructure import tradeflow
from sim import cards as K, prompt as P
from web import binance_feed, live


def _make_bullish_div_df():
    """构造与实盘图一致的看涨 CVD 底背离：
    先跌出第一个低点（强主动卖盘，CVD 创低），反弹后再跌出更低的低点（含下影线收阳），
    但买盘承接使 CVD 明显高于前低。
    """
    specs = [
        # (open, high, low, close, vol, taker_buy)
        (110, 111, 108, 109, 100, 30),   # 0: delta -40, cvd -40
        (109, 110, 106, 107, 100, 30),   # 1: delta -40, cvd -80
        (107, 108, 104, 105, 100, 25),   # 2: delta -50, cvd -130
        (105, 106, 102, 103, 120, 20),   # 3: delta -80, cvd -210
        (103, 104, 100, 101, 150, 25),   # 4: 第一个波段低点 low=100, delta -100, cvd -310
        (101, 104, 101, 103, 100, 70),   # 5: 反弹 delta +40, cvd -270
        (103, 106, 103, 105, 100, 75),   # 6: 反弹 delta +50, cvd -220
        (105, 108, 104, 107, 100, 70),   # 7: 波段高点 high=108, delta +40, cvd -180
        (107, 107, 104, 105, 80, 35),    # 8: 回落 delta -10, cvd -190
        (105, 106, 103, 104, 80, 35),    # 9: 回落 delta -10, cvd -200
        (104, 105, 101, 102, 80, 35),    # 10: 回落 delta -10, cvd -210
        (102, 103, 99.5, 100, 90, 42),   # 11: delta -6, cvd -216
        (100, 101, 98.5, 99, 90, 44),    # 12: delta -2, cvd -218
        (99, 102, 97.5, 101.5, 140, 95), # 13: 第二个更低低点 low=97.5(收阳), delta +50, cvd -168 > -310
        (101.5, 104, 101, 103.5, 120, 85),  # 14: 跟随阳线 delta +50, cvd -118
    ]
    # 前置 10 根平稳线以满足 20 根窗口检查
    prefix = [(111, 112, 110, 111, 50, 25)] * 10
    rows = []
    t0 = 1_700_000_000
    for i, (o, h, l, c, v, b) in enumerate(prefix + specs):
        rows.append({
            "time": t0 + i * 900,
            "open": float(o), "high": float(h), "low": float(l), "close": float(c),
            "ema20": 106.0, "atr": 2.0,
            "tick_volume": float(v), "taker_buy_volume": float(b),
        })
    return pd.DataFrame(rows)


def test_bars_to_text_and_cards_include_delta_and_window_cvd():
    df = _make_bullish_div_df().tail(4).reset_index(drop=True)
    txt = P.bars_to_text(df)
    lines = txt.splitlines()
    assert lines[0] == "序号 开 高 低 收 ema20 量 净量 cvd"
    # 窗口归零：第一根 delta=-6 -> cvd=-6；第二根 delta=-2 -> cvd=-8；第三根 +50 -> +42；第四根 +50 -> +92
    assert lines[1].endswith(" 90 -6 -6")
    assert lines[2].endswith(" 90 -2 -8")
    assert lines[3].endswith(" 140 +50 +42")
    assert lines[4].endswith(" 120 +50 +92")

    # include_flow=False 时隐藏净量与 cvd
    no_flow = P.bars_to_text(df, include_flow=False).splitlines()
    assert no_flow[0] == "序号 开 高 低 收 ema20 量"

    # 经验卡也同步保留净量与 cvd
    card_bars = K._bars_text(df).split(";")
    assert card_bars[2].endswith(",140,+50,+42")
    assert card_bars[3].endswith(",120,+50,+92")


def test_cvd_pivots_and_decide_prompt_expose_bullish_divergence():
    df = _make_bullish_div_df()
    pv = P.cvd_pivots_text(df)
    assert "近期波段低点" in pv
    assert "低100.00" in pv and "低97.50" in pv
    assert "价更低而CVD更高" in pv

    with patch.object(P.D, "h1_closed_before", return_value=pd.DataFrame()):
        sys_p, user_p = P.build_decide_prompt(df, "挂单: stop sell 入场98.0", "下跌通道", "", include_flow=True)
        assert "CVD 背离自主判断参考" in sys_p
        assert "cancel" in sys_p
        assert "近期波段与 CVD 对照" in user_p
        assert "价更低而CVD更高" in user_p
        assert "净量 cvd" in user_p

        _, user_no_flow = P.build_decide_prompt(df, "空仓", "下跌通道", "", include_flow=False)
        assert "近期波段与 CVD 对照" not in user_no_flow
        assert "净量 cvd" not in user_no_flow


def test_decide_prompt_respects_pyramid_add_toggle():
    df = _make_bullish_div_df()
    with patch.object(P.D, "h1_closed_before", return_value=pd.DataFrame()):
        enabled, _ = P.build_decide_prompt(df, "空仓", "震荡区间", "", allow_add=True)
        disabled, _ = P.build_decide_prompt(df, "空仓", "震荡区间", "", allow_add=False)
    assert "持仓且方向相同时挂同向突破加仓单" in enabled
    assert "同方向 place_stop/place_limit" in enabled
    assert "持仓且方向相同时挂同向突破加仓单" not in disabled
    assert "当前“持仓期间同向加仓”已关闭" in disabled
    assert "程序会直接忽略" in disabled


def test_tradeflow_detects_wick_reversal_bullish_divergence():
    df = _make_bullish_div_df()
    res = tradeflow.features(df, "15m")
    assert res["available"] is True
    assert res["divergence"] == "bullish"
    assert "看涨底背离" in res["text"]


def test_live_market_context_merges_main_tf_flow_and_bars_exposes_delta():
    df = _make_bullish_div_df()
    e = live.LiveEngine.__new__(live.LiveEngine)
    e.source, e.symbol, e.interval = "binance_spot", "BTCUSDT", "15m"
    e.orderflow_on, e.heat_ai_on = True, False
    e.lock = live.threading.RLock()
    e.m15 = df
    e.h1 = df.tail(5).copy()
    e.forming = {
        "time": int(df["time"].iloc[-1]) + 900,
        "open": 103.5, "high": 105.0, "low": 103.0, "close": 104.5,
        "tick_volume": 80.0, "taker_buy_volume": 55.0,
    }
    e.forming_h1 = None

    # 1m 快照存在但无背离，主周期 15m 有看涨背离 -> 合并后保留主周期文本与 divergence
    mock_1m = {
        "source": "binance_spot", "symbol": "BTCUSDT", "interval": "15m",
        "available_ms": 1, "age_s": 1,
        "flow": {"available": True, "interval": "1m", "text": "1m短线流", "divergence": None},
    }
    with patch("microstructure.context.at_close", return_value=mock_1m):
        ctx = e._market_context(df)
    assert ctx["flow"]["divergence"] == "bullish"
    assert "1m短线流" in ctx["flow"]["text"]
    assert "当前周期15m" in ctx["flow"]["text"]

    # /api/bars 返回逐根 delta 及 forming.delta
    payload = e.bars()
    assert payload["m15"][-1]["delta"] == 50.0
    assert payload["forming"]["delta"] == 30.0

    # decode_klines 对未收盘 forming 也保留 taker_buy_volume
    raw = [[(int(df["time"].iloc[-1]) + 900) * 1000, "103", "105", "102", "104", "80",
            9_999_999_999_999, "8000", 12, "55", "5500", "0"]]
    _, fm = binance_feed.decode_klines(raw, 10)
    assert fm is not None and fm["taker_buy_volume"] == 55.0
