"""国内期货实时行情（新浪财经公开接口）：实时报价 + 分钟/日 K 线。

时间统一为北京时间换算后的 Unix 秒；``time`` 为 K 线开盘时间，
收盘时间 = ``time + 周期秒数``。只把已收盘 K 线交给 AI，
正在走的那根单独作为 ``forming`` 返回给页面和盘中触价模拟。
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd

from sim import config as C

CN_TZ = timezone(timedelta(hours=8))

PRESETS = [
    "RB0", "AU0", "AG0", "CU0", "I0", "M0", "SR0", "CF0",
    "IF0", "IC0", "T0", "SC0", "SI0", "LC0",
]

QUOTE_URL = "https://hq.sinajs.cn/list=nf_{symbol}"
JSONP_BASE = (
    "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{symbol}=/"
    "InnerFuturesNewService"
)
FEW_MIN_URL = JSONP_BASE + ".getFewMinLine?symbol={symbol}&type={kind}"
DAILY_URL = JSONP_BASE + ".getDailyKLine?symbol={symbol}"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.sina.com.cn/",
}
_DIRECT_KINDS = {
    "1m": "1", "5m": "5", "15m": "15", "30m": "30",
    "1h": "60", "2h": "120", "4h": "240",
}
_COLUMNS = ["time", "open", "high", "low", "close", "tick_volume"]
_SYMBOL_RE = re.compile(r"[A-Z]{1,3}\d{1,4}")
_EXCHANGE_PREFIX_RE = re.compile(r"^(?:SHFE|DCE|CZCE|CFFEX|INE|GFEX)[:.]", re.I)
_QUOTE_TTL = 0.8
_KLINE_TTL = {
    "1m": 2.0, "5m": 3.0, "15m": 5.0, "30m": 8.0,
    "1h": 12.0, "2h": 20.0, "4h": 30.0, "1d": 60.0,
}

_client = httpx.Client(
    timeout=httpx.Timeout(12.0, connect=5.0, pool=5.0),
    trust_env=False,
)
_line_cache: dict[tuple[str, str], dict] = {}
_quote_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.RLock()


class FeedError(RuntimeError):
    """行情响应格式错误或上游拒绝请求。"""


class FeedUnavailable(FeedError):
    """连接失败或上游服务暂时不可用。"""


def normalize_symbol(symbol: str) -> str | None:
    """接受 RB0、rb0、SHFE:RB0、SHFE.RB0、RB2705 等写法。"""
    if not isinstance(symbol, str):
        return None
    value = _EXCHANGE_PREFIX_RE.sub("", symbol.strip()).upper()
    return value if _SYMBOL_RE.fullmatch(value) else None


def _request(url: str) -> httpx.Response:
    last = "无响应"
    for attempt in range(3):
        try:
            response = _client.get(url, headers=_HEADERS)
        except httpx.HTTPError as exc:
            last = type(exc).__name__
        else:
            if response.status_code == 200:
                return response
            last = f"HTTP {response.status_code}"
            if response.status_code in (403, 451):
                raise FeedUnavailable(f"新浪期货行情不可用（{last}）")
            if response.status_code < 500:
                raise FeedError(f"新浪期货拒绝了请求（{last}）")
        if attempt < 2:
            time.sleep(0.8 * (attempt + 1))
    raise FeedUnavailable(f"新浪期货行情不可用（{last}）")


def _decode(response: httpx.Response) -> str:
    return response.content.decode("gb18030", errors="replace")


def _number(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _parse_datetime(text: str, *, daily: bool = False) -> int | None:
    try:
        if daily:
            dt = datetime.strptime(text.strip(), "%Y-%m-%d")
        else:
            dt = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    return int(dt.replace(tzinfo=CN_TZ).timestamp())


def _parse_quote_clock(date: str, clock: str) -> int | None:
    clock = (clock or "").strip()
    date = (date or "").strip()
    if not date or not clock:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H%M%S"):
        try:
            dt = datetime.strptime(f"{date} {clock}", fmt)
            return int(dt.replace(tzinfo=CN_TZ).timestamp())
        except ValueError:
            continue
    return None


def _parse_quote(text: str) -> dict:
    match = re.search(r'hq_str_nf_([A-Za-z0-9]+)="([^"]*)"', text)
    if not match:
        raise FeedError("新浪期货报价响应格式异常")
    symbol = match.group(1).upper()
    fields = match.group(2).split(",") if match.group(2) else []
    if len(fields) < 10:
        raise FeedError(f"新浪期货未找到合约：{symbol}")
    # 中金所（IF/IC/T/TF 等）的 nf_ 字段布局与商品期货不同。
    if len(fields) >= 50 and _number(fields[0]) is not None and _number(fields[3]) is not None:
        name = fields[49] if len(fields) > 49 else symbol
        date, clock = fields[36], fields[37]
        open_, high, low, price = (_number(fields[i]) for i in range(4))
        volume, open_interest = _number(fields[4]), _number(fields[6])
    else:
        if len(fields) < 18:
            raise FeedError(f"新浪期货报价字段不完整：{symbol}")
        name, clock = fields[0], fields[1]
        date = fields[17]
        open_, high, low, price = (_number(fields[i]) for i in range(2, 6))
        volume, open_interest = _number(fields[13]), _number(fields[14])
    if price is None or price <= 0:
        raise FeedError(f"新浪期货 {symbol} 暂无有效报价")
    ts = _parse_quote_clock(date, clock) or int(time.time())
    return {
        "symbol": symbol,
        "name": name,
        "price": price,
        "open": open_,
        "high": high,
        "low": low,
        "volume": volume,
        "open_interest": open_interest,
        "ts": ts,
        "date": date,
        "clock": clock,
    }


def quote(symbol: str) -> dict:
    """获取单合约实时快照（短缓存，供轮询与盘中 forming 更新共用）。"""
    sym = normalize_symbol(symbol)
    if not sym:
        raise FeedError("无效的国内期货代码")
    now = time.monotonic()
    with _cache_lock:
        cached = _quote_cache.get(sym)
        if cached and now - cached[0] < _QUOTE_TTL:
            return dict(cached[1])
    response = _request(QUOTE_URL.format(symbol=sym))
    data = _parse_quote(_decode(response))
    with _cache_lock:
        _quote_cache[sym] = (time.monotonic(), data)
    return dict(data)


def price(symbol: str) -> float:
    return float(quote(symbol)["price"])


def _extract_array(text: str) -> list:
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < start:
        raise FeedError("新浪期货 K 线响应格式异常")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise FeedError("新浪期货 K 线 JSON 解析失败") from exc
    if not isinstance(data, list):
        raise FeedError("新浪期货 K 线响应不是数组")
    return data


def _parse_intraday(items: list, tf_sec: int) -> list[dict]:
    """新浪分钟 K 的 d 字段是北京时间收盘时刻；转换成开盘时刻 time。"""
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        end = _parse_datetime(item.get("d", ""))
        if end is None:
            continue
        open_ = _number(item.get("o"))
        high = _number(item.get("h"))
        low = _number(item.get("l"))
        close = _number(item.get("c"))
        volume = _number(item.get("v"))
        if None in (open_, high, low, close):
            continue
        rows.append({
            "time": end - tf_sec,
            "open": open_, "high": high, "low": low, "close": close,
            "tick_volume": volume if volume is not None else 0.0,
            "_close_time": end,
        })
    rows.sort(key=lambda row: row["_close_time"])
    deduped = []
    for row in rows:
        if deduped and deduped[-1]["time"] == row["time"]:
            deduped[-1] = row
        else:
            deduped.append(row)
    return deduped


def _resample_hourly(rows: list[dict], hours: int) -> list[dict]:
    """把 1 小时 K 按国内期货常用的 09:00/21:00 锚点合并为 2h/4h K 线。

    新浪虽然也提供原生 2h/4h 接口，但部分品种的相邻周期会重叠；保留此函数
    作为上游周期接口不可用时的确定性回退。
    """
    buckets: dict[int, list[dict]] = {}
    ends: dict[int, int] = {}
    for row in rows:
        bucket_start = _bucket_start(row["time"], f"{hours}h")
        buckets.setdefault(bucket_start, []).append(row)
        ends[bucket_start] = bucket_start + hours * 3600
    result = []
    for bucket_start in sorted(buckets):
        group = buckets[bucket_start]
        result.append({
            "time": bucket_start,
            "open": group[0]["open"],
            "high": max(row["high"] for row in group),
            "low": min(row["low"] for row in group),
            "close": group[-1]["close"],
            "tick_volume": sum(row["tick_volume"] for row in group),
            "_close_time": ends[bucket_start],
        })
    return result


def _parse_daily(items: list) -> list[dict]:
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _parse_datetime(item.get("d", ""), daily=True)
        if start is None:
            continue
        open_ = _number(item.get("o"))
        high = _number(item.get("h"))
        low = _number(item.get("l"))
        close = _number(item.get("c"))
        volume = _number(item.get("v"))
        if None in (open_, high, low, close):
            continue
        rows.append({
            "time": start,
            "open": open_, "high": high, "low": low, "close": close,
            "tick_volume": volume if volume is not None else 0.0,
            # 日线按当天 00:00 开盘、次日 00:00 收盘，避免盘中提前使用当日日线。
            "_close_time": start + 86400,
        })
    rows.sort(key=lambda row: row["time"])
    deduped = []
    for row in rows:
        if deduped and deduped[-1]["time"] == row["time"]:
            deduped[-1] = row
        else:
            deduped.append(row)
    return deduped


def _fetch_rows(symbol: str, interval: str) -> list[dict]:
    if interval == "1d":
        response = _request(DAILY_URL.format(symbol=symbol))
        return _parse_daily(_extract_array(_decode(response)))
    kind = _DIRECT_KINDS.get(interval)
    if not kind:
        raise FeedError(f"国内期货行情不支持周期：{interval}")
    try:
        response = _request(FEW_MIN_URL.format(symbol=symbol, kind=kind))
        rows = _parse_intraday(_extract_array(_decode(response)), int(C.TF_SECONDS[interval]))
    except FeedError as exc:
        if isinstance(exc, FeedUnavailable) or interval not in ("2h", "4h"):
            raise
        rows = []
    if interval in ("2h", "4h") and len(rows) < 2:
        hourly_response = _request(FEW_MIN_URL.format(symbol=symbol, kind="60"))
        hourly = _parse_intraday(_extract_array(_decode(hourly_response)), 3600)
        return _resample_hourly(hourly, int(C.TF_SECONDS[interval]) // 3600)
    return rows


def _split_closed(rows: list[dict], now: float) -> tuple[list[dict], dict | None]:
    closed, forming = [], None
    for row in rows:
        bar = {key: row[key] for key in _COLUMNS}
        if row["_close_time"] > now:
            # 新浪 K 线最后一个时间戳是当前周期收盘时刻；此时它尚未收盘。
            if forming is None:
                forming = bar
            continue
        closed.append(bar)
    return closed, forming


def _refresh_forming_with_quote(symbol: str, cache: dict, tf_sec: int) -> None:
    forming = cache.get("forming")
    if not forming:
        return
    try:
        snapshot = quote(symbol)
    except FeedError:
        return
    ts = snapshot.get("ts")
    if not ts or not (forming["time"] <= ts <= forming["time"] + tf_sec + 5):
        return
    price_value = float(snapshot["price"])
    forming["close"] = price_value
    forming["high"] = max(float(forming["high"]), price_value)
    forming["low"] = min(float(forming["low"]), price_value)


def _bucket_start(ts: int, interval: str) -> int:
    """按行情周期计算时间戳所在 K 线开盘时刻。"""
    dt = datetime.fromtimestamp(ts, CN_TZ)
    if interval == "1d":
        return int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    if interval == "2h":
        hour, day = (dt.hour if dt.hour % 2 == 1 else dt.hour - 1), dt
        if hour < 0:
            hour, day = 23, dt - timedelta(days=1)
        return int(day.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp())
    if interval == "4h":
        hour = 1 + 4 * (((dt.hour - 1) % 24) // 4)
        day = dt - timedelta(days=1) if dt.hour < 1 else dt
        return int(day.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp())
    tf_sec = int(C.TF_SECONDS[interval])
    return ts - ts % tf_sec


def _forming_from_quote(
    symbol: str,
    interval: str,
    closed: list[dict],
    now: float,
    previous: dict | None = None,
) -> dict | None:
    """盘中由最新报价合成或续写当前未收盘 K 线。

    仅当报价时间仍在交易中（默认 120 秒内）才合成。已有同周期 forming 时
    保留其开盘价、最高/最低价和成交量，只用新报价更新收盘与高低点。
    """
    # 新浪原生 2h/4h 的会话锚点随品种变化，不能安全地用固定整点推算当前根；
    # 这两档只使用上游直接返回的未收盘 K，避免把报价写进错误时间桶。
    if interval in ("2h", "4h"):
        return None
    try:
        snapshot = quote(symbol)
    except FeedError:
        return None
    ts = _number(snapshot.get("ts"))
    price_value = _number(snapshot.get("price"))
    if ts is None or price_value is None or price_value <= 0:
        return None
    if now - ts > 120 or ts - now > 5:
        return None
    tf_sec = int(C.TF_SECONDS[interval])
    start = _bucket_start(int(ts), interval)
    if not (start <= ts < start + tf_sec + 5):
        return None
    if closed and start <= int(closed[-1]["time"]):
        return None
    if previous is not None and int(previous.get("time", -1)) == start:
        open_ = float(previous["open"])
        high = max(float(previous["high"]), float(price_value))
        low = min(float(previous["low"]), float(price_value))
        volume = float(previous.get("tick_volume") or 0.0)
    else:
        open_ = float(closed[-1]["close"]) if closed else float(snapshot.get("open") or price_value)
        high = max(open_, float(price_value))
        low = min(open_, float(price_value))
        volume = 0.0
    return {
        "time": start,
        "open": open_,
        "high": high,
        "low": low,
        "close": float(price_value),
        "tick_volume": volume,
    }


def klines(symbol: str, interval: str, limit: int) -> tuple[pd.DataFrame, dict | None]:
    """返回 (已收盘 K 线 DataFrame, 正在走的那根 dict 或 None)。"""
    sym = normalize_symbol(symbol)
    if not sym:
        raise FeedError("无效的国内期货代码")
    if interval not in C.TF_SECONDS:
        raise FeedError(f"国内期货行情不支持周期：{interval}")
    tf_sec = int(C.TF_SECONDS[interval])
    now = time.time()
    key = (sym, interval)
    with _cache_lock:
        cached = _line_cache.get(key)
        previous_forming = dict(cached["forming"]) if cached and cached.get("forming") else None
        refresh = cached is None
        if cached is not None:
            age = time.monotonic() - cached["monotonic"]
            expired_forming = bool(
                cached.get("forming")
                and cached["forming"]["time"] + tf_sec <= now
            )
            refresh = age >= _KLINE_TTL.get(interval, 5.0) or expired_forming
    if refresh:
        rows = _fetch_rows(sym, interval)
        closed, forming = _split_closed(rows, now)
        if forming is None:
            forming = _forming_from_quote(sym, interval, closed, now, previous_forming)
        cached = {
            "closed": closed,
            "forming": forming,
            "monotonic": time.monotonic(),
        }
        with _cache_lock:
            _line_cache[key] = cached
    else:
        with _cache_lock:
            cached = _line_cache.get(key)
            if cached is not None:
                if cached.get("forming"):
                    _refresh_forming_with_quote(sym, cached, tf_sec)
                else:
                    cached["forming"] = _forming_from_quote(
                        sym, interval, cached.get("closed") or [], now,
                    )
    if cached is None or not cached.get("closed") and not cached.get("forming"):
        raise FeedUnavailable(f"新浪期货暂无 {sym} {interval} 行情")
    closed = cached.get("closed") or []
    keep = max(1, int(limit))
    df = pd.DataFrame(closed[-keep:], columns=_COLUMNS)
    forming = dict(cached["forming"]) if cached.get("forming") else None
    return df, forming
