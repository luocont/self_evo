"""提示词组装：K 线紧凑文本、seed 加载、plan/decide 两阶段提示。

时间一律隐藏：K 线只给相对序号和 OHLC，不给日期。
"""
from __future__ import annotations
import functools
import json
import math
import pandas as pd
from . import config as C
from . import data as D


def fmt_vol(v) -> str:
    """自适应格式化成交量：大数取整省 token，小数保留有效位，避免高单价品种小周期被取整成 0。"""
    if pd.isna(v):
        return "-"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(x):
        return "-"
    ax = abs(x)
    if ax == 0:
        return "0"
    if ax >= 10:
        return f"{x:.0f}"
    if ax >= 0.01:
        return f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{x:.2g}"


def fmt_signed_vol(v) -> str:
    """带正负号的紧凑主动成交净量/CVD 格式化。"""
    if pd.isna(v):
        return "-"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(x):
        return "-"
    s = fmt_vol(abs(x))
    if s in ("-", "0"):
        return s
    return f"+{s}" if x > 0 else f"-{s}"


def delta_cvd_series(df: pd.DataFrame) -> tuple[list[float], list[float]] | tuple[None, None]:
    """基于窗口内已有 taker_buy_volume / tick_volume 算逐根主动净量 Δ 与窗口归零累计 CVD。
    无主动买量列或全部无效时返回 (None, None)。"""
    if df is None or len(df) == 0:
        return None, None
    if "tick_volume" not in df.columns or "taker_buy_volume" not in df.columns:
        return None, None
    vols = pd.to_numeric(df["tick_volume"], errors="coerce").tolist()
    buys = pd.to_numeric(df["taker_buy_volume"], errors="coerce").tolist()
    deltas: list[float] = []
    cvds: list[float] = []
    acc = 0.0
    any_valid = False
    for v, b in zip(vols, buys):
        if (math.isfinite(v) and math.isfinite(b) and v >= 0 and b >= 0 and b <= v):
            d = 2.0 * b - v
            acc += d
            deltas.append(d)
            cvds.append(acc)
            any_valid = True
        else:
            deltas.append(math.nan)
            cvds.append(math.nan)
    if not any_valid:
        return None, None
    return deltas, cvds


def cvd_pivots_text(df: pd.DataFrame, last_n: int | None = None) -> str:
    """提取当前窗口内近期摆动高低点及其对应 CVD（纯客观数据，不下交易结论），
    帮助模型在读长表时快速核对价格与 CVD 是否背离。"""
    if df is None or len(df) < 10:
        return ""
    seg = df.tail(last_n) if last_n else df
    n = len(seg)
    if n < 10:
        return ""
    deltas, cvds = delta_cvd_series(seg)
    if cvds is None:
        return ""
    h = pd.to_numeric(seg["high"], errors="coerce").astype(float).tolist()
    l = pd.to_numeric(seg["low"], errors="coerce").astype(float).tolist()
    atr = 0.0
    if "atr" in seg.columns and seg["atr"].notna().any():
        atr = float(seg["atr"].dropna().iloc[-1])
    if not (math.isfinite(atr) and atr > 0):
        ranges = [hh - ll for hh, ll in zip(h, l) if math.isfinite(hh) and math.isfinite(ll)]
        atr = (sum(ranges) / len(ranges)) if ranges else 0.0
    if not (math.isfinite(atr) and atr > 0):
        return ""

    thr = 1.0 * atr
    k = 2
    cand = []
    for i in range(k, n - k):
        if h[i] >= max(h[i - k:i + k + 1]):
            cand.append((i, "H", h[i]))
        if l[i] <= min(l[i - k:i + k + 1]):
            cand.append((i, "L", l[i]))
    kept: list[tuple[int, str, float]] = []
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

    # 尾部最近 k 根尚无右侧确认，若创出更低低点或更高高点也纳入锚点，避免刚出背离时漏掉最新极值。
    lows = [(i, p) for i, t, p in kept if t == "L"]
    highs = [(i, p) for i, t, p in kept if t == "H"]
    tail_start = max(0, n - k - 1)
    tail_lo_i = min(range(tail_start, n), key=lambda i: l[i])
    tail_hi_i = max(range(tail_start, n), key=lambda i: h[i])
    if lows:
        last_li, last_lp = lows[-1]
        if tail_lo_i > last_li and (l[tail_lo_i] < last_lp or (tail_lo_i - last_li >= 4 and max(h[last_li:tail_lo_i + 1]) - l[tail_lo_i] >= thr)):
            lows.append((tail_lo_i, l[tail_lo_i]))
    elif n >= 10:
        prev_lo_i = min(range(0, tail_start), key=lambda i: l[i])
        lows = [(prev_lo_i, l[prev_lo_i]), (tail_lo_i, l[tail_lo_i])]
    if highs:
        last_hi, last_hp = highs[-1]
        if tail_hi_i > last_hi and (h[tail_hi_i] > last_hp or (tail_hi_i - last_hi >= 4 and h[tail_hi_i] - min(l[last_hi:tail_hi_i + 1]) >= thr)):
            highs.append((tail_hi_i, h[tail_hi_i]))
    elif n >= 10:
        prev_hi_i = max(range(0, tail_start), key=lambda i: h[i])
        highs = [(prev_hi_i, h[prev_hi_i]), (tail_hi_i, h[tail_hi_i])]

    lows = [(i, p) for i, p in lows if math.isfinite(cvds[i])][-4:]
    highs = [(i, p) for i, p in highs if math.isfinite(cvds[i])][-4:]
    if len(lows) < 2 and len(highs) < 2:
        return ""

    lab = lambda idx: idx - (n - 1)
    lines = []
    if len(lows) >= 2:
        row = " → ".join(f"{lab(i)}低{p:.2f}(cvd {fmt_signed_vol(cvds[i])})" for i, p in lows)
        (i1, p1), (i2, p2) = lows[-2], lows[-1]
        if p2 < p1 and cvds[i2] > cvds[i1]:
            row += "（最近两低：价更低而CVD更高）"
        lines.append("近期波段低点：" + row)
    if len(highs) >= 2:
        row = " → ".join(f"{lab(i)}高{p:.2f}(cvd {fmt_signed_vol(cvds[i])})" for i, p in highs)
        (i1, p1), (i2, p2) = highs[-2], highs[-1]
        if p2 > p1 and cvds[i2] < cvds[i1]:
            row += "（最近两高：价更高而CVD更低）"
        lines.append("近期波段高点：" + row)
    return "\n".join(lines)


