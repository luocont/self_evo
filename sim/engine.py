"""一局引擎：抽行情、画区间、逐根推进、挂单/撤单/成交、算 R。

AI 决策通过 Decider 接口注入，引擎不关心 AI 怎么来的。
"""
from __future__ import annotations
import random
import math
from copy import deepcopy
from dataclasses import dataclass, field, asdict
from typing import Protocol
import numpy as np
import pandas as pd

from . import config as C
from . import data as D


# ---------- 决策协议 ----------

@dataclass
class ZonePlan:
    """开局 AI 给出的上下价和周期。skip>0 表示这段没机会、快进 skip 根再重判。"""
    cycle: str
    upper: float          # 上方价（阻力）
    lower: float          # 下方价（支撑）
    reason: str = ""
    skip: int = 0         # 0=正常做；>0=跳过这么多根 K 线再重新判


@dataclass
class BarDecision:
    """逐根决策。action 之一：
    hold（不动）/ place_stop（挂突破单）/ place_limit（挂限价单）/
    cancel（撤单）/ modify（仅延伸未触发的止盈）/ close（尾段浮盈主动平仓）。
    下单必须给 tp1；tp2 为兼容字段并强制等于 tp1；TP1 命中即全平。
    """
    action: str
    side: str = ""        # buy / sell（下单时必填）
    entry: float = 0.0
    sl: float = 0.0
    tp1: float = 0.0
    tp2: float = 0.0
    reason: str = ""
    cycle: str = ""       # 这一根 AI 判断的周期
    upper: float = 0.0    # 这一根 AI 重判的上方阻力（0=没给，不更新）
    lower: float = 0.0    # 这一根 AI 重判的下方支撑（0=没给，不更新）
    market_context: dict = field(default_factory=dict)
    flow_effect: str = ""


class Decider(Protocol):
    def plan(self, warmup: pd.DataFrame) -> ZonePlan: ...
    def decide(self, ctx: pd.DataFrame, state: "EpisodeState") -> BarDecision: ...


# ---------- 订单与持仓 ----------

@dataclass
class Order:
    kind: str             # stop / limit
    side: str             # buy / sell
    entry: float
    sl: float
    tp1: float
    tp2: float

@dataclass
class Position:
    side: str
    entry: float
    sl: float
    tp1: float
    tp2: float
    half_closed: bool = False   # tp1 是否已平掉一半
    realized_R: float = 0.0     # 已平部分贡献的 R（半仓口径）
    initial_risk: float = 0.0   # 入场风险，延伸目标不改变 R 的分母
    tp1_t: int | None = None          # TP1 平半仓所在 K 线开盘时间戳
    tp1_settled_at: int | None = None # 盘中实时触发 TP1 平半仓的时间戳
    units: float = 1.0                # 同向加仓合并后的等额批次数量
    ai_tp: float = 0.0                # AI 在越过含费保本线后画出的动态止盈线
    ai_tp_armed: bool = False         # 本次越线是否已经成功画线
    ai_tp_cross_count: int = 0        # 同一仓位多次越线重画的次数
    ai_tp_last_cross_snapshot: dict = field(default_factory=dict)
    ai_tp_last_reason: str = ""
    ai_tp_updated_at: int | None = None


@dataclass
class EpisodeState:
    pending: Order | None = None
    position: Position | None = None
    risk: float = 0.0     # 入场时 |entry-sl|，用于算 R


# ---------- 一局 ----------

@dataclass
class Episode:
    episode_id: str
    start_index: int
    real_time_start: int
    cycle: str
    upper: float
    lower: float
    atr: float
    zone_plan_reason: str = ""
    steps: list = field(default_factory=list)
    result_R: float | None = None
    outcome: str = ""     # 止盈 / 止损 / 尾段浮盈平仓 / 超时平仓 / 未触发作废
    review: str = ""
    gross_R: float | None = None
    cost_R: float | None = None
    net_R: float | None = None
    cost_bps: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionCosts:
    """每笔成交按名义金额估算摩擦，不改变原有 OHLC 触发规则。"""
    spread: float = field(default_factory=lambda: C.SPREAD_BPS)
    slippage: float = field(default_factory=lambda: C.SLIPPAGE_BPS)
    commission: float = field(default_factory=lambda: C.COMMISSION_BPS)

    def __post_init__(self):
        if any(not math.isfinite(x) or x < 0 for x in asdict(self).values()):
            raise ValueError("交易成本必须为有限非负基点数")

    def cost_R(self, pos: Position, exit_px: float, risk: float) -> float:
        if risk <= 0:
            return 0.0
        avg_exit = (pos.tp1 + exit_px) / 2 if pos.half_closed else exit_px
        rate = (self.spread / 2 + self.slippage + self.commission) / 10000
        return (pos.entry + avg_exit) * rate / risk


def _touches_zone(bar, upper_band, lower_band) -> bool:
    """K 线是否进入上带或下带区间。"""
    lo, hi = bar["low"], bar["high"]
    up_lo, up_hi = upper_band
    dn_lo, dn_hi = lower_band
    hit_up = lo <= up_hi and hi >= up_lo
    hit_dn = lo <= dn_hi and hi >= dn_lo
    return hit_up or hit_dn


def _entry_triggers_up(order: Order) -> bool:
    return (order.kind == "stop") == (order.side == "buy")


def _fill_pending(order: Order, bar) -> bool:
    """挂单在这根 K 线是否成交（用 OHLC 判断）。"""
    if str(order.kind).lower() == "market":
        return True
    if _entry_triggers_up(order):
        return bar["high"] >= order.entry
    return bar["low"] <= order.entry


def _entry_bar_exit(pos: Position, order: Order, bar, bar_time: int, *,
                    use_ticks: bool, settled_at: int | None = None,
                    ai_managed_exit: bool = False):
    """成交当根只用确知不早于成交的价格推进出场。"""
    up = _entry_triggers_up(order)

    buy = pos.side == "buy"

    def triggered(price):
        return price >= order.entry if up else price <= order.entry

    def at_price(price):
        return _exit_hit(pos, {"low": price, "high": price}, bar_time,
                         use_ticks=False, settled_at=settled_at,
                         ai_managed_exit=ai_managed_exit)

    lo, hi, close = bar["low"], bar["high"], bar["close"]
    at_open = triggered(bar["open"])
    if at_open:
        # 开盘已成交：先处理开盘就越过的出场价，剩下整根都在成交之后。
        result = at_price(bar["open"])
        if result[0]:
            return result
        after_lo, after_hi = lo, hi
    else:
        # 只有触发方向的极值必然不早于成交；另一侧只用确定在之后的收盘价。
        after_lo, after_hi = (close, hi) if up else (lo, close)

    dynamic_tp = (
        float(pos.ai_tp)
        if ai_managed_exit and math.isfinite(float(pos.ai_tp or 0.0))
        and float(pos.ai_tp or 0.0) > 0
        else None
    )
    if ai_managed_exit:
        # 无硬止盈：用一个永远不会命中的方向极值占位，目标只留给反向平仓单。
        target = dynamic_tp if dynamic_tp is not None else (
            float("inf") if buy else float("-inf")
        )
    else:
        target = pos.tp2 if pos.half_closed else pos.tp1
    sl_certain = after_lo <= pos.sl if buy else after_hi >= pos.sl
    if at_open:
        needs_ticks = sl_certain and (hi >= target if buy else lo <= target)
    else:
        opposite = pos.sl if order.kind == "stop" else target
        needs_ticks = lo <= opposite if up else hi >= opposite
    if needs_ticks and use_ticks and C.USE_TICK_FOR_SAME_BAR:
        seg = D.ticks_in_bar(bar_time)
        if seg is not None:
            prices = seg["bid"].values  # ticks_in_bar 按时间升序
            prices = prices[(lo <= prices) & (prices <= hi)]
            if not at_open:
                hits = np.flatnonzero(triggered(prices))
                prices = prices[hits[0]:] if len(hits) else prices[:0]
            stops = prices <= pos.sl if buy else prices >= pos.sl
            # 缺失的 tick 不能把 K 线已证实的止损排到止盈之后。
            if not sl_certain or stops.any():
                targets = prices >= target if buy else prices <= target
                for price in prices[stops | targets]:
                    result = at_price(price)
                    if result[0]:
                        return result

    if not at_open:
        # 先处理触发方向极值，再处理收盘；不假定另一侧极值在成交之后。
        result = at_price(hi if up else lo)
        return result if result[0] else at_price(close)

    # 开盘之后两侧都确认触及却无法排序时，沿用止损优先。
    return _exit_hit(pos, bar, bar_time, use_ticks=False, settled_at=settled_at,
                     ai_managed_exit=ai_managed_exit)


