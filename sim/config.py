"""全局配置。改默认规则就改这里。"""
import datetime as _dt
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 同时监控多个市场：仅在这里改为 True 后重启服务。每路都可能产生模型费用。
MULTI_MARKET_ENABLED = True

# 数据路径
M15_PATH = Path(r"D:\MT5_K线数据\XAUUSD_M15.parquet")
H1_PATH = Path(r"D:\MT5_K线数据\XAUUSD_H1.parquet")
TICK_DIR = Path(r"D:\MT5_tick数据\tickmonths")
TICK_PRICE_SCALE = 100.0        # tick 里的 bid_p/ask_p 要除以这个数

# 产物路径
SEED_DIR = ROOT / "knowledge" / "seed"
CARDS_DIR = ROOT / "knowledge" / "cards"
EPISODES_DIR = ROOT / "episodes"
EPISODES_CSV = ROOT / "episodes.csv"

# 市场周期（五类）
CYCLES = ["极速上涨", "极速下跌", "上涨通道", "下跌通道", "震荡区间"]

# ---- 周期配置 ----
# 当前周期(主图,逐根决策) 与 大周期(定方向) 的秒数。
# 回测默认 M15 + H1，保持历史行为不变；实盘按所选周期覆盖。
BASE_TF_SEC = 900       # 当前周期每根秒数（M15=900）
HIGH_TF_SEC = 3600      # 大周期每根秒数（H1=3600）
BASE_TF_LABEL = "M15"   # 显示用；品种不告诉 AI，但周期可以
HIGH_TF_LABEL = "H1"

# 当前周期 -> 自动配的大周期（币安 interval 名）
TF_PAIR = {
    "1m": "30m", "5m": "30m", "15m": "1h", "30m": "2h", "1h": "4h", "4h": "1d",
}
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
              "2h": 7200, "4h": 14400, "1d": 86400}

def set_timeframe(base_interval: str):
    """实盘切周期时调用：设置 BASE/HIGH 的秒数与标签。"""
    global BASE_TF_SEC, HIGH_TF_SEC, BASE_TF_LABEL, HIGH_TF_LABEL
    high_interval = TF_PAIR.get(base_interval, "1h")
    BASE_TF_SEC = TF_SECONDS[base_interval]
    HIGH_TF_SEC = TF_SECONDS[high_interval]
    BASE_TF_LABEL = base_interval
    HIGH_TF_LABEL = high_interval
    return high_interval

# 预设品种（也可手动输入，程序会去币安核对）
PRESET_SYMBOLS = ["XAUUSDT", "XAGUSDT", "BTCUSDT", "ETHUSDT", "SOLUSDT", "ANTUSDT"]

def _load_dates(path):
    """本地 JSON：train_end、sample_start、sample_end，均为 YYYY-MM-DD（UTC）。
    未设置时使用全部历史数据，不划出独立测试期。
    """
    if not path.exists():
        return 2**63 - 1, -(2**63), 2**63 - 1
    dates = json.loads(path.read_text(encoding='utf-8-sig'))
    def timestamp(key):
        day = _dt.date.fromisoformat(dates[key])
        return int(_dt.datetime.combine(day, _dt.time(), _dt.timezone.utc).timestamp())
    start, end = timestamp('sample_start'), timestamp('sample_end')
    if start >= end:
        raise ValueError('sample_start 必须早于 sample_end')
    return timestamp('train_end'), start, end


TRAIN_END, SAMPLE_START, SAMPLE_END = _load_dates(Path(__file__).with_name('local_dates.json'))
TEST_START = TRAIN_END