@functools.lru_cache(maxsize=16)
def _read_seed(name: str) -> str:
    p = C.SEED_DIR / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


@functools.lru_cache(maxsize=1)
def all_seed() -> str:
    """把 seed 目录下所有资料拼成一段，每次决策都整体给模型。
    顺序：人设 -> 逐棒检查单 -> 五个周期文件。"""
    order = ["00_人设与思维.txt", "01_逐棒检查单.txt", "02_EMA20用法.txt",
             "cycle_极速上涨.txt", "cycle_极速下跌.txt",
             "cycle_上涨通道.txt", "cycle_下跌通道.txt", "cycle_震荡区间.txt"]
    parts = []
    for name in order:
        txt = _read_seed(name)
        if txt:
            parts.append(f"===== {name} =====\n{txt}")
    return "\n\n".join(parts)


def persona_and_checklist() -> str:
    return _read_seed("00_人设与思维.txt") + "\n\n" + _read_seed("01_逐棒检查单.txt")


def cycle_seed(cycle: str) -> str:
    return _read_seed(f"cycle_{cycle}.txt")


def bars_to_text(df: pd.DataFrame, last_n: int | None = None, *, include_flow: bool = True) -> str:
    """M15 K 线转紧凑文本。隐藏时间，只给序号与 OHLC + EMA20 + 量（有主动买量时附净量与窗口 CVD）。"""
    return _bars_core(df, last_n, include_flow=include_flow)


def _bars_core(df: pd.DataFrame, last_n: int | None = None, *, include_flow: bool = True) -> str:
    if last_n:
        df = df.tail(last_n)
    has_ema = "ema20" in df.columns
    has_vol = "tick_volume" in df.columns
    deltas, cvds = delta_cvd_series(df) if include_flow else (None, None)
    has_flow = deltas is not None and cvds is not None
    head = ("序号 开 高 低 收"
            + (" ema20" if has_ema else "")
            + (" 量" if has_vol else "")
            + (" 净量 cvd" if has_flow else ""))
    lines = [head]
    base = len(df)
    for k, (_, r) in enumerate(df.iterrows()):
        idx = k - base + 1  # ...-2,-1,0（0=最新一根）
        row = f"{idx} {r['open']:.2f} {r['high']:.2f} {r['low']:.2f} {r['close']:.2f}"
        if has_ema and pd.notna(r["ema20"]):
            row += f" {r['ema20']:.2f}"
        elif has_ema:
            row += " -"                      # 前面 K 线不够算 ema20，占位，保证列对齐
        if has_vol:
            row += f" {fmt_vol(r['tick_volume'])}"
        if has_flow:
            row += f" {fmt_signed_vol(deltas[k])} {fmt_signed_vol(cvds[k])}"
        lines.append(row)
    return "\n".join(lines)


def h1_text(m15_close_time: int, *, include_flow: bool = True) -> str:
    """给 AI 看的 H1 大周期文本：只含已收盘的 H1（无未来函数），最近 N 根。"""
    h1 = D.h1_closed_before(m15_close_time, C.H1_CONTEXT_BARS)
    if len(h1) == 0:
        return ""
    return _bars_core(h1, include_flow=include_flow)


# ---------- 阶段一：开局 plan ----------

