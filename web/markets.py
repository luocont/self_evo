"""可选多路监控。管理器只管路由和设置；交易与存档仍由各自的 LiveEngine 处理。"""
from __future__ import annotations

import gzip
import json
import math
import re
import threading
import zlib
from pathlib import Path

from sim import config as C
from . import live, live_checkpoint

SETTINGS_FILE = Path(__file__).with_name('.multi_settings.json')
MAX_MARKETS = 12
_FIELDS = ('source', 'symbol', 'interval')
_RULES = {'atr_mult': ('ATR_MULT', float, .1, 3.),
          'min_tp1_atr': ('MIN_TP1_ATR', float, 0., 10.),
          'cards_per_side': ('CARDS_PER_SIDE', int, 1, 60)}
_SHARED = {'orderflow': 'orderflow_on', 'heat_ai': 'heat_ai_on',
           'pyramid_add': 'pyramid_add_enabled',
           'feishu_webhook_url': 'feishu_webhook_url'}


def _key(source, symbol, interval):
    if not isinstance(source, str) or source not in live._FEEDS:
        raise ValueError('不支持的数据源')
    if not isinstance(interval, str) or interval not in C.TF_PAIR:
        raise ValueError('不支持的周期')
    sym = live._normalize_symbol(symbol, source) if isinstance(symbol, str) else None
    if not sym:
        raise ValueError('请填写交易所:品种，例如 OANDA:XAUUSD' if source == 'tradingview' else '无效的品种')
    return source, sym, interval


def _current(e):
    return e.source, e.symbol, e.interval


def _target(e):
    with e.lock:
        return tuple(e.switch_req[k] for k in _FIELDS) if e.switch_req else _current(e)


def _globals(data):
    values = {}
    for key, (attr, convert, low, high) in _RULES.items():
        try:
            value = convert(data.get(key, getattr(C, attr)))
            if not math.isfinite(value):
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise ValueError(f'参数错误：{key}') from None
        values[key] = max(low, min(high, value))
    for key in ('orderflow', 'heat_ai', 'pyramid_add'):
        if not isinstance(data.get(key, True), bool):
            raise ValueError(f'参数错误：{key}')
        values[key] = data.get(key, True)
    url = data.get('feishu_webhook_url', '')
    if not isinstance(url, str) or (url.strip() and not live._FEISHU_URL.fullmatch(url.strip())):
        raise ValueError('请填写飞书自定义机器人的 HTTPS Webhook URL')
    values['feishu_webhook_url'] = url.strip()
    return values


def _restored_key(mid, configured, *, migrating=False):
    # 异步切换提交后、原局归档前断电：优先续跑未结束的原市场，避免套用新代码或周期。
    path = live.LIVE_EP_DIR / f'.active_{mid}.json.gz'
    if migrating and not path.exists():
        path = live.LIVE_EP_DIR / '.active.json.gz'
    if path.exists():
        try:
            with gzip.open(path, 'rt', encoding='utf-8') as f:
                doc = json.load(f)
            if doc['version'] == 1:
                return _key(*doc['market'])
        except (OSError, EOFError, KeyError, TypeError, ValueError, zlib.error):
            # 让引擎按原有保护逻辑报告坏档，不能删档、覆盖或另起新局。
            pass
    return configured


