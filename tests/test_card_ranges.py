from sim import config as C
from web import card_browser as CB


def _card(card_id, *, cycle="上涨通道", source="binance", symbol="SOLUSDT",
          interval="5m", decision=1_800_000_000, end=1_800_003_600):
    return {
        "card_id": card_id,
        "cycle": cycle,
        "source": source,
        "symbol": symbol,
        "interval": interval,
        "decision": {"action": "place_stop", "side": "buy"},
        "result": {"outcome": "止盈", "R": 1.2},
        "meta": {"decision_time": decision, "end_time": end, "real_time_start": 1_799_990_000},
    }


def test_card_ranges_builds_context_and_decision_times(monkeypatch):
    cards = [
        _card("b", decision=1_800_000_300),
        _card("a", decision=1_800_000_000),
    ]
    monkeypatch.setattr(CB.cards, "load_cards", lambda cycle: cards if cycle == "上涨通道" else [])

    rows = CB.card_ranges(source="binance", symbol="solusdt", interval="5m")

    assert [row["id"] for row in rows] == ["a", "b"]
    first = rows[0]
    assert first["interval_sec"] == 300
    assert first["context_bars"] == C.CARD_HIST_BARS
    assert first["decision_time"] == 1_800_000_000
    assert first["decision_bar_time"] == 1_799_999_700
    assert first["context_start_time"] == 1_800_000_000 - C.CARD_HIST_BARS * 300
    assert first["end_time"] == 1_800_003_600


def test_card_ranges_filters_market_and_skips_missing_decision_time(monkeypatch):
    cards = [
        _card("target"),
        _card("other-symbol", symbol="ETHUSDT"),
        _card("other-source", source="binance_spot"),
        _card("other-interval", interval="1m"),
        {**_card("no-time"), "meta": {"end_time": 1_800_003_600}},
    ]
    monkeypatch.setattr(CB.cards, "load_cards", lambda cycle: cards if cycle == "上涨通道" else [])

    rows = CB.card_ranges(source="binance", symbol="SOLUSDT", interval="5m")

    assert [row["id"] for row in rows] == ["target"]


def test_preview_exposes_source_time_fields(monkeypatch):
    monkeypatch.setattr(CB.cards, "load_cards", lambda cycle: [_card("x")] if cycle == "上涨通道" else [])

    result = CB.browse_cards("binance", "上涨通道", 1)

    row = result["cards"][0]
    assert row["context_start_time"] == 1_800_000_000 - C.CARD_HIST_BARS * 300
    assert row["decision_time"] == 1_800_000_000
    assert row["end_time"] == 1_800_003_600
    assert row["source"] == "binance"
    assert row["symbol"] == "SOLUSDT"
    assert row["interval"] == "5m"
