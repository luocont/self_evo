"""下单死规则：每单必须有 tp1、tp2；tp1 盈亏比锁在 [1.0, 1.5]，
且实盘止损距离不得超过配置的价格上限（20x 默认 0.5%）。

盈亏比 rr1 = |tp1 - entry| / |entry - sl|
- rr1 < 1.0  -> 拉近止损，使 rr1 = 1.0
- rr1 > 1.5  -> 在不突破止损上限的前提下拉远止损，使 rr1 = 1.5
- 止损距离 > 上限 -> 收紧到上限；若结构位在更远处，宁可不出手
入场价 entry 和 tp1 永不改动，只动 sl。
"""
from __future__ import annotations


RR_MIN = 1.0
RR_MAX = 1.5


class RuleError(ValueError):
    pass


def _round_stop(side: str, entry: float, risk: float) -> float:
    return entry - risk if side == "buy" else entry + risk


def enforce(side: str, entry: float, sl: float, tp1: float, tp2: float, *,
            max_stop_pct: float | None = None):
    """校验并修正一单。返回修正后的 (sl, tp1, tp2)。非法方向/缺价会抛 RuleError。"""
    if max_stop_pct is None:
        try:
            from . import config as C
            max_stop_pct = C.MAX_STOP_PCT
        except (ImportError, ValueError):
            max_stop_pct = None
    if side not in ("buy", "sell"):
        raise RuleError(f"side 必须 buy/sell，收到 {side!r}")
    if not (tp1 and tp2 and entry and sl):
        raise RuleError("entry/sl/tp1/tp2 都必须给")
    if entry <= 0 or tp1 <= 0 or tp2 <= 0 or sl <= 0:
        raise RuleError("entry/sl/tp1/tp2 必须为正数")

    # 方向一致性：买单 tp 在上、sl 在下；卖单相反
    if side == "buy":
        if not (tp1 > entry and sl < entry):
            raise RuleError("买单要求 tp1>entry 且 sl<entry")
        if tp2 < tp1:
            tp2 = tp1
    else:
        if not (tp1 < entry and sl > entry):
            raise RuleError("卖单要求 tp1<entry 且 sl>entry")
        if tp2 > tp1:
            tp2 = tp1

    reward = abs(tp1 - entry)
    risk = abs(entry - sl)
    if risk <= 0:
        raise RuleError("止损风险为 0")

    # 杠杆对应的硬止损上限：无论 AI 给多远，都不允许超过。
    max_risk = None
    if max_stop_pct is not None and max_stop_pct > 0:
        max_risk = entry * float(max_stop_pct)
        if risk > max_risk:
            risk = max_risk
            sl = _round_stop(side, entry, risk)

    rr1 = reward / risk
    if rr1 < RR_MIN:
        # 盈亏比不足 -> 收紧止损到 rr1=RR_MIN。因为 reward<risk，新止损一定更近。
        new_risk = reward / RR_MIN
        risk = new_risk
        sl = _round_stop(side, entry, risk)
    elif rr1 > RR_MAX:
        # 盈亏比过高 -> 尝试放宽止损到 rr1=RR_MAX，但不能突破杠杆止损上限。
        new_risk = reward / RR_MAX
        if max_risk is None or new_risk <= max_risk + 1e-12:
            sl = _round_stop(side, entry, new_risk)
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
