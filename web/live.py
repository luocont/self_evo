"""实盘引擎：币安实时 K 线 → 和回测同一个 EpisodeRunner 逐根推进 → 模拟成交。

- 只把已收盘的 M15/H1 交给 AI（正在走的那根只给页面画图与盘中实时结算）。
- AI 只在每根 M15 收盘时调用一次。
- 不真下单：挂单触价成交、止盈（含 TP1 半仓与 TP2 全平）、止损及反向平仓在盘中实时结算，不等 K 线收盘。
- 读回测攒下的经验卡给 AI 参考；实盘结果写进单独的 cards_live / episodes_live。
"""
from __future__ import annotations
import collections
import dataclasses
import json
import logging
import math
import re
import os
import threading
import time
import traceback
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pandas as pd

from sim import config as C, data as D, cards as CARDS, labels as LAB
from sim import llm as LLM
from web import orderflow as OF
from sim.engine import EpisodeRunner, ExecutionCosts, Order, ZonePlan
from sim.ai_decider import AIDecider
from sim.chart_data import _chart_data
from . import binance_feed as F
from . import binance_spot as SPOT
from . import heat as HEAT
from . import mt5_feed as MT5
from . import tradingview_feed as TV
from . import live_checkpoint as checkpoint
from . import binance_broker as BNB

ROOT = C.ROOT
LIVE_EP_DIR = ROOT / "episodes_live"
LIVE_CARDS_DIR = ROOT / "knowledge" / "cards_live"
BOOT_M15 = 400
BOOT_H1 = 200
HISTORY_KEEP = 20
STREAM_LOG_KEEP = 6
POLL_SEC = 0.5
MAX_CATCHUP = 8          # 较长积压仅补算已有订单，不追发过期信号


SETTINGS_FILE = Path(__file__).resolve().parent / ".live_settings.json"   # 设置页的值存盘（已 gitignore）


_FEISHU_URL = re.compile(r"https://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9_-]{1,128}")
_LOG = logging.getLogger(__name__)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _format_feishu_order(symbol: str, interval: str, order, reason: str,
                         *, reverse_exit: bool = False, previous_order=None) -> str:
    side = "做多" if order.side == "buy" else "做空"
    kind = "市价复投" if order.kind == "market" else ("突破单" if order.kind == "stop" else "限价单")
    if reverse_exit:
        updated = previous_order is not None and previous_order.side == order.side
        title = "【模拟反向平仓挂单更新】" if updated else "【模拟反向平仓挂单】"
        px_info = (f"{previous_order.entry} → {order.entry}"
                   if updated and previous_order.entry != order.entry else f"{order.entry}")
        text = (f"{title}{symbol} · {interval} · 反向{side}{kind}\n"
                f"平仓触发价：{px_info}（触发仅平仓，不反手开仓）")
    else:
        updated = previous_order is not None and previous_order.side == order.side
        title = "【模拟挂单更新】" if updated else "【模拟挂单信号】"
        text = (f"{title}{symbol} · {interval} · {side}{kind}\n"
                f"入场：{order.entry} | 止损：{order.sl}\n"
                f"止盈 1：{order.tp1} | 止盈 2：{order.tp2}")
        if updated:
            diffs = [
                f"{label} {getattr(previous_order, f)} → {getattr(order, f)}"
                for f, label in (("entry", "入场"), ("sl", "止损"), ("tp1", "止盈 1"), ("tp2", "止盈 2"))
                if getattr(previous_order, f) != getattr(order, f)
            ]
            if diffs:
                text += "\n变更：" + "；".join(diffs)
    if reason:
        text += f"\n理由：{reason[:1000]}"
    return text


def _send_feishu_order(url: str, symbol: str, interval: str, order, reason: str,
                       *, reverse_exit: bool = False, previous_order=None):
    _send_feishu_text(url, _format_feishu_order(symbol, interval, order, reason,
                                                reverse_exit=reverse_exit,
                                                previous_order=previous_order))


def _format_feishu_fill(symbol: str, interval: str, position, order_kind: str = "",
                        *, is_add: bool = False) -> str:
    side = "多单" if position.side == "buy" else "空单"
    kind = "（突破单）" if order_kind == "stop" else ("（限价单）" if order_kind == "limit" else "")
    title = "【模拟同向加仓成交】" if is_add else "【模拟挂单成交】"
    units = float(getattr(position, "units", 1.0) or 1.0)
    units_text = f"\n合并批次：{units:g}" if is_add else ""
    entry_label = "合并入场" if is_add else "成交入场"
    return (f"{title}{symbol} · {interval} · {side}{kind}\n"
            f"{entry_label}：{position.entry} | 止损：{position.sl}\n"
            f"止盈 1：{position.tp1} | 止盈 2：{position.tp2}{units_text}")


def _send_feishu_fill(url: str, symbol: str, interval: str, position,
                      order_kind: str = "", *, is_add: bool = False):
    _send_feishu_text(url, _format_feishu_fill(
        symbol, interval, position, order_kind, is_add=is_add
    ))


def _format_feishu_modify(symbol: str, interval: str, previous_position, position, reason: str = "") -> str:
    side = "多单" if position.side == "buy" else "空单"
    diffs = [
        f"{label} {getattr(previous_position, f)} → {getattr(position, f)}"
        for f, label in (("sl", "止损"), ("tp1", "止盈 1"), ("tp2", "止盈 2"))
        if getattr(previous_position, f) != getattr(position, f)
    ]
    tp1_note = f"{position.tp1}（已平半仓）" if position.half_closed else f"{position.tp1}"
    text = (f"【模拟修改止盈止损】{symbol} · {interval} · {side}\n"
            f"入场：{position.entry}\n"
            f"变更：{'；'.join(diffs)}\n"
            f"当前：止损 {position.sl} | 止盈 1：{tp1_note} | 止盈 2：{position.tp2}")
    if reason:
        text += f"\n理由：{reason[:1000]}"
    return text


def _send_feishu_modify(url: str, symbol: str, interval: str, previous_position, position, reason: str = ""):
    _send_feishu_text(url, _format_feishu_modify(symbol, interval, previous_position, position, reason))


def _format_feishu_exit(symbol: str, interval: str, position, outcome: str,
                        exit_px: float | None, net_R: float | None, *, half_exit: bool = False) -> str:
    side = "多单" if position.side == "buy" else "空单"
    if half_exit:
        return (f"【模拟半仓止盈提醒】{symbol} · {interval} · {side}\n"
                f"TP1 平半仓：{position.tp1} | 入场：{position.entry}\n"
                f"剩余半仓：止损 {position.sl} | TP2 {position.tp2}")
    r_text = f"{net_R:+.2f}R" if net_R is not None else "—"
    half_note = "（含 TP1 已平半仓）" if position.half_closed else ""
    px_text = f"{exit_px}" if exit_px is not None else "—"
    return (f"【模拟平仓提醒】{symbol} · {interval} · {side} · {outcome}\n"
            f"入场：{position.entry} | 平仓：{px_text}\n"
            f"净盈亏：{r_text}{half_note}")


def _send_feishu_exit(url: str, symbol: str, interval: str, position, outcome: str,
                      exit_px: float | None, net_R: float | None, *, half_exit: bool = False):
    _send_feishu_text(url, _format_feishu_exit(symbol, interval, position, outcome,
                                               exit_px, net_R, half_exit=half_exit))


def _send_feishu_batch(url: str, messages: list[str]):
    for text in messages:
        _send_feishu_text(url, text)


def _send_feishu_text(url: str, text: str) -> dict:
    if not url or not _FEISHU_URL.fullmatch(url):
        return {"ok": False, "error": "请先保存飞书 Webhook URL"}
    try:
        payload = {"msg_type": "text", "content": {"text": text}}
        req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                      headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        with build_opener(_NoRedirect()).open(req, timeout=5) as resp:
            result = json.load(resp)
        if not isinstance(result, dict) or result.get("code", result.get("StatusCode")) != 0:
            _LOG.warning("飞书机器人拒绝了通知，请检查机器人安全设置")
            return {"ok": False, "error": "飞书拒绝了消息，请检查机器人关键词、签名或 IP 白名单设置"}
        return {"ok": True}
    except Exception as exc:
        # 异常和响应正文可能包含 webhook，日志只记录错误类型。
        _LOG.warning("飞书通知发送失败：%s", type(exc).__name__)
        return {"ok": False, "error": "未能发送到飞书，请检查网络和 Webhook URL"}


def load_settings(path: Path | None = SETTINGS_FILE) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8")) if path else {}
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


DEFAULT_SOURCE = "binance_spot"
DEFAULT_MARKET_SOURCE = DEFAULT_SOURCE  # 新部署默认币安现货 XAUTUSDT，已有设置优先。
SOURCES = [(DEFAULT_SOURCE, "币安现货"), ("binance", "币安合约"), ("mt5", "MetaTrader 5 (MT5)"),
           ("tradingview", "TradingView")]
_SOURCE_NAMES = dict(SOURCES)
_FEEDS = {DEFAULT_SOURCE: SPOT, "binance": F, "mt5": MT5, "tradingview": TV}
_BINANCE_SOURCES = {DEFAULT_SOURCE, "binance"}
def _normalize_symbol(symbol: str, source: str) -> str | None:
    symbol = symbol.strip()
    if source == "tradingview":
        return TV.normalize_symbol(symbol)
    if source in _BINANCE_SOURCES:
        symbol = symbol.upper()
        pattern = r"[A-Z0-9]{3,20}"
    else:
        pattern = r"[A-Za-z0-9_.#&+/-]{1,64}"
    return symbol if re.fullmatch(pattern, symbol) else None


def _presets(source: str) -> list[str]:
    if source == 'mt5':
        return MT5.presets()
    return getattr(_FEEDS[source], "PRESETS", C.PRESET_SYMBOLS)


def saved_market(path: Path | None = SETTINGS_FILE) -> tuple[str, str, str]:
    """上次用的品种和周期；没有或不合法就用默认。"""
    s = load_settings(path)
    source = s.get("source")
    has_source = isinstance(source, str) and source in _FEEDS
    source = source if has_source else DEFAULT_MARKET_SOURCE
    stored_symbol = s.get("symbol") if has_source else None
    sym = _normalize_symbol(stored_symbol, source) if isinstance(stored_symbol, str) else None
    sym = sym or (MT5.PRESETS[0] if source == 'mt5' else _presets(source)[0])
    iv = s.get("interval", "15m")
    if not isinstance(iv, str) or iv not in C.TF_PAIR:
        iv = "15m"
    return sym, iv, source