PLAN_SYSTEM = """你是价格行为交易分析师。下面给你两个周期的 K 线（已隐藏日期和品种）：
大周期 H1（已收盘，定大方向）和当前周期 M15（找入场）。每根给了：序号 开 高 低 收 ema20 量（若开启订单流且数据源提供，末尾会附 净量 cvd）。
ema20 是20根指数均线（只用该根及之前的收盘价算，无未来信息）。
量 是这根 K 线的成交量，只用来和前后几根比大小（放量/缩量），不同品种单位不同，不要看绝对数。
净量 是主动买量减主动卖量（Δ），cvd 是当前窗口内净量的累计曲线，用于辅助观察主动买卖动能及价量背离。
先看 H1 定大方向（多头/空头/震荡），再看 M15 的具体结构。
价格行为里 20EMA 很重要：强趋势里价格常沿 20EMA 走、回调到 20EMA 附近；震荡里价格在 20EMA 两侧反复穿越、均线走平。
你的任务：判断当前 M15 的市场周期，并给出上下两个关键价格（上方阻力、下方支撑）。
市场周期只能是这五个之一：极速上涨、极速下跌、上涨通道、下跌通道、震荡区间。

重要：上方阻力和下方支撑之间的距离，至少要有 {MIN_TP1_ATR} 个 ATR 宽。
区间太窄说明结构空间不足、交易难以覆盖成本并取得正期望。
如果这段行情找不出这么宽的清晰结构，就不要硬画一个窄区间，直接判铁丝网、给 skip 跳过。

如果这段行情没有清晰结构、不值得做（例如铁丝网 barbwire：价格贴着 20EMA 来回缠、全是小实体和十字星、上下边界几乎重叠），
就不要硬给交易区间。此时把 skip 设为你想跳过的 K 线根数（5 到 50 之间），程序会快进这么多根，再让你重新判断。
有清晰的支撑阻力、值得等机会时，skip 填 0。

下面的资料和例子都只是参考，不是规则。你可以不照做。
如果你看到的行情和资料不一样，按你自己的判断来。

只输出一个 JSON，不要任何别的文字：
{"cycle":"五选一","upper":上方价(数字),"lower":下方价(数字),"skip":0或要跳过的根数,"reason":"为什么，一两句，说清大周期H1方向、是否跳过及原因"}
"""


def build_plan_prompt(warmup: pd.DataFrame, min_gap: float = 0.0,
                      atr: float = 0.0, extra: str = "", *, include_flow: bool = True) -> tuple[str, str]:
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    system = (PLAN_SYSTEM.replace("H1", high).replace("M15", base)
              .replace("{MIN_TP1_ATR}", f"{C.MIN_TP1_ATR:g}")
              + "\n\n【全部参考资料（五个周期都在里面，自己判断是哪个）】\n" + all_seed())
    m15_close = int(warmup["time"].iloc[-1]) + C.BASE_TF_SEC
    h1 = h1_text(m15_close, include_flow=include_flow)
    parts = []
    if min_gap > 0:
        # 程序已算好最小点距，直接告诉 AI，省得它自己估 ATR。
        parts.append(f"【硬性要求】阻力和支撑的距离（阻力 − 支撑）至少 {min_gap:.2f} 点"
                     f"（当前 ATR≈{atr:.2f}，={C.MIN_TP1_ATR:g} 个 ATR）。"
                     f"达不到就别画区间，判铁丝网给 skip 跳过。")
    if h1:
        parts.append(f"【大周期 {high}（已收盘，定大方向；0=最新已收盘的K线）】\n" + h1)
    if extra:      # 辅助数据放在最新 K 线之前
        parts.append("【辅助数据（订单流/期权/挂单墙/成交量分布，参考，不是规则）】\n" + extra)
    if include_flow:
        pv_txt = cvd_pivots_text(warmup, C.CONTEXT_BARS)
        if pv_txt:
            parts.append(f"【当前周期 {base} 近期波段与 CVD 对照（序号与下方 K 线一致，参考，不是规则）】\n" + pv_txt)
    parts.append(f"【当前周期 {base}（0=最新）】\n" + bars_to_text(warmup, C.CONTEXT_BARS, include_flow=include_flow))
    return system, "\n\n".join(parts)


# ---------- 阶段二：逐根 decide ----------