def _reverse_exit_price(exit_order: Order, bar) -> float:
    """反向平仓单的实际触发价：突破单若开盘已越过触发价，按开盘价成交，避免虚优成交。"""
    px = float(exit_order.entry)
    if exit_order.kind == "stop" and "open" in bar:
        bar_open = float(bar["open"])
        if _entry_triggers_up(exit_order):
            return max(px, bar_open)
        return min(px, bar_open)
    return px


def _exit_hit(pos: Position, bar, bar_time: int, *, use_ticks: bool = True,
              exit_order: Order | None = None, settled_at: int | None = None,
              ai_managed_exit: bool = False):
    """处理持仓在这根 K 线的出场推进，支持半仓 tp1 + tp2 及持仓反向平仓挂单。
    返回 (done, exit_price_for_log, outcome)：
      done=True 表示整单已出场；done=False 表示还有半仓在场（已平 tp1）。
    """
    lo, hi = bar["low"], bar["high"]
    buy = pos.side == "buy"

    # 若存在反向平仓挂单，按触发方向并入对应一侧（仅平仓，不反手开新仓）：
    # - 反向突破单（stop）与止损同侧：更靠近现价的那一个先触发；
    # - 反向限价单（limit）与止盈同侧：更靠近现价的那一个先触发。
    sl_px, sl_outcome = pos.sl, "止损"
    rev_target_px = None
    if exit_order is not None and exit_order.side != pos.side:
        rev_px = _reverse_exit_price(exit_order, bar)
        if exit_order.kind == "stop":
            if (buy and rev_px > pos.sl) or (not buy and rev_px < pos.sl):
                sl_px, sl_outcome = rev_px, "反向平仓"
        else:
            rev_target_px = rev_px

    if ai_managed_exit:
        # AI 动态止盈：越过含费保本线后，价格触及 AI 画出的目标线立即全平。
        hit_sl = (lo <= sl_px) if buy else (hi >= sl_px)
        targets = []
        if math.isfinite(float(pos.ai_tp or 0.0)) and float(pos.ai_tp or 0.0) > 0:
            targets.append((float(pos.ai_tp), "AI动态止盈"))
        if rev_target_px is not None:
            targets.append((rev_target_px, "反向平仓"))
        hit_targets = [
            (price, outcome) for price, outcome in targets
            if ((hi >= price) if buy else (lo <= price))
        ]
        target_px, target_outcome = (
            (min(hit_targets, key=lambda item: item[0]) if buy
             else max(hit_targets, key=lambda item: item[0]))
            if hit_targets else (None, "")
        )
        if hit_sl and target_px is not None:
            first = _which_first(pos, bar_time, sl_px, target_px) if use_ticks else "sl"
            if first == "sl":
                return True, sl_px, sl_outcome
            return True, target_px, target_outcome
        if hit_sl:
            return True, sl_px, sl_outcome
        if target_px is not None:
            return True, target_px, target_outcome
        return False, None, ""

    # 未平半仓前：可能本根同时碰保护侧（止损/反向突破平仓）和目标侧（TP1/反向限价平仓）
    if not pos.half_closed:
        hit_sl = (lo <= sl_px) if buy else (hi >= sl_px)
        rev_before_tp1 = (
            rev_target_px is not None
            and ((rev_target_px <= pos.tp1) if buy else (rev_target_px >= pos.tp1))
        )
        if rev_before_tp1:
            hit_rev = (hi >= rev_target_px) if buy else (lo <= rev_target_px)
            if hit_sl and hit_rev:
                first = _which_first(pos, bar_time, sl_px, rev_target_px) if use_ticks else "sl"
                if first == "sl":
                    return True, sl_px, sl_outcome
                return True, rev_target_px, "反向平仓"
            if hit_sl:
                return True, sl_px, sl_outcome
            if hit_rev:
                return True, rev_target_px, "反向平仓"
            return False, None, ""

        hit_tp1 = (hi >= pos.tp1) if buy else (lo <= pos.tp1)
        if hit_sl and hit_tp1:
            first = _which_first(pos, bar_time, sl_px, pos.tp1) if use_ticks else "sl"
            if first == "sl":
                return True, sl_px, sl_outcome
            return True, pos.tp1, "止盈"
        elif hit_sl:
            return True, sl_px, sl_outcome
        elif hit_tp1:
            return True, pos.tp1, "止盈"
        else:
            return False, None, ""

    # 已平半仓（或本根刚平）：剩半仓不移保本,用保护侧（原止损/反向突破平仓）扛到目标侧（tp2/反向限价平仓）
    # (回测: "扛原止损到tp2" 平均R最高 0.193 vs 现状保本 0.156)
    hit_sl = (lo <= sl_px) if buy else (hi >= sl_px)
    if pos.tp2 == pos.tp1:
        # tp2 等于 tp1：剩半仓也在 tp1 出，本根若已到 tp1 直接全平
        return True, pos.tp2, "止盈"

    tp_px, tp_outcome = pos.tp2, "止盈"
    if rev_target_px is not None:
        if (buy and rev_target_px < pos.tp2) or (not buy and rev_target_px > pos.tp2):
            tp_px, tp_outcome = rev_target_px, "反向平仓"

    hit_tp = (hi >= tp_px) if buy else (lo <= tp_px)
    if hit_sl and hit_tp:
        first = _which_first(pos, bar_time, sl_px, tp_px) if use_ticks else "sl"
        if first == "sl":
            return True, sl_px, sl_outcome
        return True, tp_px, tp_outcome
    if hit_tp:
        return True, tp_px, tp_outcome
    if hit_sl:
        return True, sl_px, sl_outcome
    return False, None, ""


def _do_half_tp1(pos: Position, *, bar_time: int | None = None,
                 settled_at: int | None = None):
    """tp1 平半仓：记 0.5 * rr1 的 R。剩半仓不移保本,仍用原始止损扛到 tp2。"""
    risk = pos.initial_risk or abs(pos.entry - pos.sl)
    rr1 = abs(pos.tp1 - pos.entry) / risk if risk > 0 else 0.0
    pos.realized_R += 0.5 * rr1
    pos.half_closed = True
    if bar_time is not None and pos.tp1_t is None:
        pos.tp1_t = int(bar_time)
    if settled_at is not None and pos.tp1_settled_at is None:
        pos.tp1_settled_at = int(settled_at)
    # 止损保持不动（原始结构位止损）


