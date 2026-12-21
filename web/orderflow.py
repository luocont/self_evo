"""币安公开衍生品数据。snapshot_data 提供结构化快照，snapshot 保留 AI 文本接口。"""
from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import httpx

from microstructure import options as opt
from microstructure.symbols import resolve

BASE = 'https://fapi.binance.com'
EOPT = 'https://eapi.binance.com'
_TIMEOUT = httpx.Timeout(5.0, connect=3.0, pool=3.0)
_HISTORY = Path(__file__).resolve().parents[1] / 'episodes_live' / 'derivatives.sqlite3'
_SUPPORTED = ['5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d']
_CACHE = {}
_TTL = 60.0
_CACHE_MAX = 8
_CACHE_LOCK = threading.Lock()
_max_pain = opt.max_pain


def _cache_get(key, now_ms: int):
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is None:
            return None
        fresh = (
            0 <= now_ms - hit["observed_at_ms"] < _TTL * 1000
            and all(term["expiry_ms"] > now_ms for term in hit["options"]["expiries"])
        )
        if not fresh:
            _CACHE.pop(key, None)
            return None
        return deepcopy(hit)


def _cache_put(key, data: dict, now_ms: int) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = deepcopy(data)
        for old_key, old in list(_CACHE.items()):
            try:
                expired = now_ms - old["observed_at_ms"] >= _TTL * 1000
            except (KeyError, TypeError):
                expired = True
            if expired:
                _CACHE.pop(old_key, None)
        if len(_CACHE) > _CACHE_MAX:
            ordered = sorted(
                _CACHE.items(),
                key=lambda item: item[1].get("observed_at_ms", 0),
            )
            for old_key, _ in ordered[:- _CACHE_MAX]:
                _CACHE.pop(old_key, None)


def _period(interval):
    return interval if interval in _SUPPORTED else '15m'


def _get(path, _base=BASE, **params):
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            response = client.get(_base + path, params=params)
        if response.status_code == 200:
            return response.json()
    except (httpx.HTTPError, ValueError):
        pass
    return None


def _series(rows, fields):
    series = []
    for row in opt.records(rows):
        point = {k: opt.number(row.get(v)) for k, v in fields.items()}
        if all(x is None for x in point.values()):
            continue
        ts = opt.number(row.get('timestamp'))
        point['time_ms'] = int(ts) if ts else None
        series.append(point)
    return sorted(series, key=lambda x: x['time_ms'] or 0)


def _futures(symbol, period):
    data = {'symbol': symbol}
    queries = [
        ('oi', 'openInterestHist', {'oi': 'sumOpenInterest'}),
        ('taker', 'takerlongshortRatio', {'taker_ratio': 'buySellRatio', 'buy': 'buyVol', 'sell': 'sellVol'}),
        ('account', 'globalLongShortAccountRatio', {'account_ratio': 'longShortRatio',
                                                   'long_fraction': 'longAccount', 'short_fraction': 'shortAccount'}),
    ]
    if symbol:
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = {key: pool.submit(_get, '/futures/data/'+endpoint, symbol=symbol, period=period, limit=4)
                    for key, endpoint, _ in queries}
            funding = pool.submit(_get, '/fapi/v1/premiumIndex', symbol=symbol)
    for key, _, fields in queries:
        raw = jobs[key].result() if symbol else None
        rows = _series(raw, fields)
        data[key+'_history'] = rows
        data[key+'_time_ms'] = rows[-1]['time_ms'] if rows else None
        for field in fields:
            data[field] = rows[-1][field] if rows else None
    premium = funding.result() if symbol else None
    if not isinstance(premium, dict):
        premium = {}
    data['last_funding_rate'] = opt.number(premium.get('lastFundingRate'))
    data['funding_time_ms'] = opt.number(premium.get('time'))
    data['next_funding_time_ms'] = opt.number(premium.get('nextFundingTime'))
    hist = data['oi_history']
    data['oi_change_pct'] = ((hist[-1]['oi']/hist[0]['oi']-1)*100
                             if len(hist) > 1 and hist[0]['oi'] > 0 else None)
    data['missing'] = [k for k in ('oi', 'oi_change_pct', 'taker_ratio', 'account_ratio',
                                    'oi_time_ms', 'taker_time_ms', 'account_time_ms', 'last_funding_rate',
                                    'funding_time_ms') if data[k] is None]
    return data


