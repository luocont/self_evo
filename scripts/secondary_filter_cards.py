#!/usr/bin/env python3
"""Archive non-portable experience cards and keep cross-market patterns.

The filter is intentionally conservative. Statistics use every card with a
known counterfactual delta_R in a cluster, including losing and neutral cards.
It never selects only positive cards before calculating the win rate.
"""

from __future__ import annotations

import argparse
import collections
import copy
import datetime as dt
import json
import math
import os
import shutil
import statistics
from pathlib import Path
from typing import Any


CYCLES = ("极速上涨", "极速下跌", "上涨通道", "下跌通道", "震荡区间")
ACTIONS_WITH_SIDE = {"place_stop", "place_limit"}
ACTIONS_WITHOUT_SIDE = {"cancel"}
FILTER_VERSION = 1
DEFAULT_THRESHOLDS = {
    "min_symbols": 2,
    "min_episodes": 2,
    "min_episode_symbols": 3,
    "min_samples": 3,
    "min_mean_delta_r": 0.25,
    "min_win_rate": 0.55,
}


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _symbol(card: dict) -> str:
    context = card.get("market_context") or {}
    return str(context.get("symbol") or card.get("symbol") or "").strip().upper()


def _episode(card: dict) -> str:
    meta = card.get("meta") or {}
    return str(meta.get("episode") or card.get("episode_id") or "").strip()


def _decision(card: dict) -> dict:
    value = card.get("decision")
    return value if isinstance(value, dict) else {}


def _location(card: dict) -> str:
    context = card.get("market_context") or {}
    profile = context.get("profile") or {}
    return str(profile.get("location") or "").strip()


def _cluster_key(card: dict) -> tuple[str, str, str, str] | None:
    cycle = str(card.get("cycle") or "")
    decision = _decision(card)
    action = str(decision.get("action") or "")
    side = str(decision.get("side") or "")
    location = _location(card)
    if cycle not in CYCLES or not location:
        return None
    if action in ACTIONS_WITH_SIDE and side not in {"buy", "sell"}:
        return None
    if action in ACTIONS_WITHOUT_SIDE:
        side = ""
    elif action not in ACTIONS_WITH_SIDE:
        return None
    return cycle, action, side, location


def _cluster_dict(key: tuple[str, str, str, str]) -> dict[str, str]:
    return dict(zip(("cycle", "action", "side", "location"), key))


def _cluster_stats(cards: list[dict]) -> dict:
    values = [float(card["counterfactual"]["delta_R"]) for card in cards]
    by_symbol: dict[str, list[float]] = collections.defaultdict(list)
    episodes_by_symbol: dict[str, set[str]] = collections.defaultdict(set)
    for card, value in zip(cards, values):
        symbol = _symbol(card) or "UNKNOWN"
        by_symbol[symbol].append(value)
        episodes_by_symbol[symbol].add(_episode(card) or card.get("card_id", ""))
    episodes = {_episode(card) or card.get("card_id", "") for card in cards}
    episode_symbols = {
        (
            _episode(card) or card.get("card_id", ""),
            _symbol(card) or "UNKNOWN",
        )
        for card in cards
    }
    return {
        "samples": len(cards),
        "episodes": len(episodes),
        "episode_symbols": len(episode_symbols),
        "symbols": len(by_symbol),
        "mean_delta_r": round(statistics.fmean(values), 6),
        "win_rate": round(sum(value > 0 for value in values) / len(values), 6),
        "by_symbol": {
            symbol: {
                "samples": len(symbol_values),
                "episodes": len(episodes_by_symbol[symbol]),
                "mean_delta_r": round(statistics.fmean(symbol_values), 6),
                "win_rate": round(
                    sum(value > 0 for value in symbol_values) / len(symbol_values), 6
                ),
            }
            for symbol, symbol_values in sorted(by_symbol.items())
        },
    }


def _passes(stats: dict, thresholds: dict) -> tuple[bool, list[str]]:
    reasons = []
    if stats["symbols"] < thresholds["min_symbols"]:
        reasons.append("too_few_symbols")
    if stats["episodes"] < thresholds["min_episodes"]:
        reasons.append("too_few_episodes")
    if stats["episode_symbols"] < thresholds["min_episode_symbols"]:
        reasons.append("too_few_independent_market_samples")
    if stats["samples"] < thresholds["min_samples"]:
        reasons.append("too_few_samples")
    if stats["mean_delta_r"] < thresholds["min_mean_delta_r"]:
        reasons.append("mean_delta_r_too_low")
    if stats["win_rate"] < thresholds["min_win_rate"]:
        reasons.append("win_rate_too_low")
    if any(item["mean_delta_r"] <= 0 for item in stats["by_symbol"].values()):
        reasons.append("negative_symbol_mean")
    return not reasons, reasons