def _merge_add_position(pos: Position, order: Order) -> float:
    """把一笔等额同向加仓合并进原仓位；止损止盈继续沿用原仓位的共享保护价。"""
    old_units = max(float(pos.units or 1.0), 1.0)
    new_units = old_units + 1.0
    pos.entry = (float(pos.entry) * old_units + float(order.entry)) / new_units
    pos.units = new_units
    pos.initial_risk = abs(pos.entry - pos.sl)
    pos.ai_tp = 0.0
    pos.ai_tp_armed = False
    pos.ai_tp_last_cross_snapshot = {}
    pos.ai_tp_last_reason = ""
    pos.ai_tp_updated_at = None
    return pos.initial_risk


def _which_first(pos: Position, bar_time: int, sl_price: float, tp_price: float) -> str:
    """同根 K 线同时触及两价，用 tick 找先到的。缺 tick 保守按 sl 先。"""
    if not C.USE_TICK_FOR_SAME_BAR:
        return "sl"
    seg = D.ticks_in_bar(bar_time)
    if seg is None:
        return "sl"
    for p in seg["bid"].values:
        if pos.side == "buy":
            if p <= sl_price:
                return "sl"
            if p >= tp_price:
                return "tp"
        else:
            if p >= sl_price:
                return "sl"
            if p <= tp_price:
                return "tp"
    return "sl"


def pick_start(df: pd.DataFrame, rng: random.Random, train_only=True) -> int:
    """随机挑一个开局点（warmup 之后还要留够推进空间）。
    开局时间限定在配置的左闭右开采样窗口内。"""
    lo = C.WARMUP_BARS + C.ATR_PERIOD + 1
    hi = len(df) - C.MAX_BARS - 2
    s_lo = getattr(C, "SAMPLE_START", None)
    s_hi = getattr(C, "SAMPLE_END", None)
    for _ in range(500):
        i = rng.randint(lo, hi)
        ts = int(df["time"].iloc[i])
        if s_lo is not None and not (s_lo <= ts < s_hi):
            continue
        if train_only and not D.is_train(ts):
            continue
        if np.isnan(df["atr"].iloc[i]):
            continue
        return i
    raise RuntimeError("找不到合适的开局点（检查 SAMPLE_START/END 是否在数据范围内）")


