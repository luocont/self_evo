"""Optional Binance public data, independent of trading and REST bar ingestion."""
from __future__ import annotations

from collections import deque
import json
import logging
import math
import os
import re
import threading
import time
from urllib.parse import unquote, urlsplit

import httpx

from .orderbook import OrderBook, OutOfSync
from .profile import from_trades

log = logging.getLogger(__name__)


def websocket_proxy_kwargs() -> dict:
    """Read standard HTTP proxy variables for websocket-client connections."""
    raw = next(
        (value.strip() for value in (
            os.getenv("HTTPS_PROXY"),
            os.getenv("https_proxy"),
            os.getenv("HTTP_PROXY"),
            os.getenv("http_proxy"),
        ) if value and value.strip()),
        "",
    )
    if not raw:
        return {}
    parsed = urlsplit(raw if "://" in raw else f"http://{raw}")
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return {}
    kwargs = {
        "http_proxy_host": parsed.hostname,
        "http_proxy_port": parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
        "proxy_type": "http",
    }
    if parsed.username is not None:
        kwargs["http_proxy_auth"] = (
            unquote(parsed.username),
            unquote(parsed.password or ""),
        )
    return kwargs


def _events(trades, book, now):
    """Heuristic candidates only. Freeze the first four minutes before testing the last."""
    split = now - 60
    before = [p for ts, p, _ in trades if ts <= split]
    after = [(p, q) for ts, p, q in trades if ts > split]
    if len(before) < 10 or len(after) < 5:
        return []
    hi, lo = max(before), min(before)
    close = after[-1][0]
    out = []
    for side, sign, edge, recovery in [('BUY', 1, hi, 'ask_recovery'),
                                        ('SELL', -1, lo, 'bid_recovery')]:
        if any(sign * (p - edge) > 0 for p, _ in after):
            held = all(sign * (p - edge) > 0 for p, _ in after[-3:])
            if held:
                out.append(side + '_BREAKOUT_CANDIDATE')
            elif sign * (close - edge) <= 0:
                out.append(side + '_BREAKOUT_REJECTION')
        imbalance = sum(q for _, q in after) / sum(abs(q) for _, q in after)
        progress = sign * (close - after[0][0])
        if (sign * imbalance >= 0.4 and progress <= book['ask'] - book['bid']
                and (book[recovery] or 0) >= 0.7):
            out.append(side + '_ABSORPTION_CANDIDATE')
    return out