DECIDE_SYSTEM = """你是价格行为交易分析师，正在逐根 K 线做决策。日期和品种已隐藏。
给你两个周期：大周期 H1（已收盘，定大方向）和当前周期 M15（逐根决策）。每根给了：序号 开 高 低 收 ema20 量（若开启订单流且数据源提供，末尾会附 净量 cvd）。
ema20 是20根指数均线（只用该根及之前的收盘价算，无未来信息）。
量 是这根 K 线的成交量，只用来和前后几根比大小（放量/缩量），不同品种单位不同，不要看绝对数。
净量（Δ=主动买量−主动卖量）和 cvd（当前窗口内净量累计值）用于辅助观察主动买卖动能与 CVD 背离，不同品种绝对单位不同，只看同窗口内高低点相对变化和斜率。
先用 H1 看大方向，再在 M15 上顺大方向找入场；结合 20EMA 看（收盘在均线哪一侧、是否回踩均线、均线斜率）。
价格已经碰到你标的支撑或阻力区，现在每根新 K 线你都要做一个决策。

你能选的动作（action）只有这些：
- hold：这一根不动。
- place_stop：空仓时挂突破开仓单{STOP_ADD_HINT}。
- place_limit：空仓时挂限价开仓单{LIMIT_ADD_HINT}。
- cancel：撤掉当前挂单。
{MANAGE_ACTIONS}

开仓/加仓订单类型偏好（反向平仓触发单不受此限）：
- 趋势周期（极速上涨、极速下跌、上涨通道、下跌通道）：尽量多用突破单（place_stop），等价格顺势突破信号棒高/低点或关键结构确认再成交；尽量少用限价单（place_limit），不要为了拿更好价格或照搬参考资料里的“回调/均线挂限价”而逆势接单，没有清晰突破信号宁可 hold。
- 震荡区间：区间内部尽量别追突破单；只有当边界清晰、阻力/支撑防守有效且不易被突破时，才在区间下沿用限价单接多、上沿接空。如果你判断当前震荡区间容易被突破（容易打止损）——例如边界已被反复测试、价格贴边蓄力不回落、高低点单边挤压逼近边界、强趋势棒饱满收在边界缺少长影线拒绝、或大周期 H1 强单边顺推该边界——就不要挂限价单，改为 hold 观望，或等真突破确认/回踩后再用突破单（place_stop）顺势做。
- 若下方参考资料里的挂单习惯与以上开仓偏好冲突，以以上偏好为准；如果你破例在趋势里用限价单，或在震荡里挂限价单，必须在 reason 里说明原因（为何不用突破单 / 为何判断边界不易被突破）。

CVD 背离自主判断参考（仅当下方 K 线提供 净量/cvd 时结合价格行为自主判断，不是死规则）：
- 看涨底背离：价格创阶段新低（含下影线）但对应 cvd 未同步创新低、反而抬高或净量明显转正，往往说明下方卖压衰竭、存在被动买盘承接。此环境下慎继续顺旧跌势挂空或追空；若当前已有未成交空单且出现止跌或反抽迹象，应优先评估 cancel 撤掉空单。
- 看跌顶背离：价格创阶段新高（含上影线）但对应 cvd 未同步创新高、反而回落或净量明显转负，往往说明上方买盘乏力、存在被动抛压吸收。此环境下慎追多或挂多；若当前已有未成交多单且动能转弱，应优先评估 cancel 撤单。
- 极速单边强趋势中的短暂背离也可能继续被趋势碾压，请结合 20EMA、大周期方向与信号棒形态综合判断，并在 reason 里写清 CVD 是否有背离以及是否影响你的决策。

{EXIT_RULES}

{MANAGEMENT_DISCIPLINE}

{ENTRY_EXIT_RULES}

每个决策都要写 reason（理由），说清你把止损止盈放在哪个结构位、为什么；
也要说一下你为什么把支撑阻力(upper/lower)放在现在这两个价位。

每一根都要重新给出当前你看到的上方阻力(upper)和下方支撑(lower)两个价位：
按最新这根 K 线重新判断，不要照搬开局或上一根的值。价格跌破原支撑就把 lower 下移到新的结构位，
突破原阻力就把 upper 上移。这两个价位只用来更新页面上的参考区间，不会动你已有的挂单或持仓。
upper 与 lower 的距离至少要 {MIN_TP1_ATR} 个 ATR（太窄的区间不会被采用，会保持上一根）。

下面的资料和过去的例子都只是参考，不是规则。你可以不照做，按你自己对这段行情的判断来。
在 reason 里写清楚：你参考了什么，或者为什么没参考。

{OUTPUT_RULES}
"""


def timeout_context_text(timeout_context: dict | None,
                         ai_managed_exit: bool = False) -> str:
    if not timeout_context:
        return ""
    round_no = int(timeout_context.get("round_no") or 0)
    if round_no <= 0:
        return ""
    max_bars = int(timeout_context.get("max_bars") or C.MAX_BARS)
    close_from = int(timeout_context.get("close_from_bar") or C.TIMEOUT_CLOSE_FROM_BAR)
    ai_exit = bool(ai_managed_exit or timeout_context.get("ai_managed_exit"))
    if ai_exit:
        lines = [
            f"【轮次与AI动态止盈】当前第 {round_no}/{max_bars} 轮；"
            "本策略没有 TP1 硬止盈：价格越过含费保本线时会另行生成动态止盈线，"
            "触及该线才平仓；回落后撤线，再次越线重画；"
            f"第 {max_bars} 轮仍未平仓将强制超时平仓。"
        ]
    else:
        lines = [
            f"【轮次与尾段锁盈】当前第 {round_no}/{max_bars} 轮；"
            f"第 {close_from} 轮起进入尾段锁盈窗口，第 {max_bars} 轮仍未平仓将强制超时平仓。"
        ]
    if not timeout_context.get("has_position"):
        lines.append("当前无持仓，close 不可用。")
        return "\n".join(lines)
    side = "多" if timeout_context.get("side") == "buy" else "空"
    entry = float(timeout_context.get("entry") or 0.0)
    mark = float(timeout_context.get("mark_price") or 0.0)
    unrealized = float(timeout_context.get("unrealized_R") or 0.0)
    realized = float(timeout_context.get("realized_R") or 0.0)
    net_r = float(timeout_context.get("net_R") or 0.0)
    lines.append(
        f"当前持仓：{side}单，入场 {entry:g}，当前收盘 {mark:g}。"
        f"当前持仓浮动 {unrealized:+.3f}R，已落袋 {realized:+.3f}R；"
        f"若现在按收盘价平仓，预计本局净收益 {net_r:+.3f}R（已扣估算成本）。"
    )
    if ai_exit:
        if net_r > 0:
            lines.append(
                "当前已越过含费保本线：动态止盈线由独立管理器负责生成和重画。"
                "自动决策不能输出 close；继续按原规则管理挂单，或等待触线、止损、"
                "反向平仓触发单和最终超时保护。"
            )
        else:
            lines.append(
                "当前还没过含费保本线，不会生成动态止盈线；"
                "继续持有，或由原止损、反向平仓触发单、超时保护出场。"
            )
    elif timeout_context.get("close_allowed"):
        lines.append(
            "当前满足浮盈锁利条件：优先输出 {\"action\":\"close\"} 立即按当前收盘价"
            "平仓锁定利润，不要等到最终强制超时。"
        )
    elif round_no < close_from:
        lines.append(f"尚未到第 {close_from} 轮，close 不可用；继续按原规则决策。")
    else:
        lines.append(
            "当前预计平仓净收益不为正（仍浮亏或不够覆盖成本），不能 close；"
            "继续持有等待价格恢复，或在保护价触发时出场。"
        )
    return "\n".join(lines)