def _options(prefix):
    out = {'underlying': prefix, 'index_price': None, 'expiries': []}
    if not prefix:
        return out
    info = _get('/eapi/v1/exchangeInfo', _base=EOPT)
    terms = opt.expirations(info, prefix, int(time.time()*1000))
    if not terms:
        return out
    with ThreadPoolExecutor(max_workers=5) as pool:
        mark = pool.submit(_get, '/eapi/v1/mark', _base=EOPT)
        index = pool.submit(_get, '/eapi/v1/index', _base=EOPT, underlying=prefix+'USDT')
        oi = {e: pool.submit(_get, '/eapi/v1/openInterest', _base=EOPT,
                             underlyingAsset=prefix, expiration=e) for e, _ in terms}
    price = index.result()
    if isinstance(price, dict):
        out['index_price'] = opt.number(price.get('indexPrice'))
    now = int(time.time()*1000)
    for e, end in terms:
        if end > now:
            out['expiries'].append(opt.profile(prefix, e, end, now, out['index_price'],
                                                oi[e].result(), mark.result()))
    return out


def _text(data):
    f = data['futures']
    parts = []
    if f['oi_change_pct'] is not None:
        parts.append(f"持仓量近{len(f['oi_history'])}个样本 {f['oi_change_pct']:+.1f}%")
    if f['taker_ratio'] is not None:
        ratios = '→'.join(f"{x['taker_ratio']:.2f}" if x['taker_ratio'] is not None else '缺'
                          for x in f['taker_history'])
        parts.append('主动买卖比 '+ratios)
    if f['account_ratio'] is not None:
        parts.append(f"全市场账户多空比 {f['account_ratio']:.2f}")
    if f['last_funding_rate'] is not None:
        parts.append(f"最近资金费率 {f['last_funding_rate']:+.4%}")
    if parts:
        parts.insert(0, f"币安永续 {f['symbol']} {data['period']}")
    for term in data['options']['expiries']:
        items = []
        for key, label, fmt in [('call_wall', '看涨OI峰', 'g'), ('put_wall', '看跌OI峰', 'g'),
                                ('max_pain', 'MaxPain', 'g'), ('pcr_oi', '持仓PCR', '.2f'),
                                ('atm_iv', 'ATM IV', '.1%'), ('rr25', 'RR25(看涨减看跌)', '+.1%'),
                                ('gamma_peak_strike', '无方向Gamma×OI峰', 'g')]:
            if term[key] is not None:
                items.append(f'{label} {term[key]:{fmt}}')
        if term.get('call_oi_change') is not None and term.get('put_oi_change') is not None:
            elapsed = (data['observed_at_ms']-term['previous_observed_at_ms'])/60000
            items.append(f"距上次{elapsed:.1f}分钟看涨/看跌OI变化 "
                         f"{term['call_oi_change']:+g}/{term['put_oi_change']:+g}")
        if items:
            parts.append(f"{data['options']['underlying']}期权 {term['expiry']}到期"
                         f"(余{term['hours_to_expiry']:.1f}小时) " + '、'.join(items))
    return '；'.join(parts)


def snapshot_data(symbol: str, interval: str) -> dict:
    """当前快照；缓存不重写观测时间。历史回放不能调用实时接口。"""
    mapping = resolve(symbol)
    period = _period(interval)
    key = mapping['symbol'], period
    now = int(time.time()*1000)
    hit = _cache_get(key, now)
    if hit is not None:
        return hit
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = pool.submit(_futures, mapping['futures'], period)
        options = pool.submit(_options, mapping['options'])
    data = {'source': 'Binance', 'symbol': key[0], 'period': period,
            'observed_at_ms': int(time.time()*1000), 'futures': futures.result(),
            'options': options.result(), 'missing': []}
    missing = data['missing']
    if not mapping['futures']:
        missing.append('futures.unmapped')
    else:
        missing.extend('futures.'+k for k in data['futures']['missing'])
    if not mapping['options']:
        missing.append('options.unmapped')
    elif not data['options']['expiries']:
        missing.append('options.expiries')
    for term in data['options']['expiries']:
        missing.extend(f"options.{term['expiry']}.{k}" for k in term['missing'])
    if data['futures']['oi_history'] or data['options']['expiries']:
        try:
            opt.save_history(_HISTORY, data)
        except (OSError, sqlite3.Error, ValueError):
            missing.append('oi_history.persistence')
    data['text'] = _text(data)
    if mapping['futures'] or mapping['options']:
        _cache_put(key, data, now)
    return data


def snapshot(symbol: str, interval: str) -> str:
    return snapshot_data(symbol, interval)['text']