class MarketStream:
    def __init__(self, symbol: str, spot: bool):
        self.symbol, self.spot = symbol.upper(), spot
        if not re.fullmatch(r'[A-Z0-9_]+', self.symbol):
            raise ValueError('invalid Binance symbol')
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._threads = []
        self._sockets = {}
        self._errors = {}
        self._book = None
        self._trades = deque(maxlen=150000)
        self._trade_id = self._trade_since = None

    def start(self):
        # Lazy import: replay / simulation never requires websocket-client.
        import websocket
        with self._lock:
            if any(t.is_alive() for t in self._threads):
                return
            self._stop.clear()
            self._errors.clear()
            proxy = websocket_proxy_kwargs()
            self._threads = [threading.Thread(target=self._worker,
                              args=(kind, websocket.create_connection, proxy), daemon=True,
                              name=f'{self.symbol}-{kind}') for kind in ('depth', 'trade')]
            for t in self._threads:
                t.start()

    def stop(self):
        with self._lock:
            self._stop.set()
            sockets = list(self._sockets.values())
        for ws in sockets:
            try:
                ws.shutdown()
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=0.3)

    def timed_out_streams(self):
        # 状态页只读取错误类型，不复制盘口和逐笔成交数据。
        with self._lock:
            return [kind for kind in ('trade', 'depth')
                    if self._errors.get(kind, '').endswith(('Timeout', 'TimeoutError', 'TimeoutException'))]

    def _url(self, kind):
        suffix = 'depth@100ms' if kind == 'depth' else 'aggTrade'
        base = 'stream.binance.com:443' if self.spot else (
            'fstream.binance.com/public' if kind == 'depth' else 'fstream.binance.com/market')
        return f'wss://{base}/ws/{self.symbol.lower()}@{suffix}'

    def _bootstrap(self):
        url = ('https://api.binance.com/api/v3/depth' if self.spot else
               'https://fapi.binance.com/fapi/v1/depth')
        response = httpx.get(url, params={'symbol': self.symbol, 'limit': 1000}, timeout=6)
        response.raise_for_status()
        return OrderBook(response.json(), self.spot)

    def _worker(self, kind, connect, proxy=None):
        delay = 1
        while not self._stop.is_set():
            ws = None
            started = time.monotonic()
            try:
                ws = connect(self._url(kind), timeout=8, **(proxy or {}))
                ws.settimeout(60)
                with self._lock:
                    self._sockets[kind] = ws
                while not self._stop.is_set():
                    msg = json.loads(ws.recv())
                    if msg.get('s') != self.symbol:
                        raise OutOfSync('unexpected symbol')
                    # First event retained; later events wait in the socket during REST.
                    if kind == 'depth' and self._book is None:
                        book = self._bootstrap()
                        with self._lock:
                            self._book = book
                    with self._lock:
                        if kind == 'depth':
                            if not self._book.update(msg):
                                continue
                        else:
                            self._trade(msg)
                        self._errors.pop(kind, None)
            except Exception as exc:
                if not self._stop.is_set():
                    with self._lock:
                        self._errors[kind] = type(exc).__name__
                    log.warning('%s %s stream reset: %s', self.symbol, kind, type(exc).__name__)
            finally:
                with self._lock:
                    self._sockets.pop(kind, None)
                    if kind == 'depth':
                        self._book = None
                    else:
                        self._trades.clear()
                        self._trade_id = self._trade_since = None
                if ws is not None:
                    try:
                        ws.close(timeout=1)
                    except OSError:
                        pass
            if time.monotonic() - started > 120:
                delay = 1
            self._stop.wait(delay)
            delay = min(60, delay * 2)

    def _trade(self, msg):
        tid, ts = int(msg['a']), int(msg['T']) / 1000
        if self._trade_id is not None:
            if tid <= self._trade_id:
                return
            if tid != self._trade_id + 1 or ts < self._trades[-1][0]:
                raise OutOfSync('aggregate trade gap')
        p, q = float(msg['p']), float(msg['q'])
        if not (0 < p < math.inf and 0 < q < math.inf and isinstance(msg['m'], bool)):
            raise ValueError('invalid trade')
        if self._trade_since is None:
            self._trade_since = ts
        while self._trades and self._trades[0][0] <= ts - 300:
            self._trades.popleft()
        if len(self._trades) == self._trades.maxlen:
            self._trade_since = self._trades[1][0]
        self._trades.append((ts, p, -q if msg['m'] else q))
        self._trade_id = tid

    def snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            book = self._book
            bt = book.samples[-1][0] if book and book.synced else None
            tt = self._trades[-1][0] if self._trades else None
            quality = 'warming'
            if self._stop.is_set():
                quality = 'stopped'
            elif self._errors:
                quality = 'error'
            elif bt is not None and tt is not None:
                if not (-2 <= now - bt <= 10 and -2 <= now - tt <= 15):
                    quality = 'stale'
                elif now - max(book.since, self._trade_since) >= 60:
                    quality = 'live'
            result = dict(symbol=self.symbol, market='spot' if self.spot else 'perpetual',
                          timestamp=now, available_at=now, depth_time=bt, trade_time=tt,
                          quality=quality, errors=dict(self._errors), events=[], text='')
            if quality != 'live':
                return result
            result.update(book.features(now))
            trades = [t for t in self._trades if t[0] > now - 300]
            coverage = min(300, int(now - max(book.since, self._trade_since)))
        result['coverage_s'] = coverage
        result['delta_1m'] = sum(q for ts, _, q in trades if ts > now - 60)
        if coverage == 300:
            result['delta_5m'] = sum(q for _, _, q in trades)
            result['events'] = _events(trades, result, now)
        else:
            result['ofi_5m'] = None
        # Fixed relative price granularity (about 1 bp), actual traded sizes only.
        step = 10 ** (math.floor(math.log10(trades[-1][1])) - 4)
        result['profile'] = from_trades([(p, abs(q)) for _, p, q in trades], step)
        market = '现货' if self.spot else '永续'
        text = (f"币安{market} {self.symbol} 实时：近1分钟主动成交差 {result['delta_1m']:+.5g}，"
                f"盘口批次OFI {result['ofi_1m']:+.5g}，五档OBI {result['obi']:+.3f}，"
                f"点差 {result['spread_bps']:.2f}bp")
        if result['profile']:
            text += f"，近{coverage}秒逐价成交POC {result['profile']['poc']:.8g}"
        if result['events']:
            text += '；候选事件（非确认）：' + '、'.join(result['events'])
        result['text'] = text
        return result