def build_decide_prompt(ctx: pd.DataFrame, state_text: str, cycle: str,
                        cards_text: str, min_tp1_pts: float = 0.0,
                        atr: float = 0.0, extra: str = "", *, include_flow: bool = True,
                        allow_add: bool = True,
                        timeout_context: dict | None = None,
                        ai_managed_exit: bool = False) -> tuple[str, str]:
    """每次把全部 seed 资料放进 system，让模型自己判周期。
    cycle 只用于选经验卡（卡仍按模型上一根报告的周期发）。"""
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    ai_exit = bool(ai_managed_exit or (timeout_context or {}).get("ai_managed_exit"))
    if ai_exit:
        manage_actions = (
            "- modify：兼容保留，可忽略（TP1 已不再是自动止盈目标）。\n"
            "- close：自动决策中不可用。越过含费保本线后由独立止盈线管理器画线，"
            "价格触线才自动平仓。"
        )
        exit_rules = (
            "注意：本策略不设置 TP1 硬止盈，也不通过每根收盘 K 线的 close 指令平仓。\n"
            "价格越过含费保本线时，独立管理器会立即调用你画一条动态止盈线；触及该线全平。\n"
            "若价格回落到含费保本线下方，旧线会撤销；再次越线时结合上次越线行情重画。\n"
            "你仍可按原规则输出反向挂单、同向加仓或 cancel；原止损、反向平仓触发单和最终超时保护继续有效。\n"
            "持仓期间若给出反向挂单（如持多单时下空单 place_stop/place_limit，或持空单时下多单），"
            "系统会自动将其转为当前持仓的反向平仓触发单：价格触及该挂单价即直接平仓结束本局，不会反手开新仓；"
            "也可以 cancel 撤掉该平仓挂单。\n"
            "成交后原止损永久锁定，不得通过 modify 移动、保本或追踪。即使历史案例做过，也不能照做。\n"
            "tp1 / tp2 字段不再作为自动止盈目标；下单时可填 0，程序只保留为兼容参考，不会据此自动平仓。\n"
            "{ADD_RULE_TEXT}"
        )
        management_discipline = (
            "持仓管理纪律（AI 动态止盈线）：\n"
            "- 自动决策禁止输出 close，不会按每根收盘 K 线主动平仓。\n"
            "- 价格越过含费保本线后，独立管理器通过 AI 画线；触及该线、原止损、"
            "反向平仓触发单或最终超时保护才会离场。\n"
            "- 价格回落保本线下方时旧止盈线会自动撤销；再次越线会参考上一轮越线行情重画。\n"
            "- 你仍可用反向挂单设置条件离场触发线，但不要频繁挂撤或试图用 close 代替止盈线。"
        )
        entry_exit_rules = (
            "开仓/加仓规则（仅 place_stop / place_limit）：\n"
            "1. 必须给 entry、sl；tp1 / tp2 填 0 即可（不再有硬 TP1，程序不需要止盈目标价）。\n"
            "2. 买单：sl<entry；卖单：sl>entry。\n"
            "3. 止损必须按 K 线结构放：信号棒另一侧、最近摆动高/低点之外、或关键支撑阻力之外，"
            "给正常波动留出空间；不要贴着入场价做剥头皮。\n"
            "{STOP_CAP_RULE}\n"
            "4. 程序会把过近/过远的止损钳制到允许区间，但不会再用止盈目标价和盈亏比去反推你的止损。"
        )
        output_rules = (
            "只输出一个 JSON，不要任何别的文字：\n"
            "{\"action\":\"上面动作名之一\",\"side\":\"buy或sell(下单才填)\",\"entry\":数字,\"sl\":数字,"
            "\"upper\":当前阻力价,\"lower\":当前支撑价,\"cycle\":\"当前你判断的周期\",\"reason\":\"理由\"}\n"
            "（tp1 / tp2 字段可以不填或填 0；如果填了只作参考，不会自动平仓。）\n"
            "不下单的动作(hold/cancel)把 entry/sl 填 0，但 upper/lower 每根都要给真实价位。"
            "自动决策不要输出 close。"
        )
    else:
        manage_actions = (
            "- modify：仅持仓时可用，只能将尚未触发的止盈目标向盈利方向延伸。\n"
            f"- close：仅持仓且进入尾段（第 {C.TIMEOUT_CLOSE_FROM_BAR:g} 轮起）时可用；"
            "当前 K 线按收盘价平仓、扣除估算成本后的预计净收益为正时，可立即平仓锁盈；其他时候不可用。"
        )
        exit_rules = (
            f"注意：默认不能主动市价平仓。只有在第 {C.TIMEOUT_CLOSE_FROM_BAR:g} 轮起且持仓浮盈"
            f"（按当前收盘价平仓、扣除估算成本后的预计净收益为正）时，才允许用 close 按当前收盘价立即平仓锁盈；"
            f"若仍浮亏则不可 close，继续持有等价格恢复或到第 {C.MAX_BARS:g} 轮最终强制超时平仓。"
            "其他时候出场靠止盈 TP1（一次全平）、止损、反向平仓触发单或超时。\n"
            "{ADD_RULE_TEXT}\n"
            "持仓期间若给出反向挂单（如持多单时下空单 place_stop/place_limit，或持空单时下多单），"
            "系统会自动将其转为当前持仓的反向平仓触发单：价格触及该挂单价即直接平仓结束本局，不会反手开新仓；"
            "也可以 cancel 撤掉该平仓挂单。\n"
            "成交后原止损永久锁定，不得通过 modify 移动、保本或追踪。即使历史案例做过，也不能照做。\n"
            "多单新目标必须高于原 TP1，空单必须低于原 TP1；TP1 命中后整笔全平，本局结束。\n"
            "TP2 字段仅为兼容保留，程序会强制令 TP2 = TP1；不要再设计“TP1 平半仓、剩余仓位等 TP2”的计划。"
        )
        management_discipline = (
            f"持仓管理纪律（严控反向平仓、延伸止盈与反复挂撤）：\n"
            f"- 严控持仓反向平仓单（特别是反向限价单）：\n"
            f"  1. 明确禁止用反向平仓单变相“拉近止盈”或“微利保本”。\n"
            f"  2. TP1 尚未触发时，若大周期 {high} 趋势结构未反转，默认 hold 扛原止损等待 TP1，"
            f"容忍当前周期 {base} 的正常两腿回调以及短时跌破/站上 {base} EMA20。\n"
            f"  3. 禁止在反弹/回踩的第一道均线或小阻力/小支撑位（如 {base} EMA20）挂微利反向限价平仓单；"
            f"真需要防守离场，必须等大周期 {high} 结构真正破坏或关键波段高低点失守，"
            f"并优先使用跌破/突破关键结构的反向突破单（place_stop），而非贴着现价的限价单。\n"
            f"- 收紧 modify 延伸 TP1 的时机：只有在价格顺势推进、接近原 TP1 且动能强劲时，"
            f"才允许向下一个真实可达的结构位延伸 TP1。\n"
            f"- 减少反复挂撤：没有明确的趋势结构破坏信号时优先 hold。"
        )
        entry_exit_rules = (
            "开仓/加仓规则（仅 place_stop / place_limit，持仓后延伸止盈不重新调整盈亏比）：\n"
            "1. 必须给 entry、sl、tp1；tp2 可以填 0 或与 tp1 相同，程序会强制 TP2 = TP1。\n"
            "2. 买单：tp1>entry 且 sl<entry；卖单：tp1<entry 且 sl>entry。\n"
            "3. tp1 的盈亏比会被程序锁在 1.0 到 1.5 之间，你不用自己卡。\n"
            "{STOP_CAP_RULE}\n"
            "4. TP1 距入场至少要 {MIN_TP1_ATR} 个 ATR（别太近）；不够程序会打回让你重挑更远的 TP1。\n\n"
            "止损止盈怎么放（按 K 线结构，不要剥头皮）：\n"
            "- 止损放在结构位：信号棒另一侧、最近摆动高/低点之外、或关键支撑阻力之外，让价格有正常波动空间。\n"
            "- 不要把止损贴着入场价放很小的止损（那是剥头皮）。\n"
            "- tp1 放在下一个结构目标：前一个摆动高/低点、测量移动目标、或区间对侧，"
            "尽量往远挑；TP1 是唯一止盈目标，命中后整笔全平。"
        )
        output_rules = (
            "只输出一个 JSON，不要任何别的文字：\n"
            "{\"action\":\"上面动作名之一\",\"side\":\"buy或sell(下单才填)\",\"entry\":数字,\"sl\":数字,"
            "\"tp1\":数字,\"tp2\":数字,\"upper\":当前阻力价,\"lower\":当前支撑价,"
            "\"cycle\":\"当前你判断的周期\",\"reason\":\"理由\"}\n"
            "不下单的动作(hold/cancel/close)把 entry/sl/tp1/tp2 填 0，但 upper/lower 每根都要给真实价位。\n"
            "modify 时 entry 和 sl 必须填 0，只填要延伸的 tp1 新价格；tp2 填 0 即可，程序会自动同步为 tp1。"
        )
    stop_add_hint = "；持仓且方向相同时挂同向突破加仓单" if allow_add else ""
    limit_add_hint = "；持仓且方向相同时挂同向限价加仓单" if allow_add else ""
    if allow_add:
        add_rule_text = (
            "持仓期间若给出同方向 place_stop/place_limit，系统会在该入场价再挂一笔 10 USDT 保证金挂单；"
            "成交后按等额批次合并到原仓位，并继续共享原仓位的止损"
            + ("；止盈由越过含费保本线后另行生成的 AI 动态止盈线管理，没有 TP1 自动平仓。" if ai_exit
               else "与止盈目标。TP1 命中会整笔全平并结束本局，不会留下半仓继续加仓。")
            + "只有你判断趋势延续结构明确、值得追加风险时才发同向加仓信号，不要每根无意义重复挂单。"
        )
    else:
        add_rule_text = (
            "当前“持仓期间同向加仓”已关闭：持仓期间不要发出同方向 place_stop/place_limit，"
            "程序会直接忽略；需要离场防守时可发反向平仓触发单，或继续 hold/cancel。"
        )
    stop_cap = C.MAX_STOP_PCT
    stop_floor_pts = (
        f"{C.MIN_STOP_ATR * atr:.2f} 点（{C.MIN_STOP_ATR:g} 个 ATR）"
        if atr and atr > 0 else f"{C.MIN_STOP_ATR:g} 个 ATR"
    )
    stop_floor_rule = (
        f"   止损硬下限：止损距入场不得小于 max({stop_floor_pts}，"
        f"入场价的 {C.MIN_STOP_PCT * 100:.2f}%)。程序会把过近的止损自动拓宽，"
        f"不要按剥头皮方式贴着入场价设置。"
    )
    if stop_cap and stop_cap > 0:
        cap_txt = f"{stop_cap * 100:.2f}%"
        rr_note = (
            "   止损被钳制在硬区间后，不会再按止盈目标价反推止损。"
            if ai_exit else
            "   止损被钳制在硬区间后，若盈亏比因此高于 1.5，程序会保留更高盈亏比，"
            "不会突破止损上限。"
        )
        stop_cap_rule = (
            f"   止损硬上限：止损距入场价绝对不得超过 {cap_txt}。"
            f"如果结构止损需要超过 {cap_txt}，宁可 hold 不下单；"
            f"程序会把超过 {cap_txt} 的止损直接收紧到上限。\n"
            f"{stop_floor_rule}\n"
            + rr_note
        )
    else:
        stop_cap_rule = (
            "   止损距离没有统一硬上限；但仍应按结构位和波动设置，不要剥头皮。\n"
            + stop_floor_rule
        )
    system = (DECIDE_SYSTEM
              .replace("{MANAGE_ACTIONS}", manage_actions)
              .replace("{EXIT_RULES}", exit_rules)
              .replace("{MANAGEMENT_DISCIPLINE}", management_discipline)
              .replace("{ENTRY_EXIT_RULES}", entry_exit_rules)
              .replace("{OUTPUT_RULES}", output_rules)
              .replace("H1", high).replace("M15", base)
              .replace("{MIN_TP1_ATR}", f"{C.MIN_TP1_ATR:g}")
              .replace("{CLOSE_FROM}", f"{C.TIMEOUT_CLOSE_FROM_BAR:g}")
              .replace("{MAX_BARS}", f"{C.MAX_BARS:g}")
              .replace("{STOP_ADD_HINT}", stop_add_hint)
              .replace("{LIMIT_ADD_HINT}", limit_add_hint)
              .replace("{ADD_RULE_TEXT}", add_rule_text)
              .replace("{STOP_CAP_RULE}", stop_cap_rule)
              + "\n\n【全部参考资料（五个周期都在，自己判断当前是哪个）】\n" + all_seed())
    parts = []
    if min_tp1_pts > 0:
        # 程序已算好 TP1 最小点距，直接告诉 AI。
        parts.append(f"【硬性要求】若下单，TP1 距入场至少 {min_tp1_pts:.2f} 点"
                     f"（当前 ATR≈{atr:.2f}，={C.MIN_TP1_ATR:g} 个 ATR）。不够会被打回重挑。")
    if cards_text:
        parts.append("【历史案例：按动作相对不动的模拟净差评估，不把整局盈亏归给单步。旧例贡献未知；各步净差不可相加，也不保证重现。】\n" + cards_text)
    m15_close = int(ctx["time"].iloc[-1]) + C.BASE_TF_SEC
    h1 = h1_text(m15_close, include_flow=include_flow)
    if h1:
        parts.append(f"【大周期 {high}（已收盘，定大方向；0=最新已收盘的K线）】\n" + h1)
    parts.append("【当前持仓/挂单状态】\n" + state_text)
    timeout_text = timeout_context_text(timeout_context, ai_managed_exit=ai_exit)
    if timeout_text:
        parts.append(timeout_text)
    if extra:      # 辅助数据放在最新 K 线之前，最新行情仍然在最底部（注意力最高的位置）
        parts.append("【辅助数据（订单流/期权/挂单墙/成交量分布，参考，不是规则）】\n" + extra)
    if include_flow:
        pv_txt = cvd_pivots_text(ctx, C.CONTEXT_BARS)
        if pv_txt:
            parts.append(f"【当前周期 {base} 近期波段与 CVD 对照（序号与下方 K 线一致，参考，不是规则）】\n" + pv_txt)
    parts.append(f"【当前周期 {base}（0=最新）】\n" + bars_to_text(ctx, C.CONTEXT_BARS, include_flow=include_flow))
    user = "\n\n".join(parts)
    return system, user