class EpisodeRunner:
    """逐根推进的一局。回测和实盘共用这一套逻辑，保证规则完全一样。

    用法：
        r = EpisodeRunner(decider, episode_id)
        r.begin(df, last_idx)          # last_idx = 当前最新已收盘那根的下标
        每收盘一根新 K 线 j：r.feed(df, j)   # 返回 True 表示这局结束
    df 必须含到 j 为止的全部已收盘 K 线（含 atr/ema20 列），下标单调递增不变。
    """

    def __init__(self, decider: Decider, episode_id: str, *, use_ticks: bool = True,
                 costs: ExecutionCosts | None = None, allow_same_side_add: bool = True,
                 ai_managed_exit: bool = False):
        self.costs = costs or ExecutionCosts()
        self._reviews = []
        self._bars = []
        self.decider = decider
        self.use_ticks = use_ticks
        self.allow_same_side_add = allow_same_side_add
        self.ai_managed_exit = bool(ai_managed_exit)
        self.entry_fill_gate = None      # 实盘可选钩子：未获交易所确认时阻止本地成交
        self.episode_id = episode_id
        self.ep: Episode | None = None
        self.done = False
        self.plan: ZonePlan | None = None
        self.skip_events: list = []
        self.skip_count = 0
        self.skip_left = 0
        self.active = False          # 区间已激活(不在跳过中)
        self.i0: int | None = None   # 激活后的开局根下标
        self.step = 0                # 激活后已处理的根数(对应回测的 MAX_BARS 计数)
        self.state = EpisodeState()
        self.rezone_count = 0
        self.engaged = False
        self.atr: float | None = None
        self.upper_band = None
        self.lower_band = None

    # ---------- 阶段 ----------
    @property
    def phase(self) -> str:
        if self.done:
            return "done"
        if self.plan is None:
            return "planning"
        if self.skip_left > 0:
            return "skipping"
        if not self.engaged:
            return "waiting"
        return "engaged"

    def begin(self, df: pd.DataFrame, last_idx: int):
        warmup = df.iloc[last_idx + 1 - C.WARMUP_BARS:last_idx + 1].reset_index(drop=True)
        self.plan = self.decider.plan(warmup)
        self._after_plan(df, last_idx)

    def _after_plan(self, df: pd.DataFrame, last_idx: int):
        nxt = last_idx + 1
        if self.plan.skip > 0 and self.skip_count < C.MAX_SKIP:
            self.skip_count += 1
            self.skip_left = int(self.plan.skip)
            t = int(df["time"].iloc[last_idx]) + C.BASE_TF_SEC
            self.skip_events.append({"event": "skip", "from_bar": int(nxt), "n": int(self.plan.skip),
                                     "to_bar": int(nxt + self.plan.skip), "reason": self.plan.reason,
                                     "t": t})
            return
        if self.plan.skip > 0:      # 跳满 MAX_SKIP 次还在说跳 -> 作废
            row = df.iloc[min(nxt, len(df) - 1)]
            self._make_ep(nxt, int(row["time"]), float(row["atr"]))
            self.ep.outcome = "多次跳过无机会"
            self.ep.steps.append(self._zone_event(int(row["time"])))
            self.done = True
            return
        self.active = True          # 区间在下一根到来时激活

    def _make_ep(self, i0: int, t0: int, atr: float):
        self.i0 = i0
        self.atr = atr
        half = C.ATR_MULT * atr
        self.upper_band = (self.plan.upper - half, self.plan.upper + half)
        self.lower_band = (self.plan.lower - half, self.plan.lower + half)
        self.ep = Episode(
            episode_id=self.episode_id, start_index=i0, real_time_start=t0,
            cycle=self.plan.cycle, upper=self.plan.upper, lower=self.plan.lower,
            atr=atr, zone_plan_reason=self.plan.reason, cost_bps=asdict(self.costs),
        )
        self.ep.steps.extend(self.skip_events)

    def _zone_event(self, t: int) -> dict:
        return {"event": "init_zone", "upper": self.plan.upper, "lower": self.plan.lower,
                "cycle": self.plan.cycle, "reason": self.plan.reason, "t": t}

    def _finish(self, outcome: str, *, exit_px: float | None = None):
        self.ep.outcome = outcome
        if exit_px is not None:
            st = self.state
            self.ep.gross_R = _final_R(st.position, exit_px, st.risk, outcome)
            self.ep.cost_R = self.costs.cost_R(st.position, exit_px, st.risk)
            self.ep.result_R = self.ep.net_R = self.ep.gross_R - self.ep.cost_R
        self.done = True
        if self.state.position is None or exit_px is not None:
            self._review_actions()

    def _review_actions(self):
        """局末复盘单动作 vs 不动；两支此后均不再决策，截止本局末根。"""
        for i, (offset, step, before, after) in enumerate(self._reviews):
            bars = self._bars[offset:]
            if not bars:
                continue
            # 行情反应相对决策收盘价，不等于实际持仓浮盈。只看下一次决策前的行情。
            origin = step['bar'][3]
            step['extra']['reaction'] = {
                'next_close_change': float(bars[0]['close']) - origin,
                'next_high_change': float(bars[0]['high']) - origin,
                'next_low_change': float(bars[0]['low']) - origin,
                'through': int(bars[-1]['time']) + C.BASE_TF_SEC,
            }
            hold = self._passive_R(before, bars)
            # 最后一次有效动作后未再干预，直接复用实际净值，避免重复读取同根 tick。
            action = (self.ep.net_R or 0.0) if i == len(self._reviews) - 1 else self._passive_R(after, bars)
            step['extra']['counterfactual'] = {
                'action_R': action, 'hold_R': hold, 'delta_R': action - hold, 'bars': len(bars)}
            if after.pending and not before.pending and len(bars) > 1:
                delayed = self._passive_R(after, bars[1:])
                step['extra']['counterfactual'].update(delayed_R=delayed, timing_delta_R=action - delayed)
            if before.position and after.position:
                step['extra']['counterfactual']['changes'] = {
                    field: [getattr(before.position, field), getattr(after.position, field)]
                    for field in ('sl', 'tp1', 'tp2') if getattr(before.position, field) != getattr(after.position, field)}

    def _passive_R(self, st, bars):
        st = deepcopy(st)  # 分支间不能共享半仓和风险状态
        pos, order = st.position, st.pending
        if not (pos or order):
            return 0.0
        for bar in bars:
            t = int(bar['time'])
            if pos is None:
                if not _fill_pending(order, bar):
                    continue
                st.risk = abs(order.entry - order.sl)
                pos = Position(order.side, order.entry, order.sl, order.tp1, order.tp2,
                               initial_risk=st.risk)
                entry_order, order = order, None
                result = _entry_bar_exit(pos, entry_order, bar, t, use_ticks=self.use_ticks,
                                         ai_managed_exit=self.ai_managed_exit)
            else:
                exit_order = order if (order is not None and order.side != pos.side) else None
                result = _exit_hit(pos, bar, t, use_ticks=self.use_ticks, exit_order=exit_order,
                                   ai_managed_exit=self.ai_managed_exit)
            done, px, outcome = result
            if done:
                break
        else:
            if pos is None:
                return 0.0
            px, outcome = float(bars[-1]['close']), '超时平仓'
        return _final_R(pos, px, st.risk, outcome) - self.costs.cost_R(pos, px, st.risk)

    def _finish_auto_exit(self, j, bar, exit_px, outcome, *, intrabar: bool = False):
        import time as _time
        st = self.state
        extra = {"exit": exit_px, "outcome": outcome,
                 "half_closed": st.position.half_closed}
        if intrabar:
            extra["intrabar"] = True
            extra["settled_at"] = int(_time.time())
        self.ep.steps.append(_snap(j, bar, st, BarDecision("auto_exit"), extra=extra))
        self._finish(outcome, exit_px=exit_px)

    def fill_live_pending(self, j: int, bar: dict) -> bool:
        """实盘盘中检测开仓/同向加仓挂单触价成交，并立即同步仓位。"""
        import time as _time
        st = self.state
        if (not self.active or self.done or self.skip_left or self.ep is None
                or st.pending is None):
            return False
        if st.position is not None and (
                st.position.half_closed or st.pending.side != st.position.side):
            return False
        if not _fill_pending(st.pending, bar):
            return False
        if not self._allow_entry_fill(st.pending, is_add=st.position is not None):
            return False
        o = st.pending
        now_ts = int(_time.time())
        if st.position is not None:
            st.risk = _merge_add_position(st.position, o)
            st.pending = None
            fill = _snap(
                j, bar, st, BarDecision("filled"),
                extra={
                    "filled_at": o.entry, "intrabar": True,
                    "settled_at": now_ts, "add": True,
                },
            )
            self.ep.steps.append(fill)
            return True
        st.risk = abs(o.entry - o.sl)
        st.position = Position(o.side, o.entry, o.sl, o.tp1, o.tp2, initial_risk=st.risk)
        st.pending = None
        fill = _snap(j, bar, st, BarDecision("filled"),
                     extra={"filled_at": o.entry, "intrabar": True, "settled_at": now_ts})
        self.ep.steps.append(fill)
        done, exit_px, outcome = _entry_bar_exit(
            st.position, o, bar, int(bar["time"]), use_ticks=False, settled_at=now_ts,
            ai_managed_exit=self.ai_managed_exit
        )
        if done:
            self._bars.append({k: float(bar[k]) if k != "time" else int(bar[k])
                               for k in ("time", "open", "high", "low", "close")})
            self._finish_auto_exit(j, bar, exit_px, outcome, intrabar=True)
        elif st.position.half_closed:
            fill["position"] = asdict(st.position)
        return True

    def _allow_entry_fill(self, order: Order, *, is_add: bool) -> bool:
        gate = getattr(self, "entry_fill_gate", None)
        if gate is None:
            return True
        return bool(gate(order, is_add))

    def adopt_live_position(self, *, side: str, entry: float, sl: float,
                            tp1: float, tp2: float, units: float | None = None,
                            j: int | None = None, bar=None, intrabar: bool = True) -> bool:
        """交易所确认成交后，把真实成交价和仓位回写到本地引擎。"""
        import time as _time
        if self.ep is None or self.done or self.state is None:
            return False
        try:
            entry_px = float(entry)
            sl_px = float(sl)
            tp1_px = float(tp1)
            tp2_px = float(tp2)
        except (TypeError, ValueError):
            return False
        if not all(math.isfinite(x) for x in (entry_px, sl_px, tp1_px, tp2_px)) or entry_px <= 0:
            return False
        st = self.state
        if st.position is not None:
            if st.position.side != side:
                return False
            target_units = max(
                float(st.position.units or 1.0) + 1.0,
                float(units or 0.0),
            )
            st.position.entry = entry_px
            st.position.units = target_units
            st.position.initial_risk = abs(entry_px - float(st.position.sl))
            st.position.ai_tp = 0.0
            st.position.ai_tp_armed = False
            st.position.ai_tp_last_cross_snapshot = {}
            st.position.ai_tp_last_reason = ""
            st.position.ai_tp_updated_at = None
            st.risk = st.position.initial_risk
            st.pending = None
            if j is not None and bar is not None:
                fill = _snap(
                    int(j), bar, st, BarDecision("filled"),
                    extra={"filled_at": entry_px, "intrabar": bool(intrabar),
                           "settled_at": int(_time.time()), "add": True,
                           "exchange_sync": True},
                )
                self.ep.steps.append(fill)
            return True
        risk = abs(entry_px - sl_px)
        pos = Position(side, entry_px, sl_px, tp1_px, tp2_px,
                       initial_risk=risk, units=float(units or 1.0))
        st.risk = risk
        st.position = pos
        st.pending = None
        if j is not None and bar is not None:
            fill = _snap(
                int(j), bar, st, BarDecision("filled"),
                extra={"filled_at": entry_px, "intrabar": bool(intrabar),
                       "settled_at": int(_time.time()), "exchange_sync": True},
            )
            self.ep.steps.append(fill)
        return True

    def rollback_live_pending(self, j: int | None = None, bar=None, *,
                              reason: str = "币安拒单，已回滚本地挂单") -> bool:
        """币安拒单或撤单时，清掉本地挂单并记录一条撤单说明。"""
        if self.ep is None or self.state.pending is None:
            return False
        self.state.pending = None
        if j is not None and bar is not None:
            dec = BarDecision("cancel", reason=reason)
            self.ep.steps.append(_snap(
                int(j), bar, self.state, dec,
                extra={"applied": True, "exchange_sync": True,
                       "rejected_rollback": True},
            ))
        return True

    def sync_live_half_closed(self, *, bar=None) -> bool:
        """币安真实持仓已减半（交易所 TP1 成交）时，同步本地半仓状态。"""
        import time as _time
        if self.ep is None or self.done or self.state.position is None:
            return False
        pos = self.state.position
        if pos.half_closed:
            return False
        if self.state.pending is not None and self.state.pending.side == pos.side:
            self.state.pending = None
        _do_half_tp1(
            pos,
            bar_time=int(bar["time"]) if bar is not None and "time" in bar else None,
            settled_at=int(_time.time()),
        )
        return True

    def finish_live_exchange(self, j: int, bar, exit_px: float,
                             outcome: str = "交易所已平仓",
                             *, record_result: bool = True) -> bool:
        """币安实际仓位已平（交易所止损/止盈/人工平仓）时结束本地持仓。"""
        if self.ep is None or self.done or self.state.position is None:
            return False
        self.state.pending = None
        if record_result:
            self._finish_auto_exit(int(j), bar, float(exit_px), outcome, intrabar=True)
        else:
            import time as _time
            extra = {
                "exit": float(exit_px),
                "outcome": outcome,
                "half_closed": self.state.position.half_closed,
                "intrabar": True,
                "settled_at": int(_time.time()),
                "market_switch": True,
                "exchange_sync": True,
            }
            self.ep.steps.append(_snap(
                int(j), bar, self.state, BarDecision("auto_exit"), extra=extra,
            ))
            self.ep.outcome = outcome
            self.done = True
        return True

    def finish_live_entry_closed(self, j: int, bar, exit_px: float,
                                 outcome: str = "成交后交易所平仓") -> bool:
        """本地仍记为挂单，但币安已成交并紧急平仓时，直接结束本局。"""
        if self.ep is None or self.done:
            return False
        self.state.pending = None
        import time as _time
        extra = {
            "exit": float(exit_px),
            "outcome": outcome,
            "half_closed": False,
            "intrabar": True,
            "settled_at": int(_time.time()),
            "exchange_sync": True,
            "filled_canceled": True,
        }
        self.ep.steps.append(_snap(
            int(j), bar, self.state, BarDecision("auto_exit"), extra=extra,
        ))
        self.ep.outcome = outcome
        self.done = True
        return True

    def abort_live_phantom(self, j: int | None = None, bar=None, *,
                           reason: str = "币安无持仓，已回滚未确认成交的本地持仓") -> bool:
        """交易所从未持有该仓位时，丢弃本地幽灵持仓且不生成经验卡。"""
        if self.ep is None or self.done:
            return False
        if self.state.position is None and self.state.pending is None:
            return False
        t = int(self._bars[-1]["time"]) if self._bars else int(self.ep.real_time_start or 0)
        if bar is not None and "time" in bar:
            t = int(bar["time"])
        self.ep.steps.append({
            "bar_index": int(j if j is not None else (self.ep.start_index or 0)),
            "t": t,
            "bar": [float(bar["open"]), float(bar["high"]),
                    float(bar["low"]), float(bar["close"])] if bar is not None else [0.0, 0.0, 0.0, 0.0],
            "pending": None,
            "position": None,
            "decision": asdict(BarDecision("cancel", reason=reason)),
            "extra": {"applied": True, "exchange_sync": True,
                      "phantom_rollback": True},
        })
        self.state.pending = None
        self.state.position = None
        self.state.risk = 0.0
        self.ep.outcome = reason
        self.ep.result_R = None
        self.ep.gross_R = None
        self.ep.cost_R = None
        self.ep.net_R = None
        self.done = True
        self._reviews.clear()
        return True

    def check_live_exit(self, j: int, bar: dict, *, allow_exit_order: bool = True) -> bool:
        """实盘盘中检测止盈/止损/反向平仓触发，不等当前 K 线收盘。返回是否有状态变化。"""
        st = self.state
        if not self.active or self.done or self.skip_left or self.ep is None or st.position is None:
            return False
        prev_half = st.position.half_closed
        exit_order = (st.pending if (allow_exit_order and st.pending is not None
                                     and st.pending.side != st.position.side) else None)
        import time as _time
        bar_time = int(bar["time"])
        done, exit_px, outcome = _exit_hit(
            st.position, bar, bar_time, use_ticks=False,
            exit_order=exit_order, settled_at=int(_time.time()),
            ai_managed_exit=self.ai_managed_exit,
        )
        if done:
            st.pending = None
            self._bars.append({k: float(bar[k]) if k != "time" else int(bar[k])
                               for k in ("time", "open", "high", "low", "close")})
            self._finish_auto_exit(j, bar, exit_px, outcome, intrabar=True)
            return True
        if st.position.half_closed and not prev_half:
            if st.pending is not None and st.pending.side == st.position.side:
                st.pending = None
            for step in reversed(self.ep.steps):
                dec = step.get("decision") or {}
                ex = step.get("extra") or {}
                if dec.get("action") == "filled" and ex.get("intrabar") and step.get("t") == bar_time:
                    step["position"] = asdict(st.position)
                    break
            return True
        return False

    def _do_rezone(self, df, j, bar_time):
        self.plan, self.upper_band, self.lower_band, self.atr = _rezone(df, self.decider, j, self.atr)
        self.rezone_count += 1
        self.ep.steps.append({"event": "rezone", "bar_index": int(j),
                              "upper": self.plan.upper, "lower": self.plan.lower,
                              "cycle": self.plan.cycle, "reason": self.plan.reason,
                              "count": self.rezone_count, "t": bar_time})

    # ---------- 喂一根已收盘 K 线 ----------
    def _replan_after_skip(self, df: pd.DataFrame, j: int):
        warmup = df.iloc[j + 1 - C.WARMUP_BARS:j + 1].reset_index(drop=True)
        self.plan = self.decider.plan(warmup)
        self._after_plan(df, j)

    def _skip_shock_reason(self, bar, atr: float) -> str:
        """跳过期间检测剧烈波动；返回非空字符串表示应提前重判。"""
        if not self.plan or not math.isfinite(atr) or atr <= 0:
            return ""
        try:
            high = float(bar["high"])
            low = float(bar["low"])
            close = float(bar["close"])
        except (KeyError, TypeError, ValueError):
            return ""
        if not all(math.isfinite(v) for v in (high, low, close)):
            return ""
        limit = C.SKIP_SHOCK_ATR * atr
        bar_range = high - low
        if bar_range > limit:
            return (
                f"跳过期间单根振幅 {bar_range:.4g} 超过 {C.SKIP_SHOCK_ATR:g}×ATR"
                f"（{limit:.4g}），提前结束跳过并重新判断。"
            )
        try:
            upper = float(self.plan.upper)
            lower = float(self.plan.lower)
        except (TypeError, ValueError):
            return ""
        if math.isfinite(upper) and close > upper + limit:
            return (
                f"跳过期间收盘 {close:g} 上破原阻力 {upper:g} 超过 "
                f"{C.SKIP_SHOCK_ATR:g}×ATR（{limit:.4g}），提前结束跳过并重新判断。"
            )
        if math.isfinite(lower) and close < lower - limit:
            return (
                f"跳过期间收盘 {close:g} 下破原支撑 {lower:g} 超过 "
                f"{C.SKIP_SHOCK_ATR:g}×ATR（{limit:.4g}），提前结束跳过并重新判断。"
            )
        return ""

    def feed(self, df: pd.DataFrame, j: int, *, execution_bar=None, passive=False,
             already_filled: bool = False) -> bool:
        if self.done:
            return True
        # 跳过中：正常只数根数；遇到剧烈波动则提前结束跳过并重新判断。
        if self.skip_left > 0:
            row = df.iloc[j]
            try:
                atr = float(row["atr"])
            except (KeyError, TypeError, ValueError):
                atr = float("nan")
            shock_reason = self._skip_shock_reason(row, atr)
            self.skip_left -= 1
            if shock_reason:
                self.skip_events.append({
                    "event": "skip_interrupt", "n": 0, "t": int(row["time"]),
                    "reason": shock_reason,
                })
                if passive:
                    self.skip_left = 1  # 恢复在线后再重新规划
                else:
                    self.skip_left = 0
                    self._replan_after_skip(df, j)
                return self.done
            if self.skip_left == 0:
                if passive:
                    self.skip_left = 1  # 恢复在线后再重新规划
                else:
                    self._replan_after_skip(df, j)
            return self.done
        if not self.active:
            return self.done
        # 盘中手动挂单的首根仅用挂单后观测到的行情撮合，AI 仍看完整收盘线。
        closed_bar = df.iloc[j]
        bar = closed_bar if execution_bar is None else execution_bar
        rec_bar = closed_bar if already_filled else bar
        self._bars.append({k: rec_bar[k] for k in ('time', 'open', 'high', 'low', 'close')})
        bar_time = int(bar["time"])
        if self.ep is None:         # 激活后的第一根：建局，画区间
            self._make_ep(j, bar_time, float(closed_bar["atr"]))
            self.ep.steps.append(self._zone_event(bar_time))
        if not passive or self.state.position or self.state.pending:
            self._process(df, j, bar, bar_time, passive=passive, already_filled=already_filled)
        if not self.done:
            self.step += 1
            if self.step >= C.MAX_BARS:
                if self.state.position is not None:
                    exit_px = float(closed_bar["close"])
                    self._finish("超时平仓", exit_px=exit_px)
                else:
                    self._finish("未成交超时")
        return self.done

    def _process(self, df, j, bar, bar_time, *, passive=False, already_filled: bool = False):
        st = self.state
        plan = self.plan
        if not self.engaged:
            if _touches_zone(bar, self.upper_band, self.lower_band):
                self.engaged = True
            else:
                # 还没碰到区间、价格已走远且无单无仓 -> 换区间
                mid = (plan.upper + plan.lower) / 2
                half_span = abs(plan.upper - plan.lower) / 2
                if abs(bar["close"] - mid) > (half_span + C.REZONE_LEAVE_ATR * self.atr) \
                        and st.pending is None and st.position is None:
                    if self.rezone_count >= C.MAX_REZONE:
                        self._finish("多次换区间未触发")
                        return
                    self._do_rezone(df, j, bar_time)
                return

        # 已碰过区间：若无单无仓且价格又走远，也让 AI 换区间
        if self.engaged and st.pending is None and st.position is None:
            mid = (plan.upper + plan.lower) / 2
            half_span = abs(plan.upper - plan.lower) / 2
            if abs(bar["close"] - mid) > (half_span + C.REZONE_LEAVE_ATR * self.atr):
                if self.rezone_count >= C.MAX_REZONE:
                    self._finish("多次换区间未成交")
                    return
                self._do_rezone(df, j, bar_time)
                self.engaged = False  # 换了新区间，重新等它被碰到
                return

        fill_step = None
        if already_filled and self.ep is not None:
            closed_bar = df.iloc[j]
            for step in reversed(self.ep.steps):
                dec = step.get("decision") or {}
                ex = step.get("extra") or {}
                if dec.get("action") == "filled" and ex.get("intrabar") and step.get("t") == bar_time:
                    step["bar_index"] = int(j)
                    step["bar"] = [float(closed_bar["open"]), float(closed_bar["high"]),
                                   float(closed_bar["low"]), float(closed_bar["close"])]
                    fill_step = step
                    break

        # 先判已有持仓是否出场（持仓本根之前已存在，本根极值可判；含反向平仓挂单）
        if st.position is not None:
            exit_order = st.pending if (st.pending is not None and st.pending.side != st.position.side) else None
            done, exit_px, outcome = _exit_hit(
                st.position, bar, bar_time, use_ticks=self.use_ticks, exit_order=exit_order,
                ai_managed_exit=self.ai_managed_exit,
            )
            if done:
                st.pending = None
                self._finish_auto_exit(j, df.iloc[j] if already_filled else bar, exit_px, outcome)
                return
            if (st.position.half_closed and st.pending is not None
                    and st.pending.side == st.position.side):
                st.pending = None
            if already_filled:
                if fill_step is not None and st.position.half_closed:
                    fill_step["position"] = asdict(st.position)
                return

        # 再判挂单是否成交：空仓开新仓，持仓同向单按等额批次合并加仓。
        can_fill_entry = (
            st.pending is not None
            and (
                st.position is None
                or (not st.position.half_closed
                    and st.pending.side == st.position.side)
            )
        )
        if (can_fill_entry and _fill_pending(st.pending, bar)
                and self._allow_entry_fill(st.pending, is_add=st.position is not None)):
            o = st.pending
            if st.position is not None:
                st.pending = None
                st.risk = _merge_add_position(st.position, o)
                fill = _snap(
                    j, bar, st, BarDecision("filled"),
                    extra={"filled_at": o.entry, "add": True},
                )
                self.ep.steps.append(fill)
                done, exit_px, outcome = _entry_bar_exit(
                    st.position, o, bar, bar_time, use_ticks=self.use_ticks,
                    ai_managed_exit=self.ai_managed_exit
                )
                if done:
                    self._finish_auto_exit(j, bar, exit_px, outcome)
                elif st.position.half_closed:
                    fill["position"] = asdict(st.position)
                return
            st.risk = abs(o.entry - o.sl)
            st.position = Position(o.side, o.entry, o.sl, o.tp1, o.tp2, initial_risk=st.risk)
            st.pending = None
            fill = _snap(j, bar, st, BarDecision("filled"), extra={"filled_at": o.entry})
            self.ep.steps.append(fill)
            done, exit_px, outcome = _entry_bar_exit(st.position, o, bar, bar_time,
                                                     use_ticks=self.use_ticks,
                                                     ai_managed_exit=self.ai_managed_exit)
            if done:
                self._finish_auto_exit(j, bar, exit_px, outcome)
            elif st.position.half_closed:
                # 本根没有单独的出场步，成交步保留收盘时剩半仓的状态。
                fill["position"] = asdict(st.position)
            return

        if passive:
            # 停机时只执行已有指令，不用事后行情伪造当时的 AI 决策。
            self.ep.steps.append(_snap(j, bar, st, BarDecision('hold', reason='离线补算，仅执行原订单'),
                                       extra={'offline': True}))
            return
        # 逐根决策（基于到当前根为止的上下文）
        ctx = df.iloc[max(0, j - C.CONTEXT_BARS + 1):j + 1].reset_index(drop=True)
        self.prepare_decision(float(df.iloc[j]["close"]))
        dec = self.decider.decide(ctx, st)
        self.commit_decision(df, j, dec)

    def decision_context(self, price: float) -> dict:
        """给 AI 的轮次和持仓盈亏上下文；不改变交易状态。"""
        round_no = self.step + 1
        ctx = {
            "round_no": round_no,
            "max_bars": C.MAX_BARS,
            "close_from_bar": C.TIMEOUT_CLOSE_FROM_BAR,
            "ai_managed_exit": bool(self.ai_managed_exit),
            "mark_price": float(price),
            "has_position": self.state.position is not None,
        }
        pos = self.state.position
        if pos is not None:
            risk = self.state.risk or pos.initial_risk or abs(pos.entry - pos.sl)
            leg_r, gross_r, net_r = _position_pnl(
                pos, risk, float(price), self.costs
            )
            ctx.update(
                side=pos.side,
                entry=float(pos.entry),
                half_closed=bool(pos.half_closed),
                unrealized_R=leg_r,
                realized_R=float(pos.realized_R),
                gross_R=gross_r,
                net_R=net_r,
                close_allowed=(
                    (not self.ai_managed_exit
                     and round_no >= C.TIMEOUT_CLOSE_FROM_BAR)
                    and net_r > 0
                ),
            )
        return ctx

    def prepare_decision(self, price: float):
        """把当前轮次和浮盈信息交给支持该上下文的 decider。"""
        setter = getattr(self.decider, "set_timeout_context", None)
        if callable(setter):
            setter(self.decision_context(price))

    def _validate_close(self, round_no: int, price: float,
                        *, manual: bool = False) -> tuple[bool, str]:
        pos = self.state.position
        if pos is None:
            return False, "未持仓，不能主动平仓。"
        if self.ai_managed_exit and not manual:
            return False, (
                "当前由越保本线后生成的 AI 动态止盈线管理仓位，"
                "不能按每根收盘 K 线主动 close；只能等待价格触及动态止盈线、"
                "止损、反向平仓触发单或最终超时保护。"
            )
        if not self.ai_managed_exit and round_no < C.TIMEOUT_CLOSE_FROM_BAR:
            return False, (
                f"当前第 {round_no} 轮，尚未到第 {C.TIMEOUT_CLOSE_FROM_BAR} 轮尾段锁盈窗口，"
                "不能主动平仓。"
            )
        risk = self.state.risk or pos.initial_risk or abs(pos.entry - pos.sl)
        leg_r, gross_r, net_r = _position_pnl(pos, risk, price, self.costs)
        if not math.isfinite(net_r) or net_r <= 0:
            side_txt = "多" if pos.side == "buy" else "空"
            return False, (
                f"第 {round_no} 轮按收盘价 {price:g} 平仓，当前{side_txt}单浮动 "
                f"{leg_r:+.3f}R，预计本局净收益 {net_r:+.3f}R（已扣估算成本），"
                "不满足浮盈锁利条件，不能主动平仓。"
            )
        side_txt = "多" if pos.side == "buy" else "空"
        if self.ai_managed_exit:
            return True, (
                f"含费保本线上方 AI 动态止盈：{side_txt}单按当前收盘价 {price:g} 平仓，"
                f"当前浮动 {leg_r:+.3f}R，预计本局净收益 {net_r:+.3f}R（已扣手续费）。"
            )
        return True, (
            f"第 {round_no} 轮尾段浮盈锁利：{side_txt}单按当前收盘价 {price:g} 平仓，"
            f"当前浮动 {leg_r:+.3f}R，预计本局净收益 {net_r:+.3f}R（已扣估算成本）。"
        )

    def commit_decision(self, df, j, dec, *, manual=False):
        """手动和自动共用同一个动作入口。手动决策不重复撮合、计时或推进跳过期。"""
        if not self.active or self.done or self.skip_left:
            return False
        bar = df.iloc[j]
        if self.ep is None:
            self._make_ep(j, int(bar['time']), float(bar['atr']))
            self.ep.steps.append(self._zone_event(int(bar['time'])))
        if any(s.get('bar_index') == j and 'decision' in s for s in reversed(self.ep.steps)):
            return False
        st = self.state
        before = deepcopy(st)
        round_no = self.step + 1
        close_px = None
        close_outcome = ""
        if dec.action == "close":
            price = float(bar["close"])
            close_ok, close_note = self._validate_close(
                round_no, price, manual=manual
            )
            dec.side = st.position.side if st.position is not None else ""
            dec.entry = dec.sl = dec.tp1 = dec.tp2 = 0.0
            dec.reason = close_note + (
                ("；" + dec.reason) if dec.reason else ""
            )
            if close_ok:
                st.pending = None
                close_px = price
                close_outcome = "AI浮盈平仓" if self.ai_managed_exit else "尾段浮盈平仓"
        else:
            atr_value = float(bar["atr"]) if "atr" in bar else None
            if atr_value is not None and not math.isfinite(atr_value):
                atr_value = None
            _apply_decision(
                dec, st, allow_same_side_add=self.allow_same_side_add,
                atr=atr_value, ai_managed_exit=self.ai_managed_exit,
            )
        # 每根用 AI 重判的支撑/阻力更新区间带（只更新显示参考，不动已有挂单/持仓）。
        self._update_zone(dec, bar)
        trace = getattr(self.decider, "last_trace", None)
        reverse_exit = (
            before.position is not None
            and dec.action in ("place_stop", "place_limit")
            and st.pending is not None
            and st.pending.side != before.position.side
            and before != st
        )
        applied = before != st or close_px is not None
        extra = {
            "zone": {"upper": self.plan.upper, "lower": self.plan.lower,
                     "upper_band": list(self.upper_band),
                     "lower_band": list(self.lower_band)},
            "trace": trace, "manual": manual, "applied": applied,
            "reverse_exit": reverse_exit,
        }
        if dec.action == "close":
            extra["round_no"] = round_no
            if close_px is not None:
                extra.update(exit=close_px, outcome=close_outcome)
        self.ep.steps.append(_snap(j, bar, st, dec, extra=extra))
        if applied:
            self.engaged = True
            self._reviews.append((len(self._bars), self.ep.steps[-1], before, deepcopy(st)))
        if close_px is not None:
            self._finish(close_outcome, exit_px=close_px)
        return True

    def _update_zone(self, dec: "BarDecision", bar):
        """AI 每根给的 upper/lower 重判支撑阻力：更新 plan 和区间带（显示用）。
        两个价都要有效(>0)、上>下、且宽度 >= MIN_TP1_ATR*ATR 才更新；
        否则保持上一根（和开局 plan 的区间宽度下限一致，避免突然变得太窄）。
        不碰 st.pending/st.position。"""
        up, lo = dec.upper, dec.lower
        if up and lo:
            if up < lo:
                up, lo = lo, up
            if up == lo:
                return
            atr = self.atr or float(bar["atr"])
            min_width = C.MIN_TP1_ATR * atr
            if atr > 0 and (up - lo) < min_width:
                return                      # 太窄，不足 2 个 ATR -> 保持上一根
            half = C.ATR_MULT * atr
            self.plan.upper, self.plan.lower = up, lo
            self.upper_band = (up - half, up + half)
            self.lower_band = (lo - half, lo + half)

    def finish_data_end(self):
        """数据用完还没结束（回测尾部边界）。"""
        if self.done:
            return
        if self.ep is None:
            return
        if self.state.position is not None and self._bars:
            self._finish("数据结束平仓", exit_px=float(self._bars[-1]['close']))
        else:
            self._finish("未成交超时")


