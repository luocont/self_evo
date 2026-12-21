import json
import time

from web import orderflow
from web.heat import (HEAT_KEEP_H, HEAT_PAYLOAD_H, _MinuteRow, HeatFeed)


def test_compact_minute_row_roundtrip(tmp_path):
    cache = tmp_path / "heat.jsonl"
    now_min = int(time.time() // 60) * 60
    fresh = now_min - 60
    old = int(time.time() - (HEAT_KEEP_H + 2) * 3600) // 60 * 60
    rows = [
        {"s": "SOLUSDT", "b": 1.0, "m": old, "c": [[100, 1, 1, 1]]},
        {"s": "SOLUSDT", "b": 1.0, "m": fresh,
         "c": [[100, 4.0, 2.0, 2], [101, 0.0, 3.0, 3]]},
        {"s": "OTHER", "b": 1.0, "m": fresh, "c": [[100, 99, 99, 99]]},
    ]
    cache.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows),
                     encoding="utf-8")
    hf = HeatFeed(cache)
    hf.symbol = "SOLUSDT"
    hf.bin = 1.0
    hf._load_cache("SOLUSDT")
    assert list(hf.minutes) == [fresh]
    assert isinstance(hf.minutes[fresh], _MinuteRow)
    assert hf.minutes[fresh].get(100) == (4.0, 2.0, 2)
    assert hf.minutes[fresh].get(101) == (0.0, 3.0, 3)
    cols = hf._columns(60, fresh - 60)
    assert cols[0]["t"] == fresh
    assert [100, 3.0] in cols[0]["c"]
    assert [101, -1.0] in cols[0]["c"]


def test_payload_caps_lookback_and_columns():
    hf = HeatFeed(None)
    hf.symbol = "SOLUSDT"
    hf.bin = 1.0
    now = int(time.time() // 60) * 60
    hf.minutes[now - 8 * 3600] = _MinuteRow.from_cells([[100, 1, 0, 1]])
    for offset in range(0, 6 * 60, 2):
        hf.minutes[now - offset] = _MinuteRow.from_cells([[100, 1, 0, 1]])
    data = hf.payload(300, 0, 100.0)
    assert data["col_sec"] >= 60
    assert data["cols"]
    cutoff = int(time.time()) - HEAT_PAYLOAD_H * 3600 - data["col_sec"]
    assert all(col["t"] >= cutoff for col in data["cols"])
    assert len(data["cols"]) <= 182


def test_orderflow_cache_is_bounded_and_evicts_expired():
    orderflow._CACHE.clear()
    now = int(time.time() * 1000)
    base = {"observed_at_ms": now, "options": {"expiries": [{"expiry_ms": now + 3600_000}]}}
    for i in range(orderflow._CACHE_MAX + 5):
        orderflow._cache_put(("S", f"5m{i}"), base, now + i)
    assert len(orderflow._CACHE) == orderflow._CACHE_MAX
    assert orderflow._cache_get(("S", "5m0"), now + 1000) is None
    orderflow._cache_put(("S", "expired"), {**base, "observed_at_ms": now - 120_000},
                         now + 1000)
    assert ("S", "expired") not in orderflow._CACHE
    orderflow._CACHE.clear()
