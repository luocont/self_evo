"""设置页经验卡浏览：只读、按市场周期和来源分页。"""
from __future__ import annotations

from math import isfinite

from sim import cards, config as C

PAGE_SIZE = 8


def _result_r(card: dict) -> float | None:
    result = card.get("result")
    if not isinstance(result, dict):
        return None
    value = cards.selection_score(card)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) else None


def _text(value, limit=4000) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _positive_int(value) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _interval_seconds(card: dict) -> int:
    interval = card.get("interval")
    if isinstance(interval, str) and interval in C.TF_SECONDS:
        return int(C.TF_SECONDS[interval])
    return int(C.BASE_TF_SEC)


def _time_fields(card: dict) -> dict:
    meta = card.get("meta") if isinstance(card.get("meta"), dict) else {}
    decision = _positive_int(meta.get("decision_time"))
    end = _positive_int(meta.get("end_time"))
    episode_start = _positive_int(meta.get("real_time_start"))
    step = _interval_seconds(card)
    context_start = decision - C.CARD_HIST_BARS * step if decision is not None else None
    return {
        "context_start_time": context_start,
        "decision_time": decision,
        "decision_bar_time": decision - step if decision is not None else None,
        "end_time": end,
        "episode_start_time": episode_start,
        "context_bars": int(C.CARD_HIST_BARS),
        "interval_sec": step,
    }


def _market_fields(card: dict) -> dict:
    return {
        "cycle": _text(card.get("cycle"), 40),
        "source": _text(card.get("source"), 32),
        "symbol": _text(card.get("symbol"), 64),
        "interval": _text(card.get("interval"), 16),
    }


def _range_preview(card: dict) -> dict:
    decision = card.get("decision") if isinstance(card.get("decision"), dict) else {}
    result = card.get("result") if isinstance(card.get("result"), dict) else {}
    preview = {
        "id": _text(card.get("card_id"), 160),
        "action": _text(decision.get("action"), 40),
        "side": _text(decision.get("side"), 12),
        "outcome": _text(result.get("outcome"), 100),
        "r": result.get("R"),
        **_market_fields(card),
        **_time_fields(card),
    }
    return preview


def _preview(card: dict) -> dict:
    decision = card.get("decision")
    result = card.get("result")
    return {
        **_market_fields(card),
        **_time_fields(card),
        "action": _text(decision.get("action"), 40) if isinstance(decision, dict) else "",
        "side": _text(decision.get("side"), 12) if isinstance(decision, dict) else "",
        "outcome": _text(result.get("outcome"), 100) if isinstance(result, dict) else "",
        "r": result.get('R') if isinstance(result, dict) else None,
        "credit_R": cards.action_credit(card),
        "reaction": card.get('reaction'),
        **{key: _text(card.get(key)) for key in ("reason", "zone_text", "zone_reason", "after")},
    }


def browse_cards(source: str, cycle: str, page: int) -> dict:
    # 回测卡和实盘卡已合并到同一个卡库，不再区分来源；source 参数保留仅为兼容旧调用。
    rows = []
    selected = []
    for name in C.CYCLES:
        items = [c for c in cards.load_cards(name) if isinstance(c, dict)]
        returns = [_result_r(c) for c in items]
        wins = sum(r is not None and r > C.CARD_WIN_R for r in returns)
        losses = sum(r is not None and r < C.CARD_LOSS_R for r in returns)
        rows.append({"cycle": name, "total": len(items), "wins": wins, "losses": losses,
                     "other": len(items) - wins - losses})
        if name == cycle:
            selected = items
    pages = max(1, (len(selected) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    offset = (page - 1) * PAGE_SIZE
    return {"cycles": rows, "page": page, "pages": pages,
            "cards": [_preview(c) for c in selected[::-1][offset:offset + PAGE_SIZE]]}


def card_ranges(*, source: str | None = None, symbol: str | None = None,
                interval: str | None = None) -> list[dict]:
    """返回带来源时间段的轻量经验卡列表，供前端 K 线图叠加。

    传入 source/symbol/interval 时只返回同一市场的卡；旧卡缺少市场字段时不强行匹配。
    """
    wanted = {
        "source": (source or "").strip(),
        "symbol": (symbol or "").strip().upper(),
        "interval": (interval or "").strip(),
    }
    out = []
    for cycle in C.CYCLES:
        for card in cards.load_cards(cycle):
            if not isinstance(card, dict):
                continue
            fields = _market_fields(card)
            if wanted["source"] and fields["source"] != wanted["source"]:
                continue
            if wanted["symbol"] and fields["symbol"].upper() != wanted["symbol"]:
                continue
            if wanted["interval"] and fields["interval"] != wanted["interval"]:
                continue
            preview = _range_preview(card)
            if preview["decision_time"] is None:
                continue
            out.append(preview)
    out.sort(key=lambda item: (item["decision_time"], item["id"]))
    return out