def state_to_text(state, ai_managed_exit: bool = False) -> str:
    if state.position is not None:
        p = state.position
        units = float(getattr(p, "units", 1.0) or 1.0)
        if ai_managed_exit:
            dynamic = (
                f"当前 AI 止盈线={p.ai_tp:.2f}"
                if float(getattr(p, "ai_tp", 0.0) or 0.0) > 0
                else "当前未画 AI 止盈线"
            )
            text = (f"持仓: {p.side} 入场{p.entry:.2f} 止损{p.sl:.2f} "
                    f"合并批次={units:g} "
                    f"（止损锁定；无硬 TP1；{dynamic}；自动决策禁止 close）")
        else:
            text = (f"持仓: {p.side} 入场{p.entry:.2f} 止损{p.sl:.2f} "
                    f"tp1={p.tp1:.2f} tp2={p.tp2:.2f} "
                    f"合并批次={units:g} "
                    "（止损锁定，只能向盈利方向延伸 TP1；TP1 命中即全平）")
        if state.pending is not None and state.pending.side == p.side:
            o = state.pending
            text += (f"\n已挂同向加仓单: {o.kind} {o.side} 入场{o.entry:.2f}"
                     + ("（成交后合并进原仓位并共享原止损；可 cancel 撤销）" if ai_managed_exit
                        else "（成交后合并进原仓位并共享原止损止盈；可 cancel 撤销）"))
        elif state.pending is not None and state.pending.side != p.side:
            o = state.pending
            text += (f"\n已挂反向平仓单: {o.kind} {o.side} 触发价{o.entry:.2f}"
                     "（触及即平仓结束本局，不开新仓；可 cancel 撤销或重下反向单改价）")
        return text
    if state.pending is not None:
        o = state.pending
        if ai_managed_exit:
            return (f"挂单: {o.kind} {o.side} 入场{o.entry:.2f} 止损{o.sl:.2f} "
                    "（无硬 TP1，成交后过含费保本线由 AI 决定何时平仓）")
        return (f"挂单: {o.kind} {o.side} 入场{o.entry:.2f} 止损{o.sl:.2f} "
                f"tp1={o.tp1:.2f} tp2={o.tp2:.2f}")
    return "空仓，无挂单。"