def run_episode(df: pd.DataFrame, decider: Decider, episode_id: str,
                rng: random.Random, train_only=True, start_index: int | None = None,
                *, costs: ExecutionCosts | None = None) -> Episode:
    """回测一局：用 EpisodeRunner 逐根喂历史 K 线（与实盘同一套逻辑）。"""
    i0 = start_index if start_index is not None else pick_start(df, rng, train_only)
    r = EpisodeRunner(decider, episode_id, costs=costs)
    r.begin(df, i0 - 1)
    j = i0
    while not r.done and j < len(df):
        r.feed(df, j)
        j += 1
    r.finish_data_end()
    if r.ep is None:                 # 极端边界：一直在跳过直到数据尽头
        row = df.iloc[min(i0, len(df) - 1)]
        r._make_ep(i0, int(row["time"]), float(row["atr"]))
        r._finish("多次跳过无机会")
    return r.ep


def _rezone(df, decider, j, prev_atr):
    """价格走远时让 AI 重新给上下价。用到当前根为止的最近 K 线当 warmup。"""
    recent = df.iloc[max(0, j - C.WARMUP_BARS):j].reset_index(drop=True)
    new_plan = decider.plan(recent)
    new_atr = float(df["atr"].iloc[j]) if not np.isnan(df["atr"].iloc[j]) else prev_atr
    half = C.ATR_MULT * new_atr
    upper_band = (new_plan.upper - half, new_plan.upper + half)
    lower_band = (new_plan.lower - half, new_plan.lower + half)
    return new_plan, upper_band, lower_band, new_atr