class LiveEngine:
    # 周期标签和高周期行情提供器仍由 sim 进程共享，锁顺序：context → market → lock。
    _context_lock = threading.RLock()

    def __init__(self, symbol: str | None = None, interval: str = "15m",
                 settings_path: Path | None = SETTINGS_FILE, heat_cache: Path | None = HEAT.CACHE_FILE,
                 *, source: str = DEFAULT_SOURCE, instance_id: str | None = None):
        if instance_id is not None and not re.fullmatch(r'm[1-9][0-9]*', instance_id):
            raise ValueError('无效监控编号')
        self.instance_id = instance_id or 'default'
        self.on_mt5_resolved = None
        self._stop_event = threading.Event()
        self._threads = []
        self._capture_stream = None
        if instance_id:
            settings_path = None  # 多路设置由管理器统一持久化
        self.settings_path = settings_path       # None = 不存盘（测试用）
        self.symbol = symbol if symbol is not None else _presets(source)[0]
        self.source = source
        self._market_lock = threading.Lock()  # 切源与 AI 推进互斥；不会在持锁时等待行情
        self.interval = interval
        self.high_interval = C.TF_PAIR[interval] if instance_id else C.set_timeframe(interval)
        self.tf_sec = C.TF_SECONDS[interval]
        self.lock = threading.RLock()
        self.m15: pd.DataFrame | None = None
        self.h1: pd.DataFrame | None = None
        self.forming: dict | None = None
        self.forming_h1: dict | None = None
        self.price: float | None = None
        self.queue: collections.deque[int] = collections.deque()
        self.runner: EpisodeRunner | None = None
        self.ai: AIDecider | None = None
        self._plan_retry_index: int | None = None
        self.paused = False
        self.ai_busy = False
        self.ai_task = ""
        self.error = ""
        self.connectivity_failed = False
        self.orderflow_on = True                # 默认开启订单流/期权辅助
        self.heat_ai_on = True                  # 默认开启热力图/成交量辅助
        self.pyramid_add_enabled = True         # 默认开启持仓期间同向加仓
        self.feishu_webhook_url = ""
        self._restore_settings()                # 读回上次设置页存的值（没有就用默认）
        prefix = f'.heat_{instance_id}' if instance_id else '.heat'
        if instance_id and heat_cache:
            heat_cache = heat_cache.with_name(f'{prefix}_cache.jsonl')
        spot_cache = heat_cache.with_name(f'{prefix}_spot_cache.jsonl') if heat_cache else None
        self._heat_feeds = {"binance": HEAT.HeatFeed(cache_path=heat_cache),
                            DEFAULT_SOURCE: HEAT.HeatFeed(cache_path=spot_cache, feed=SPOT)}
        self.history: list[dict] = []          # 已结束的实盘局（新的在后）
        self.pending_labels: list[str] = []
        self.started = False
        # 流式：当前这次 AI 调用的思考/正文缓冲 + 历史段落（SSE 推给页面）
        self.stream_cond = threading.Condition(self.lock)
        self.stream_seq = 0
        self.stream_cur = {"id": 0, "reasoning": "", "content": "", "t": 0, "phase": "", "done": True}
        self.stream_log: list[dict] = []       # 过去几段，新的在后
        self.switch_req: dict | None = None     # 待处理的切换请求
        self._decision_requested = False
        self._order_window = None
        self._intrabar_fill = None
        self._last_action_time = None
        self._checkpoint_path = LIVE_EP_DIR / '.active.json.gz' if settings_path == SETTINGS_FILE else (
            settings_path.with_suffix('.active.json.gz') if settings_path else None)
        if instance_id:
            self._checkpoint_path = LIVE_EP_DIR / f'.active_{instance_id}.json.gz'
        self._offline_end = -1
        self._restored_id = None
        self._save_failed = False
        self._binance_sync_ts = 0.0
        self._binance_last_snapshot: dict | None = None
        self._last_binance_sync_error = ""
        self._binance_close_pending = False
        self._reenter_after_tp1 = False
        self._reentry_margin_usdt = None
        self._poll_wakeup = threading.Event()
        self._worker_wakeup = threading.Event()
        LIVE_EP_DIR.mkdir(parents=True, exist_ok=True)
        LIVE_CARDS_DIR.mkdir(parents=True, exist_ok=True)
        self._load_history()
        self._load_pending()      # 恢复上次没补完标签的局（重启不丢，B 修复）

    # ---------------- 启动 ----------------
    def import_single_checkpoint(self):
        """首次启用时让 m1 接手旧局；沿用原局号和已有动作 ID。"""
        if self.instance_id != 'm1':
            raise ValueError('单路存档只能导入首路')
        previous = LIVE_EP_DIR / '.active.json.gz'
        if previous.exists() and not self._checkpoint_path.exists():
            previous.replace(self._checkpoint_path)
        pending = LIVE_EP_DIR / '.pending_labels.json'
        if pending.exists() and not self._pending_file().exists():
            pending.replace(self._pending_file())
            self._load_pending()

    def _activate_context(self):
        self.high_interval = C.set_timeframe(self.interval)
        D.H1_PROVIDER = self._h1_provider

    def start(self):
        with self.lock:
            if self.started or self._stop_event.is_set():
                return
            self.started = True
            if self.instance_id == 'default':
                self._activate_context()
            for name, target in [('live-poll', self._poll_loop), ('market-snapshots', self._capture_loop),
                                 ('live-ai', self._worker_loop)]:
                thread = threading.Thread(target=target, name=f'{name}-{self.instance_id}', daemon=True)
                self._threads.append(thread)
                thread.start()

    def stop(self):
        """删除一路不作废其模拟局；已落盘的检查点、历史和经验卡都保留。"""
        self._stop_event.set()
        self._poll_wakeup.set()
        self._worker_wakeup.set()
        with self.stream_cond:
            self.started = False
            self.stream_cond.notify_all()
            stream = self._capture_stream
        if stream is not None:
            stream.stop()
        for feed in self._heat_feeds.values():
            feed.stop()
        deadline = time.monotonic() + 1
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(max(0, deadline - time.monotonic()))
        if self.runner is not None:
            try:
                with self.lock:
                    self._save_active()
            except Exception:
                _LOG.warning("停止前保存模拟局检查点失败", exc_info=True)

    @property
    def _feed(self):
        return _FEEDS[self.source]

    @property
    def heat(self):
        return self._heat_feeds.get(self.source)

    def _binance_execution_symbol(self) -> str | None:
        if getattr(self, "source", None) not in _BINANCE_SOURCES:
            return None
        symbol = str(getattr(self, "symbol", "") or "").upper()
        if not symbol:
            return None
        return symbol

    def _binance_execution_state(self) -> dict:
        symbol = self._binance_execution_symbol()
        if symbol is None:
            return {
                "active": False,
                "enabled": bool(BNB.BRIDGE.enabled),
                "configured": bool(BNB.BRIDGE.configured),
                "signal_source": self.source,
                "symbol": "",
            }
        data = BNB.BRIDGE.status(symbol)
        data["active"] = bool(data.get("enabled"))
        data["signal_source"] = self.source
        return data

    def _bootstrap(self):
        if self.source == 'mt5':
            actual = MT5.resolve(self.symbol)
            if self.on_mt5_resolved:
                self.on_mt5_resolved(self, actual)
            elif actual != self.symbol:
                with self.lock:
                    self.symbol = actual
                    if not self._save_settings():
                        raise RuntimeError('无法保存 MT5 实际品种名称')
        m, fm = self._feed.klines(self.symbol, self.interval, BOOT_M15)
        h, fh = self._feed.klines(self.symbol, self.high_interval, BOOT_H1)
        if len(m) < C.WARMUP_BARS or h.empty:
            raise RuntimeError(f"{self.symbol} 历史行情不足，等待至少 {C.WARMUP_BARS} 根主周期 K 线")
        m, h = F.add_indicators(m, self.interval), F.add_indicators(h, self.high_interval)
        price = fm["close"] if fm else float(m["close"].iloc[-1])
        bin_symbol = self._binance_execution_symbol()
        if bin_symbol:
            BNB.BRIDGE.set_market(bin_symbol)
        if self._stop_event.is_set():
            return
        if self.heat is not None:
            self.heat.start(self.symbol, price)
            if self._stop_event.is_set():
                self.heat.stop()
                return
            if self.heat.symbol != self.symbol:
                self.heat.set_symbol(self.symbol, price)
        with self.lock:
            if self._checkpoint_path and self._checkpoint_path.exists():
                try:
                    m = checkpoint.restore(self, self._checkpoint_path, m)
                    if self.runner is not None:
                        # 旧存档可能带 0 成本：统一按当前含费保本口径重算，且启用 AI 动态止盈。
                        self.runner.ai_managed_exit = True
                        self.runner.costs = ExecutionCosts(
                            commission=FEE_BREAKEVEN_RATE * 10000.0
                        )
                    self._restored_id = self.runner.episode_id
                except Exception as exc:
                    self.runner = self.ai = None
                    raise RuntimeError(f'恢复原模拟局失败，暂停开新局：{exc}') from exc
            self.m15, self.h1 = m, h
            self.forming, self.forming_h1 = fm, fh
            self.price = price
            self.error = ""
            self.connectivity_failed = False
        if bin_symbol and self.runner is not None:
            self._reconcile_binance_execution(force=True)
        if (bin_symbol and self.runner is not None and not self.runner.done
                and self.runner.state.position is not None):
            self._sync_binance_transition(None, False)
            pos = self.runner.state.position
            if self.runner.ep is not None:
                BNB.BRIDGE.enqueue(
                    "protect", self.runner.ep.episode_id,
                    side=pos.side, symbol=bin_symbol, price=self.price,
                    sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2,
                    half_closed=bool(pos.half_closed),
                    ai_managed_exit=True,
                )

    def _save_active(self):
        path = getattr(self, '_checkpoint_path', None)
        if not path:
            return
        self._save_failed = True
        if self.runner is None:
            path.unlink(missing_ok=True)
        else:
            checkpoint.write(path, checkpoint.snapshot(self))
        self._save_failed = False

    def replay_failed_entry(self, episode_id: str) -> dict:
        """在 AI 分析空闲时恢复失败挂单，避免决策并发覆盖刚恢复的本地状态。"""
        if not self._context_lock.acquire(timeout=0.25):
            return {"ok": False, "error": "AI 正在分析行情，请等待本轮结束后再恢复挂单"}
        try:
            return self._replay_failed_entry_locked(episode_id)
        finally:
            self._context_lock.release()

    def _replay_failed_entry_locked(self, episode_id: str) -> dict:
        """恢复当前未结束局被拒绝的入场挂单，并交给正常同步流程处理。"""
        bin_symbol = self._binance_execution_symbol()
        if not bin_symbol:
            return {"ok": False, "error": "当前市场未启用币安执行"}
        with self.lock:
            runner = self.runner
            if runner is None or runner.ep is None or runner.done:
                return {"ok": False, "error": "当前没有可恢复的实盘局"}
            if runner.ep.episode_id != episode_id:
                return {
                    "ok": False,
                    "error": f"当前局为 {runner.ep.episode_id}，不是 {episode_id}",
                }
            state = runner.state
            if state.position is not None or state.pending is not None:
                return {"ok": False, "error": "当前局已有持仓或挂单，不能重复恢复"}
            event = BNB.BRIDGE.failed_entry(episode_id, bin_symbol)
            if event is None:
                return {"ok": False, "error": "没有找到可恢复的失败入场记录"}
            try:
                order = Order(
                    kind=str(event["kind"]),
                    side=str(event["side"]),
                    entry=float(event["entry"]),
                    sl=float(event["sl"]),
                    tp1=float(event["tp1"]),
                    tp2=float(event["tp2"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                return {"ok": False, "error": f"失败入场记录不完整：{exc}"}
            state.pending = order
            self._save_active()

        queued = BNB.BRIDGE.enqueue(
            "entry", episode_id, side=order.side, symbol=bin_symbol,
            price=self.price, entry=order.entry, kind=order.kind,
            sl=order.sl, tp1=order.tp1, tp2=order.tp2,
            units=int(event.get("units") or 1),
            ai_managed_exit=bool(getattr(runner, "ai_managed_exit", False)),
        )
        if not queued:
            with self.lock:
                if self.runner is runner and state.pending == order:
                    state.pending = None
                    self._save_active()
            return {"ok": False, "error": "恢复挂单未能加入执行队列"}
        return {
            "ok": True,
            "episode_id": episode_id,
            "symbol": bin_symbol,
            "kind": order.kind,
            "side": order.side,
            "entry": order.entry,
        }

    def _h1_provider(self, m15_close_time: int, n: int | None):
        h = self.h1
        hi_sec = C.TF_SECONDS[self.high_interval]
        closed = h[h["time"] + hi_sec <= m15_close_time]
        if n:
            closed = closed.tail(n)
        return closed.reset_index(drop=True)

    # ---------------- 流式：AI 边想边推 ----------------
    def _open_stream(self, phase: str):
        """一根 K 线的决策开始：开一段新流（本段内的重试都并进来）。"""
        with self.stream_cond:
            self.stream_seq += 1
            self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "",
                               "t": int(time.time()), "phase": phase, "done": False}
            self.ai_busy = True
            self.ai_task = {
                "plan": "开局判周期",
                "manual": "手动模拟决策",
                "take_profit": "画动态止盈线",
            }.get(phase, "逐根决策")
            self.stream_cond.notify_all()

    def _make_sink(self, phase: str, try_idx: int = 0):
        """返回写入当前段的 sink。try_idx>0 表示本段内的重试，先插一个分隔标记。
        若还没开段（兼容直接调用），则补开一段。"""
        with self.stream_cond:
            if self._stop_event.is_set():
                raise InterruptedError('监控已停止')
            if self.stream_cur.get("done", True):
                self._open_stream_locked(phase)
            if try_idx > 0:
                sep = f"\n\n── 第 {try_idx + 1} 次（重挑，上次不合规）──\n"
                self.stream_cur["content"] += sep
                self.stream_cond.notify_all()

        def sink(piece: str, kind: str):
            with self.stream_cond:
                if self._stop_event.is_set():
                    raise InterruptedError('监控已停止')
                if kind == "reasoning":
                    self.stream_cur["reasoning"] += piece
                else:
                    self.stream_cur["content"] += piece
                self.stream_cond.notify_all()
        return sink

    def _open_stream_locked(self, phase: str):
        """已持 stream_cond 时开段。"""
        self.stream_seq += 1
        self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "",
                           "t": int(time.time()), "phase": phase, "done": False}
        self.ai_busy = True
        self.ai_task = {
            "plan": "开局判周期",
            "manual": "手动模拟决策",
            "take_profit": "画动态止盈线",
        }.get(phase, "逐根决策")
        self.stream_cond.notify_all()

    def _flush_stream(self):
        with self.stream_cond:
            cur = self.stream_cur
            cur["done"] = True
            if cur["reasoning"] or cur["content"]:
                self.stream_log.append(dict(cur))
                self.stream_log = self.stream_log[-STREAM_LOG_KEEP:]
            self.stream_cond.notify_all()

    def _capture_loop(self):
        try:
            self._capture_until_stopped()
        finally:
            if self._capture_stream is not None:
                self._capture_stream.stop()
                self._capture_stream = None

    def _capture_until_stopped(self):
        """网络与存储不占用 AI 线程；单线程拥有 stream，切换后丢弃旧请求。"""
        from microstructure import storage, tradeflow
        stream = active = None
        due = 0
        while not self._stop_event.is_set():
            try:
                with self.lock:
                    key = self.source, self.symbol, self.interval, self.orderflow_on, self.heat_ai_on
                    frame, price, heat = self.m15, self.price, self.heat
                source, symbol, interval, flow_on, heat_on = key
                if key != active:
                    if stream is not None:
                        stream.stop()
                        self._capture_stream = None
                    stream, active, due = None, key, 0
                if (source not in _BINANCE_SOURCES or not (flow_on or heat_on) or
                        frame is None or price is None or time.monotonic() < due):
                    self._stop_event.wait(1)
                    continue
                due = time.monotonic() + 30
                data = {}
                if flow_on:
                    if stream is None:
                        try:
                            from microstructure.stream import MarketStream
                            stream = MarketStream(symbol, spot=source == DEFAULT_SOURCE)
                            with self.lock:
                                self._capture_stream = stream
                                if self._stop_event.is_set():
                                    return
                                stream.start()
                        except Exception:
                            stream = None
                            _LOG.exception('实时深度不可用，保留K线成交数据')
                    try:
                        data['options'] = OF.snapshot_data(symbol, interval)
                    except Exception:
                        _LOG.exception('衍生品数据不可用')
                    if self._stop_event.is_set():
                        return
                    try:
                        minutes, _ = _FEEDS[source].klines(symbol, '1m', 180)
                        data['flow'] = tradeflow.features(minutes, '1m')
                    except Exception:
                        _LOG.exception('分钟成交数据不可用')
                    if stream is not None:
                        data['book'] = stream.snapshot()
                if heat_on and heat is not None and heat.symbol == symbol:
                    try:
                        atr = float(frame['atr'].iloc[-1])
                        profile = heat.profile_data(price, atr)
                        profile['text'] = '\n'.join(filter(None, [heat.ai_text(price, atr), profile.get('text')]))
                        data['profile'] = profile
                    except Exception:
                        _LOG.exception('成交分布不可用')
                if data and not self._stop_event.is_set() and key == (self.source, self.symbol, self.interval, self.orderflow_on, self.heat_ai_on):
                    storage.save(source, symbol, interval, time.time_ns() // 1000000, data)
            except Exception:
                _LOG.exception('市场快照采集失败')
                self._stop_event.wait(5)

    def _market_context(self, frame):
        from microstructure import context, tradeflow
        if self.source not in _BINANCE_SOURCES or not (self.orderflow_on or self.heat_ai_on):
            return {}
        period = C.TF_SECONDS[self.interval]
        close = int(frame['time'].iloc[-1]) + period
        # 补跑积压K线绝不能带入现在的盘口。最新一根则按实际决策时刻取数。
        now = time.time_ns() // 1000000
        cutoff = now if close <= now / 1000 < close + period else close * 1000
        data = context.at_close(self.source, self.symbol, self.interval, cutoff, period,
                                flow=self.orderflow_on, heat=self.heat_ai_on)
        if self.orderflow_on:
            tf_flow = tradeflow.features(frame, self.interval)
            if tf_flow.get('available'):
                cur_flow = data.get('flow') or {}
                if not cur_flow.get('available'):
                    if not data:
                        data = dict(source=self.source, symbol=self.symbol, interval=self.interval,
                                    available_ms=close * 1000, age_s=(cutoff - close * 1000) // 1000)
                    data['flow'] = tf_flow
                elif cur_flow.get('interval') != self.interval:
                    merged = dict(cur_flow)
                    merged['text'] = '\n'.join(filter(None, [cur_flow.get('text', ''),
                                                             f"当前周期{self.interval}：{tf_flow['text']}"]))
                    if tf_flow.get('divergence') is not None:
                        merged['divergence'] = tf_flow['divergence']
                    data['flow'] = merged
        return data

    def stream_events(self):
        """SSE 生成器：先发快照，再按片段推增量。只比较长度，不排队，断线重连也不会乱。"""
        def ev(name, data):
            return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self.stream_cond:
            log = [dict(x) for x in self.stream_log[-6:]]
            cur = dict(self.stream_cur)
        yield ev("snapshot", {"log": log, "cur": cur})
        cid, r_len, c_len, done = cur["id"], len(cur["reasoning"]), len(cur["content"]), cur["done"]
        idle = 0
        while not self._stop_event.is_set():
            with self.stream_cond:
                self.stream_cond.wait(timeout=1.0)
                if self._stop_event.is_set():
                    return
                cur = dict(self.stream_cur)
            if cur["id"] != cid:
                yield ev("start", cur)
                cid, r_len, c_len, done = cur["id"], len(cur["reasoning"]), len(cur["content"]), cur["done"]
                idle = 0
                continue
            out = {}
            if len(cur["reasoning"]) > r_len:
                out["reasoning"] = cur["reasoning"][r_len:]; r_len = len(cur["reasoning"])
            if len(cur["content"]) > c_len:
                out["content"] = cur["content"][c_len:]; c_len = len(cur["content"])
            if out:
                out["id"] = cid
                yield ev("delta", out)
                idle = 0
            if cur["done"] and not done:
                done = True
                yield ev("end", {"id": cid})
            idle += 1
            if idle >= 15:
                idle = 0
                yield ": ping\n\n"

    # ---------------- 行情轮询 ----------------
    def _poll_market(self, h1_tick: int) -> int:
        m, fm = self._feed.klines(self.symbol, self.interval, 8)
        with self.lock:
            previous = self.m15
        last_t = int(previous["time"].iloc[-1])
        fresh = m[m["time"] > last_t]
        if len(fresh) and int(fresh["time"].iloc[0]) - last_t > self.tf_sec:
            m, fm = self._feed.klines(self.symbol, self.interval, 200)
            fresh = m[m["time"] > last_t]
        updated = previous
        if len(fresh):
            if self.source in ('binance', 'binance_spot') and any(
                    int(t) != last_t + i * self.tf_sec for i, t in enumerate(fresh.time, 1)):
                raise RuntimeError('行情存在缺口，保留当前模拟局并等待补齐')
            base = previous.drop(columns=['atr', 'ema20', 'close_time'], errors='ignore')
            updated = F.add_indicators(pd.concat([base, fresh], ignore_index=True), self.interval)
        refresh_high = len(fresh) > 0 or h1_tick <= 0
        if refresh_high:
            h, fh = self._feed.klines(self.symbol, self.high_interval, BOOT_H1)
            if h.empty:
                raise RuntimeError("大周期无已收盘 K 线")
            h = F.add_indicators(h, self.high_interval)
            h1_tick = 2 if self.source == "tradingview" else 20
        price = fm["close"] if fm else float(updated["close"].iloc[-1])
        # 指标和大周期成功后才一起提交主图游标与决策队列，失败留待下轮补抓。
        with self.lock:
            self.m15, self.forming, self.price = updated, fm, price
            if getattr(self, '_order_window', None) is not None and fm:
                self._observe_after_order(fm)
            if getattr(self, '_intrabar_fill', None) is not None and fm:
                self._observe_window(self._intrabar_fill, fm)
            if refresh_high:
                self.h1, self.forming_h1 = h, fh
            self.queue.extend(range(len(previous), len(updated)))
            self.error = ""
            self.connectivity_failed = False
        wakeup = getattr(self, '_worker_wakeup', None)
        if wakeup is not None:
            wakeup.set()
        if len(fresh):
            self._check_labels()
        return h1_tick - 1

    def _poll_loop(self):
        h1_tick = 0
        while not self._stop_event.is_set():
            self._poll_wakeup.clear()
            try:
                self._apply_switch()
                if self.m15 is None:
                    self._bootstrap()
                    h1_tick = 2 if self.source == "tradingview" else 20
                    continue
                h1_tick = self._poll_market(h1_tick)
            except Exception as e:
                name = _SOURCE_NAMES[self.source]
                with self.lock:
                    self.error = f"{name}行情获取失败：{e}"
                    self.connectivity_failed = (
                        (self.source == "binance" and isinstance(e, F.FeedUnavailable))
                        or (self.source == "tradingview" and isinstance(e, TV.FeedUnavailable))
                    )
            delay = 15 if self.source == "tradingview" else (5 if self.m15 is None else POLL_SEC)
            self._poll_wakeup.wait(delay)

    # ---------------- AI 决策线程 ----------------
    def _worker_loop(self):
        while not self._stop_event.is_set():
            try:
                if not self._context_lock.acquire(timeout=.25):
                    continue
                try:
                    if self._stop_event.is_set():
                        return
                    self._activate_context()
                    wakeup = getattr(self, '_worker_wakeup', None)
                    if wakeup is not None:
                        wakeup.clear()
                    with self._market_lock:
                        delay = self._worker_step()
                finally:
                    self._context_lock.release()
                if delay and not self._stop_event.is_set():
                    wakeup = getattr(self, '_worker_wakeup', None)
                    if wakeup is not None:
                        wakeup.wait(delay)
                    else:
                        self._stop_event.wait(delay)
            except Exception as e:
                self._set_busy(False)
                if self._stop_event.is_set():
                    return
                self.error = f"AI 调用出错，20 秒后重试：{e}"
                traceback.print_exc()
                self._stop_event.wait(20)

    def _worker_step(self):
        if self.m15 is None or self.switch_req:
            return 1
        self._reconcile_binance_execution()
        if getattr(self, '_save_failed', False):
            with self.lock:
                self._save_active()
        if (self.runner is not None and self.runner.done
                and getattr(self, "_binance_close_pending", False)):
            return 1.0
        if self.paused:
            self._decision_requested = False
            return 1
        if self.runner is None or self.runner.done:
            reenter = bool(getattr(self, "_reenter_after_tp1", False)
                           and self.runner is not None and self.runner.done)
            previous_plan = self.runner.plan if (reenter and self.runner is not None) else None
            if self.runner is not None and self.runner.done:
                self._finalize(self.runner)
            if reenter and previous_plan is not None and self.m15 is not None:
                self._reenter_after_tp1 = False
                self._new_reentry_episode(self.m15, previous_plan)
                self._force_reentry_decide(self.m15)
            else:
                self._reenter_after_tp1 = False
                self._reentry_margin_usdt = None
                self._new_episode()
            return 0
        with self.lock:
            if len(self.queue) > MAX_CATCHUP:
                self._offline_end = self.queue[-1]
            j = self.queue[0] if self.queue else None
            df = self.m15
        if j is None:
            tp_delay = self._check_ai_tp_crossing(df)
            if tp_delay is not None:
                return tp_delay
            if self._check_live_execution(df):
                return 0
            if not self._decision_requested:
                return 0.5
            self._decision_requested = False
            self._decide_latest_close(df)
            return 0
        self._set_busy(True, self._task_name())
        previous_order = (dataclasses.replace(self.runner.state.pending)
                          if self.runner.state.pending is not None else None)
        previous_position = (dataclasses.replace(self.runner.state.position)
                             if self.runner.state.position is not None else None)
        previous_done = self.runner.done
        previous_half_closed = bool(previous_position and previous_position.half_closed)
        bar_t = int(df['time'].iloc[j])
        with self.lock:
            intrabar_fill = getattr(self, '_intrabar_fill', None)
            already_filled = intrabar_fill is not None and intrabar_fill['time'] == bar_t
            if already_filled:
                execution_bar = self._observe_window(intrabar_fill, df.iloc[j])
            else:
                execution_bar = self._observe_after_order(df.iloc[j]) if self._order_window else None
        passive = j <= getattr(self, '_offline_end', -1)
        self.runner.feed(df, j, execution_bar=execution_bar, passive=passive,
                         already_filled=already_filled)
        with self.lock:
            self._order_window = None
            if getattr(self, '_intrabar_fill', None) is not None and self._intrabar_fill['time'] <= bar_t:
                self._intrabar_fill = None
            ep = self.runner.ep
            if ep and ep.steps and ep.steps[-1].get('bar_index') == j and 'decision' in ep.steps[-1]:
                self._last_action_time = int(df['time'].iloc[j])
            if self.queue and self.queue[0] == j:
                self.queue.popleft()
            self._save_active()
        self._set_busy(False)
        if not passive:
            self._notify_step_events(
                previous_order=previous_order,
                previous_position=previous_position,
                previous_done=previous_done,
                previous_half_closed=previous_half_closed,
                bar_close=float(df['close'].iloc[j]),
            )
        else:
            self._sync_binance_transition(previous_position, previous_done, previous_order)
        return 0

    def _dispatch_feishu(self, messages: list[str], name: str = "feishu-notify"):
        if getattr(self, '_stop_event', None) and self._stop_event.is_set():
            return
        url = self.feishu_webhook_url
        if url and messages:
            threading.Thread(target=_send_feishu_batch, name=name, daemon=True,
                             args=(url, list(messages))).start()

    def _build_order_msg(self, previous_order) -> str | None:
        r = self.runner
        if r is None:
            return None
        order = r.state.pending
        if order is not None and order != previous_order:
            pos = r.state.position
            reverse_exit = pos is not None and order.side != pos.side
            last_step = r.ep.steps[-1] if (r.ep and r.ep.steps) else {}
            decision = last_step.get("decision") or {}
            return _format_feishu_order(
                self.symbol, self.interval, dataclasses.replace(order),
                decision.get("reason") or "",
                reverse_exit=reverse_exit,
                previous_order=previous_order,
            )
        return None

    def _build_fill_msg(self, previous_position, previous_order=None) -> str | None:
        r = self.runner
        if r is None or r.state.position is None:
            return None
        added = False
        if previous_position is not None:
            added = (float(getattr(r.state.position, "units", 1.0) or 1.0)
                     > float(getattr(previous_position, "units", 1.0) or 1.0))
            if not added:
                return None
        order_kind = previous_order.kind if previous_order is not None else ""
        return _format_feishu_fill(
            self.symbol, self.interval, dataclasses.replace(r.state.position),
            order_kind, is_add=added,
        )

    def _build_modify_msg(self, previous_position) -> str | None:
        r = self.runner
        if r is None or previous_position is None or r.state.position is None:
            return None
        pos = r.state.position
        if pos.side != previous_position.side or pos.entry != previous_position.entry:
            return None
        if not any(getattr(previous_position, f) != getattr(pos, f) for f in ("sl", "tp1", "tp2")):
            return None
        last_step = r.ep.steps[-1] if (r.ep and r.ep.steps) else {}
        decision = last_step.get("decision") or {}
        reason = (decision.get("reason") or "") if decision.get("action") == "modify" else ""
        return _format_feishu_modify(
            self.symbol, self.interval, previous_position, dataclasses.replace(pos), reason
        )

    def _build_exit_msg(self, previous_done: bool, previous_half_closed: bool, bar_close: float) -> str | None:
        r = self.runner
        if r is None or r.state.position is None:
            return None
        pos = dataclasses.replace(r.state.position)
        if r.done and not previous_done and r.ep is not None and r.ep.result_R is not None:
            last_step = r.ep.steps[-1] if r.ep.steps else {}
            last_dec = last_step.get("decision") or {}
            last_ex = last_step.get("extra") or {}
            exit_px = last_ex.get("exit") if last_dec.get("action") == "auto_exit" else bar_close
            outcome = r.ep.outcome or "平仓"
            net_R = r.ep.net_R if r.ep.net_R is not None else r.ep.result_R
            return _format_feishu_exit(self.symbol, self.interval, pos, outcome, exit_px, net_R)
        if not r.done and pos.half_closed and not previous_half_closed:
            return _format_feishu_exit(
                self.symbol, self.interval, pos, "TP1半仓止盈", pos.tp1, None, half_exit=True
            )
        return None

    def _notify_step_events(self, previous_order, previous_position,
                            previous_done: bool, previous_half_closed: bool, bar_close: float):
        # 按单根 K 线真实发生顺序推送：成交 → 半仓/平仓 → 修改止盈止损 → 新挂单/更新挂单
        r = self.runner
        if (r is not None and r.done and not previous_done and r.ep is not None
                and r.ep.outcome == "止盈" and self._binance_execution_active()):
            try:
                status = BNB.BRIDGE.status(self._binance_execution_symbol())
                self._reentry_margin_usdt = (
                    status.get("effective_margin_usdt")
                    or status.get("planned_margin_usdt")
                    or status.get("margin_usdt")
                )
            except Exception:
                self._reentry_margin_usdt = None
            self._reenter_after_tp1 = True
        self._sync_binance_transition(previous_position, previous_done, previous_order)
        msgs = [
            m for m in (
                self._build_fill_msg(previous_position, previous_order),
                self._build_exit_msg(previous_done, previous_half_closed, bar_close),
                self._build_modify_msg(previous_position),
                self._build_order_msg(previous_order),
            ) if m
        ]
        self._dispatch_feishu(msgs)

    def _sync_binance_transition(self, previous_position, previous_done: bool,
                                 previous_order=None):
        """币安 K 线驱动策略，策略状态变化时同步到币安模拟盘。"""
        bin_symbol = self._binance_execution_symbol()
        r = self.runner
        if bin_symbol is None or r is None or r.ep is None:
            return
        pos = r.state.position
        current_pending = r.state.pending
        pending = current_pending
        if pending is not None and pos is not None:
            if pending.side != pos.side or pos.half_closed:
                pending = None
        eid = r.ep.episode_id
        ai_exit = bool(getattr(r, "ai_managed_exit", False))
        had = previous_position is not None
        has = pos is not None
        opened = not had and has
        prev_units = float(getattr(previous_position, "units", 1.0) or 1.0) if had else 0.0
        pos_units = float(getattr(pos, "units", 1.0) or 1.0) if has else 0.0
        units_added = had and has and pos_units > prev_units + 1e-9
        pending_units = int(round(pos_units + 1.0)) if (pending is not None and has) else None
        if pending is not None:
            extra = {}
            if getattr(self, "_reentry_margin_usdt", None):
                extra["margin_usdt"] = float(self._reentry_margin_usdt)
                extra["wait_only"] = True
            BNB.BRIDGE.enqueue(
                "entry", eid, side=pending.side, symbol=bin_symbol,
                price=self.price, entry=pending.entry, kind=pending.kind,
                sl=pending.sl, tp1=pending.tp1, tp2=pending.tp2,
                units=pending_units,
                ai_managed_exit=ai_exit,
                **extra,
            )
        elif (previous_order is not None and pending is None
              and not opened and not units_added
              and (not has or previous_order.side == pos.side)):
            cancel_units = int(round(pos_units + 1.0)) if has else None
            BNB.BRIDGE.enqueue(
                "cancel_entry", eid, side=previous_order.side, symbol=bin_symbol,
                price=self.price, entry=previous_order.entry, kind=previous_order.kind,
                sl=previous_order.sl, tp1=previous_order.tp1, tp2=previous_order.tp2,
                units=cancel_units,
                ai_managed_exit=ai_exit,
            )
        if opened:
            BNB.BRIDGE.enqueue(
                "open", eid, side=pos.side, symbol=bin_symbol, price=self.price,
                sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2,
                ai_tp=float(getattr(pos, "ai_tp", 0.0) or 0.0),
                half_closed=bool(pos.half_closed),
                ai_managed_exit=ai_exit,
            )
            for unit in range(2, int(round(pos_units)) + 1):
                BNB.BRIDGE.enqueue(
                    "add", eid, side=pos.side, symbol=bin_symbol, price=self.price,
                    sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2,
                    ai_tp=float(getattr(pos, "ai_tp", 0.0) or 0.0),
                    half_closed=bool(pos.half_closed), units=unit,
                    ai_managed_exit=ai_exit,
                )
        elif units_added:
            for unit in range(int(round(prev_units)) + 1, int(round(pos_units)) + 1):
                BNB.BRIDGE.enqueue(
                    "add", eid, side=pos.side, symbol=bin_symbol, price=self.price,
                    sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2,
                    ai_tp=float(getattr(pos, "ai_tp", 0.0) or 0.0),
                    half_closed=bool(pos.half_closed), units=unit,
                    ai_managed_exit=ai_exit,
                )
        half_event = (
            has and pos.half_closed and (not had or not previous_position.half_closed)
        )
        if half_event:
            BNB.BRIDGE.enqueue(
                "half", eid, side=pos.side, symbol=bin_symbol, price=self.price,
                sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2, half_closed=True,
                ai_tp=float(getattr(pos, "ai_tp", 0.0) or 0.0),
                ai_managed_exit=ai_exit,
            )
        modified = (
            has and had and not r.done and not opened and not half_event
            and any(
                getattr(pos, field) != getattr(previous_position, field)
                for field in ("sl", "tp1", "tp2", "ai_tp")
            )
        )
        if modified:
            BNB.BRIDGE.enqueue(
                "protect", eid, side=pos.side, symbol=bin_symbol, price=self.price,
                sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2,
                ai_tp=float(getattr(pos, "ai_tp", 0.0) or 0.0),
                half_closed=bool(pos.half_closed),
                ai_managed_exit=ai_exit,
            )
        if has and r.done and not previous_done:
            BNB.BRIDGE.enqueue("close", eid, side=pos.side, symbol=bin_symbol, price=self.price,
                               ai_managed_exit=ai_exit)
        elif had and not has:
            BNB.BRIDGE.enqueue("close", eid, side=previous_position.side,
                               symbol=bin_symbol, price=self.price,
                               ai_managed_exit=ai_exit)

    def _binance_execution_active(self) -> bool:
        return bool(
            self._binance_execution_symbol() and BNB.BRIDGE.enabled
            and BNB.BRIDGE.configured
        )

    def _binance_entry_fill_gate(self, order, is_add: bool) -> bool:
        """实盘不允许本地按 K 线直接撮合，成交统一由币安真实持仓对账回写。"""
        return not self._binance_execution_active()

    @staticmethod
    def _infer_exchange_outcome(pos, exit_px: float) -> str:
        if pos.side == "buy":
            if exit_px <= pos.sl + 1e-9:
                return "止损"
            if getattr(pos, "ai_tp", 0.0) and exit_px >= pos.ai_tp - 1e-9:
                return "AI动态止盈"
            if exit_px >= pos.tp2 - 1e-9:
                return "止盈"
        else:
            if exit_px >= pos.sl - 1e-9:
                return "止损"
            if getattr(pos, "ai_tp", 0.0) and exit_px <= pos.ai_tp + 1e-9:
                return "AI动态止盈"
            if exit_px <= pos.tp2 + 1e-9:
                return "止盈"
        return "交易所已平仓"

    def _reconcile_binance_execution(self, *, force: bool = False) -> bool:
        """定期用币安真实持仓校准本地引擎：确认成交、回滚拒单/幽灵仓、同步交易所平仓。"""
        bin_symbol = self._binance_execution_symbol()
        if not bin_symbol or not BNB.BRIDGE.enabled or not BNB.BRIDGE.configured:
            return False
        r = self.runner
        if r is None or r.ep is None:
            return False
        now = time.monotonic()
        if not force and now - getattr(self, "_binance_sync_ts", 0.0) < 1.0:
            return False
        with self.lock:
            st = r.state
            active_state = st.pending is not None or st.position is not None or r.done
        if not force and not active_state:
            return False
        self._binance_sync_ts = now
        episode_id = r.ep.episode_id
        try:
            snap = BNB.BRIDGE.execution_snapshot(
                episode_id, bin_symbol, check_entry_order=True,
            )
        except Exception as exc:
            _LOG.warning("币安仓位对账失败：%s", exc)
            return False
        self._binance_last_snapshot = snap
        if not snap.get("ok"):
            err = str(snap.get("error") or "")
            if err and err != getattr(self, "_last_binance_sync_error", ""):
                self._last_binance_sync_error = err
                _LOG.warning("币安仓位对账暂不可用：%s", err)
            return False
        self._last_binance_sync_error = ""
        position = snap.get("position")
        exchange_side = str((position or {}).get("side") or "")
        episode = snap.get("episode") or {}
        if r.done:
            if position is None:
                self._binance_close_pending = False
                return False
            self._binance_close_pending = True
            if episode.get("opened") and not episode.get("flat"):
                if self.runner is r and r.ep is not None:
                    BNB.BRIDGE.enqueue(
                        "close", episode_id, side=exchange_side,
                        symbol=bin_symbol, price=self.price,
                        ai_managed_exit=bool(getattr(r, "ai_managed_exit", False)),
                    )
            else:
                self.error = "币安仍有持仓但本局已结束，已暂停开新局，请人工检查"
            return False
        self._binance_close_pending = False

        with self.lock:
            if self.runner is not r or r.ep is None or r.ep.episode_id != episode_id:
                return False
            previous_order = (dataclasses.replace(r.state.pending)
                              if r.state.pending is not None else None)
            previous_position = (dataclasses.replace(r.state.position)
                                 if r.state.position is not None else None)
            previous_done = r.done
            previous_half_closed = bool(previous_position and previous_position.half_closed)
            st = r.state
            pos, pending = st.position, st.pending
            df = self.m15
            bar = self.forming if self.forming is not None else (
                df.iloc[-1] if df is not None and len(df) else None
            )
            bar_index = int(len(df) - 1) if df is not None and len(df) else 0
            changed = False
            if pos is None and pending is not None:
                if position is not None:
                    if exchange_side == pending.side:
                        changed = r.adopt_live_position(
                            side=exchange_side,
                            entry=float(position.get("avg_px") or pending.entry),
                            sl=float(episode.get("sl") or pending.sl),
                            tp1=float(episode.get("tp1") or pending.tp1),
                            tp2=float(episode.get("tp2") or pending.tp2),
                            units=float(snap.get("entry_target_units") or 1.0),
                            j=bar_index if bar is not None else None,
                            bar=bar,
                        )
                    else:
                        self.error = (
                            f"币安实际持仓方向 {exchange_side} 与本地挂单方向 {pending.side} 不一致"
                        )
                elif snap.get("entry_closed"):
                    exit_px = None
                    try:
                        raw_exit = snap.get("entry_close_price")
                        if raw_exit is not None:
                            exit_px = float(raw_exit)
                    except (TypeError, ValueError):
                        exit_px = None
                    if exit_px is None:
                        latest_exit = snap.get("latest_exit") or {}
                        latest_result = latest_exit.get("result") or {}
                        try:
                            parsed = float(
                                latest_result.get("avg_px")
                                or latest_result.get("avgPrice")
                                or 0
                            )
                            if parsed > 0:
                                exit_px = parsed
                        except (TypeError, ValueError):
                            pass
                    if exit_px is None:
                        exit_px = float(
                            bar["close"] if bar is not None
                            else (
                                self.price if self.price is not None
                                else pending.entry
                            )
                        )
                    if bar is None:
                        bar = {
                            "time": int(time.time()), "open": exit_px,
                            "high": exit_px, "low": exit_px, "close": exit_px,
                        }
                    close_reason = str(snap.get("entry_close_reason") or "")
                    outcome = (
                        "成交后紧急平仓"
                        if close_reason == "emergency_close"
                        else "成交后交易所平仓"
                    )
                    changed = r.finish_live_entry_closed(
                        bar_index, bar, exit_px, outcome=outcome,
                    )
                    if changed:
                        _LOG.warning(
                            "币安入场挂单成交后已平仓，已结束本地局 %s（%s）",
                            episode_id, close_reason or outcome,
                        )
                elif snap.get("entry_rejected"):
                    reason = str(snap.get("reject_reason") or "币安拒单")
                    changed = r.rollback_live_pending(
                        bar_index if bar is not None else None, bar,
                        reason=f"币安拒绝或撤销挂单：{reason}；已回滚本地挂单",
                    )
                    if changed:
                        _LOG.warning("币安拒单，已回滚本地挂单 %s：%s", episode_id, reason)
            elif pos is None and pending is None:
                if (position is None and snap.get("entry_closed")
                        and episode.get("opened")):
                    exit_px = None
                    try:
                        raw_exit = snap.get("entry_close_price")
                        if raw_exit is not None:
                            exit_px = float(raw_exit)
                    except (TypeError, ValueError):
                        exit_px = None
                    if exit_px is None:
                        latest_exit = snap.get("latest_exit") or {}
                        latest_result = latest_exit.get("result") or {}
                        try:
                            parsed = float(
                                latest_result.get("avg_px")
                                or latest_result.get("avgPrice")
                                or 0
                            )
                            if parsed > 0:
                                exit_px = parsed
                        except (TypeError, ValueError):
                            pass
                    if exit_px is None:
                        exit_px = float(
                            bar["close"] if bar is not None
                            else (
                                self.price if self.price is not None
                                else (episode.get("entry_price") or 1.0)
                            )
                        )
                    if bar is None:
                        bar = {
                            "time": int(time.time()), "open": exit_px,
                            "high": exit_px, "low": exit_px, "close": exit_px,
                        }
                    close_reason = str(snap.get("entry_close_reason") or "")
                    outcome = (
                        "成交后紧急平仓"
                        if close_reason == "emergency_close"
                        else "成交后交易所平仓"
                    )
                    changed = r.finish_live_entry_closed(
                        bar_index, bar, exit_px, outcome=outcome,
                    )
                    if changed:
                        _LOG.warning(
                            "币安本局已成交后平仓，已结束本地空仓局 %s（%s）",
                            episode_id, close_reason or outcome,
                        )
                elif (position is not None and episode.get("opened")
                        and not episode.get("flat")
                        and exchange_side in {"buy", "sell"}
                        and episode.get("sl") is not None
                        and episode.get("tp1") is not None
                        and episode.get("tp2") is not None):
                    try:
                        changed = r.adopt_live_position(
                            side=exchange_side,
                            entry=float(
                                position.get("avg_px")
                                or episode.get("entry_price")
                                or 0
                            ),
                            sl=float(episode["sl"]),
                            tp1=float(episode["tp1"]),
                            tp2=float(episode["tp2"]),
                            units=float(snap.get("episode_units") or 1.0),
                            j=bar_index if bar is not None else None,
                            bar=bar,
                        )
                    except (TypeError, ValueError):
                        changed = False
            elif pos is not None:
                if position is None:
                    if episode.get("opened"):
                        exit_px = float(
                            bar["close"] if bar is not None
                            else (self.price if self.price is not None else pos.entry)
                        )
                        latest_exit = snap.get("latest_exit") or {}
                        latest_result = latest_exit.get("result") or {}
                        if (latest_exit.get("action") == "close"
                                and latest_result.get("avg_px") is not None):
                            try:
                                exit_px = float(latest_result["avg_px"])
                            except (TypeError, ValueError):
                                pass
                        outcome = self._infer_exchange_outcome(pos, exit_px)
                        if bar is None:
                            bar = {
                                "time": int(time.time()), "open": exit_px,
                                "high": exit_px, "low": exit_px, "close": exit_px,
                            }
                        changed = r.finish_live_exchange(
                            bar_index, bar, exit_px, outcome=outcome,
                        )
                        if changed:
                            _LOG.warning(
                                "币安实际已无持仓，已结束本地持仓 %s（%s）",
                                episode_id, outcome,
                            )
                    elif not episode.get("opened"):
                        changed = r.abort_live_phantom(
                            bar_index if bar is not None else None, bar,
                            reason="币安无持仓且本局未实际开仓，已回滚本地幽灵持仓",
                        )
                        if changed:
                            _LOG.warning("检测到未确认成交的本地幽灵持仓 %s，已回滚", episode_id)
                elif exchange_side != pos.side:
                    self.error = (
                        f"币安实际持仓方向 {exchange_side} 与本地持仓 {pos.side} 不一致，请人工检查"
                    )
                else:
                    try:
                        qty = float(position.get("quantity") or 0)
                        open_qty = float(snap.get("open_quantity") or 0)
                    except (TypeError, ValueError):
                        qty, open_qty = 0.0, 0.0
                    exchange_half = bool(episode.get("half_closed"))
                    if (not exchange_half and open_qty > 0 and qty > 0
                            and qty <= open_qty * 0.6 + 1e-12):
                        exchange_half = True
                    if exchange_half and not pos.half_closed:
                        changed = r.sync_live_half_closed(bar=bar)
                    try:
                        episode_units = float(snap.get("episode_units") or 0)
                    except (TypeError, ValueError):
                        episode_units = 0.0
                    if (not changed
                            and episode_units > float(pos.units or 1.0) + 1e-9
                            and episode_units > 0):
                        changed = r.adopt_live_position(
                            side=exchange_side,
                            entry=float(position.get("avg_px") or pos.entry),
                            sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2,
                            units=episode_units,
                            j=bar_index if bar is not None else None,
                            bar=bar,
                        )
                    elif (not changed and pending is not None
                          and pending.side == pos.side and not pos.half_closed):
                        try:
                            base = snap.get("entry_base_quantity")
                            filled_add = (
                                snap.get("entry_is_add") and base is not None
                                and qty > float(base) + 1e-9
                            )
                        except (TypeError, ValueError):
                            filled_add = False
                        if filled_add:
                            changed = r.adopt_live_position(
                                side=exchange_side,
                                entry=float(position.get("avg_px") or pending.entry),
                                sl=pos.sl, tp1=pos.tp1, tp2=pos.tp2,
                                units=float(
                                    snap.get("entry_target_units")
                                    or (float(pos.units or 1.0) + 1.0)
                                ),
                                j=bar_index if bar is not None else None,
                                bar=bar,
                            )
                        elif snap.get("entry_rejected"):
                            reason = str(snap.get("reject_reason") or "币安拒单")
                            changed = r.rollback_live_pending(
                                bar_index if bar is not None else None, bar,
                                reason=f"币安拒绝或撤销加仓挂单：{reason}；已回滚本地挂单",
                            )
            if changed:
                self._save_active()
        if changed:
            self._notify_step_events(
                previous_order=previous_order,
                previous_position=previous_position,
                previous_done=previous_done,
                previous_half_closed=previous_half_closed,
                bar_close=float(
                    self.price if self.price is not None
                    else (bar["close"] if bar is not None else 0.0)
                ),
            )
        return changed

    def _notify_order(self, previous_order):
        msg = self._build_order_msg(previous_order)
        if msg:
            self._dispatch_feishu([msg], name="feishu-notify")

    def _notify_fill(self, previous_position, previous_order=None):
        msg = self._build_fill_msg(previous_position, previous_order)
        if msg:
            self._dispatch_feishu([msg], name="feishu-fill-notify")

    def _notify_modify(self, previous_position):
        msg = self._build_modify_msg(previous_position)
        if msg:
            self._dispatch_feishu([msg], name="feishu-modify-notify")

    def _notify_exit(self, previous_done: bool, previous_half_closed: bool, bar_close: float):
        msg = self._build_exit_msg(previous_done, previous_half_closed, bar_close)
        if msg:
            self._dispatch_feishu([msg], name="feishu-exit-notify")

    def _decide_latest_close(self, df):
        """仅绕过等区间，不绕过暂停、跳过或已处理的收盘线。"""
        j = len(df) - 1
        stamp = int(df['time'].iloc[j])
        if self.runner.phase != 'waiting' or stamp == self._last_action_time:
            return
        ctx = df.tail(C.CONTEXT_BARS).reset_index(drop=True)
        self._set_busy(True, '手动模拟决策')
        previous_order = (dataclasses.replace(self.runner.state.pending)
                          if self.runner.state.pending is not None else None)
        previous_position = (dataclasses.replace(self.runner.state.position)
                             if self.runner.state.position is not None else None)
        try:
            self.runner.prepare_decision(float(df['close'].iloc[j]))
            dec = self.ai.decide(ctx, self.runner.state, phase='manual')
            with self.lock:
                switching = self.switch_req and any(self.switch_req[k] != getattr(self, k)
                                                    for k in ('source', 'symbol', 'interval'))
                if self.paused or switching or self.queue or int(self.m15['time'].iloc[-1]) != stamp:
                    self.error = '行情或运行状态已变化，手动决策未执行'
                    return
                if not self.runner.commit_decision(df, j, dec, manual=True):
                    return
                self._last_action_time = stamp
                if self.runner.state.pending is not None:
                    # 当前未收盘线可能早在挂单前就触价，不能整根用于成交判断。
                    self._order_window = {'time': stamp + self.tf_sec, 'baseline': dict(self.forming or {}),
                                          'bar': None}
                self._save_active()
            self._notify_step_events(
                previous_order=previous_order,
                previous_position=previous_position,
                previous_done=False,
                previous_half_closed=bool(previous_position and previous_position.half_closed),
                bar_close=float(df['close'].iloc[j]),
            )
        finally:
            self._set_busy(False)

    @staticmethod
    def _snapshot_number(value, digits=10):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(number):
            return None
        return round(number, digits)

    def _ai_tp_snapshot(self, df, pos, price: float, breakeven: float) -> dict:
        """保存越过含费保本线时的紧凑行情，供同一仓位下次越线比较。"""
        def packed(frame, limit):
            rows = []
            for row in frame.tail(limit).to_dict("records"):
                item = {
                    "time": int(row.get("time") or 0),
                    "open": self._snapshot_number(row.get("open")),
                    "high": self._snapshot_number(row.get("high")),
                    "low": self._snapshot_number(row.get("low")),
                    "close": self._snapshot_number(row.get("close")),
                }
                for field in ("ema20", "atr", "volume", "quote_volume",
                              "tick_volume", "taker_buy_volume"):
                    value = self._snapshot_number(row.get(field))
                    if value is not None:
                        item[field] = value
                rows.append(item)
            return rows

        atr = self._snapshot_number(df["atr"].iloc[-1]) if "atr" in df.columns else None
        ema20 = (
            self._snapshot_number(df["ema20"].iloc[-1])
            if "ema20" in df.columns else None
        )
        forming = self.forming if isinstance(self.forming, dict) else {}
        plan = self.runner.plan if self.runner is not None else None
        return {
            "captured_at_ms": int(time.time() * 1000),
            "interval": self.interval,
            "price": self._snapshot_number(price),
            "fee_breakeven": self._snapshot_number(breakeven),
            "atr": atr,
            "ema20": ema20,
            "forming_bar": {
                key: self._snapshot_number(forming.get(key))
                for key in ("open", "high", "low", "close", "volume")
                if forming.get(key) is not None
            },
            "recent_bars": packed(df, 24),
            "higher_timeframe_bars": packed(self.h1, 8) if self.h1 is not None else [],
            "plan": {
                "cycle": getattr(plan, "cycle", ""),
                "upper": self._snapshot_number(getattr(plan, "upper", None)),
                "lower": self._snapshot_number(getattr(plan, "lower", None)),
            },
            "position": {
                "side": pos.side,
                "entry": self._snapshot_number(pos.entry),
                "sl": self._snapshot_number(pos.sl),
                "units": self._snapshot_number(getattr(pos, "units", 1.0)),
            },
            "cross_index": int(getattr(pos, "ai_tp_cross_count", 0) or 0) + 1,
        }

    def _check_ai_tp_crossing(self, df):
        """轻量监测含费保本线；只在越线时调用 AI，回落后撤掉旧止盈并保留越线快照。"""
        now = time.monotonic()
        clear_previous = None
        with self.lock:
            r = self.runner
            if (r is None or r.done or not r.active or r.skip_left or r.ep is None
                    or not getattr(r, "ai_managed_exit", False)):
                return None
            pos = r.state.position
            if pos is None:
                return None
            raw_price = self.price
            if raw_price is None and isinstance(self.forming, dict):
                raw_price = self.forming.get("close")
            price = self._snapshot_number(raw_price)
            breakeven = _fee_breakeven_price(pos.entry, pos.side)
            if price is None or breakeven is None:
                return None
            favorable = price > breakeven if pos.side == "buy" else price < breakeven
            if not favorable:
                if float(getattr(pos, "ai_tp", 0.0) or 0.0) > 0 or getattr(pos, "ai_tp_armed", False):
                    clear_previous = dataclasses.replace(pos)
                    pos.ai_tp = 0.0
                    pos.ai_tp_armed = False
                    pos.ai_tp_updated_at = int(time.time() * 1000)
                    self._save_active()
                else:
                    return None
            elif getattr(pos, "ai_tp_armed", False) and float(getattr(pos, "ai_tp", 0.0) or 0.0) > 0:
                return None
            elif float(getattr(pos, "ai_tp", 0.0) or 0.0) > 0:
                # 极端恢复场景下只清掉未确认的旧线，下一次轮询再重新画。
                clear_previous = dataclasses.replace(pos)
                pos.ai_tp = 0.0
                pos.ai_tp_armed = False
                pos.ai_tp_updated_at = int(time.time() * 1000)
                self._save_active()
            elif now < float(getattr(self, "_ai_tp_retry_after", 0.0) or 0.0):
                return 0.5

        if clear_previous is not None:
            self._sync_binance_transition(clear_previous, False)
            return 0.0

        with self.lock:
            r = self.runner
            pos = r.state.position if r is not None else None
            if (r is None or pos is None or r.done or not r.active
                    or not getattr(r, "ai_managed_exit", False)):
                return None
            raw_price = self.price
            if raw_price is None and isinstance(self.forming, dict):
                raw_price = self.forming.get("close")
            price = self._snapshot_number(raw_price)
            breakeven = _fee_breakeven_price(pos.entry, pos.side)
            if price is None or breakeven is None:
                return None
            favorable = price > breakeven if pos.side == "buy" else price < breakeven
            if not favorable:
                return 0.5
            runner_ref = r
            ai = self.ai
            if ai is None:
                return None
            ctx = df.tail(C.CONTEXT_BARS).reset_index(drop=True).copy()
            current_snapshot = self._ai_tp_snapshot(df, pos, price, breakeven)
            previous_snapshot = dict(
                getattr(pos, "ai_tp_last_cross_snapshot", {}) or {}
            )
            side, entry = pos.side, float(pos.entry)

        tick_size = 0.0
        try:
            tick_size = float(BNB.BRIDGE._instrument(
                self._binance_execution_symbol()
            ).get("tick_size") or 0.0)
        except Exception:
            tick_size = 0.0

        self._set_busy(True, "画动态止盈线")
        try:
            result = ai.decide_take_profit(
                ctx, runner_ref.state, price, breakeven,
                current_snapshot, previous_snapshot, tick_size=tick_size,
            )
        except Exception as exc:
            self._ai_tp_retry_after = time.monotonic() + 3.0
            _LOG.warning("动态止盈线 AI 调用失败，3 秒后重试：%s", exc)
            return 0.5
        finally:
            self._set_busy(False)

        if result is None:
            self._ai_tp_retry_after = time.monotonic() + 2.0
            return 0.5
        tp_line, reason = result
        with self.lock:
            r = self.runner
            pos = r.state.position if r is not None else None
            if (r is not runner_ref or pos is None or r.done or not r.active
                    or pos.side != side or abs(float(pos.entry) - entry) > 1e-9):
                return None
            live_raw = self.price
            if live_raw is None and isinstance(self.forming, dict):
                live_raw = self.forming.get("close")
            live_price = self._snapshot_number(live_raw)
            live_be = _fee_breakeven_price(pos.entry, pos.side)
            still_favorable = (
                live_price is not None and live_be is not None
                and (live_price > live_be if pos.side == "buy" else live_price < live_be)
            )
            if not still_favorable:
                self._ai_tp_retry_after = time.monotonic() + 1.0
                return 0.5
            previous = dataclasses.replace(pos)
            pos.ai_tp = float(tp_line)
            pos.ai_tp_armed = True
            pos.ai_tp_cross_count = int(getattr(pos, "ai_tp_cross_count", 0) or 0) + 1
            pos.ai_tp_last_cross_snapshot = current_snapshot
            pos.ai_tp_last_reason = reason
            pos.ai_tp_updated_at = int(time.time() * 1000)
            self._save_active()
        self._sync_binance_transition(previous, False)
        return 0.0

    def _check_live_execution(self, df) -> bool:
        """盘中实时检测挂单成交与止盈止损结算（不等当前未收盘 K 线结束）。"""
        with self.lock:
            r = self.runner
            fm = dict(self.forming) if getattr(self, 'forming', None) else None
            if (r is None or r.done or not r.active or r.skip_left or r.ep is None
                    or fm is None or self.queue):
                return False
            last_closed_t = int(df['time'].iloc[-1])
            fm_t = int(fm['time'])
            if fm_t <= last_closed_t:
                return False
            st = r.state
            if st.position is None and st.pending is None:
                return False
            previous_order = dataclasses.replace(st.pending) if st.pending is not None else None
            previous_position = dataclasses.replace(st.position) if st.position is not None else None
            previous_done = r.done
            previous_half_closed = bool(previous_position and previous_position.half_closed)
            last_idx = len(df) - 1
            changed = False
            if st.position is None and st.pending is not None:
                ow = getattr(self, '_order_window', None)
                if ow is not None and ow['time'] == fm_t:
                    fill_bar = dict(ow['bar']) if ow.get('bar') is not None else None
                else:
                    fill_bar = fm
                if fill_bar is None:
                    return False
                changed = r.fill_live_pending(last_idx, fill_bar)
                if not changed:
                    return False
                self._order_window = None
                if r.done:
                    self._intrabar_fill = None
                else:
                    self._intrabar_fill = {'time': fm_t, 'baseline': dict(fm), 'bar': None}
                self._save_active()
            elif st.position is not None:
                ifill = getattr(self, '_intrabar_fill', None)
                if ifill is not None and ifill['time'] == fm_t:
                    exit_bar = self._observe_window(ifill, fm)
                    if exit_bar is None:
                        return False
                else:
                    exit_bar = fm
                ow = getattr(self, '_order_window', None)
                allow_exit_order = not (ow is not None and ow['time'] == fm_t and ow.get('bar') is None)
                changed = r.check_live_exit(last_idx, exit_bar, allow_exit_order=allow_exit_order)
                if not changed:
                    if (st.pending is not None
                            and st.pending.side == st.position.side
                            and not st.position.half_closed):
                        if ow is not None and ow['time'] == fm_t:
                            fill_bar = dict(ow['bar']) if ow.get('bar') is not None else None
                        else:
                            fill_bar = fm
                        if fill_bar is not None:
                            changed = r.fill_live_pending(last_idx, fill_bar)
                            if changed:
                                self._order_window = None
                    if not changed:
                        return False
                else:
                    if r.done:
                        self._intrabar_fill = None
                        self._order_window = None
                self._save_active()
        if changed:
            self._notify_step_events(
                previous_order=previous_order,
                previous_position=previous_position,
                previous_done=previous_done,
                previous_half_closed=previous_half_closed,
                bar_close=float(fm['close']),
            )
        return changed

    @staticmethod
    def _observe_window(window, bar):
        """仅采纳基准时刻后轮询到的价格及突破原极值的新高低；无法确认的触价不算。"""
        if window is None or int(bar['time']) != window['time']:
            return None
        base, seen = window['baseline'], window['bar']
        px = float(bar['close'])
        if seen is None:
            seen = window['bar'] = dict(time=window['time'], open=px, high=px, low=px)
        seen['close'] = px
        high = float(bar['high']) if bar['high'] > base.get('high', float('inf')) else px
        low = float(bar['low']) if bar['low'] < base.get('low', -float('inf')) else px
        seen['high'] = max(seen['high'], high, px)
        seen['low'] = min(seen['low'], low, px)
        return dict(seen)

    def _observe_after_order(self, bar):
        """仅采纳挂单后轮询到的价格及突破原极值的新高低；无法确认的触价不算。"""
        return self._observe_window(self._order_window, bar)

    def _task_name(self) -> str:
        ph = self.runner.phase if self.runner else "planning"
        return {"skipping": "跳过计数", "waiting": "等价格碰区间",
                "engaged": "逐根决策", "planning": "开局判周期"}.get(ph, ph)

    def _set_busy(self, busy: bool, task: str = ""):
        with self.lock:
            self.ai_busy = busy
            self.ai_task = task if busy else ""

    def _next_id(self) -> str:
        prefix = 'live_' if self.instance_id == 'default' else f'live_{self.instance_id}_'
        nums = [int(p.stem[len(prefix):]) for p in LIVE_EP_DIR.glob(prefix + '*.json')
                if p.stem[len(prefix):].isdigit()]
        # m1 从旧版迁入的未完成局也可能仍使用旧编号，单路模式不能再次占用。
        if self.instance_id == 'default' and (LIVE_EP_DIR / '.active_m1.json.gz').exists():
            nums.append(max(nums, default=0) + 1)
        return f'{prefix}{max(nums, default=0) + 1:04d}'

    def _new_episode(self):
        with self.lock:
            df = self.m15
            if self._plan_retry_index is None:
                self._plan_retry_index = len(df) - 1
            last_idx = self._plan_retry_index
            self._prepare_ai(df, last_idx)
        self._begin_episode(df, last_idx)
        with self.lock:
            self.queue = collections.deque(j for j in self.queue if j > last_idx)
            self._plan_retry_index = None
            self._offline_end = -1
            self._save_active()

    def _new_reentry_episode(self, df, previous_plan):
        """TP1 全平后不重新等开局，沿用上一局区间并立即建立空仓新局。"""
        last_idx = len(df) - 1
        with self.lock:
            self._prepare_ai(df, last_idx)
            plan = ZonePlan(
                cycle=previous_plan.cycle,
                upper=float(previous_plan.upper),
                lower=float(previous_plan.lower),
                reason="TP1 全平后立即复投，沿用上一局区间。",
                skip=0,
            )
            self.ai.last_cycle = plan.cycle
            self.runner.plan = plan
            self.runner._after_plan(df, last_idx)
            self.queue = collections.deque(j for j in self.queue if j > last_idx)
            self._plan_retry_index = None
            self._offline_end = -1
            self._save_active()

    def _force_reentry_decide(self, df):
        """TP1 全平后立即调用一次 AI 判断多空，并以市价单复投。"""
        with self.lock:
            r = self.runner
            last_idx = len(df) - 1
            stamp = int(df["time"].iloc[last_idx])
            price = float(self.price or df["close"].iloc[last_idx])
            ctx = df.tail(C.CONTEXT_BARS).reset_index(drop=True)
        if r is None:
            return
        self._set_busy(True, "TP1后AI复投")
        try:
            r.prepare_decision(price)
            dec = self.ai.decide(
                ctx, r.state, phase="reentry",
                force_reentry=True, reentry_price=price,
            )
            if (dec.action not in ("place_stop", "place_limit")
                    or dec.side not in ("buy", "sell")
                    or not dec.entry or not dec.sl or not dec.tp1):
                self.error = "TP1 后立即复投未获得有效 AI 挂单，暂不追单，等待下一次决策。"
                self._reentry_margin_usdt = None
                return
            dec.reason = "TP1 全平后立即复投：" + (dec.reason or "")
            with self.lock:
                switching = bool(self.switch_req and any(
                    self.switch_req[k] != getattr(self, k)
                    for k in ("source", "symbol", "interval")
                ))
                if self.paused or switching or self.queue or int(self.m15["time"].iloc[-1]) != stamp:
                    self.error = "行情或运行状态已变化，TP1 后立即复投未执行。"
                    self._reentry_margin_usdt = None
                    return
                if not r.commit_decision(df, last_idx, dec, manual=True):
                    self.error = "TP1 后立即复投参数未通过风控，保持空仓等待下一次决策。"
                    self._reentry_margin_usdt = None
                    return
                if r.state.pending is None:
                    self.error = "TP1 后立即复投挂单参数无效，保持空仓等待下一次决策。"
                    self._reentry_margin_usdt = None
                    return
                self._last_action_time = stamp
                self._save_active()
            self._notify_step_events(None, None, False, False, price)
        finally:
            self._set_busy(False)
            self._reentry_margin_usdt = None

    def _begin_episode(self, df, last_idx: int):
        self._set_busy(True, "开局判周期")
        try:
            self.runner.begin(df, last_idx)
        except Exception:
            # 失败的局不能留给逐根处理；保留起点和队列，下次重新开局。
            with self.lock:
                self.runner = self.ai = None
            raise
        finally:
            self._set_busy(False)

    def _prepare_ai(self, df, last_idx: int):
        """建好 AIDecider + runner（开局 plan 之前）。调用方已持锁或在单线程里。"""
        self._order_window = None
        self._intrabar_fill = None
        provider = CARDS.make_provider()
        def scoped_cards(cycle, around_time=None, market_context=None):
            # 关闭订单流或外部行情缺失时也要按本路过滤带市场标签的卡片。
            context = dict(market_context or {}, source=self.source, symbol=self.symbol, interval=self.interval)
            return provider(cycle, around_time, context)

        self.ai = AIDecider(card_provider=scoped_cards,
                            around_time=int(df["time"].iloc[last_idx]),
                            max_tokens_plan=None, max_tokens_decide=None)
        self.ai.stream_open = self._open_stream      # 一根K线决策开始时开一段
        self.ai.stream_factory = self._make_sink     # 每次调用模型写入当前段，重试并进来
        self.ai.stream_end = self._flush_stream
        self.ai.market_provider = self._market_context
        self.ai.flow_enabled = lambda: bool(self.orderflow_on)
        self.ai.add_enabled = lambda: bool(getattr(self, "pyramid_add_enabled", True))
        self.ai.ai_managed_exit = True
        # 本地历史报价属于固定品种和周期，不能用于实时行情的同根先后判定。
        self.runner = EpisodeRunner(self.ai, self._next_id(), use_ticks=False,
                                    allow_same_side_add=bool(getattr(self, "pyramid_add_enabled", True)),
                                    costs=ExecutionCosts(commission=FEE_BREAKEVEN_RATE * 10000.0),
                                    ai_managed_exit=True)
        self.runner.entry_fill_gate = self._binance_entry_fill_gate
        self._binance_last_snapshot = None

    def _new_episode_at(self, df, last_idx: int):
        """从指定下标开局（历史回放用）：last_idx 是开局 plan 能看到的最后一根已收盘。
        与 _new_episode 唯一区别是起点可指定，其余（AI/卡/流式/落盘）完全一致。"""
        with self.lock:
            self._prepare_ai(df, last_idx)
        self._begin_episode(df, last_idx)

    def _abandon(self, why: str):
        r = self.runner
        bin_symbol = self._binance_execution_symbol()
        if r is not None and r.ep is not None and not r.done:
            order = r.state.pending
            position = r.state.position
            if order is not None and bin_symbol:
                BNB.BRIDGE.enqueue(
                    "cancel_entry", r.ep.episode_id, side=order.side,
                    symbol=bin_symbol, price=self.price, entry=order.entry,
                    kind=order.kind, sl=order.sl, tp1=order.tp1, tp2=order.tp2,
                    ai_managed_exit=bool(getattr(r, "ai_managed_exit", False)),
                )
            if position is not None and bin_symbol:
                BNB.BRIDGE.enqueue(
                    "close", r.ep.episode_id, side=position.side,
                    symbol=bin_symbol, price=self.price,
                    ai_managed_exit=bool(getattr(r, "ai_managed_exit", False)),
                )
            if order is not None or position is not None:
                last = (
                    self.m15.iloc[-1]
                    if self.m15 is not None and len(self.m15) else None
                )
                forming = self.forming
                price = self.price or (
                    position.entry if position is not None
                    else order.entry if order is not None else 1.0
                )
                if forming is not None:
                    bar = {
                        "time": int(forming.get("time", time.time())),
                        "open": float(forming.get("open", price)),
                        "high": float(forming.get("high", price)),
                        "low": float(forming.get("low", price)),
                        "close": float(forming.get("close", price)),
                    }
                elif last is not None:
                    bar = {
                        "time": int(last["time"]),
                        "open": float(last["open"]),
                        "high": float(last["high"]),
                        "low": float(last["low"]),
                        "close": float(last["close"]),
                    }
                else:
                    now = int(time.time())
                    bar = {"time": now, "open": float(price),
                           "high": float(price), "low": float(price),
                           "close": float(price)}
                j = (
                    int(len(self.m15) - 1)
                    if self.m15 is not None and len(self.m15) else 0
                )
                if order is not None:
                    r.rollback_live_pending(
                        j, bar, reason=f"切换市场，撤销挂单：{why}",
                    )
                if position is not None:
                    r.finish_live_exchange(
                        j, bar, float(price),
                        outcome="切换市场平仓", record_result=False,
                    )
        if r is not None and r.ep is not None:
            if not r.done:
                r._finish(why)
            self._save_active()
            self._finalize(r)
        elif r is not None:
            self.runner = None
            self._save_active()
        self.runner = None
        self._plan_retry_index = None
        self.queue.clear()

    # ---------------- 设置存盘 ----------------
    def _restore_settings(self):
        s = load_settings(self.settings_path)
        if not s:
            return
        self.orderflow_on = bool(s.get("orderflow", self.orderflow_on))
        self.heat_ai_on = bool(s.get("heat_ai", self.heat_ai_on))
        self.pyramid_add_enabled = bool(s.get("pyramid_add", self.pyramid_add_enabled))
        url = s.get("feishu_webhook_url")
        if isinstance(url, str) and _FEISHU_URL.fullmatch(url):
            self.feishu_webhook_url = url
        try:
            if "atr_mult" in s:
                C.ATR_MULT = max(0.1, min(3.0, float(s["atr_mult"])))
            if "min_tp1_atr" in s:
                C.MIN_TP1_ATR = max(0.0, min(10.0, float(s["min_tp1_atr"])))
            if "cards_per_side" in s:
                C.CARDS_PER_SIDE = max(1, min(60, int(s["cards_per_side"])))
        except (TypeError, ValueError):
            pass

    def _save_settings(self) -> bool:
        if not self.settings_path:
            return True
        data = {"symbol": self.symbol, "interval": self.interval, "source": self.source,
                "orderflow": self.orderflow_on, "heat_ai": self.heat_ai_on,
                "pyramid_add": self.pyramid_add_enabled,
                "atr_mult": C.ATR_MULT, "min_tp1_atr": C.MIN_TP1_ATR,
                "cards_per_side": C.CARDS_PER_SIDE, "feishu_webhook_url": self.feishu_webhook_url}
        try:
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.settings_path)
            return True
        except OSError as e:
            self.error = f"设置没能存盘：{e}"
            return False

    # ---------------- 切换品种 / 周期 ----------------
    def get_config(self) -> dict:
        with self.lock:
            market = self.switch_req or {"source": self.source, "symbol": self.symbol, "interval": self.interval}
        source, interval = market["source"], market["interval"]
        return {
            "source": source, "symbol": market["symbol"], "interval": interval,
            "high_interval": C.TF_PAIR[interval],
            "presets": _presets(source), "intervals": list(C.TF_PAIR.keys()),
            "sources": SOURCES,
            "atr_mult": C.ATR_MULT, "min_tp1_atr": C.MIN_TP1_ATR,
            "cards_per_side": C.CARDS_PER_SIDE, "min_tp1_retry": C.MAX_TP1_RETRY,
            "orderflow": self.orderflow_on,
            "heat_ai": self.heat_ai_on,
            "pyramid_add": self.pyramid_add_enabled,
            "feishu_configured": bool(self.feishu_webhook_url),
            "model": LLM.model_config(),
        }

    def test_feishu(self) -> dict:
        with self.lock:
            url = self.feishu_webhook_url
        return _send_feishu_text(url, "【飞书通知测试】Self-Evolving Trader 测试消息。此消息不是交易信号。")

    def set_config(self, body: dict) -> dict:
        changed = []
        url = body.get("feishu_webhook_url", "")
        if not isinstance(url, str) or (url.strip() and not _FEISHU_URL.fullmatch(url.strip())):
            return {"ok": False, "error": "请填写飞书自定义机器人的 HTTPS Webhook URL"}
        previous_heat_ai = self.heat_ai_on
        previous_pyramid_add = self.pyramid_add_enabled
        try:
            if "atr_mult" in body:
                C.ATR_MULT = max(0.1, min(3.0, float(body["atr_mult"]))); changed.append("区间ATR")
            if "min_tp1_atr" in body:
                C.MIN_TP1_ATR = max(0.0, min(10.0, float(body["min_tp1_atr"]))); changed.append("TP1最小ATR")
            if "cards_per_side" in body:
                C.CARDS_PER_SIDE = max(1, min(60, int(body["cards_per_side"]))); changed.append("发卡数")
            if "orderflow" in body:
                self.orderflow_on = bool(body["orderflow"]); changed.append("订单流辅助")
            if "heat_ai" in body:
                self.heat_ai_on = bool(body["heat_ai"]); changed.append("热力图/成交量辅助")
            if "pyramid_add" in body:
                if not isinstance(body["pyramid_add"], bool):
                    raise ValueError("同向加仓开关必须是布尔值")
                self.pyramid_add_enabled = body["pyramid_add"]; changed.append("同向加仓")
        except (TypeError, ValueError) as e:
            return {"ok": False, "error": f"参数错误：{e}"}
        # 模型 base/model/key（key 留空=不改）
        m = body.get("model")
        if isinstance(m, dict) and ("base" in m or "model" in m or "key" in m):
            LLM.set_overrides(base=m.get("base"), model=m.get("model"), key=m.get("key"))
            changed.append("模型")
        # 品种/周期切换走 request_switch（会作废当前局重开）
        if any(k in body for k in ("symbol", "interval", "source")):
            analyze_now = body.get("analyze_now") is True
            r = self.request_switch(body.get("symbol"), body.get("interval"), body.get("source"),
                                    analyze_now=analyze_now, save_on_change=False)
            if not r.get("ok"):
                self.heat_ai_on = previous_heat_ai
                self.pyramid_add_enabled = previous_pyramid_add
                return r
            if self.heat_ai_on != previous_heat_ai and "热力图/成交量辅助" not in changed:
                changed.append("热力图/成交量辅助")
            changed.append("行情设置（已请求模拟决策，暂停、跳过或本根已处理时不重复执行）" if analyze_now else "行情设置")
        with self.lock:
            previous_url = self.feishu_webhook_url
            if "feishu_webhook_url" in body:
                self.feishu_webhook_url = url.strip()
                changed.append("飞书通知")
            if changed and not self._save_settings():
                self.feishu_webhook_url = previous_url
                self.heat_ai_on = previous_heat_ai
                self.pyramid_add_enabled = previous_pyramid_add
                return {"ok": False, "error": "设置未能存盘"}
        if self.runner is not None:
            self.runner.allow_same_side_add = self.pyramid_add_enabled
        if previous_pyramid_add and not self.pyramid_add_enabled:
            self._cancel_same_side_add_pending()
        return {"ok": True, "changed": changed, "config": self.get_config()}

    def _cancel_same_side_add_pending(self):
        """关闭同向加仓时，撤销持仓中尚未成交的同向加仓挂单。"""
        r = self.runner
        if r is None or r.ep is None or r.done:
            return
        with self.lock:
            st = r.state
            pos, order = st.position, st.pending
            if pos is None or order is None or order.side != pos.side:
                return
            previous_order = dataclasses.replace(order)
            previous_position = dataclasses.replace(pos)
            st.pending = None
            self._save_active()
        self._notify_step_events(
            previous_order=previous_order,
            previous_position=previous_position,
            previous_done=False,
            previous_half_closed=bool(previous_position.half_closed),
            bar_close=float(self.price or 0.0),
        )

    def request_switch(self, symbol: str | None, interval: str | None, source: str | None = None,
                       *, analyze_now: bool = False, save_on_change: bool = True) -> dict:
        with self.lock:
            current = self.switch_req or {"source": self.source, "symbol": self.symbol, "interval": self.interval}
        target = current["source"] if source is None else source
        if not isinstance(target, str) or target not in _FEEDS:
            return {"ok": False, "error": "不支持的数据源"}
        iv = current["interval"] if interval is None else interval
        if not isinstance(iv, str) or iv not in C.TF_PAIR:
            return {"ok": False, "error": "不支持的周期"}
        if symbol is None:
            symbol = current["symbol"] if target == current["source"] else (
                MT5.PRESETS[0] if target == 'mt5' else _presets(target)[0])
        if not isinstance(symbol, str):
            return {"ok": False, "error": "无效的品种"}
        sym = _normalize_symbol(symbol, target)
        if sym is None:
            error = "请填写交易所:品种，例如 OANDA:XAUUSD" if target == "tradingview" else "无效的品种"
            return {"ok": False, "error": error}
        if target == 'mt5':
            try:
                sym = MT5.cached_symbol(sym)
            except ValueError as exc:
                return {'ok': False, 'error': str(exc)}
        # MT5 与 TradingView 在行情线程连接；离线时仍能保存并切回。
        if target in _BINANCE_SOURCES and sym not in _presets(target) and (target, sym) != (self.source, self.symbol):
            try:
                _FEEDS[target].price(sym)
            except F.FeedUnavailable:
                if target != "binance":
                    return {"ok": False, "error": f"{_SOURCE_NAMES[target]}行情暂时不可用"}
                # 合约网络不通仍允许切换，交给行情线程报告连通性故障。
            except Exception:
                return {"ok": False, "error": f"{_SOURCE_NAMES[target]}行情不可用或未找到品种：{sym}"}
        left_binance = current["source"] in _BINANCE_SOURCES and target not in _BINANCE_SOURCES
        entered_binance = current["source"] not in _BINANCE_SOURCES and target in _BINANCE_SOURCES
        with self.lock:
            self.switch_req = {"source": target, "symbol": sym, "interval": iv, "analyze_now": analyze_now}
            if left_binance:
                self.heat_ai_on = False
                if save_on_change:
                    self._save_settings()
            elif entered_binance:
                self.heat_ai_on = True
                if save_on_change:
                    self._save_settings()
            self._poll_wakeup.set()
        return {"ok": True, "pending": True}

    def _apply_switch(self):
        with self.lock:
            if self.switch_req is None:
                return
            needs_context = (
                self.instance_id == 'default'
                or (self.runner is not None and self.runner.ep is not None)
            )
        has_context = False
        if needs_context:
            if not self._context_lock.acquire(blocking=False):
                return
            has_context = True
        if not self._market_lock.acquire(blocking=False):
            if has_context:
                self._context_lock.release()
            return
        try:
            if has_context:
                self._activate_context()
            with self.lock:
                req = self.switch_req
                if not req:
                    return
                if not has_context and self.runner is not None and self.runner.ep is not None:
                    return
                self.switch_req = None
                if (req["source"], req["symbol"], req["interval"]) == (self.source, self.symbol, self.interval):
                    self._decision_requested |= req["analyze_now"]
                    return
                self._decision_requested = req["analyze_now"]
                self._last_action_time = None
                self._order_window = None
                self._intrabar_fill = None
                self._abandon(f"切换到 {req['source']} {req['symbol']} {req['interval']}")
                old_heat = self.heat
                self.source, self.symbol, self.interval = req["source"], req["symbol"], req["interval"]
                if has_context:
                    self._activate_context()
                else:
                    self.high_interval = C.TF_PAIR[self.interval]
                self.tf_sec = C.TF_SECONDS[self.interval]
                self.m15 = self.h1 = self.forming = self.forming_h1 = self.price = None
                self.ai = None
                self.stream_log = []
                self.error = "正在连接新行情…"
                self.connectivity_failed = False
                self.stream_seq += 1
                self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "", "t": 0,
                                   "phase": "", "done": True}
                self.stream_cond.notify_all()
                self._save_settings()
            if old_heat is not None and old_heat.symbol:
                old_heat.set_symbol("", 0)  # 暂停旧市场的订单簿和成交量采集
        finally:
            self._market_lock.release()
            if has_context:
                self._context_lock.release()

    # ---------------- 一局结束 ----------------
    def _finalize(self, r: EpisodeRunner):
        ep = r.ep
        if ep is None:
            return
        with self.lock:
            df = self.m15
        d = dataclasses.asdict(ep)
        d["symbol"] = self.symbol
        d["meta"] = {"model": "ai", "calls": self.ai.usage["calls"] if self.ai else 0,
                     "prompt_tokens": self.ai.usage["prompt"] if self.ai else 0,
                     "source": f"{self.source}_live", "symbol": self.symbol, "interval": self.interval}
        try:
            d["meta"]["chart"] = _chart_data(df, ep)
        except Exception:
            pass
        path = LIVE_EP_DIR / f"{ep.episode_id}.json"
        checkpoint.write(path, d)
        if ep.result_R is not None or any((s.get('extra') or {}).get('counterfactual') for s in ep.steps):
            try:
                new_cards = CARDS.extract_cards_from_episode(d, df)
                for c in new_cards:
                    c["symbol"] = self.symbol
                    c['source'], c['interval'] = self.source, self.interval
                # 实盘卡和回测卡写进同一个卡库 knowledge/cards/（不再分 cards_live）
                CARDS.save_cards(new_cards)
            except Exception as exc:
                raise RuntimeError(f'经验卡写入失败，保留原局重试：{exc}') from exc
        with self.lock:
            if ep.result_R is not None and ep.episode_id not in self.pending_labels:
                self.pending_labels.append(ep.episode_id)
                self._save_pending()
            self.history = [h for h in self.history if h['episode_id'] != ep.episode_id]
            self.history.append(self._summary(d))
            self.history = self.history[-HISTORY_KEEP:]
            self.runner = None
            self._save_active()

    def _check_labels(self):
        """局结束就算三重障碍标签。compute_labels 已改为用"已有的 K 线"算，
        不再死等满 MAX_BARS 根未来数据（实盘里那要等很久，重启还会丢）。
        算出即定、从 pending 移除；成交但数据实在不足(seg 为空)的极少数才保留重试。"""
        with self.lock:
            df = self.m15
            pending = list(self.pending_labels)
        if df is None:
            return
        keep = []
        for eid in pending:
            p = LIVE_EP_DIR / f"{eid}.json"
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                meta = d.get("meta", {})
                if (meta.get("source"), d.get("symbol"), meta.get("interval", "15m")) != (
                        f"{self.source}_live", self.symbol, self.interval):
                    keep.append(eid)
                    continue
                lab = LAB.compute_labels(d, df)
                if lab:
                    d["labels"] = lab
                    checkpoint.write(p, d)
                else:
                    keep.append(eid)      # 成交步之后还没有一根可用 K 线，下个 tick 再试
            except Exception:
                keep.append(eid)
        with self.lock:
            self.pending_labels = keep + [eid for eid in self.pending_labels if eid not in pending]
            self._save_pending()

    def _pending_file(self) -> Path:
        suffix = '' if self.instance_id == 'default' else '_' + self.instance_id
        return LIVE_EP_DIR / f'.pending_labels{suffix}.json'

    def _save_pending(self):
        """待补标签的局 ID 落盘，重启能恢复（否则重启后这些局永远补不上标签）。"""
        try:
            checkpoint.write(self._pending_file(), self.pending_labels)
        except OSError:
            pass

    def _load_pending(self):
        try:
            data = json.loads(self._pending_file().read_text(encoding="utf-8"))
            if isinstance(data, list):
                self.pending_labels = [str(x) for x in data]
        except (OSError, ValueError):
            pass

    def _load_history(self):
        prefix = 'live_' if self.instance_id == 'default' else f'live_{self.instance_id}_'
        files = [p for p in LIVE_EP_DIR.glob(prefix + '*.json') if p.stem[len(prefix):].isdigit()]
        if self.instance_id == 'm1':
            files.extend(p for p in LIVE_EP_DIR.glob('live_*.json') if p.stem[5:].isdigit())
        files = sorted(files, key=lambda p: p.stat().st_mtime_ns)[-HISTORY_KEEP:]
        for p in files:
            try:
                self.history.append(self._summary(json.loads(p.read_text(encoding="utf-8"))))
            except Exception:
                pass

    @staticmethod
    def _summary(d: dict) -> dict:
        meta = d.get("meta", {})
        return {"episode_id": d["episode_id"], "cycle": d.get("cycle"),
                "market": (meta.get("source"), d.get("symbol"), meta.get("interval", "15m")),
                "outcome": d.get("outcome"), "R": d.get("result_R"),
                "upper": d.get("upper"), "lower": d.get("lower"),
                "steps": _compact_steps(d.get("steps", []), d["episode_id"])}

    # ---------------- 给页面的数据 ----------------
    def toggle_pause(self) -> bool:
        self.paused = not self.paused
        return self.paused

    def state(self) -> dict:
        with self.lock:
            req = self.switch_req
            if req is not None and (req["source"], req["symbol"], req["interval"]) != (self.source, self.symbol, self.interval):
                return {"booting": True, "source": req["source"], "symbol": req["symbol"],
                        "interval": req["interval"], "error": "正在切换市场…",
                        "connectivity_failed": False,
                        "binance_execution": self._binance_execution_state()}
            if self.m15 is None:
                return {"booting": True, "source": self.source, "symbol": self.symbol,
                        "interval": self.interval, "error": self.error,
                        "connectivity_failed": self.connectivity_failed,
                        "binance_execution": self._binance_execution_state()}
            r = self.runner
            plan = r.plan if r else None
            st = r.state if r else None
            steps = _compact_steps(
                r.ep.steps if r and r.ep else [],
                r.episode_id if r else "",
                active_pos=st.position if (st and r and not r.done) else None,
            )
            if r and not r.ep and r.skip_events:
                steps = [_compact(s, r.episode_id) for s in r.skip_events]
            market = (f"{self.source}_live", self.symbol, self.interval)
            history = [h for h in self.history if h.get("market") == market]
            last_dec = next((s for s in reversed(steps) if s["kind"] == "decision" and not s.get('offline')), None)
            if last_dec is None and r is None:
                for h in reversed(history):
                    last_dec = next((s for s in reversed(h["steps"]) if s["kind"] == "decision"), None)
                    if last_dec:
                        break
            now = MT5.server_now() if self.source == "mt5" else time.time()
            countdown = int(self.forming["time"] + self.tf_sec - now) if self.forming else None
            pos_v, pend_v, tent = self._view_pos_pend(st)
            ub, lb = (r.upper_band, r.lower_band) if r else (None, None)
            if plan is not None and ub is None and r.skip_left == 0 and self.m15 is not None:
                half = C.ATR_MULT * float(self.m15["atr"].iloc[-1])   # 区间还没激活：用最新 ATR 预览
                ub = (plan.upper - half, plan.upper + half)
                lb = (plan.lower - half, plan.lower + half)
            stream = self._capture_stream
            timeouts = []
            if (self.orderflow_on and self.source in _BINANCE_SOURCES and stream is not None
                    and stream.symbol == self.symbol and stream.spot == (self.source == DEFAULT_SOURCE)):
                timeouts = stream.timed_out_streams()
            return {
                "stream_timeouts": timeouts,
                "symbol": self.symbol, "interval": self.interval, "high_interval": self.high_interval,
                "source": self.source, "presets": _presets(self.source), "intervals": list(C.TF_PAIR.keys()),
                "ai_managed_exit": bool(getattr(r, "ai_managed_exit", False)),
                "price": self.price, "atr_mult": C.ATR_MULT,
                "atr": (float(self.m15["atr"].iloc[-1])
                        if self.m15 is not None and len(self.m15)
                        and pd.notna(self.m15["atr"].iloc[-1]) else None),
                "min_tp1_atr": C.MIN_TP1_ATR,
                "countdown": max(0, min(self.tf_sec, countdown)) if countdown is not None else None,
                "tf_sec": self.tf_sec,
                "error": '模拟局存档未成功，暂停推进并重试，请检查磁盘。' if self._save_failed else self.error,
                "connectivity_failed": self.connectivity_failed,
                "ai": {"paused": self.paused, "busy": self.ai_busy, "task": self.ai_task,
                       "phase": r.phase if r else "planning",
                       "skip_left": r.skip_left if r else 0,
                        "queue": len(self.queue),
                        "recovering": sum(j <= self._offline_end for j in self.queue)},
                "episode": {"id": r.episode_id if r else None,
                            "restored": bool(r and r.episode_id == self._restored_id),
                            "start_t": r.ep.real_time_start if r and r.ep else None},
                "plan": None if plan is None else {
                    "cycle": plan.cycle, "upper": plan.upper, "lower": plan.lower,
                    "reason": plan.reason, "skip": plan.skip,
                    "upper_band": list(ub) if ub else None,
                    "lower_band": list(lb) if lb else None},
                "position": pos_v,
                "pending": pend_v,
                "tentative_fill": tent,
                "last_decision": last_dec,
                "timeline": steps,
                "history": history[-8:],
                "binance_execution": self._binance_execution_state(),
            }

    def _view_pos_pend(self, st):
        """给页面的持仓/挂单视图。挂单被正在走的这根 K 线碰到时，页面立刻显示"已成交"
        (tentative=True)。只改显示，不动引擎状态：真正的成交、出场、AI 决策仍按收盘 K 线，
        所以结果和回测一致。AI 还在想或有积压时不提前显示（那一步 AI 可能撤单）。"""
        if st is None:
            return None, None, False
        if st.position:
            pend = dataclasses.asdict(st.pending) if st.pending is not None else None
            return _pos(st.position, self.price, st.risk), pend, False
        if st.pending is None:
            return None, None, False
        if self._binance_execution_active():
            # 实盘挂单以币安真实成交为准，不再用本地 K 线提前显示“已成交”。
            return None, dataclasses.asdict(st.pending), False
        if self.forming and not self.queue and not self.ai_busy:
            from sim.engine import _fill_pending, Position
            o = st.pending
            bar = self.forming
            if self._order_window and self._order_window['time'] == int(bar['time']):
                bar = self._order_window['bar']
            if bar is not None and _fill_pending(o, bar):
                p = Position(o.side, o.entry, o.sl, o.tp1, o.tp2)
                return _pos(p, self.price, abs(o.entry - o.sl)), None, True
        return None, dataclasses.asdict(st.pending), False

    def bars(self) -> dict:
        with self.lock:
            if self.m15 is None:
                return {"booting": True}
            m = self.m15.tail(400)
            h = self.h1.tail(200)
            def _delta_of(vol, buy):
                if pd.isna(vol) or pd.isna(buy):
                    return None
                v, b = float(vol), float(buy)
                if not (v >= 0 and b >= 0 and b <= v):
                    return None
                return round(2.0 * b - v, 6)

            def pack(df):
                buys = df["taker_buy_volume"] if "taker_buy_volume" in df.columns else [None] * len(df)
                return [{"time": int(t), "open": o, "high": hi, "low": lo, "close": c,
                         "ema20": None if pd.isna(e) else round(float(e), 3),
                         "vol": 0.0 if pd.isna(v) else float(v),
                         "delta": _delta_of(v, b)}
                        for t, o, hi, lo, c, e, v, b in zip(df["time"], df["open"], df["high"],
                                                            df["low"], df["close"], df["ema20"],
                                                            df["tick_volume"], buys)]

            forming = dict(self.forming) if self.forming else None
            if forming is not None and "delta" not in forming:
                forming["delta"] = _delta_of(forming.get("tick_volume"), forming.get("taker_buy_volume"))
            return {"market": [self.source, self.symbol, self.interval], "m15": pack(m), "h1": pack(h),
                    "forming": forming, "forming_h1": self.forming_h1}

    def heat_payload(self, since: int = 0) -> dict:
        """页面画挂单热力图和成交量分布用。只给图上能看到的那段时间。"""
        with self.lock:
            if self.heat is None:
                return {"available": False}
            m = self.m15
            if m is None:
                return {"booting": True}
            first = int(m["time"].iloc[-min(400, len(m))])
            tf, price = self.tf_sec, self.price
            data = self.heat.payload(tf, max(int(since or 0), first), price)
            data["key"] = f"{self.source}:{data['key']}"
            return data

    def trace(self) -> dict:
        with self.lock:
            t = self.ai.last_trace if self.ai else None
        return t or {}


FEE_BREAKEVEN_RATE = 0.0005


def _fee_breakeven_price(entry, side, fee_rate=FEE_BREAKEVEN_RATE):
    """含双边手续费的保本平仓价；开仓、平仓均按 Taker 费率估算。"""
    try:
        entry = float(entry)
        fee_rate = float(fee_rate)
    except (TypeError, ValueError):
        return None
    if entry <= 0 or fee_rate < 0 or fee_rate >= 1:
        return None
    if side == "buy":
        return entry * (1.0 + fee_rate) / (1.0 - fee_rate)
    if side == "sell":
        return entry * (1.0 - fee_rate) / (1.0 + fee_rate)
    return None


def _pos(p, price, risk) -> dict:
    d = dataclasses.asdict(p)
    if price is not None and risk:
        d["float_R"] = round(((price - p.entry) if p.side == "buy" else (p.entry - price)) / risk, 3)
    d["risk"] = risk
    d["fee_breakeven_price"] = _fee_breakeven_price(p.entry, p.side)
    d["fee_breakeven_rate"] = FEE_BREAKEVEN_RATE
    return d


def _tp1_step(pos: dict, eid: str, fallback_t, *, offline: bool = False) -> dict | None:
    """构造 TP1 平半仓的前端展示步（供主图标记与时间线复用）。"""
    tp1 = pos.get("tp1")
    tp2 = pos.get("tp2")
    if not tp1 or (tp2 is not None and tp2 == tp1):
        return None
    t = pos.get("tp1_t") or fallback_t
    if not t:
        return None
    realized = round(float(pos.get("realized_R") or 0.0), 3)
    sl = pos.get("sl")
    settled_at = pos.get("tp1_settled_at")
    r_txt = f"（已锁 +{realized:.2f}R）" if realized > 0 else ""
    sl_txt = f"{float(sl):g}" if sl else "原止损"
    tp2_txt = f"{float(tp2):g}" if tp2 else "—"
    return {
        "kind": "decision", "action": "tp1_partial", "side": pos.get("side"),
        "manual": False, "applied": True, "reverse_exit": False, "offline": offline,
        "intrabar": bool(settled_at), "settled_at": settled_at,
        "entry": None, "sl": sl, "tp1": tp1, "tp2": tp2, "realized_R": realized,
        "cycle": None,
        "reason": f"触及 TP1 {float(tp1):g} 自动平半仓{r_txt}，剩半仓保留原止损 {sl_txt} 持有至 TP2 {tp2_txt}。",
        "t": t, "ep": eid, "filled_at": None, "exit": tp1, "outcome": "TP1平半仓",
    }


def _compact_steps(raw_steps: list, eid: str, *, active_pos=None) -> list[dict]:
    """压缩步列表，并在首次进入 TP1 半仓状态的位置补出 TP1 平半仓展示步。"""
    out: list[dict] = []
    tp1_emitted = False
    for s in raw_steps:
        comp = _compact(s, eid)
        if "event" in s:
            out.append(comp)
            continue
        pos = s.get("position") or {}
        ex = s.get("extra") or {}
        dec = s.get("decision") or {}
        act = dec.get("action")
        half_now = bool(pos.get("half_closed") or ex.get("half_closed"))
        if half_now and not tp1_emitted:
            tp1_item = _tp1_step(pos, eid, s.get("t"), offline=bool(ex.get("offline", False)))
            if tp1_item is not None:
                tp1_emitted = True
                if act == "filled":
                    out.append(comp)
                    out.append(tp1_item)
                    continue
                out.append(tp1_item)
        out.append(comp)
    if not tp1_emitted and active_pos is not None and getattr(active_pos, "half_closed", False):
        tp1_item = _tp1_step(dataclasses.asdict(active_pos), eid, getattr(active_pos, "tp1_t", None))
        if tp1_item is not None:
            out.append(tp1_item)
    return out


def _compact(s: dict, eid: str) -> dict:
    """把一步压成页面用的小结构（不带 trace 全文）。"""
    if "event" in s:
        return {"kind": "event", "event": s["event"], "t": s.get("t"), "ep": eid,
                "upper": s.get("upper"), "lower": s.get("lower"), "cycle": s.get("cycle"),
                "n": s.get("n"), "reason": s.get("reason", "")}
    d = s.get("decision", {})
    ex = s.get("extra", {}) or {}
    return {"kind": "decision", "action": d.get("action"), "side": d.get("side"),
            "manual": ex.get('manual', False), "applied": ex.get('applied'),
            "reverse_exit": bool(ex.get("reverse_exit")), "offline": ex.get('offline', False),
            "intrabar": bool(ex.get("intrabar")), "settled_at": ex.get("settled_at"),
            "add": bool(ex.get("add")), "units": (s.get("position") or {}).get("units"),
            "entry": d.get("entry"), "sl": d.get("sl"), "tp1": d.get("tp1"), "tp2": d.get("tp2"),
            "cycle": d.get("cycle"), "reason": d.get("reason", ""), "t": s.get("t"), "ep": eid,
            "filled_at": ex.get("filled_at"), "exit": ex.get("exit"), "outcome": ex.get("outcome")}