class MarketManager:
    def __init__(self, settings_path=SETTINGS_FILE, *, single_settings_path=live.SETTINGS_FILE):
        self.path = Path(settings_path)
        self.lock = threading.RLock()
        self.engines = {}
        self.started = False
        first = not self.path.exists()
        if first:
            data = live.load_settings(single_settings_path)
            symbol, interval, source = live.saved_market(single_settings_path)
            rows = [dict(id='m1', symbol=symbol, interval=interval, source=source)]
        else:
            # 不把损坏的多路设置当作「首次使用」，以免回退到单路并覆盖原档。
            data = json.loads(self.path.read_text(encoding='utf-8-sig'))
            rows = data['markets']
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MARKETS:
            raise ValueError('监控市场数量无效')
        self.shared = _globals(data)
        for key, (attr, *_) in _RULES.items():
            setattr(C, attr, self.shared[key])
        keys = set()
        for row in rows:
            mid = row['id']
            if not isinstance(mid, str) or not re.fullmatch(r'm[1-9][0-9]*', mid) or mid in self.engines:
                raise ValueError('监控 ID 无效或重复')
            key = _restored_key(mid, _key(*(row[k] for k in _FIELDS)), migrating=first)
            if key in keys:
                raise ValueError('监控市场重复，请检查本地设置和存档')
            keys.add(key)
            self.engines[mid] = self._make(mid, key, paused=row.get('paused') is True)
        self.active = data.get('active') if data.get('active') in self.engines else next(iter(self.engines))
        self.next_id = max(int(data.get('next_id', 1)), max(int(k[1:]) for k in self.engines) + 1)
        if first:
            self.engines['m1'].import_single_checkpoint()
        self._save()

    def _make(self, mid, key, paused=False):
        source, symbol, interval = key
        e = live.LiveEngine(symbol, interval, source=source, settings_path=None, instance_id=mid)
        e.on_mt5_resolved = self._resolved
        self._apply_shared(e)
        e.paused = paused
        return e

    def _resolved(self, e, actual):
        # 目录首次就绪后，通用名和完整名可能指向同一个组合。保留明确指定的那一路。
        with self.lock, e.lock:
            if self.engines.get(e.instance_id) is not e or e.switch_req:
                raise RuntimeError('监控已移除或正在切换')
            if actual == e.symbol:
                return
            if ('mt5', actual, e.interval) in self._occupied(exclude=e.instance_id):
                raise RuntimeError(f'MT5 {actual} · {e.interval} 已在监控中，请移除重复监控')
            previous, e.symbol = e.symbol, actual
            try:
                self._save()
            except OSError:
                e.symbol = previous
                raise

    def _apply_shared(self, e):
        with e.lock:
            for key, attr in _SHARED.items():
                value = self.shared[key]
                if key in ('orderflow', 'heat_ai') and e.source not in live._BINANCE_SOURCES:
                    value = False
                setattr(e, attr, value)
            if e.runner is not None:
                e.runner.allow_same_side_add = e.pyramid_add_enabled

    def _save(self):
        rows = [dict(id=mid, paused=e.paused, **dict(zip(_FIELDS, _target(e))))
                for mid, e in self.engines.items()]
        live_checkpoint.write(self.path, dict(active=self.active, next_id=self.next_id,
                                              markets=rows, **self.shared))

    def start(self):
        with self.lock:
            if not self.started:
                self.started = True
                for e in self.engines.values():
                    e.start()

    def stop(self):
        with self.lock:
            self.started = False
            engines = list(self.engines.values())
        for e in engines:
            e.stop()

    def selected(self):
        with self.lock:
            return self.active, self.engines[self.active]

    def read(self, method, *args):
        mid, engine = self.selected()
        result = dict(getattr(engine, method)(*args), market_id=mid)
        if method in ('state', 'get_config'):
            result['multi_market'] = True
        return result

    def stream_events(self):
        mid, engine = self.selected()
        for event in engine.stream_events():
            if self.active != mid:
                break
            yield event

    def _occupied(self, exclude=None):
        keys = set()
        for mid, e in self.engines.items():
            if mid != exclude:
                with e.lock:
                    keys.update((_current(e), _target(e)))
        return keys

    def list_markets(self, **status):
        with self.lock:
            markets = []
            for mid, e in self.engines.items():
                with e.lock:
                    source, symbol, interval = _target(e)
                    switching = (source, symbol, interval) != _current(e)
                    state = {} if switching else e.state()
                    ai = state.get('ai') or {}
                    markets.append(dict(id=mid, active=mid == self.active, source=source,
                                        symbol=symbol, interval=interval, high_interval=C.TF_PAIR[interval],
                                        price=state.get('price'), booting=switching or bool(state.get('booting')),
                                        error=state.get('error', ''), paused=e.paused, busy=bool(ai.get('busy')),
                                        task=ai.get('task', ''), phase=ai.get('phase', 'planning'),
                                        position=bool(state.get('position')), pending=bool(state.get('pending')),
                                        last_action=(state.get('last_decision') or {}).get('action', '')))
            return dict(active=self.active, markets=markets, max_markets=MAX_MARKETS, **status)

    def add(self, body):
        with self.lock:
            try:
                if not isinstance(body, dict):
                    raise ValueError('请求格式错误')
                source = body.get('source')
                symbols, intervals = body.get('symbols'), body.get('intervals')
                if isinstance(symbols, str):
                    symbols = re.split(r'[,，\s]+', symbols.strip(' ,，\t\r\n'))
                if not isinstance(symbols, list) or not symbols or not isinstance(intervals, list) or not intervals:
                    raise ValueError('请填写品种并选择周期')
                occupied = self._occupied()
                additions = []
                for symbol in symbols:
                    for interval in intervals:
                        key = _key(source, symbol, interval)
                        if source == 'mt5':
                            key = (source, live.MT5.cached_symbol(key[1]), interval)
                        if key not in occupied:
                            additions.append(key)
                            occupied.add(key)
                        if len(self.engines) + len(additions) > MAX_MARKETS:
                            raise ValueError(f'最多同时监控 {MAX_MARKETS} 个市场')
                if additions and source in live._BINANCE_SOURCES:
                    for sym in dict.fromkeys(item[1] for item in additions):
                        if sym not in live._presets(source):
                            try:
                                live._FEEDS[source].price(sym)
                            except live.F.FeedUnavailable:
                                if source != 'binance':
                                    raise ValueError('币安行情暂时不可用') from None
                            except Exception:
                                raise ValueError(f'行情不可用或未找到品种：{sym}') from None
                if additions and source == 'cn_futures':
                    for sym in dict.fromkeys(item[1] for item in additions):
                        if sym not in live._presets(source):
                            try:
                                live._FEEDS[source].price(sym)
                            except live._FEEDS[source].FeedUnavailable:
                                raise ValueError('国内期货行情暂时不可用') from None
                            except Exception:
                                raise ValueError(f'国内期货行情不可用或未找到合约：{sym}') from None
            except ValueError as exc:
                return self.list_markets(ok=False, error=str(exc))
            new = {f'm{self.next_id + i}': self._make(f'm{self.next_id + i}', key)
                   for i, key in enumerate(additions)}
            if new:
                previous = self.active
                self.engines.update(new)
                self.active = next(iter(new))
                self.next_id += len(new)
                try:
                    self._save()
                except OSError:
                    for mid in new:
                        del self.engines[mid]
                    self.active, self.next_id = previous, self.next_id - len(new)
                    return self.list_markets(ok=False, error='监控设置未能存盘')
                if self.started:
                    for e in new.values():
                        e.start()
            return self.list_markets(ok=True, added=len(new), skipped=len(symbols)*len(intervals)-len(new))

    def select(self, mid):
        with self.lock:
            if mid not in self.engines:
                return self.list_markets(ok=False, error='监控市场不存在')
            previous, self.active = self.active, mid
            try:
                self._save()
            except OSError:
                self.active = previous
                return self.list_markets(ok=False, error='监控设置未能存盘')
            return self.list_markets(ok=True)

    def remove(self, mid):
        with self.lock:
            if mid not in self.engines or len(self.engines) == 1:
                return self.list_markets(ok=False, error='市场不存在或只剩最后一个市场')
            previous, engines = self.active, self.engines.copy()
            ids = list(engines)
            removed = self.engines.pop(mid)
            if self.active == mid:
                self.active = ids[(ids.index(mid) + 1) % len(ids)]
            try:
                self._save()
            except OSError:
                self.active, self.engines = previous, engines
                return self.list_markets(ok=False, error='监控设置未能存盘')
        removed.stop()
        return self.list_markets(ok=True)

    def toggle(self, expected=None):
        with self.lock:
            if expected is not None and expected != self.active:
                return {'ok': False, 'error': '当前市场已切换，请刷新后重试'}
            e = self.engines[self.active]
            paused = e.toggle_pause()
            try:
                self._save()
            except OSError:
                e.toggle_pause()
                return {'ok': False, 'error': '监控设置未能存盘'}
            return {'ok': True, 'paused': paused, 'market_id': self.active}

    def set_config(self, body, expected=None, *, switch_only=False):
        with self.lock:
            if expected is not None and expected != self.active:
                return {'ok': False, 'error': '当前市场已切换，请刷新后重试'}
            if not isinstance(body, dict):
                return {'ok': False, 'error': '请求格式错误'}
            e = self.engines[self.active]
            if switch_only:
                body = {k: body[k] for k in _FIELDS if k in body}
            try:
                shared = _globals({**self.shared, **body})
                if any(k in body for k in _FIELDS):
                    src, sym, iv = _target(e)
                    target = body.get('source', src)
                    if isinstance(target, str) and target in live._FEEDS and target != src:
                        sym = live.MT5.PRESETS[0] if target == 'mt5' else live._presets(target)[0]
                    key = _key(target, body.get('symbol', sym), body.get('interval', iv))
                    if target == 'mt5':
                        key = (target, live.MT5.cached_symbol(key[1]), key[2])
                    if key in self._occupied(exclude=self.active):
                        raise ValueError('该数据源、品种和周期已在监控中')
                    if src in live._BINANCE_SOURCES and target not in live._BINANCE_SOURCES:
                        shared['heat_ai'] = False
                    elif src not in live._BINANCE_SOURCES and target in live._BINANCE_SOURCES:
                        shared['heat_ai'] = True
                    body = {**body, **dict(zip(_FIELDS, key))}
            except ValueError as exc:
                return {'ok': False, 'error': str(exc)}
            # 暂不让行情线程消费 switch_req；存盘失败时可恢复先前请求和规则，
            # 避免用户收到失败提示后，后台仍结束原局并切换到另一市场。
            with e.lock:
                previous, pending = self.shared, e.switch_req
                try:
                    result = e.set_config(body)
                    if result.get('ok'):
                        self.shared = shared
                        self._save()
                except OSError:
                    result = {'ok': False, 'error': '监控设置未能存盘，请重试'}
                if not result.get('ok'):
                    self.shared, e.switch_req = previous, pending
                    for key, (attr, *_) in _RULES.items():
                        setattr(C, attr, self.shared[key])
                    self._apply_shared(e)
                    return result
            for engine in self.engines.values():
                self._apply_shared(engine)
            if switch_only:
                return {'ok': True, 'pending': True}
            result['config'].update(multi_market=True, market_id=self.active)
            return result