# 一局参数
WARMUP_BARS = 200               # AI 开局先看多少根（给出上下价和周期）
MAX_BARS = 80                   # 碰到区间后，一局最多走多少根
TIMEOUT_CLOSE_FROM_BAR = 70     # 从第70轮起，AI 可在浮盈时主动平仓锁利；MAX_BARS 仍是最终上限
ATR_PERIOD = 14
ATR_MULT = 0.75                 # 区间宽度 = 上/下价 ± ATR_MULT * ATR（默认各 0.75 ATR，总带宽 1.5 ATR）
MIN_TP1_ATR = 3.0               # TP1 距入场至少这么多个 ATR；不够则打回让 AI 重选（用户定：3 个 ATR）
MAX_TP1_RETRY = 2               # TP1 不够时最多重试几次；仍不够则保持 AI 的决策
MIN_STOP_ATR = 2.0              # 止损至少离入场 2 个 ATR，避免被正常波动扫掉
MIN_STOP_PCT = 0.004            # 止损至少离入场 0.4% 的价格
# 实盘统一止损上限（相对入场价的比例）。回测默认不启用；币安实盘启动时
# 按执行配置设置，例如 20x 时单笔保证金最大亏损 10% => 最大价格止损 0.5%。
MAX_STOP_PCT = None
ZONE_LEAVE_ATR = 1.0            # 价格离区间超过这么多 ATR 且无单无仓 -> 结束
CONTEXT_BARS = 100              # 每次决策给 AI 看的 M15 K 线根数（也是经验卡里存的根数）
H1_CONTEXT_BARS = 80            # 每次决策给 AI 看多少根"已收盘"的 H1（大周期，防未来函数）

# 换区间：价格走远时让 AI 重新给上下价
REZONE_LEAVE_ATR = 2.0          # 收盘离开当前区间这么多 ATR（且无单无仓）-> 换区间
MAX_REZONE = 3                  # 一局最多换几次区间，超过则结束（未成交）

# 跳过（AI 判铁丝网/没机会，主动快进 N 根再重判）
SKIP_MIN = 5                    # AI 给的跳过根数下限（夹住）
SKIP_MAX = 50                   # 上限
MAX_SKIP = 5                    # 一局最多跳几次，超过则作废
SKIP_SHOCK_ATR = 2.0            # 跳过期间单根振幅或收盘突破原区间超过 N 个 ATR -> 提前重判

# 经验卡
CARDS_PER_SIDE = 30            # 发卡：盈利最多30 + 亏损最多30（不随机抽，发现有的）
CARD_WIN_R = 0.0                # R > 这个值 = 赢卡
CARD_LOSS_R = 0.0              # R < 这个值 = 亏卡（R==0 不发）
COMPRESS_TRIGGER = 45          # 某周期盈利卡或亏损卡攒到这个数 -> 压缩一次
COMPRESS_KEEP = 30            # 压缩后每侧留几张（让 AI 选）
OVERLAP_EXCLUDE_DAYS = 0        # 0 = 关闭时间窗口排除；>0 时排除与当前局前后各 N 天重叠的卡
COMPRESSED_OUT_DIR = CARDS_DIR / "compressed_out"   # 被压缩掉的卡归档到这里（不删）
COMPRESS_LOG = CARDS_DIR / "_compress_log.jsonl"     # 每次压缩记录：留谁删谁+AI理由
# 经验卡里的 K 线（大小周期都一样）：共看 CARD_HIST_BARS 根，
# 最近 CARD_RAW_BARS 根存原始数据(开高低收ema20量)，更早的那几十根只存程序算出的"关键结构"。
# 决策看的实时行情不受影响,仍是 CONTEXT_BARS/H1_CONTEXT_BARS。
CARD_HIST_BARS = 100
CARD_RAW_BARS = 20
CARD_PIVOT_ATR = 1.5            # 摆动高低点：和上一个摆动点至少差这么多个 ATR 才算
CARD_PIVOT_MAX = 6              # 最多列几个摆动点（取最近的）
CARD_VOL_SPIKE = 2.0            # 放量：成交量 >= 均量的这么多倍
CARD_VOL_MAX = 3                # 最多列几根放量的
CARD_AFTER_MAX = 10             # "之后发生了什么"最多列几步

# 参考价成交后的成本估算，单位 bp = 0.01%；默认零兼容旧记录，按交易品种校准。
SPREAD_BPS = 0.0       # 全点差，每边扣一半
SLIPPAGE_BPS = 0.0     # 每边平均执行损耗（所有成交统一估计）
COMMISSION_BPS = 0.0   # 单边成交额费率
# 同一根 K 线里同时碰到止损和止盈时，用 tick 判断谁先到
USE_TICK_FOR_SAME_BAR = True