TAKE_PROFIT_SYSTEM = """你是持仓风险管理员。现在只做一件事：为同一笔已有持仓画一条动态止盈线。
不要改变开仓方向、入场价或止损，也不要输出平仓指令。

规则：
1. 多单的 tp_line 必须同时高于当前价和含费保本线；空单的 tp_line 必须同时低于当前价和含费保本线。
2. 止盈线是交易所条件单价格，价格触及就会全仓平仓，因此必须参考真实结构位、ATR、近期高低点、EMA、成交量和动能，不能为了“多赚一点”画在明显无法到达的位置。
3. 如果给出了“同一仓位上一次越线时的快照”，必须把上次和本次行情做比较：上次是否很快跌回成本、阻力/支撑是否移动、ATR和动能是否扩大。若上次刚越线就被打回，本次应更重视压力/支撑和回撤风险；只有结构延续且动能增强时才把线放得更远。
4. 每次重新越过含费保本线都是独立画线机会。不要因上次目标价而机械照抄。
5. 止盈线必须避开费用区，并给交易所价格舍入留出至少一个最小价位。

只输出一个 JSON，不要其他文字：
{"tp_line": 数字, "reason": "一两句，说明结构位、与上次越线相比的变化以及为何选这个价格"}
"""


def build_take_profit_prompt(ctx: pd.DataFrame, state, current_price: float,
                             breakeven_price: float, current_snapshot: dict,
                             previous_snapshot: dict | None = None, *,
                             include_flow: bool = True, extra: str = "") -> tuple[str, str]:
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    pos = state.position
    side = "多单" if pos.side == "buy" else "空单"
    system = TAKE_PROFIT_SYSTEM
    parts = [
        f"【当前持仓】{side}，入场 {pos.entry:.10g}，止损 {pos.sl:.10g}，"
        f"当前价 {current_price:.10g}，含费保本线 {breakeven_price:.10g}。"
    ]
    if previous_snapshot:
        previous = json.dumps(
            previous_snapshot, ensure_ascii=False, separators=(",", ":"),
            default=str,
        )
        parts.append(
            "【同一仓位上一次越过含费保本线时的行情快照】\n" + previous +
            "\n请明确比较它与本次快照：价格结构、ATR/EMA、成交量/动能及上次越线后的表现。"
        )
    else:
        parts.append(
            "【上次越线快照】这是本仓位第一次越过含费保本线，没有旧快照可比较；"
            "请按本次行情独立画线。"
        )
    current = json.dumps(
        current_snapshot, ensure_ascii=False, separators=(",", ":"),
        default=str,
    )
    parts.append("【本次越线时的行情快照】\n" + current)
    m15_close = int(ctx["time"].iloc[-1]) + C.BASE_TF_SEC
    h1 = h1_text(m15_close, include_flow=include_flow)
    if h1:
        parts.append(
            f"【大周期 {high}（已收盘；0=最新）】\n" + h1
        )
    if extra:
        parts.append("【辅助数据（参考）】\n" + extra)
    if include_flow:
        pv_txt = cvd_pivots_text(ctx, C.CONTEXT_BARS)
        if pv_txt:
            parts.append(
                f"【当前周期 {base} 近期波段与 CVD 对照】\n" + pv_txt
            )
    parts.append(
        f"【当前周期 {base} 已收盘 K 线（0=最新）】\n" +
        bars_to_text(ctx, C.CONTEXT_BARS, include_flow=include_flow)
    )
    parts.append(
        f"硬性检查：{side}的 tp_line 必须在当前价 {current_price:.10g} 和"
        f"含费保本线 {breakeven_price:.10g} 的盈利一侧，否则会被程序打回。"
    )
    return system, "\n\n".join(parts)
