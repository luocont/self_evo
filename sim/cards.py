"""经验卡：从完整记录抽卡、按周期存 jsonl、压缩、发卡。

设计（用户定）：
- 不复盘、无 lesson 字段：卡只记当时 AI 的想法(完整理由)、决策、程序算的结果。
- 不随机抽卡：在周期内按市场环境相似度排序，盈亏分别限额，无上下文保留原顺序。
- 压缩：各侧达到配置阈值时，让 AI 选择具有代表性的案例。
  被压掉的卡不删，移到 compressed_out/<周期>.jsonl 归档，供日后大复盘。
"""
from __future__ import annotations
import json
import math
import os
from copy import deepcopy
import threading
from pathlib import Path
import pandas as pd
from . import config as C, data as D, llm
from .card_features import features, similarity
from .prompt import delta_cvd_series, fmt_signed_vol, fmt_vol

_cards_lock = threading.RLock()


def _safe_cycle(cycle: str) -> str:
    """保险：周期名只允许五类之一，否则归到震荡区间。
    防止意外的路径分隔符建出嵌套目录。"""
    return cycle if cycle in C.CYCLES else "震荡区间"


def _card_file(cycle: str) -> Path:
    return C.CARDS_DIR / f"{_safe_cycle(cycle)}.jsonl"


def _archive_file(cycle: str) -> Path:
    return C.COMPRESSED_OUT_DIR / f"{_safe_cycle(cycle)}.jsonl"


def _bars_text(df: pd.DataFrame) -> str:
    """每根格式：开,高,低,收,ema20,量（有主动买量时附 净量,cvd，无未来函数）。"""
    out = []
    has_ema = "ema20" in df.columns
    has_vol = "tick_volume" in df.columns
    deltas, cvds = delta_cvd_series(df)
    has_flow = deltas is not None and cvds is not None
    for k, (_, r) in enumerate(df.iterrows()):
        row = f"{r['open']:.2f},{r['high']:.2f},{r['low']:.2f},{r['close']:.2f}"
        if has_ema:
            row += f",{r['ema20']:.2f}" if pd.notna(r["ema20"]) else ",-"
        if has_vol:
            row += f",{fmt_vol(r['tick_volume'])}"
        if has_flow:
            row += f",{fmt_signed_vol(deltas[k])},{fmt_signed_vol(cvds[k])}"
        out.append(row)
    return ";".join(out)


# ---------- 关键结构（程序算，不用 AI，只用这段 K 线自己的数据，无未来函数）----------

def _pivots(h: list, l: list, thr: float, k: int = 3) -> list[tuple]:
    """摆动高低点。先找左右各 k 根内的极值，再按顺序去重：
    连续两个同类只留更极端的；和上一个摆动点相差不到 thr 的反向点丢掉。"""
    n = len(h)
    cand = []
    for i in range(k, n - k):
        if h[i] >= max(h[i - k:i + k + 1]):
            cand.append((i, "H", h[i]))
        if l[i] <= min(l[i - k:i + k + 1]):
            cand.append((i, "L", l[i]))
    kept: list[tuple] = []
    for i, t, p in cand:
        if not kept:
            kept.append((i, t, p))
            continue
        _, lt, lp = kept[-1]
        if t == lt:
            if (t == "H" and p > lp) or (t == "L" and p < lp):
                kept[-1] = (i, t, p)
        elif abs(p - lp) >= thr:
            kept.append((i, t, p))
    return kept


