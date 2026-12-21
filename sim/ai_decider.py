"""AI 决策器：做 plan 和逐根 decide。

卡片来源通过 card_provider 注入（可为 None）：
  card_provider(cycle, around_time) -> str  返回拼好的经验卡文本。
"""
from __future__ import annotations
import logging
import inspect
import math
import os
import pandas as pd
from . import llm, prompt as P, config as C
from .engine import ZonePlan, BarDecision, EpisodeState


_LOG = logging.getLogger(__name__)


class AIDecider:
    def __init__(self, card_provider=None, around_time: int | None = None,
                 max_tokens_plan=None, max_tokens_decide=None, temperature=0.3):
        self.card_provider = card_provider
        self.around_time = around_time
        self.mtp = max_tokens_plan
        self.mtd = max_tokens_decide
        self.temp = temperature
        self.usage = {"prompt": 0, "completion": 0, "calls": 0}
        self.last_cycle = "震荡区间"   # 上一根模型报告的周期，用于选 seed/卡
        self.last_trace = None          # 最近一次调用的回放数据(prompt/卡/原始输出)
        self.extra_context = None       # 兼容原有文字回调
        self.market_provider = None
        self.market_context = {}
        self.flow_enabled = None        # 可选 callable()->bool，控制 K 线表是否附带 净量/cvd
        self.add_enabled = None         # 可选 callable()->bool，控制提示词是否允许同向加仓
        self.timeout_context = {}       # 当前轮次/持仓盈亏/尾段平仓资格（由引擎每根更新）
        self.stream_sink = None         # 兼容旧接口：callable(piece,kind)
        self.stream_open = None         # 实盘：callable(phase)，一根K线决策开始时开一段
        self.stream_factory = None      # 实盘：callable(phase, try_idx)->sink，写入当前段
        self.stream_end = None          # 实盘：callable()，一段结束
        self._turn_try = 0              # 本段内第几次调用模型（0=首次，>0=重试）

    def set_timeout_context(self, context: dict | None):
        self.timeout_context = dict(context or {})

    def _chat(self, system, user, max_tokens, phase="decide", *, diagnostics=None):
        options = {"candidate_parser": _parse_plan_json} if phase == "plan" else {}
        sink = None
        if self.stream_factory is not None:
            # 同一根 K 线内的多次调用（空输出重试 / TP1 重挑 / 区间重画）并进一段，
            # 由 _begin_turn/_end_turn 控制段边界；这里只在重试时插一个分隔标记。
            sink = self.stream_factory(phase, self._turn_try)
            self._turn_try += 1
            if os.environ.get("TRADER_AI_SUBPROCESS", "0").strip().lower() in {"1", "true", "yes", "on"}:
                from . import llm_isolated
                return llm_isolated.chat_stream(system, user, max_tokens=max_tokens,
                                                temperature=self.temp, on_piece=sink,
                                                diagnostics=diagnostics, **options)
            return llm.chat_stream(system, user, max_tokens=max_tokens,
                                   temperature=self.temp, on_piece=sink,
                                   diagnostics=diagnostics, **options)
        if self.stream_sink is not None:
            if os.environ.get("TRADER_AI_SUBPROCESS", "0").strip().lower() in {"1", "true", "yes", "on"}:
                from . import llm_isolated
                return llm_isolated.chat_stream(system, user, max_tokens=max_tokens,
                                                temperature=self.temp, on_piece=self.stream_sink,
                                                diagnostics=diagnostics, **options)
            return llm.chat_stream(system, user, max_tokens=max_tokens,
                                   temperature=self.temp, on_piece=self.stream_sink,
                                   diagnostics=diagnostics, **options)
        if os.environ.get("TRADER_AI_SUBPROCESS", "0").strip().lower() in {"1", "true", "yes", "on"}:
            from . import llm_isolated
            return llm_isolated.chat_stream(system, user, max_tokens=max_tokens,
                                            temperature=self.temp, diagnostics=diagnostics,
                                            **options)
        return llm.chat(system, user, max_tokens=max_tokens, temperature=self.temp,
                        diagnostics=diagnostics, **options)

    def _begin_turn(self, phase: str, system: str, user: str, cards_text: str = ""):
        """一根 K 线的决策开始：开一段流（之后的重试都并进这一段）。"""
        self.last_trace = {"phase": phase, "system": system, "user": user, "cards_text": cards_text,
                           "raw_output": "", "attempts": [], "market_context": self.market_context}
        self._turn_try = 0
        if self.stream_open is not None:
            self.stream_open(phase)

    def _end_turn(self):
        if self.stream_end is not None:
            self.stream_end()

    def _acc(self, usage):
        self.usage["prompt"] += usage.get("prompt_tokens", 0)
        self.usage["completion"] += usage.get("completion_tokens", 0)
        self.usage["calls"] += 1

    def _observe(self, frame):
        from .data import replay_market
        self.market_context = {}
        try:
            if self.market_provider:
                self.market_context = self.market_provider(frame) or {}
            elif (market := replay_market()):
                from microstructure.context import at_close
                cutoff = (int(frame['time'].iloc[-1]) + 900) * 1000
                self.market_context = at_close(*market, '15m', cutoff, 900)
        except Exception:
            _LOG.exception('市场快照不可用，本次仅使用价格行为')

    def _extra(self, phase: str) -> str:
        if self.market_context:
            from microstructure.context import describe
            return describe(self.market_context, phase)
        if self.extra_context is None:
            return ""
        try:
            return self.extra_context(phase) or ""
        except Exception:
            return ""

    def _include_flow(self) -> bool:
        fn = getattr(self, "flow_enabled", None)
        if fn is None:
            return True
        try:
            return bool(fn())
        except Exception:
            return True

    def _include_add(self) -> bool:
        fn = getattr(self, "add_enabled", None)
        if fn is None:
            return True
        try:
            return bool(fn())
        except Exception:
            return True

    def plan(self, warmup: pd.DataFrame) -> ZonePlan:
        self._observe(warmup)
        atr = float(warmup["atr"].iloc[-1])
        min_width = C.MIN_TP1_ATR * atr          # 区间上下价距离至少这么宽（点数）
        # 程序先算好"至少间隔多少点"，直接写进提示词，AI 不用自己估 ATR。
        inc_flow = self._include_flow()
        plan_kw = {"min_gap": min_width, "atr": atr, "extra": self._extra("plan")}
        if "include_flow" in inspect.signature(P.build_plan_prompt).parameters:
            plan_kw["include_flow"] = inc_flow
        system, user = P.build_plan_prompt(warmup, **plan_kw)       # 辅助数据放在最新K线之前

        self._begin_turn("plan", system, user)
        d, raw = self._ask_json(system, user, self.mtp, "plan")
        extra_user = user
        self.last_trace["raw_output"] = raw
        if d is None:
            # 兜底：用 warmup 高低点，周期默认震荡
            upper = float(warmup["high"].tail(50).max())
            lower = float(warmup["low"].tail(50).min())
            self.last_cycle = "震荡区间"
            self._end_turn()
            return ZonePlan("震荡区间", upper, lower, reason="模型两次未返回有效区间，使用近期高低点")

        def _parse(dd):
            cyc = dd.get("cycle", "震荡区间")
            cyc = cyc if cyc in C.CYCLES else "震荡区间"
            up, lo = float(dd.get("upper")), float(dd.get("lower"))
            if up < lo:
                up, lo = lo, up
            return cyc, up, lo, _clip_skip(dd.get("skip", 0))

        cycle, upper, lower, skip = _parse(d)

        # 区间宽度 < TP1 最小 ATR -> 打回让 AI 重画区间（最多 MAX_TP1_RETRY 次）。
        # AI 主动跳过的不校验宽度（它已选择不做）。
        if skip == 0 and atr > 0:
            for _ in range(C.MAX_TP1_RETRY):
                if (upper - lower) >= min_width:
                    break
                width_pts = upper - lower
                extra_user = (extra_user +
                    f"\n\n【重画区间】你上次给的区间只有 {width_pts:.2f} 点宽"
                    f"（阻力 {upper:.2f} - 支撑 {lower:.2f}），太窄。规则要求支撑与阻力的距离"
                    f"至少 {min_width:.2f} 点（={C.MIN_TP1_ATR} 个 ATR，当前 ATR≈{atr:.2f}），"
                    f"否则 TP1 放到对侧也到不了最小盈利。请重新给出更宽的支撑阻力；"
                    f"若这段确实没有足够宽的结构，就判为铁丝网、给 skip 跳过。只输出 JSON。")
                d2, raw2 = self._ask_json(system, extra_user, self.mtp, "plan")
                if d2 is None:
                    break
                d, raw = d2, raw2
                cycle, upper, lower, skip = _parse(d2)
                self.last_trace["user"] = extra_user
                self.last_trace["raw_output"] = raw
                if skip > 0:
                    break
            # 重画后仍太窄且 AI 没主动跳 -> 当铁丝网跳过
            if skip == 0 and (upper - lower) < min_width:
                skip = C.SKIP_MIN
                d = dict(d)
                d["reason"] = (f"区间仅 {upper - lower:.2f} 点宽，"
                               f"不足 {min_width:.2f} 点({C.MIN_TP1_ATR} ATR)，按铁丝网跳过")

        self.last_cycle = cycle
        self._end_turn()
        return ZonePlan(cycle=cycle, upper=upper, lower=lower,
                        reason=str(d.get("reason", "")), skip=skip)

    def decide(self, ctx: pd.DataFrame, state: EpisodeState, *, phase: str = "decide") -> BarDecision:
        # 用上一根模型报告的周期选 seed 和卡（第一根用开局 plan 的周期）。
        cycle = self.last_cycle
        self._observe(ctx)
        mode = 'manage' if state.position is not None else 'decide'
        cards_text = ""
        if self.card_provider is not None:
            kwargs = {}
            if self.market_context and 'market_context' in inspect.signature(self.card_provider).parameters:
                kwargs['market_context'] = self.market_context
            cards_text = self.card_provider(cycle, self.around_time, **kwargs) or ""
        state_text = P.state_to_text(state)
        # 当前 ATR，用来量 TP1 够不够 MIN_TP1_ATR
        atr = 0.0
        try:
            atr = float(ctx["atr"].iloc[-1])
        except Exception:
            atr = 0.0
        min_tp1_pts = C.MIN_TP1_ATR * atr        # 程序先算好 TP1 至少离入场多少点
        # 把"至少多少点"直接写进提示词，AI 不用自己估 ATR。
        inc_flow = self._include_flow()
        allow_add = self._include_add()
        dec_kw = {"min_tp1_pts": min_tp1_pts, "atr": atr, "extra": self._extra(mode)}
        if "include_flow" in inspect.signature(P.build_decide_prompt).parameters:
            dec_kw["include_flow"] = inc_flow
        if "allow_add" in inspect.signature(P.build_decide_prompt).parameters:
            dec_kw["allow_add"] = allow_add
        if "timeout_context" in inspect.signature(P.build_decide_prompt).parameters:
            dec_kw["timeout_context"] = self.timeout_context
        system, user = P.build_decide_prompt(ctx, state_text, cycle, cards_text, **dec_kw)
        if self.market_context:
            user = '在决策JSON中增加 flow_effect 字符串，简述市场证据如何影响本次动作；没有影响写 none。\n' + user
        self._begin_turn(phase, system, user, cards_text)
        d, raw = self._ask_json(system, user, self.mtd, phase)
        # TP1 最小 ATR 校验（仅空仓开新单时校验；持仓反向单仅作平仓触发，不校验 TP1）
        extra_user = user
        if d is not None and atr > 0 and state.position is None:
            for _ in range(C.MAX_TP1_RETRY):
                a = d.get("action")
                if a not in ("place_stop", "place_limit"):
                    break
                entry, tp1 = _f(d.get("entry")), _f(d.get("tp1"))
                if not entry or not tp1:
                    break
                tp1_pts = abs(tp1 - entry)
                if tp1_pts >= min_tp1_pts:
                    break
                extra_user = (extra_user +
                    f"\n\n【重挑 TP1】你上次给的 TP1={tp1}，离入场只有 {tp1_pts:.2f} 点，"
                    f"不够。规则要求 TP1 距入场至少 {min_tp1_pts:.2f} 点"
                    f"（={C.MIN_TP1_ATR} 个 ATR，当前 ATR≈{atr:.2f}）。"
                    f"请把 TP1 放到更远的结构目标重做这次决策，其它字段照常，只输出 JSON。")
                d2, raw2 = self._ask_json(system, extra_user, self.mtd, phase)
                if d2 is None:
                    break
                d, raw = d2, raw2

        self.last_trace.update(user=extra_user, raw_output=raw)
        self._end_turn()
        if d is None:
            return BarDecision("hold", reason="模型两次无JSON，保守不动", market_context=self.market_context)
        action = d.get("action", "hold")
        if action not in ("hold", "place_stop", "place_limit", "cancel", "modify", "close"):
            action = "hold"
        rep_cycle = d.get("cycle", "") or ""
        if rep_cycle in C.CYCLES:
            self.last_cycle = rep_cycle
        norm_cycle = rep_cycle if rep_cycle in C.CYCLES else cycle
        return BarDecision(
            action=action,
            market_context=self.market_context,
            flow_effect=str(d.get('flow_effect') or 'none')[:240] if self.market_context else '',
            side=d.get("side", "") or "",
            entry=_f(d.get("entry")),
            sl=_f(d.get("sl")),
            tp1=_f(d.get("tp1")),
            tp2=_f(d.get("tp2")),
            cycle=norm_cycle,
            upper=_f(d.get("upper")),
            lower=_f(d.get("lower")),
            reason=str(d.get("reason", "")),
        )

    def _ask_json(self, system, user, max_tokens, phase):
        """调一次模型，取 JSON；偶发空输出重试一次。返回 (dict|None, 原始文本)。"""
        d, raw = None, ""
        attempts = self.last_trace["attempts"]
        for _ in range(2):
            diag = {"attempt": len(attempts) + 1, "finish_reason": None, "reasoning_chars": 0,
                    "content_chars": 0, "termination": "error", "json_parsed": False}
            try:
                txt, usage = self._chat(system, user, max_tokens, phase, diagnostics=diag)
                self._acc(usage)
                raw = txt
                try:
                    d = _parse_plan_json(txt) if phase == "plan" else llm.extract_json(txt)
                    diag["json_parsed"] = True
                    break
                except ValueError:
                    continue
            except Exception as exc:
                diag["error_type"] = type(exc).__name__
                self._end_turn()
                raise
            finally:
                attempts.append(diag)
                if not diag["json_parsed"] or diag["finish_reason"] == "length":
                    _LOG.warning("AI %s attempt=%d finish_reason=%r termination=%s reasoning_chars=%d "
                                 "content_chars=%d json_parsed=%s error_type=%s", phase, diag["attempt"],
                                 diag["finish_reason"], diag["termination"], diag["reasoning_chars"],
                                 diag["content_chars"], diag["json_parsed"], diag.get("error_type"))
        return d, raw