def _apply_decision(dec: BarDecision, state: EpisodeState, *,
                    allow_same_side_add: bool = True, atr: float | None = None,
                    ai_managed_exit: bool = False):
    from . import rules
    a = dec.action
    if a in ("place_stop", "place_limit") and state.position is None:
        try:
            sl, tp1, tp2 = rules.enforce(
                dec.side, dec.entry, dec.sl, dec.tp1, dec.tp2,
                atr=atr, ai_managed_exit=ai_managed_exit,
            )
        except rules.RuleError:
            return  # 非法下单 -> 当作不动
        dec.sl, dec.tp1, dec.tp2 = sl, tp1, tp2  # 回写，便于落盘记录修正后的值
        kind = "stop" if a == "place_stop" else "limit"
        state.pending = Order(kind, dec.side, dec.entry, sl, tp1, tp2)
    elif a in ("place_stop", "place_limit") and state.position is not None:
        p = state.position
        if dec.side not in ("buy", "sell"):
            return
        if dec.side == p.side:
            if not allow_same_side_add:
                dec.reason = "持仓期间同向加仓功能已关闭，忽略本次同向加仓信号。" + dec.reason
                return
            if p.half_closed:
                dec.reason = "TP1 已平半仓，当前不再同向加仓。" + dec.reason
                return
            try:
                sl, tp1, tp2 = rules.enforce(
                    dec.side, dec.entry, dec.sl, dec.tp1, dec.tp2,
                    atr=atr, ai_managed_exit=ai_managed_exit,
                )
            except rules.RuleError:
                return
            kind = "stop" if a == "place_stop" else "limit"
            # 加仓沿用原仓位的共享止损止盈，避免合并后出现两套冲突保护单。
            state.pending = Order(kind, dec.side, dec.entry, p.sl, p.tp1, p.tp2)
            dec.sl, dec.tp1, dec.tp2 = p.sl, p.tp1, p.tp2
            dec.reason = (
                f"同向加仓{'突破' if kind == 'stop' else '限价'}单 @ {dec.entry:g}；"
                f"成交后按等额批次合并，共享原止损 {p.sl:g} 与止盈目标。"
                + dec.reason
            )
            return
        if not math.isfinite(dec.entry) or dec.entry <= 0:
            return
        kind = "stop" if a == "place_stop" else "limit"
        # 持仓期间收到反向单：转为平仓触发单，触发后直接平仓结束本局，不反手开新仓。
        state.pending = Order(kind, dec.side, dec.entry, 0.0, 0.0, 0.0)
        dec.sl = dec.tp1 = dec.tp2 = 0.0
        tag = f"反向{'突破' if kind == 'stop' else '限价'}单转为平仓触发 @ {dec.entry:g}（仅平仓，不反手开仓）。"
        dec.reason = tag + dec.reason
    elif a == "cancel":
        state.pending = None
    elif a == "modify":
        # 不再调用开仓的盈亏比修正，否则延伸 TP1 会连带移动止损。
        p = state.position
        requested_tp = dec.tp1 or dec.tp2
        notes = []
        if p and dec.sl and dec.sl != p.sl:
            notes.append('止损已锁定')
        # 快照和经验卡只记录实际变更；模型原始请求另存在 trace 中。
        dec.entry = dec.sl = dec.tp1 = dec.tp2 = 0.0
        if p is None:
            dec.reason = '未持仓，不能延伸止盈。' + dec.reason
            return
        dec.side = p.side
        direction = 1 if p.side == 'buy' else -1
        price = requested_tp
        old = p.tp1
        if price and price != old:
            if p.half_closed:
                notes.append('TP1 已触发')
            elif not math.isfinite(price) or price <= 0 or direction * (price - old) <= 0:
                notes.append('TP1 只能向盈利方向延伸')
            else:
                p.tp1 = price
                p.tp2 = price
                dec.tp1 = price
                dec.tp2 = price
                notes.append(f'TP1 {old} → {price}')
        dec.reason = ('；'.join(notes) or '未提供更远的止盈目标') + '。' + dec.reason
    # close 由 EpisodeRunner 在尾段校验并结算；hold 不动


