from datetime import datetime

import pandas as pd
import pytest

from sim import config as C
from web import cn_futures_feed as CN
from web import live


def _ts(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN.CN_TZ).timestamp())


def _hourly_item(close_text: str, price: float) -> dict:
    return {"d": close_text, "o": str(price - 1), "h": str(price + 2),
            "l": str(price - 2), "c": str(price), "v": "10"}


@pytest.fixture(autouse=True)
def _clear_cache():
    CN._line_cache.clear()
    CN._quote_cache.clear()
    yield
    CN._line_cache.clear()
    CN._quote_cache.clear()


def test_normalize_symbol():
    assert CN.normalize_symbol("rb0") == "RB0"
    assert CN.normalize_symbol("SHFE:rb2605") == "RB2605"
    assert CN.normalize_symbol("CFFEX.IF0") == "IF0"
    assert CN.normalize_symbol("GFEX:si0") == "SI0"
    assert CN.normalize_symbol("BAD!") is None


def test_parse_quote_commodity_and_cffex():
    fields = [""] * 44
    fields[0], fields[1] = "螺纹钢连续", "150000"
    fields[2:6] = ["2947", "2971", "2937", "2940"]
    fields[13], fields[14], fields[17] = "1845766", "876042", "2026-12-21"
    commodity = CN._parse_quote('var hq_str_nf_RB0="%s";' % ",".join(fields))
    assert commodity["symbol"] == "RB0"
    assert commodity["price"] == 2940.0
    assert commodity["open"] == 2947.0
    assert commodity["high"] == 2971.0
    assert commodity["low"] == 2937.0
    assert commodity["ts"] == _ts("2026-12-21 15:00:00")

    cffex = [""] * 50
    cffex[0:5] = ["3921", "3947.2", "3912.2", "3920.8", "50991"]
    cffex[6], cffex[36], cffex[37] = "146315", "2026-12-21", "15:00:00"
    cffex[49] = "沪深300指数期货连续"
    parsed = CN._parse_quote('var hq_str_nf_IF0="%s";' % ",".join(cffex))
    assert parsed["symbol"] == "IF0"
    assert parsed["price"] == 3920.8
    assert parsed["volume"] == 50991.0
    assert parsed["open_interest"] == 146315.0
    assert parsed["ts"] == _ts("2026-12-21 15:00:00")


def test_parse_intraday_converts_end_time_to_open_time():
    items = [
        {"d": "2026-12-21 09:10:00", "o": "10", "h": "12", "l": "9", "c": "11", "v": "20"},
        {"d": "2026-12-21 09:05:00", "o": "9", "h": "11", "l": "8", "c": "10", "v": "15"},
    ]
    rows = CN._parse_intraday(items, 300)
    assert [row["time"] for row in rows] == [
        _ts("2026-12-21 09:00:00"),
        _ts("2026-12-21 09:05:00"),
    ]
    assert rows[0]["_close_time"] == _ts("2026-12-21 09:05:00")
    assert rows[1]["_close_time"] == _ts("2026-12-21 09:10:00")


def test_resample_hourly_uses_session_anchors():
    items = [
        _hourly_item("2026-12-21 10:00:00", 10),
        _hourly_item("2026-12-21 11:15:00", 12),
        _hourly_item("2026-12-21 14:15:00", 14),
        _hourly_item("2026-12-21 15:00:00", 16),
        _hourly_item("2026-12-21 22:00:00", 20),
        _hourly_item("2026-12-21 23:00:00", 22),
        _hourly_item("2026-12-22 01:00:00", 24),
    ]
    hourly = CN._parse_intraday(items, 3600)

    two = CN._resample_hourly(hourly, 2)
    assert [row["time"] for row in two] == [
        _ts("2026-12-21 09:00:00"),
        _ts("2026-12-21 13:00:00"),
        _ts("2026-12-21 21:00:00"),
        _ts("2026-12-21 23:00:00"),
    ]
    first = two[0]
    assert (first["open"], first["high"], first["low"], first["close"], first["tick_volume"]) == (
        9.0, 14.0, 8.0, 12.0, 20.0
    )

    four = CN._resample_hourly(hourly, 4)
    assert [row["time"] for row in four] == [
        _ts("2026-12-21 09:00:00"),
        _ts("2026-12-21 13:00:00"),
        _ts("2026-12-21 21:00:00"),
    ]
    night = four[-1]
    assert night["_close_time"] == _ts("2026-12-22 01:00:00")
    assert night["tick_volume"] == 30.0


