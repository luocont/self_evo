"""提示词组装：K 线紧凑文本、seed 加载、plan/decide 两阶段提示。

时间一律隐藏：K 线只给相对序号和 OHLC，不给日期。
"""
from __future__ import annotations
import functools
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
因为入场后 TP1 常放到区间对侧，区间太窄则 TP1 到不了最小盈利。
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
- modify：仅持仓时可用，只能将尚未触发的止盈目标向盈利方向延伸。
- close：仅持仓且进入尾段（第 {CLOSE_FROM} 轮起）时可用；当前 K 线按收盘价平仓、扣除估算成本后的预计净收益为正时，可立即平仓锁盈；其他时候不可用。

开仓/加仓订单类型偏好（反向平仓触发单不受此限）：
- 趋势周期（极速上涨、极速下跌、上涨通道、下跌通道）：尽量多用突破单（place_stop），等价格顺势突破信号棒高/低点或关键结构确认再成交；尽量少用限价单（place_limit），不要为了拿更好价格或照搬参考资料里的“回调/均线挂限价”而逆势接单，没有清晰突破信号宁可 hold。
- 震荡区间：区间内部尽量别追突破单；只有当边界清晰、阻力/支撑防守有效且不易被突破时，才在区间下沿用限价单接多、上沿接空。如果你判断当前震荡区间容易被突破（容易打止损）——例如边界已被反复测试、价格贴边蓄力不回落、高低点单边挤压逼近边界、强趋势棒饱满收在边界缺少长影线拒绝、或大周期 H1 强单边顺推该边界——就不要挂限价单，改为 hold 观望，或等真突破确认/回踩后再用突破单（place_stop）顺势做。
- 若下方参考资料里的挂单习惯与以上开仓偏好冲突，以以上偏好为准；如果你破例在趋势里用限价单，或在震荡里挂限价单，必须在 reason 里说明原因（为何不用突破单 / 为何判断边界不易被突破）。

CVD 背离自主判断参考（仅当下方 K 线提供 净量/cvd 时结合价格行为自主判断，不是死规则）：
- 看涨底背离：价格创阶段新低（含下影线）但对应 cvd 未同步创新低、反而抬高或净量明显转正，往往说明下方卖压衰竭、存在被动买盘承接。此环境下慎继续顺旧跌势挂空或追空；若当前已有未成交空单且出现止跌或反抽迹象，应优先评估 cancel 撤掉空单。
- 看跌顶背离：价格创阶段新高（含上影线）但对应 cvd 未同步创新高、反而回落或净量明显转负，往往说明上方买盘乏力、存在被动抛压吸收。此环境下慎追多或挂多；若当前已有未成交多单且动能转弱，应优先评估 cancel 撤单。
- 极速单边强趋势中的短暂背离也可能继续被趋势碾压，请结合 20EMA、大周期方向与信号棒形态综合判断，并在 reason 里写清 CVD 是否有背离以及是否影响你的决策。

注意：默认不能主动市价平仓。只有在第 {CLOSE_FROM} 轮起且持仓浮盈（按当前收盘价平仓、扣除估算成本后的预计净收益为正）时，才允许用 close 按当前收盘价立即平仓锁盈；若仍浮亏则不可 close，继续持有等价格恢复或到第 {MAX_BARS} 轮最终强制超时平仓。其他时候出场靠止盈(tp1/tp2)、止损、反向平仓触发单或超时。
{ADD_RULE_TEXT}
持仓期间若给出反向挂单（如持多单时下空单 place_stop/place_limit，或持空单时下多单），系统会自动将其转为当前持仓的反向平仓触发单：价格触及该挂单价即直接平仓结束本局，不会反手开新仓；也可以 cancel 撤掉该平仓挂单。
成交后原止损永久锁定，不得通过 modify 移动、保本或追踪。即使历史案例做过，也不能照做。
多单新目标必须高于该目标当前价，空单必须低于该目标当前价；TP1 不得比 TP2 更远。
TP1 平半仓后只能延伸 TP2。没有更远且合理的结构目标就 hold，禁止拉近止盈。