def _final_R(pos: Position, exit_px: float, risk: float, outcome: str) -> float:
    """总 R。半仓口径：
    - 未平半仓就止损/保本出场：全仓按 exit_px 算。
    - 已平半仓（tp1 命中）：realized_R(0.5*rr1) + 剩半仓 0.5 * 剩仓 R。
    """
    if risk <= 0:
        return 0.0

    def leg_R(px):
        if pos.side == "buy":
            return (px - pos.entry) / risk
        return (pos.entry - px) / risk

    if not pos.half_closed:
        return leg_R(exit_px)
    # 已平半仓：前半仓已记 realized_R；剩半仓按 exit_px
    return pos.realized_R + 0.5 * leg_R(exit_px)


def _position_pnl(pos: Position, risk: float, price: float,
                  costs: ExecutionCosts) -> tuple[float, float, float]:
    """按当前价估算持仓：返回 (剩余仓浮动R, 本局总毛R, 平仓后总净R)。"""
    if risk <= 0:
        return 0.0, float(pos.realized_R), float(pos.realized_R)
    direction = 1 if pos.side == "buy" else -1
    leg_r = direction * (float(price) - pos.entry) / risk
    if pos.half_closed:
        gross_r = pos.realized_R + 0.5 * leg_r
    else:
        gross_r = leg_r
    net_r = gross_r - costs.cost_R(pos, float(price), risk)
    return leg_r, gross_r, net_r


def _snap(j, bar, state, dec: BarDecision, extra=None):
    e = extra or {}
    e.setdefault("cards_used", [])
    return {
        "bar_index": int(j),
        "t": int(bar["time"]),
        "bar": [float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])],
        "pending": asdict(state.pending) if state.pending else None,
        "position": asdict(state.position) if state.position else None,
        "decision": asdict(dec),
        "extra": e,
    }
