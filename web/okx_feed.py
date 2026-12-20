"""OKX 公共合约行情（无需 API Key）。

只把已确认收盘的 K 线交给策略；正在形成的那根单独返回给页面。
时间统一为 UTC 秒，字段名和币安数据源保持一致。
"""
from __future__ import annotations

import re
import time

import httpx
import pandas as pd

from .binance_feed import FeedError, FeedUnavailable

BASE = "https://www.okx.com"
PRESETS = ["SOL-USDT-SWAP", "BTC-USDT-SWAP", "ETH-USDT-SWAP"]

_INTERVALS = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1H", "2h": "2H", "4h": "4H", "1d": "1D", "1w": "1W",
}
_client = httpx.Client(timeout=httpx.Timeout(12.0, connect=5.0, pool=5.0),
                       trust_env=False)


def normalize_symbol(symbol: str) -> str | None:
    value = symbol.strip().upper()
    return value if re.fullmatch(r"[A-Z0-9]+-[A-Z0-9]+(?:-[A-Z0-9]+)?", value) else None


def _get(path: str, params: dict):
    last = "无响应"
    for attempt in range(3):
        try:
            response = _client.get(BASE + path, params=params)
        except httpx.HTTPError as exc:
            last = type(exc).__name__
        else:
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    last = "响应不是 JSON"
                else:
                    if str(payload.get("code")) == "0":
                        return payload.get("data") or []
                    last = f"OKX {payload.get('code')}: {payload.get('msg') or '接口拒绝请求'}"
            else:
                last = f"HTTP {response.status_code}"
            if response.status_code in (403, 451):
                raise FeedUnavailable(last)
            if response.status_code < 500 and response.status_code != 429:
                raise FeedError(last)
        if attempt < 2:
            time.sleep(0.8 + attempt * 0.7)
    raise FeedUnavailable(last)


def decode_klines(raw: list, limit: int) -> tuple[pd.DataFrame, dict | None]:
    rows, forming = [], None
    columns = ["time", "open", "high", "low", "close", "tick_volume",
               "quote_volume", "trade_count", "taker_buy_volume", "taker_buy_quote_volume"]
    ordered = sorted(raw, key=lambda row: int(row[0]) if row else 0)
    for item in ordered:
        if not isinstance(item, list) or len(item) < 9:
            continue
        try:
            base_volume = float(item[6])
        except (TypeError, ValueError, OverflowError):
            try:
                base_volume = float(item[5])
            except (TypeError, ValueError, OverflowError):
                base_volume = 0.0
        try:
            quote_volume = float(item[7])
        except (TypeError, ValueError, OverflowError):
            quote_volume = None
        bar = {
            "time": int(item[0]) // 1000,
            "open": float(item[1]),
            "high": float(item[2]),
            "low": float(item[3]),
            "close": float(item[4]),
            "tick_volume": base_volume,
            "quote_volume": quote_volume,
            "trade_count": None,
            "taker_buy_volume": None,
            "taker_buy_quote_volume": None,
        }
        if str(item[8]) == "1":
            rows.append(bar)
        else:
            forming = bar
    df = pd.DataFrame(rows[-limit:], columns=columns)
    return df, forming


def klines(symbol: str, interval: str, limit: int) -> tuple[pd.DataFrame, dict | None]:
    bar = _INTERVALS.get(interval)
    if bar is None:
        raise FeedError(f"OKX 不支持周期 {interval}")
    needed = max(1, int(limit)) + 1
    raw: list = []
    seen: set[str] = set()
    after: str | None = None
    for page in range(12):
        path = "/api/v5/market/candles"
        params: dict = {"instId": symbol, "bar": bar, "limit": 100}
        if page == 0:
            params["limit"] = min(max(needed, 100), 300)
        else:
            path = "/api/v5/market/history-candles"
            if after is not None:
                params["after"] = after
        batch = _get(path, params)
        if not batch:
            break
        added = 0
        for item in batch:
            if not isinstance(item, list) or not item:
                continue
            stamp = str(item[0])
            if stamp not in seen:
                seen.add(stamp)
                raw.append(item)
                added += 1
        if len(raw) >= needed or not added:
            break
        valid = [int(item[0]) for item in batch if isinstance(item, list) and item]
        if not valid:
            break
        next_after = str(min(valid))
        if next_after == after:
            break
        after = next_after
    return decode_klines(raw, limit)


def price(symbol: str) -> float:
    data = _get("/api/v5/market/ticker", {"instId": symbol})
    if not data:
        raise FeedError(f"OKX 未返回 {symbol} 行情")
    value = data[0].get("last")
    try:
        px = float(value)
    except (TypeError, ValueError, OverflowError):
        raise FeedError(f"OKX {symbol} 最新价无效") from None
    if px <= 0:
        raise FeedError(f"OKX {symbol} 最新价无效")
    return px