def structure_text(seg: pd.DataFrame, n_total: int) -> str:
    """把较早的一段 K 线压成几行"关键结构"。序号以整个窗口最新一根为 0（和提示词里一致）。
    n_total = 整个窗口的根数（原始 + 这段），用来算序号。"""
    if seg is None or len(seg) < 8:
        return ""
    lab = lambda t: t - (n_total - 1)           # 段内第 t 根 -> 相对序号（负数）
    h = seg["high"].astype(float).tolist()
    l = seg["low"].astype(float).tolist()
    c = seg["close"].astype(float).tolist()
    atr = 0.0
    if "atr" in seg.columns and seg["atr"].notna().any():
        atr = float(seg["atr"].dropna().iloc[-1])
    if not atr > 0:
        atr = sum(hh - ll for hh, ll in zip(h, l)) / len(h)
    if not atr > 0:
        return ""
    hi_i = max(range(len(h)), key=lambda i: h[i])
    lo_i = min(range(len(l)), key=lambda i: l[i])
    net = (c[-1] - c[0]) / atr
    line1 = (f"前{len(seg)}根: 高{h[hi_i]:.2f}({lab(hi_i)}) 低{l[lo_i]:.2f}({lab(lo_i)}) "
             f"净{'涨' if net >= 0 else '跌'}{abs(net):.1f}ATR")
    if "ema20" in seg.columns:
        e = seg["ema20"].astype(float)
        ok = e.notna()
        if ok.sum() >= 2:
            slope = (e[ok].iloc[-1] - e[ok].iloc[0]) / atr
            direction = "向上" if slope > 0.5 else "向下" if slope < -0.5 else "走平"
            above = int(((seg["close"].astype(float) > e) & ok).sum())
            line1 += f" ema20{direction} 收在均线上方{above}/{int(ok.sum())}根"
    lines = [line1]
    pv = _pivots(h, l, C.CARD_PIVOT_ATR * atr)[-C.CARD_PIVOT_MAX:]
    if pv:
        lines.append("摆动: " + " ".join(f"{lab(i)}{'高' if t == 'H' else '低'}{p:.2f}" for i, t, p in pv))
    if "tick_volume" in seg.columns:
        v = seg["tick_volume"].astype(float).fillna(0).tolist()
        mean = sum(v) / len(v) if v else 0
        if mean > 0:
            spikes = sorted(((x / mean, i) for i, x in enumerate(v) if x / mean >= C.CARD_VOL_SPIKE),
                            reverse=True)[:C.CARD_VOL_MAX]
            spikes.sort(key=lambda z: z[1])
            txt = f"量: 均量{fmt_vol(mean)}"
            if spikes:
                txt += " 放量: " + " ".join(f"{lab(i)}({r:.1f}倍)" for r, i in spikes)
            lines.append(txt)
    return "\n".join(lines)


def _zone_text(step: dict, ep: dict, atr: float) -> tuple[dict, str]:
    """这一步当时的支撑阻力：价位 + 离这根收盘价几个 ATR。"""
    z = (step.get("extra") or {}).get("zone") or {}
    up = z.get("upper") or ep.get("upper")
    lo = z.get("lower") or ep.get("lower")
    if not up or not lo:
        return {}, ""
    close = float(step["bar"][3]) if step.get("bar") else None
    rel = lambda p: ("" if close is None or atr <= 0 else
                     f"(收盘{'上方' if p >= close else '下方'}{abs(p - close) / atr:.1f}ATR)")
    return ({"upper": up, "lower": lo},
            f"阻力 {up:.2f}{rel(up)} 支撑 {lo:.2f}{rel(lo)}")


def _after_text(steps: list, idx: int, j: int, ep: dict) -> str:
    """这个决策之后，这一局又发生了什么（只列动作，不列 hold）。"""
    items = []
    for s in steps[idx + 1:]:
        if "event" in s:
            if s["event"] == "rezone" and s.get("bar_index") is not None:
                items.append(f"第{s['bar_index'] - j}根换区间")
            continue
        d = s.get("decision") or {}
        a = d.get("action")
        k = s.get("bar_index", j) - j
        ex = s.get("extra") or {}
        if ex.get('applied') is False:
            continue
        if a in ("place_stop", "place_limit"):
            if ex.get("reverse_exit"):
                items.append(f"第{k}根挂反向平仓({'突破' if a == 'place_stop' else '限价'})@{d.get('entry')}")
            else:
                items.append(f"第{k}根挂{'多' if d.get('side') == 'buy' else '空'}"
                             f"{'突破' if a == 'place_stop' else '限价'}单@{d.get('entry')}")
        elif a == "cancel":
            items.append(f"第{k}根撤单")
        elif a == "modify":
            parts = [f"{nm}{d[key]}" for nm, key in (("止损", "sl"), ("tp1=", "tp1"), ("tp2=", "tp2")) if d.get(key)]
            items.append(f"第{k}根改单({' '.join(parts)})")
        elif a == "filled":
            label = "同向加仓成交" if ex.get("add") else "成交"
            items.append(f"第{k}根{label}@{ex.get('filled_at')}")
        elif a == "auto_exit":
            half = "(tp1已平半仓)" if ex.get("half_closed") else ""
            items.append(f"第{k}根{ex.get('outcome', '出场')}@{ex.get('exit')}{half}")
    if len(items) > C.CARD_AFTER_MAX:
        keep_head = C.CARD_AFTER_MAX // 2
        items = items[:keep_head] + ["…"] + items[-(C.CARD_AFTER_MAX - keep_head):]
    text = " → ".join(items) if items else "之后没有新动作"
    lab = ep.get("labels") or {}
    if lab.get("mfe_R") is not None:
        text += f"（成交后最大浮盈{lab['mfe_R']}R 最大浮亏{lab.get('mae_R')}R）"
    return text