持仓管理纪律（严控反向平仓、延伸止盈与反复挂撤）：
- 严控持仓反向平仓单（特别是反向限价单）：
  1. 明确禁止用反向平仓单变相“拉近止盈”或“微利保本”。
  2. 已平半仓（TP1 已落袋）且大周期 H1 趋势结构未反转时，默认 hold 扛原止损去博 TP2，容忍当前周期 M15 的正常两腿回调以及短时跌破/站上 M15 EMA20。
  3. 禁止在反弹/回踩的第一道均线或小阻力/小支撑位（如 M15 EMA20）挂微利反向限价平仓单（价格重回均线顺势一侧往往是趋势恢复的起点，不是离场点）；真需要防守离场，必须等大周期 H1 结构真正破坏或关键波段高低点失守，并优先使用跌破/突破关键结构的反向突破单（place_stop），而非贴着现价的限价单。
- 收紧 modify 延伸 TP2 的时机：
  只有在价格顺势推进、接近原 TP2 且动能强劲时，才允许向下一个真实可达的结构位延伸 TP2；价格处于回调阶段或跌破/失守当前周期 M15 EMA20 期间，禁止盲目把 TP2 拉远（避免目标脱离结构而诱发后续恐慌提前平仓）。
- 减少反复挂撤：
  持仓时不要因为单根 K 线的小背离、小十字星或轻微停顿就匆忙挂平仓单，下一两根又推翻撤单；没有明确的趋势结构破坏信号时优先 hold。

开仓/加仓规则（仅 place_stop / place_limit，持仓后延伸止盈不重新调整盈亏比）：
1. 必须给 entry、sl、tp1、tp2 四个价。tp1 可以等于 tp2。
2. 买单：tp1>entry 且 sl<entry；卖单：tp1<entry 且 sl>entry。
3. tp1 的盈亏比会被程序锁在 1.0 到 1.5 之间，你不用自己卡。
{STOP_CAP_RULE}
4. TP1 距入场至少要 {MIN_TP1_ATR} 个 ATR（别太近）；不够程序会打回让你重挑更远的 TP1。

止损止盈怎么放（按 K 线结构，不要剥头皮）：
- 止损放在"结构位"：信号棒的另一侧、最近的摆动高/低点之外、或关键支撑阻力之外，让价格有正常波动的空间。
- 不要把止损贴着入场价放很小的止损（那是剥头皮）。止损离入场一般要有像样的空间，参考当前波动（ATR）：太小的止损很容易被正常波动扫掉。
- tp1 放在下一个结构目标：前一个摆动高/低点、测量移动(measured move)目标、或区间对侧。让这一单能吃到一段像样的行情，而不是赚几个点就跑。
  tp1 尽量往远挑，别贴着入场放近目标；在允许的盈亏比范围内优先选更远的结构位（盈亏比靠近上限而不是下限）。
  tp1 距入场至少 {MIN_TP1_ATR} 个 ATR 是硬底线，但能放更远就放更远，拿更多点数。
- tp2 放更远的结构目标，让趋势单能拿得更远。
  特别是明确的趋势周期（上涨通道/下跌通道/极速上涨/极速下跌）：tp2 不要卡在入场附近一两个结构，
  要放到趋势的下一个大目标（更远的摆动高低点、整数关口、通道对边、测量目标），让顺势单吃到一大段。
  tp1 平一半落袋后，剩半仓靠的就是 tp2——tp2 定太近，趋势走出去的利润就拿不到。
  只有震荡区间才把 tp2 收在区间对侧附近。
- 总之：止损和止盈都按你对 K 线结构的判断来定价位，追求吃到结构性的一段行情，不要做只赚几跳的剥头皮单。

每个决策都要写 reason（理由），说清你把止损止盈放在哪个结构位、为什么；
也要说一下你为什么把支撑阻力(upper/lower)放在现在这两个价位。

每一根都要重新给出当前你看到的上方阻力(upper)和下方支撑(lower)两个价位：
按最新这根 K 线重新判断，不要照搬开局或上一根的值。价格跌破原支撑就把 lower 下移到新的结构位，
突破原阻力就把 upper 上移。这两个价位只用来更新页面上的参考区间，不会动你已有的挂单或持仓。
upper 与 lower 的距离至少要 {MIN_TP1_ATR} 个 ATR（太窄的区间不会被采用，会保持上一根）。

下面的资料和过去的例子都只是参考，不是规则。你可以不照做，按你自己对这段行情的判断来。
在 reason 里写清楚：你参考了什么，或者为什么没参考。