def test_fetch_rows_uses_native_two_and_four_hour(monkeypatch):
    requested = []

    def request(url):
        requested.append(url)

        class Response:
            content = (
                b'var x=([{"d":"2026-12-21 14:00:00","o":"1","h":"2","l":"0","c":"1","v":"10"},'
                b'{"d":"2026-12-21 15:00:00","o":"1","h":"2","l":"0","c":"1","v":"10"}]);'
            )

        return Response()

    monkeypatch.setattr(CN, "_request", request)
    two_hour = CN._fetch_rows("RB0", "2h")
    four_hour = CN._fetch_rows("RB0", "4h")
    assert two_hour[-1]["time"] == _ts("2026-12-21 13:00:00")
    assert four_hour[-1]["time"] == _ts("2026-12-21 11:00:00")
    assert requested[0].endswith("type=120")
    assert requested[1].endswith("type=240")


def test_forming_is_synthesized_from_fresh_quote(monkeypatch):
    now = _ts("2026-12-21 14:57:00")
    monkeypatch.setattr(CN.time, "time", lambda: now)
    monkeypatch.setattr(CN, "quote", lambda symbol: {
        "price": 2942.0, "open": 2947.0, "ts": int(now) - 2,
    })
    closed = [
        {"time": _ts("2026-12-21 14:50:00"), "open": 2940, "high": 2941,
         "low": 2939, "close": 2940, "tick_volume": 10},
    ]
    formed = CN._forming_from_quote("RB0", "5m", closed, now)
    assert formed == {
        "time": _ts("2026-12-21 14:55:00"),
        "open": 2940.0, "high": 2942.0, "low": 2940.0,
        "close": 2942.0, "tick_volume": 0.0,
    }

    previous = dict(formed, high=2945.0, low=2938.0)
    monkeypatch.setattr(CN, "quote", lambda symbol: {
        "price": 2937.0, "open": 2947.0, "ts": int(now) - 1,
    })
    continued = CN._forming_from_quote("RB0", "5m", closed, now, previous)
    assert continued["open"] == 2940.0
    assert continued["high"] == 2945.0
    assert continued["low"] == 2937.0
    assert continued["time"] == previous["time"]


def test_stale_quote_does_not_create_forming_bar(monkeypatch):
    now = _ts("2026-12-21 16:00:00")
    monkeypatch.setattr(CN, "quote", lambda symbol: {
        "price": 2940.0, "open": 2947.0, "ts": _ts("2026-12-21 15:00:00"),
    })
    assert CN._forming_from_quote("RB0", "5m", [], now) is None