# ---------- 抽卡 ----------

def action_credit(card):
    """动作收益增量。未知与零分开，旧卡不从整局结果推断动作贡献。"""
    cf = card.get('counterfactual') or {}
    value = cf.get('delta_R')
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return round(value, 8)
    return None


def selection_score(card):
    score = action_credit(card)
    if score is not None or card.get('fmt', 2) >= 3:
        return score
    # V2 仅按整局结果补足案例数量，提示词明确标为未归因。
    return (card.get('result') or {}).get('R')


def _credit_label(card):
    score = action_credit(card)
    if score is None:
        return f"旧例·整局{card['result']['R']}R，动作贡献未知"
    return f"动作{'改善' if score > 0 else '恶化' if score < 0 else '中性'} ΔR={score:+g}"

def extract_cards_from_episode(ep_dict: dict, df: pd.DataFrame) -> list[dict]:
    """整局结果、决策后的行情和动作的反事实贡献分开保存。"""
    cards = []
    cycle = ep_dict.get("cycle", "震荡区间")
    result_R = ep_dict.get("result_R")
    outcome = ep_dict.get("outcome", "")
    steps = ep_dict["steps"]
    if not any((s.get('decision') or {}).get('action') in ('place_stop','place_limit','modify','cancel') for s in steps):
        return []
    end_index = max((s['bar_index'] for s in steps if s.get('bar_index') is not None), default=0)
    end_time = int(df.iloc[end_index]['time']) + C.BASE_TF_SEC
    end_time = max(end_time, max(((s.get('extra') or {}).get('reaction', {}).get('through', 0) for s in steps), default=0))
    result = {"outcome": outcome, "R": round(result_R, 4) if result_R is not None else None}
    for name in ('gross_R', 'cost_R', 'net_R'):
        if ep_dict.get(name) is not None:
            result[name] = round(ep_dict[name], 4)
    plan_reason = ep_dict.get("zone_plan_reason", "")
    zone_reason = plan_reason            # 随事件往后走：最近一次 开局/换区间 的理由
    raw_n, hist_n = C.CARD_RAW_BARS, C.CARD_HIST_BARS
    for idx, s in enumerate(steps):
        if "event" in s:
            if s["event"] in ("init_zone", "rezone") and s.get("reason"):
                zone_reason = s["reason"]
            continue
        if "decision" not in s:
            continue
        dec = s["decision"]
        act = dec["action"]
        if act not in ("place_stop", "place_limit", "modify", "cancel"):
            continue
        extra = s.get('extra') or {}
        if extra.get('applied') is False:
            continue
        credit = action_credit(extra)
        if credit is None and result_R is None:
            continue
        j = s["bar_index"]
        win = df.iloc[max(0, j - hist_n + 1):j + 1]
        # 周期强制归到五类之一；AI 自由发挥的名字退回这局的周期
        raw_cycle = dec.get("cycle") or ""
        step_cycle = raw_cycle if raw_cycle in C.CYCLES else cycle
        # 当时 AI 看到的 H1 大周期（只含已收盘的，无未来函数）
        m15_close = int(df.iloc[j]["time"]) + C.BASE_TF_SEC
        h1 = D.h1_closed_before(m15_close, hist_n)
        atr = float(df["atr"].iloc[j]) if "atr" in df.columns and pd.notna(df["atr"].iloc[j]) \
            else float(ep_dict.get("atr") or 0)
        zone, zone_txt = _zone_text(s, ep_dict, atr)
        cards.append({
            "card_id": f"{ep_dict['episode_id']}_b{j}",
            "cycle": step_cycle,
            "fmt": 4,
            "reaction": deepcopy(extra.get('reaction')),
            "credit_R": credit,
            "market_context": deepcopy(dec.get('market_context') or {}),
            "flow_effect": dec.get('flow_effect') or '',
            "counterfactual": deepcopy(extra.get('counterfactual')),
            # 最近 raw_n 根原始数据 + 更早那几十根的"关键结构"（大小周期都一样）
            "bars": _bars_text(win.tail(raw_n)),
            "bars_struct": structure_text(win.iloc[:-raw_n], len(win)) if len(win) > raw_n else "",
            "h1_bars": _bars_text(h1.tail(raw_n)) if len(h1) else "",
            "h1_struct": structure_text(h1.iloc[:-raw_n], len(h1)) if len(h1) > raw_n else "",
            "zone": zone,                      # 当时的支撑阻力价位
            "zone_text": zone_txt,             # 带"离收盘几个ATR"的文字
            "zone_reason": zone_reason,        # 开局/换区间时 AI 判断支撑阻力的理由
            "reason": dec.get("reason", ""),   # 这一步决策的完整理由，不精简
            "decision": {"action": act, "side": dec.get("side", ""),
                         "entry": dec.get("entry", 0), "sl": dec.get("sl", 0),
                         "tp1": dec.get("tp1", 0), "tp2": dec.get("tp2", 0)},
            "after": _after_text(steps, idx, j, ep_dict),   # 这一局后面发生了什么
            "result": result.copy(),
            "meta": {"episode": ep_dict["episode_id"], "bar_index": j,
                     "decision_time": m15_close, "end_time": end_time,
                     "real_time_start": ep_dict.get("real_time_start", 0)},
        })
    return cards


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def _write(path: Path, cards: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.jsonl.tmp')
    with tmp.open("w", encoding="utf-8") as fh:
        for c in cards:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _append(path: Path, cards: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for c in cards:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")


def load_cards(cycle: str, *, directory: Path | None = None) -> list[dict]:
    path = _card_file(cycle) if directory is None else directory / f"{_safe_cycle(cycle)}.jsonl"
    return _load(path)


def save_cards(cards: list[dict]):
    """按周期追加写入，然后检查是否需要压缩。并发安全(加锁)。"""
    C.CARDS_DIR.mkdir(parents=True, exist_ok=True)
    by_cycle: dict[str, list] = {}
    for c in cards:
        by_cycle.setdefault(c["cycle"], []).append(c)
    with _cards_lock:
        for cycle, cs in by_cycle.items():
            # 崩溃可能发生在写卡之后、清理局存档之前。按动作 ID 幂等重试。
            existing = load_cards(cycle)
            seen = {c['card_id'] for c in existing}
            seen.update(c['card_id'] for c in _load(_archive_file(cycle)))
            added = []
            for card in cs:
                if card['card_id'] not in seen:
                    seen.add(card['card_id'])
                    added.append(card)
            if not added:
                continue
            _write(_card_file(cycle), existing + added)
            maybe_compress(cycle)


# ---------- 压缩（思路 B：让 AI 选）----------

def _split_win_loss(cards: list[dict]):
    wins, losses, neutral = [], [], []
    for c in cards:
        score = selection_score(c)
        if score is not None and score > C.CARD_WIN_R:
            wins.append(c)
        elif score is not None and score < C.CARD_LOSS_R:
            losses.append(c)
        else:
            neutral.append(c)
    return wins, losses, neutral


def maybe_compress(cycle: str):
    """某侧(盈利/亏损)攒到 COMPRESS_TRIGGER 就压到 COMPRESS_KEEP。"""
    cards = load_cards(cycle)
    wins, losses, neutral = _split_win_loss(cards)
    changed = False
    if len(wins) >= C.COMPRESS_TRIGGER:
        wins = _compress_side(cycle, wins, "正向"); changed = True
    if len(losses) >= C.COMPRESS_TRIGGER:
        losses = _compress_side(cycle, losses, "负向"); changed = True
    if changed:
        _write(_card_file(cycle), wins + losses + neutral)


def _compress_side(cycle: str, side_cards: list[dict], side_name: str) -> list[dict]:
    """把一侧的卡压到 COMPRESS_KEEP 张。AI 选，失败则按 R 机械留。
    被压掉的卡归档到 compressed_out，并写压缩日志。"""
    keep_n = C.COMPRESS_KEEP
    keep_ids = _ask_ai_keep(side_cards, keep_n, side_name)
    if keep_ids is None:
        kept, dropped, how = _fallback_keep(side_cards, keep_n)
    else:
        kept = [c for c in side_cards if c["card_id"] in keep_ids]
        # 数量容错：不足则按 |R| 补齐，多了则截断，不再整单丢弃
        if len(kept) < keep_n:
            rest = sorted([c for c in side_cards if c["card_id"] not in keep_ids],
                          key=lambda c: abs(selection_score(c)), reverse=True)
            kept += rest[:keep_n - len(kept)]
            how = "ai+补齐"
        elif len(kept) > keep_n:
            kept = kept[:keep_n]
            how = "ai+截断"
        else:
            how = "ai"
        kept_ids = {c["card_id"] for c in kept}
        dropped = [c for c in side_cards if c["card_id"] not in kept_ids]
    # 归档被压掉的卡(不删)
    if dropped:
        _append(_archive_file(cycle), dropped)
    _log_compress(cycle, side_name, how, kept, dropped)
    return kept


def _ask_ai_keep(side_cards: list[dict], keep_n: int, side_name: str) -> list[str] | None:
    """让 AI 选 keep_n 张最有代表性、最不雷同的。返回 card_id 列表，失败返回 None。
    用序号(1..N)让 AI 选,输出短、不易被截断,再映射回 card_id。"""
    lines = []
    for n, c in enumerate(side_cards, 1):
        d = c["decision"]
        lines.append(
            f"#{n} {_credit_label(c)} 周期={c['cycle']}\n"
            f"  理由: {c['reason'][:120]}\n"
            f"  决策: {d['action']} {d['side']} 入场{d['entry']} 止损{d['sl']} tp1={d['tp1']} tp2={d['tp2']}"
        )
    system = (f"下面是同一市场周期的 {len(side_cards)} 个{side_name}交易例子(编号 1 到 {len(side_cards)})。"
              f"请选出 {keep_n} 个最有代表性、互相最不雷同的保留："
              f"优先保留入场方式不同、理由不同、结果大小不同的；扔掉几乎重复的。\n"
              f'只输出 JSON: {{"keep": [选{keep_n}个编号数字], "reason": "为什么"}}')
    user = "\n\n".join(lines)
    try:
        txt, _ = llm.chat(system, user, max_tokens=4096, temperature=0.3)
        d = llm.extract_json(txt)
        nums = d.get("keep", [])
        ids = []
        for x in nums:
            try:
                idx = int(x) - 1
                if 0 <= idx < len(side_cards):
                    ids.append(side_cards[idx]["card_id"])
            except (TypeError, ValueError):
                pass
        ids = list(dict.fromkeys(ids))   # 去重保序
        return ids if ids else None
    except Exception:
        return None


def _fallback_keep(side_cards: list[dict], keep_n: int):
    """AI 失败时的兜底：按 |R| 排序，留最极端的若干 + 中间均匀取。"""
    s = sorted(side_cards, key=lambda c: (action_credit(c) is not None, abs(selection_score(c))), reverse=True)
    if len(s) <= keep_n:
        return s, [], "fallback(全留)"
    # 留 |R| 最大的若干，再从剩下里均匀取补足
    kept = s[:keep_n]
    dropped = s[keep_n:]
    return kept, dropped, "fallback(按|R|)"


def _log_compress(cycle, side_name, how, kept, dropped):
    rec = {
        "cycle": cycle, "side": side_name, "how": how,
        "kept": [c["card_id"] for c in kept],
        "dropped": [c["card_id"] for c in dropped],
    }
    _append(C.COMPRESS_LOG, [rec])


# ---------- 发卡（不随机，发现有的）----------

_DAY = 86400


def _overlaps(card: dict, around_time: int | None) -> bool:
    if around_time is None or C.OVERLAP_EXCLUDE_DAYS <= 0:
        return False
    ct = card["meta"].get("real_time_start", 0)
    return abs(ct - around_time) <= C.OVERLAP_EXCLUDE_DAYS * _DAY


def pick_cards(cycle: str, around_time: int | None = None, market_context: dict | None = None) -> list[dict]:
    """只用已结束的训练局。相似度不看结果；缺失字段不加分，旧卡可兜底。"""
    context = market_context or {}
    query = features(context)
    pool = []
    with _cards_lock:
        cards = load_cards(cycle)
    for c in cards:
        meta = c['meta']
        start = meta.get('real_time_start', 0)
        end = meta.get('end_time') or start
        if not D.is_train(start) or not D.is_train(end) or _overlaps(c, around_time):
            continue
        if around_time is not None and end >= around_time:
            continue
        past = c.get('market_context') or {}
        if any(context.get(k) and (past.get(k) or c.get(k)) not in (None, '', context[k])
               for k in ('source', 'symbol', 'interval')):
            continue
        pool.append(c)
    if query:
        pool.sort(key=lambda c: similarity(query, features(c.get('market_context'))), reverse=True)
    pool.sort(key=lambda c: action_credit(c) is not None, reverse=True)
    wins, losses, _ = _split_win_loss(pool)
    return wins[:C.CARDS_PER_SIDE] + losses[:C.CARDS_PER_SIDE]


def _indent(s: str) -> str:
    return "\n".join("  " + x for x in s.splitlines())


def pick_cards_text(cycle: str, around_time: int | None = None, market_context: dict | None = None) -> str:
    chosen = pick_cards(cycle, around_time, market_context)
    if not chosen:
        return ""
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    raw_h = "开,高,低,收,ema20,量"
    lines = []
    for i, c in enumerate(chosen, 1):
        d = c["decision"]
        res = c["result"]
        parts = [f"[例{i} {_credit_label(c)} 周期={c['cycle']}]"]
        env = features(c.get('market_context'))
        if env:
            parts.append('当时环境: ' + ' '.join(f'{k}={round(v, 4) if isinstance(v, float) else v}' for k, v in env.items()))
        if c.get('flow_effect'):
            parts.append('订单流影响: ' + c['flow_effect'])
        cf = c.get('counterfactual') or {}
        if cf.get('delta_R') is not None:
            parts.append(f"动作相对不动的模拟净差={cf['delta_R']:.6g}R（之后均不干预，非整局收益）")
            if 'action_R' in cf and 'hold_R' in cf:
                parts.append(f"后续{cf.get('bars', '?')}根：执行{cf['action_R']:.5g}R，不动{cf['hold_R']:.5g}R")
            if 'timing_delta_R' in cf:
                parts.append(f"同价挂单推迟一根为{cf['delayed_R']:.5g}R，立即挂单相对延迟{cf['timing_delta_R']:+.5g}R")
            if cf.get('changes'):
                parts.append('本次调整（合计贡献）：' + '，'.join(f'{k} {old}→{new}' for k, (old, new) in cf['changes'].items()))
        reaction = c.get('reaction')
        if reaction:
            parts.append('下一根相对决策收盘价：' + '，'.join(
                f"{label}{reaction[key]:+.6g}" for label, key in [('高','next_high_change'), ('低','next_low_change'), ('收','next_close_change')]))
        if c.get("zone_text"):
            parts.append(f"当时支撑阻力: {c['zone_text']}")
        if c.get("zone_reason"):
            parts.append(f"支撑阻力理由: {c['zone_reason']}")
        for name, struct, raw in ((f"{high}大周期", c.get("h1_struct", ""), c.get("h1_bars", "")),
                                  (f"{base}", c.get("bars_struct", ""), c.get("bars", ""))):
            if struct:
                parts.append(f"{name} 较早走势(只列关键结构):\n{_indent(struct)}")
            if raw:
                rows = raw.split(";")
                cols = len(rows[0].split(",")) if rows else 0
                hdr = "开,高,低,收,ema20,量,净量,cvd" if cols >= 8 else raw_h
                parts.append(f"{name} 最近{len(rows)}根({hdr}): {raw}")
        parts.append(f"当时的想法: {c['reason']}")
        parts.append(f"当时决策: {d['action']} {d['side']} 入场{d['entry']} 止损{d['sl']} "
                     f"tp1={d['tp1']} tp2={d['tp2']}")
        # "之后发生 + 浮盈浮亏" 是整局一个(三重障碍是局级标签)，同局多张卡会重复；
        # 只在开仓卡(place_stop/place_limit)上显示，modify/cancel 卡不重复。
        if c.get("after") and d.get("action") in ("place_stop", "place_limit"):
            parts.append(f"之后发生: {c['after']}")
        total = f"{res['R']}R" if res['R'] is not None else '无成交收益'
        parts.append(f"整局结果（不代表每步贡献）: {res['outcome']} {total}")
        lines.append("\n".join(parts))
    return "\n\n".join(lines)


def make_provider():
    """兼容原有双参数调用，第三参数为当前市场环境。"""
    return pick_cards_text