def analyse(cards: list[dict], thresholds: dict | None = None) -> dict:
    limits = dict(DEFAULT_THRESHOLDS)
    limits.update(thresholds or {})
    clusters: dict[tuple[str, str, str, str], list[dict]] = collections.defaultdict(list)
    unknown = []
    for card in cards:
        delta = _finite((card.get("counterfactual") or {}).get("delta_R"))
        key = _cluster_key(card)
        if delta is None or key is None:
            unknown.append(card)
            continue
        clusters[key].append(card)

    accepted = []
    rejected = []
    for key, members in clusters.items():
        stats = _cluster_stats(members)
        passed, reasons = _passes(stats, limits)
        row = {
            "cluster": _cluster_dict(key),
            "stats": stats,
            "passed": passed,
            "reasons": reasons,
        }
        if passed:
            accepted.append((key, members, row))
        else:
            rejected.append(row)

    selected: dict[str, dict] = {}
    for key, members, row in accepted:
        by_symbol: dict[str, list[dict]] = collections.defaultdict(list)
        for card in members:
            delta = float(card["counterfactual"]["delta_R"])
            if delta > 0:
                by_symbol[_symbol(card) or "UNKNOWN"].append(card)
        for symbol, group in by_symbol.items():
            representative = max(
                group,
                key=lambda card: (
                    float(card["counterfactual"]["delta_R"]),
                    str(card.get("card_id") or ""),
                ),
            )
            if representative["card_id"] in selected:
                continue
            selected[representative["card_id"]] = {
                "cluster": _cluster_dict(key),
                "stats": row["stats"],
                "symbol": symbol,
                "delta_r": float(representative["counterfactual"]["delta_R"]),
            }
    return {
        "thresholds": limits,
        "known_cards": len(cards) - len(unknown),
        "unknown_cards": len(unknown),
        "clusters": accepted + [(key, members, row) for key, members, row in []],
        "rejected_clusters": sorted(
            rejected,
            key=lambda row: (-row["stats"]["mean_delta_r"], json.dumps(row["cluster"])),
        ),
        "selected": selected,
    }


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _load_active(cards_dir: Path) -> dict[str, list[dict]]:
    return {
        cycle: _read_jsonl(cards_dir / f"{cycle}.jsonl")
        for cycle in CYCLES
    }


def _summary(report: dict, before: int, after: int) -> dict:
    return {
        "before": before,
        "after": after,
        "archived": before - after,
        "kept_patterns": [
            {
                "cluster": row["cluster"],
                "stats": row["stats"],
            }
            for _, _, row in report["clusters"]
        ],
        "kept_cards": [
            {
                "card_id": card_id,
                "symbol": meta["symbol"],
                "cluster": meta["cluster"],
                "delta_r": meta["delta_r"],
                "cluster_mean_delta_r": meta["stats"]["mean_delta_r"],
            }
            for card_id, meta in report["selected"].items()
        ],
    }


def run(
    cards_dir: Path,
    *,
    backup_root: Path,
    log_path: Path,
    apply: bool,
    thresholds: dict | None = None,
) -> dict:
    active = _load_active(cards_dir)
    cards = [card for cycle in CYCLES for card in active[cycle]]
    report = analyse(cards, thresholds)
    before = len(cards)
    after = len(report["selected"])
    summary = _summary(report, before, after)
    if not apply:
        return {"applied": False, **summary}

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = backup_root / f"before_secondary_filter_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    for cycle in CYCLES:
        source = cards_dir / f"{cycle}.jsonl"
        if source.exists():
            shutil.copy2(source, backup_dir / source.name)

    archive_dir = cards_dir / "compressed_out"
    kept_by_cycle: dict[str, list[dict]] = {cycle: [] for cycle in CYCLES}
    dropped_by_cycle: dict[str, list[dict]] = {cycle: [] for cycle in CYCLES}
    for cycle in CYCLES:
        for original in active[cycle]:
            card = copy.deepcopy(original)
            selected = report["selected"].get(str(card.get("card_id") or ""))
            if selected:
                card["secondary_filter"] = {
                    "version": FILTER_VERSION,
                    "selected_at": stamp,
                    "cluster": selected["cluster"],
                    "cluster_stats": selected["stats"],
                    "card_delta_r": selected["delta_r"],
                    "reason": "cross_market_positive_pattern",
                }
                kept_by_cycle[cycle].append(card)
            else:
                dropped_by_cycle[cycle].append(original)

    for cycle in CYCLES:
        archive_path = archive_dir / f"{cycle}.jsonl"
        archived = _read_jsonl(archive_path)
        seen = {str(card.get("card_id") or "") for card in archived}
        for card in dropped_by_cycle[cycle]:
            card_id = str(card.get("card_id") or "")
            if card_id not in seen:
                archived.append(card)
                seen.add(card_id)
        _write_jsonl(archive_path, archived)
        _write_jsonl(cards_dir / f"{cycle}.jsonl", kept_by_cycle[cycle])

    audit = {
        "created_at": stamp,
        "filter_version": FILTER_VERSION,
        "backup_dir": str(backup_dir),
        "thresholds": report["thresholds"],
        "before": before,
        "after": after,
        "archived": before - after,
        "kept_patterns": summary["kept_patterns"],
        "kept_cards": summary["kept_cards"],
        "rejected_clusters": report["rejected_clusters"],
    }
    _write_jsonl(log_path, [audit])
    return {"applied": True, "backup_dir": str(backup_dir), **summary}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--cards-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "knowledge" / "cards",
    )
    parser.add_argument("--backup-root", type=Path)
    parser.add_argument("--log-path", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    cards_dir = args.cards_dir.resolve()
    knowledge_dir = cards_dir.parent
    result = run(
        cards_dir,
        backup_root=(args.backup_root or knowledge_dir / "card_backups").resolve(),
        log_path=(args.log_path or knowledge_dir / "secondary_filter_log.jsonl").resolve(),
        apply=args.apply,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