def test_klines_separates_forming_and_refreshes_after_close(monkeypatch):
    now = _ts("2026-12-21 14:57:00")
    monkeypatch.setattr(CN.time, "time", lambda: now)
    monkeypatch.setattr(CN.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(CN, "_refresh_forming_with_quote", lambda *args, **kwargs: None)
    monkeypatch.setattr(CN, "_forming_from_quote", lambda *args, **kwargs: None)

    calls = {"n": 0}

    def fetch(symbol, interval):
        calls["n"] += 1
        return [
            {"time": _ts("2026-12-21 14:45:00"), "open": 1, "high": 2, "low": 1,
             "close": 2, "tick_volume": 10, "_close_time": _ts("2026-12-21 14:50:00")},
            {"time": _ts("2026-12-21 14:50:00"), "open": 2, "high": 3, "low": 2,
             "close": 3, "tick_volume": 11, "_close_time": _ts("2026-12-21 14:55:00")},
            {"time": _ts("2026-12-21 14:55:00"), "open": 3, "high": 4, "low": 3,
             "close": 4, "tick_volume": 12, "_close_time": _ts("2026-12-21 15:00:00")},
        ]

    monkeypatch.setattr(CN, "_fetch_rows", fetch)
    df, forming = CN.klines("RB0", "5m", 10)
    assert len(df) == 2
    assert int(df["time"].iloc[-1]) == _ts("2026-12-21 14:50:00")
    assert forming["time"] == _ts("2026-12-21 14:55:00")
    assert forming["close"] == 4.0
    assert calls["n"] == 1

    # 同一根未收盘期间只走缓存；跨过收盘边界后强制刷新取得新收盘 K 线。
    df2, forming2 = CN.klines("RB0", "5m", 10)
    assert calls["n"] == 1
    assert len(df2) == 2 and forming2["time"] == forming["time"]

    now = _ts("2026-12-21 15:00:05")
    df3, forming3 = CN.klines("RB0", "5m", 10)
    assert calls["n"] == 2
    assert len(df3) == 3
    assert (df3["time"] == _ts("2026-12-21 14:55:00")).any()
    assert forming3 is None


def test_live_source_defaults_and_bootstrap(monkeypatch, tmp_path):
    assert live._FEEDS["cn_futures"] is CN
    assert live._normalize_symbol("SHFE:rb0", "cn_futures") == "RB0"
    assert live.saved_market(tmp_path / "missing.json") == ("RB0", "15m", "cn_futures")

    monkeypatch.setattr(live, "LIVE_EP_DIR", tmp_path / "episodes")
    monkeypatch.setattr(live, "LIVE_CARDS_DIR", tmp_path / "cards")

    def fake_klines(symbol, interval, limit):
        tf = C.TF_SECONDS[interval]
        count = 400 if interval == "5m" else 200
        start = _ts("2026-11-01 09:00:00")
        rows = []
        for i in range(count):
            price = 3000 + i * 0.5
            rows.append({
                "time": start + i * tf,
                "open": price, "high": price + 2, "low": price - 2,
                "close": price + 1, "tick_volume": 100.0,
            })
        return pd.DataFrame(rows[-limit:]), None

    monkeypatch.setattr(CN, "klines", fake_klines)
    engine = live.LiveEngine("RB0", "5m", source="cn_futures",
                             settings_path=None, heat_cache=None)
    engine._bootstrap()
    assert len(engine.m15) == 400
    assert len(engine.h1) == 200
    assert engine.price is not None
    assert not engine.orderflow_on and not engine.heat_ai_on
    assert engine.bars()["market"] == ["cn_futures", "RB0", "5m"]


def test_closed_cn_bar_is_queued_for_ai_and_forming_updates_price(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LIVE_EP_DIR", tmp_path / "episodes")
    monkeypatch.setattr(live, "LIVE_CARDS_DIR", tmp_path / "cards")
    state = {"next": False}

    def fake_klines(symbol, interval, limit):
        tf = C.TF_SECONDS[interval]
        count = 400 if interval == "5m" else 200
        start = _ts("2026-11-01 09:00:00")
        rows = [
            {
                "time": start + i * tf,
                "open": 3000 + i * 0.5, "high": 3002 + i * 0.5,
                "low": 2998 + i * 0.5, "close": 3001 + i * 0.5,
                "tick_volume": 100.0,
            }
            for i in range(count)
        ]
        forming = None
        if interval == "5m" and state["next"]:
            next_time = start + count * tf
            rows.append({
                "time": next_time, "open": 3200.0, "high": 3205.0,
                "low": 3199.0, "close": 3204.0, "tick_volume": 50.0,
            })
            forming = {
                "time": next_time + tf, "open": 3204.0, "high": 3207.0,
                "low": 3203.0, "close": 3206.0, "tick_volume": 10.0,
            }
        return pd.DataFrame(rows[-limit:]), forming

    monkeypatch.setattr(CN, "klines", fake_klines)
    engine = live.LiveEngine("RB0", "5m", source="cn_futures",
                             settings_path=None, heat_cache=None)
    engine._bootstrap()
    engine._check_labels = lambda: None
    state["next"] = True
    engine._poll_market(20)
    assert list(engine.queue) == [400]
    assert int(engine.m15["time"].iloc[-1]) == _ts("2026-11-01 09:00:00") + 400 * 300
    assert engine.forming["time"] == int(engine.m15["time"].iloc[-1]) + 300
    assert engine.price == 3206.0