只输出一个 JSON，不要任何别的文字：
{"action":"上面动作名之一","side":"buy或sell(下单才填)","entry":数字,"sl":数字,"tp1":数字,"tp2":数字,"upper":当前阻力价,"lower":当前支撑价,"cycle":"当前你判断的周期","reason":"理由"}
不下单的动作(hold/cancel/close)把 entry/sl/tp1/tp2 填 0，但 upper/lower 每根都要给真实价位。
modify 时 entry 和 sl 必须填 0，只填要延伸的 tp1 或 tp2 的新价格，未改动的目标填 0。
"""


def timeout_context_text(timeout_context: dict | None) -> str:
    if not timeout_context:
        return ""
    round_no = int(timeout_context.get("round_no") or 0)
    if round_no <= 0:
        return ""
    max_bars = int(timeout_context.get("max_bars") or C.MAX_BARS)
    close_from = int(timeout_context.get("close_from_bar") or C.TIMEOUT_CLOSE_FROM_BAR)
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
    if timeout_context.get("close_allowed"):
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
                        timeout_context: dict | None = None) -> tuple[str, str]:
    """每次把全部 seed 资料放进 system，让模型自己判周期。
    cycle 只用于选经验卡（卡仍按模型上一根报告的周期发）。"""
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    stop_add_hint = "；持仓且方向相同时挂同向突破加仓单" if allow_add else ""
    limit_add_hint = "；持仓且方向相同时挂同向限价加仓单" if allow_add else ""
    add_rule_text = (
        "持仓期间若给出同方向 place_stop/place_limit，系统会在该入场价再挂一笔 10 USDT 保证金挂单；"
        "成交后按等额批次合并到原仓位，并继续共享原仓位的止损与止盈目标。"
        "只有你判断趋势延续结构明确、值得追加风险时才发同向加仓信号，不要每根无意义重复挂单。"
        "TP1 已平半仓后不再接受同向加仓。"
        if allow_add else
        "当前“持仓期间同向加仓”已关闭：持仓期间不要发出同方向 place_stop/place_limit，"
        "程序会直接忽略；需要离场防守时可发反向平仓触发单，或在原止损止盈下继续 hold/cancel/modify。"
    )
    stop_cap = C.MAX_STOP_PCT
    if stop_cap and stop_cap > 0:
        cap_txt = f"{stop_cap * 100:.2f}%"
        stop_cap_rule = (
            f"   高杠杆硬上限：止损距入场价绝对不得超过 {cap_txt}（按当前实盘杠杆风控，"
            f"单笔保证金最大亏损约 10%）。如果结构止损需要超过 {cap_txt}，宁可 hold 不下单；"
            f"程序会把超过 {cap_txt} 的止损直接收紧到上限，不要依赖它替你放宽风险。\n"
            f"   若为满足 1.5 盈亏比需要把止损放宽到 {cap_txt} 之外，程序会保留更高盈亏比，"
            f"不会突破该止损上限。"
        )
    else:
        stop_cap_rule = "   止损距离没有统一硬上限；但仍应按结构位和波动设置，不要剥头皮。"
    system = (DECIDE_SYSTEM.replace("H1", high).replace("M15", base)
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
    timeout_text = timeout_context_text(timeout_context)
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


def state_to_text(state) -> str:
    if state.position is not None:
        p = state.position
        units = float(getattr(p, "units", 1.0) or 1.0)
        text = (f"持仓: {p.side} 入场{p.entry:.2f} 止损{p.sl:.2f} "
                f"tp1={p.tp1:.2f} tp2={p.tp2:.2f} "
                f"合并批次={units:g} "
                f"{'(TP1已平半仓，止损锁定，只能延伸TP2)' if p.half_closed else '(止损锁定，只能延伸TP1或TP2)'}")
        if state.pending is not None and state.pending.side == p.side:
            o = state.pending
            text += (f"\n已挂同向加仓单: {o.kind} {o.side} 入场{o.entry:.2f}"
                     "（成交后合并进原仓位并共享原止损止盈；可 cancel 撤销）")
        elif state.pending is not None and state.pending.side != p.side:
            o = state.pending
            text += (f"\n已挂反向平仓单: {o.kind} {o.side} 触发价{o.entry:.2f}"
                     "（触及即平仓结束本局，不开新仓；可 cancel 撤销或重下反向单改价）")
        return text
    if state.pending is not None:
        o = state.pending
        return (f"挂单: {o.kind} {o.side} 入场{o.entry:.2f} 止损{o.sl:.2f} "
                f"tp1={o.tp1:.2f} tp2={o.tp2:.2f}")
    return "空仓，无挂单。"