def _parse_plan_json(text: str) -> dict:
    data = llm.extract_json(text)
    if not isinstance(data, dict):
        raise ValueError("开局区间必须是 JSON 对象")
    for field in ("upper", "lower"):
        value = data.get(field)
        try:
            price = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("开局区间缺少有效价位") from None
        if isinstance(value, bool) or not math.isfinite(price) or price <= 0:
            raise ValueError("开局区间缺少有效价位")
    return data


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _clip_skip(v) -> int:
    """AI 给的 skip 根数，夹在 [SKIP_MIN, SKIP_MAX]；0 或非法=不跳。"""
    try:
        sv = int(v or 0)
    except (TypeError, ValueError):
        return 0
    return max(C.SKIP_MIN, min(C.SKIP_MAX, sv)) if sv > 0 else 0


if __name__ == "__main__":
    import random
    from . import data as D
    from .engine import run_episode
    df = D.load_m15()
    rng = random.Random(2026)
    ai = AIDecider()
    ep = run_episode(df, ai, "ep_ai_0001", rng, train_only=True)
    print("周期:", ep.cycle, "上下价:", round(ep.upper, 2), round(ep.lower, 2))
    print("plan理由:", ep.zone_plan_reason)
    print("步数:", len(ep.steps), "结局:", ep.outcome, "R:", ep.result_R)
    print("token用量:", ai.usage)
    # 打印前几步决策看看
    for s in ep.steps[:6]:
        d = s["decision"]
        print(f"  bar{s['bar_index']} {d['action']} {d.get('side','')} "
              f"理由={d['reason'][:40]}")
