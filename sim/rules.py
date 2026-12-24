"""下单死规则：每单必须有 tp1；tp2 为兼容字段并强制等于 tp1；tp1 盈亏比锁在 [1.0, 1.5]，
止损距离受 ATR/百分比下限和配置的价格上限双向约束。

盈亏比 rr1 = |tp1 - entry| / |entry - sl|
- rr1 < 1.0  -> 拉近止损，使 rr1 = 1.0
- rr1 > 1.5  -> 在不突破止损上限的前提下拉远止损，使 rr1 = 1.5
- 止损距离 < 下限 -> 放宽到 max(MIN_STOP_ATR*ATR, MIN_STOP_PCT*入场价)
- 止损距离 > 上限 -> 收紧到上限
入场价 entry 和 tp1 永不改动，只动 sl。
"""
from __future__ import annotations

import math


RR_MIN = 1.0
RR_MAX = 1.5


class RuleError(ValueError):
    pass


def _round_stop(side: str, entry: float, risk: float) -> float:
    return entry - risk if side == "buy" else entry + risk


def enforce(side: str, entry: float, sl: float, tp1: float, tp2: float, *,
            max_stop_pct: float | None = None, atr: float | None = None,
            min_stop_atr: float | None = None,
            min_stop_pct: float | None = None,
            ai_managed_exit: bool = False):
    """校验并修正一单。返回修正后的 (sl, tp1, tp2)。非法方向/缺价会抛 RuleError。"""
    if max_stop_pct is None or min_stop_atr is None or min_stop_pct is None:
        try:
            from . import config as C
            if max_stop_pct is None:
                max_stop_pct = C.MAX_STOP_PCT
            if min_stop_atr is None:
                min_stop_atr = C.MIN_STOP_ATR
            if min_stop_pct is None:
                min_stop_pct = C.MIN_STOP_PCT
        except (ImportError, ValueError):
            max_stop_pct = None if max_stop_pct is None else max_stop_pct
            min_stop_atr = 0.0 if min_stop_atr is None else min_stop_atr
            min_stop_pct = 0.0 if min_stop_pct is None else min_stop_pct
    if side not in ("buy", "sell"):
        raise RuleError(f"side 必须 buy/sell，收到 {side!r}")
    if not (entry and sl):
        raise RuleError("entry/sl 都必须给")
    if entry <= 0 or sl <= 0:
        raise RuleError("entry/sl 必须为正数")

    # 方向一致性：买单 sl 在下；卖单 sl 在上
    if side == "buy":
        if not sl < entry:
            raise RuleError("买单要求 sl<entry")
    else:
        if not sl > entry:
            raise RuleError("卖单要求 sl>entry")

    if not ai_managed_exit:
        if not tp1 or tp1 <= 0:
            raise RuleError("entry/sl/tp1 都必须为正数")
        if side == "buy" and not tp1 > entry:
            raise RuleError("买单要求 tp1>entry")
        if side == "sell" and not tp1 < entry:
            raise RuleError("卖单要求 tp1<entry")
    # TP1 命中即全平。TP2 仅保留字段兼容，统一等于 TP1。
    risk = abs(entry - sl)
    if risk <= 0:
        raise RuleError("止损风险为 0")

    # 止损硬区间：正常波动不能轻易扫掉，同时不得超过配置上限。
    min_risk = 0.0
    if min_stop_pct and min_stop_pct > 0:
        min_risk = max(min_risk, entry * float(min_stop_pct))
    if atr is not None and min_stop_atr and min_stop_atr > 0:
        atr_value = float(atr)
        if math.isfinite(atr_value) and atr_value > 0:
            min_risk = max(min_risk, atr_value * float(min_stop_atr))

    max_risk = None
    if max_stop_pct is not None and max_stop_pct > 0:
        max_risk = entry * float(max_stop_pct)

    if ai_managed_exit:
        # 不再根据 TP1 的盈亏比反推/收紧止损，只保留止损自身的硬性上下限。
        if min_risk > 0:
            risk = max(risk, min_risk)
        if max_risk is not None:
            risk = min(risk, max_risk)
        sl = _round_stop(side, entry, risk)
        direction = 1 if side == "buy" else -1
        try:
            ref = float(tp1) if tp1 else 0.0
        except (TypeError, ValueError):
            ref = 0.0
        if not math.isfinite(ref) or ref <= 0 or direction * (ref - entry) <= 0:
            ref = entry + direction * max(risk * 10.0, entry * 0.05)
        if not math.isfinite(ref) or ref <= 0:
            ref = entry + direction * max(risk, entry * 0.01)
        return sl, ref, ref

    tp2 = tp1
    reward = abs(tp1 - entry)
    rr1 = reward / risk
    if rr1 < RR_MIN:
        # 盈亏比不足 -> 收紧到 rr1=RR_MIN，但不能突破止损下限。
        risk = reward / RR_MIN
    elif rr1 > RR_MAX:
        # 盈亏比过高 -> 放宽到 rr1=RR_MAX；下限优先，但不能突破上限。
        risk = reward / RR_MAX

    if min_risk > 0:
        risk = max(risk, min_risk)
    if max_risk is not None:
        risk = min(risk, max_risk)
    sl = _round_stop(side, entry, risk)
    return sl, tp1, tp2


def rr1_of(side: str, entry: float, sl: float, tp1: float) -> float:
    risk = abs(entry - sl)
    if risk <= 0:
        return 0.0
    return abs(tp1 - entry) / risk


if __name__ == "__main__":
    # 自测
    # 买单，盈亏比 3（过大）且未突破 2% 上限 -> 拉远止损到 1.5
    from . import config as C
    C.MAX_STOP_PCT = 0.02
    sl, t1, t2 = enforce("buy", entry=100, sl=99, tp1=103, tp2=105)
    print("过大:", sl, t1, t2, "rr1=", rr1_of("buy", 100, sl, t1))  # 期望 rr1=1.5 -> sl=98
    # 买单，盈亏比 0.5（过小）-> 拉近止损到 1.0
    sl, t1, t2 = enforce("buy", entry=100, sl=96, tp1=102, tp2=104)
    print("过小:", sl, t1, t2, "rr1=", rr1_of("buy", 100, sl, t1))  # 期望 rr1=1.0 -> sl=98
    # 卖单，盈亏比 1.2（合规）-> 不变
    sl, t1, t2 = enforce("sell", entry=100, sl=101, tp1=98.8, tp2=97)
    print("合规:", sl, t1, t2, "rr1=", rr1_of("sell", 100, sl, t1))
    # 20x 硬上限 0.5%：超过则收紧，且不为了凑 1.5 再放宽
    sl, t1, t2 = enforce("buy", entry=100, sl=98, tp1=102, tp2=104, max_stop_pct=0.005)
    print("20x上限:", sl, t1, t2, "rr1=", rr1_of("buy", 100, sl, t1))  # sl=99.5
