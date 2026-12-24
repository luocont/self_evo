/* Self-Evolving Trader · 实战看盘前端
   轮询 /api/state（1s）和 /api/bars（1s），画 M15/H1、区间带、价位线、事件竖线。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const LW = window.LightweightCharts;
  const CSS = getComputedStyle(document.documentElement);
  const col = n => CSS.getPropertyValue(n).trim();
  const C = {
    up: col("--up"), down: col("--down"), ema: col("--ema"), res: col("--res"), sup: col("--sup"),
    entry: col("--entry"), sl: col("--sl"), tp: col("--tp"),
    order: col("--ev-order"), cancel: col("--ev-cancel"), fill: col("--ev-fill"), tp1: col("--ev-tp1"), exit: col("--ev-exit"), accent: col("--accent"),
  };
  const CYCLE_COLOR = { "极速上涨": "#34f5c8", "极速下跌": "#ff5c7a", "上涨通道": "#4ade80",
                        "下跌通道": "#f87171", "震荡区间": "#a78bfa" };
  const ACT = { hold: "不动", place_stop: "挂突破单", place_limit: "挂限价单", cancel: "撤单",
                modify: "延伸止盈", close: "平仓", filled: "成交", tp1_partial: "TP1平半仓", auto_exit: "出场" };
  const EVT = { init_zone: "给出区间", rezone: "换区间", skip: "跳过", skip_interrupt: "波动打断" };

  const pad = n => String(n).padStart(2, "0");
  const fmtCountdown = sec => {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  };
  const hm = t => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const mdhm = t => { const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}`; };
  const ymdhm = t => { const d = new Date(t * 1000); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}`; };
  const fx = (v, d = 2) => (v === null || v === undefined || v === 0 || isNaN(v)) ? "—" : Number(v).toFixed(d);
  const esc = s => String(s ?? "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

  /* ---------------- 图表 ---------------- */
  function makeChart(el, opts = {}) {
    return LW.createChart(el, Object.assign({
      autoSize: true,
      layout: { background: { type: "solid", color: "transparent" }, textColor: "#7a8a9e",
                fontFamily: "JetBrains Mono, Consolas, monospace", fontSize: 11, attributionLogo: false },
      grid: { vertLines: { color: "rgba(120,190,235,0.05)" }, horzLines: { color: "rgba(120,190,235,0.06)" } },
      rightPriceScale: { borderColor: "rgba(120,190,235,0.14)", scaleMargins: { top: 0.08, bottom: 0.08 } },
      timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 14, barSpacing: 8,
                   timeVisible: true, secondsVisible: false,
                   tickMarkFormatter: t => hm(t) },
      crosshair: { mode: LW.CrosshairMode.Normal,
                   vertLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" },
                   horzLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" } },
      localization: { timeFormatter: t => mdhm(t), priceFormatter: p => p.toFixed(2) },
    }, opts));
  }
  const candleOpts = { upColor: C.up, downColor: C.down, borderUpColor: C.up, borderDownColor: C.down,
                       wickUpColor: C.up, wickDownColor: C.down, priceLineColor: C.accent };

  const m15 = makeChart($("m15Chart"));
  const m15c = m15.addCandlestickSeries(candleOpts);
  const m15e = m15.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                   lastValueVisible: false, crosshairMarkerVisible: false });
  const h1 = makeChart($("h1Chart"), { timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 8,
                       barSpacing: 6, timeVisible: true, tickMarkFormatter: t => hm(t) } });
  const h1c = h1.addCandlestickSeries(candleOpts);
  const h1e = h1.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                 lastValueVisible: false, crosshairMarkerVisible: false });

  // 副图：成交量柱（主周期每根的成交量，涨绿跌红）+ 蓝色 CVD 累计主动净量曲线。和大周期二选一，默认成交量。
  const h1v = h1.addHistogramSeries({ priceFormat: { type: "volume" }, priceLineVisible: false,
                                      lastValueVisible: false });
  const h1cvd = h1.addLineSeries({ priceScaleId: "cvd", color: "#38bdf8", lineWidth: 2,
                                   priceLineVisible: false, lastValueVisible: false,
                                   crosshairMarkerVisible: true });
  h1.priceScale("cvd").applyOptions({ visible: false, scaleMargins: { top: 0.1, bottom: 0.1 } });
  let subMode = localStorage.getItem("subMode") === "htf" ? "htf" : "vol";
  let lastH1Len = 0, baseTagTxt = "", highTagTxt = "";
  let lastM15Bars = [], lastH1Bars = [], lastForming = null, lastFormingH1 = null;
  let lastClosedCvd = 0, hasCvdData = false;
  const volBar = b => ({ time: b.time, value: b.vol ?? b.tick_volume ?? 0,
                         color: b.close >= b.open ? "rgba(46,230,182,0.55)" : "rgba(255,92,122,0.55)" });

  function buildCvdSeries(bars) {
    let acc = 0, any = false;
    const pts = [];
    for (const b of bars) {
      if (b.delta != null && isFinite(b.delta)) {
        acc += Number(b.delta);
        any = true;
        pts.push({ time: b.time, value: acc });
      }
    }
    return { pts, end: acc, any };
  }

  // 副图只放当前模式那一路数据：两路混在同一张图会撑出不同的时间轴点集，柱子就和主图错位。
  function renderSubBars() {
    const vol = subMode === "vol";
    const m15bars = lastForming ? lastM15Bars.concat([lastForming]) : lastM15Bars;
    const h1bars = lastFormingH1 ? lastH1Bars.concat([lastFormingH1]) : lastH1Bars;
    h1v.setData(vol ? m15bars.map(volBar) : []);
    const closedCvd = buildCvdSeries(lastM15Bars);
    lastClosedCvd = closedCvd.end;
    hasCvdData = closedCvd.any || (lastForming != null && lastForming.delta != null && isFinite(lastForming.delta));
    if (vol && hasCvdData) {
      const pts = closedCvd.pts.slice();
      if (lastForming && lastForming.delta != null && isFinite(lastForming.delta)) {
        pts.push({ time: lastForming.time, value: lastClosedCvd + Number(lastForming.delta) });
      }
      h1cvd.setData(pts);
    } else {
      h1cvd.setData([]);
    }
    if (vol) $("h1Title").textContent = hasCvdData ? "成交量 · CVD" : "成交量";
    h1c.setData(vol ? [] : h1bars.map(b => ({ time: b.time, open: b.open, high: b.high,
                                              low: b.low, close: b.close })));
    h1e.setData(vol ? [] : h1bars.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
  }

  function applySubMode() {
    const vol = subMode === "vol";
    h1c.applyOptions({ visible: !vol }); h1e.applyOptions({ visible: !vol });
    h1v.applyOptions({ visible: vol }); h1cvd.applyOptions({ visible: vol });
    renderSubBars();
    $("h1Title").textContent = vol ? (hasCvdData ? "成交量 · CVD" : "成交量") : "大方向";
    $("highTag").textContent = vol ? baseTagTxt : highTagTxt;
    const r = vol ? m15.timeScale().getVisibleLogicalRange()
                  : (lastH1Len ? { from: lastH1Len - 120, to: lastH1Len + 8 } : null);
    if (r) h1.timeScale().setVisibleLogicalRange(r);
  }
  // 成交量模式下，副图时间轴跟着主图走（两边根数一致，逻辑区间直接复用）
  m15.timeScale().subscribeVisibleLogicalRangeChange(r => {
    if (subMode === "vol" && r) h1.timeScale().setVisibleLogicalRange(r);
  });
  applySubMode();

  let barTimes = new Set();
  let lastM15Len = 0, lastM15T = 0, firstLoad = true, lastBarT = 0, lastMarket = "";
  let cardRanges = [], cardRangesSeq = 0, lastCardRangeAt = 0;
  let showCardRanges = localStorage.getItem("showCardRanges") !== "0";
  let hoveredCardIds = new Set(), focusedCardId = "";

  // 每次换市场或变更品种/周期都开启新一代视图，旧请求即使晚到也不能覆盖它。
  let view = new AbortController(), activeId = null, stream = null, mutating = false;
  let marketTimer = null, marketData = null, marketVersion = 0;
  const marketHeaders = () => activeId ? { "X-Market-Id": activeId } : {};
  const displayKey = key => activeId ? `market:${activeId}:${key}` : key;
  const matchesView = data => !data.market_id || data.market_id === activeId;
  const pendingReads = new Map();
  async function readView(path) {
    const { signal } = view;
    const key = path.split('?')[0];
    if (pendingReads.get(key) === signal) return;
    pendingReads.set(key, signal);
    try {
      const res = await fetch(path, { cache: 'no-store', signal });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || '服务未连接');
      if (!signal.aborted && (key === '/api/state' || matchesView(data))) return data;
    } catch (e) {
      if (!signal.aborted && key === '/api/state') setAi({ err: '服务未连接' });
    } finally {
      if (pendingReads.get(key) === signal) pendingReads.delete(key);
    }
  }

  function syncCardRangeUI() {
    const countEl = $("cardRangeCount");
    if (countEl) countEl.textContent = cardRanges.length;
    const lg = $("lgCards");
    if (lg) {
      lg.classList.toggle("off", !showCardRanges);
      lg.title = showCardRanges
        ? "点击隐藏经验卡来源时间段；悬停 K 线可查看覆盖该时段的经验卡"
        : "点击显示经验卡来源时间段";
    }
    const setting = $("setCardRanges");
    if (setting && setting.checked !== showCardRanges) setting.checked = showCardRanges;
    if (!showCardRanges) {
      hoveredCardIds.clear();
      const tip = $("cardRangeTip");
      if (tip) tip.hidden = true;
    }
    renderCardRangeList();
  }

  function renderCardRangeList() {
    const box = $("cardRangeList");
    if (!box) return;
    if (!cardRanges.length) {
      box.innerHTML = `<div class="crl-note">当前市场暂无带时间信息的经验卡。</div>`;
      return;
    }
    const rows = cardRanges.slice().reverse().map(c => {
      const color = CYCLE_COLOR[c.cycle] || "#fbbf24";
      const bars = c.context_start_time && c.decision_time && c.interval_sec
        ? Math.round((c.decision_time - c.context_start_time) / c.interval_sec) : null;
      const action = ACT[c.action] || c.action || "—";
      return `<tr data-card-id="${esc(c.id)}"${focusedCardId === c.id ? ' class="focus"' : ""}>
        <td class="crl-id" title="${esc(c.id)}">${esc(c.id)}</td>
        <td><span style="color:${color}">●</span> ${esc(c.cycle)}</td>
        <td>${esc(action)}${c.outcome ? " · " + esc(c.outcome) : ""}</td>
        <td class="crl-range" title="${ymdhm(c.context_start_time)} → ${ymdhm(c.decision_time)}">${mdhm(c.context_start_time)} → ${mdhm(c.decision_time)}${bars ? `（${bars}×${esc(c.interval)}）` : ""}</td>
        <td class="crl-time" title="${ymdhm(c.decision_time)}">${mdhm(c.decision_time)}</td>
      </tr>`;
    }).join("");
    box.innerHTML = `<details${cardRanges.length <= 6 ? " open" : ""}><summary>当前市场经验卡来源时间段（${cardRanges.length} 张）</summary>
      <div class="crl-note">样本区间为经验卡实际读取的 ${cardRanges[0]?.interval || ""} K 线上下文；点击一行可定位到对应区间。</div>
      <div class="crl-wrap"><table><thead><tr><th>卡片</th><th>周期</th><th>动作 / 结果</th><th>来源样本区间</th><th>决策时点</th></tr></thead>
      <tbody>${rows}</tbody></table></div></details>`;
    box.querySelectorAll("tr[data-card-id]").forEach(row => {
      row.onclick = () => focusCardRange(row.dataset.cardId);
    });
  }

  function focusCardRange(id) {
    const card = cardRanges.find(c => c.id === id);
    if (!card) return;
    focusedCardId = focusedCardId === id ? "" : id;
    renderCardRangeList();
    if (focusedCardId && lastM15Bars.length) {
      const mid = (card.context_start_time + card.decision_time) / 2;
      let idx = lastM15Bars.findIndex(b => b.time >= mid);
      if (idx < 0) idx = lastM15Bars.length - 1;
      const visible = m15.timeScale().getVisibleLogicalRange?.();
      const span = visible ? Math.max(40, Math.round(visible.to - visible.from)) : 120;
      const from = Math.max(0, idx - Math.round(span / 2));
      m15.timeScale().setVisibleLogicalRange({ from, to: Math.min(lastM15Bars.length + 14, from + span) });
    }
    if (focusedCardId) setTimeout(() => {
      if (focusedCardId === id) { focusedCardId = ""; renderCardRangeList(); }
    }, 8000);
  }

  async function loadCardRanges(force = false) {
    if (!S || S.booting || view.signal.aborted) return;
    const now = Date.now();
    if (!force && now - lastCardRangeAt < 60000) return;
    lastCardRangeAt = now;
    const current = view, seq = ++cardRangesSeq;
    const wanted = { source: S.source || "", symbol: S.symbol || "", interval: S.interval || "" };
    const query = new URLSearchParams(wanted).toString();
    try {
      const res = await fetch(`/api/experience-card-ranges?${query}`, { cache: "no-store", signal: current.signal });
      const data = await res.json();
      if (!res.ok || current !== view || current.signal.aborted || seq !== cardRangesSeq) return;
      if (!S || S.source !== wanted.source || S.symbol !== wanted.symbol || S.interval !== wanted.interval) return;
      cardRanges = Array.isArray(data.cards) ? data.cards : [];
      syncCardRangeUI();
    } catch (e) {
      if (!current.signal.aborted && seq === cardRangesSeq) {
        cardRanges = [];
        syncCardRangeUI();
      }
    }
  }

  async function loadBars() {
    if (!S || mutating) return;
    const current = view, d = await readView('/api/bars');
    if (!d || view !== current) return;
    if (d.booting) {
      if (lastMarket) {
        [m15c, m15e, h1c, h1e, h1v, h1cvd].forEach(series => series.setData([]));
        startMarket("");
      }
      return;
    }
    const market = JSON.stringify(d.market || []);
    if (d.market && market !== JSON.stringify([S.source, S.symbol, S.interval])) return;
    if (market !== lastMarket) startMarket(market);
    const m = d.m15.map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close }));
    const lastT = m.length ? m[m.length - 1].time : 0;
    if (m.length !== lastM15Len || lastT !== lastM15T) {
      m15c.setData(m);
      m15e.setData(d.m15.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
      lastM15Len = m.length; lastM15T = lastT;
      barTimes = new Set(m.map(b => b.time));
      lastH1Len = d.h1.length;
      lastM15Bars = d.m15; lastH1Bars = d.h1;
      lastForming = d.forming || null; lastFormingH1 = d.forming_h1 || null;
      renderSubBars();
      if (firstLoad) {
        m15.timeScale().setVisibleLogicalRange({ from: m.length - 150, to: m.length + 14 });
        h1.timeScale().setVisibleLogicalRange(subMode === "vol"
          ? { from: m.length - 150, to: m.length + 14 }
          : { from: d.h1.length - 120, to: d.h1.length + 8 });
        firstLoad = false;
      }
    }
    if (d.forming) {
      m15c.update(d.forming); barTimes.add(d.forming.time);
      lastForming = d.forming;
      if (subMode === "vol") {
        h1v.update(volBar(d.forming));   // 正在走的这根也显示成交量
        if (hasCvdData && d.forming.delta != null && isFinite(d.forming.delta)) {
          h1cvd.update({ time: d.forming.time, value: lastClosedCvd + Number(d.forming.delta) });
        }
      }
    }
    lastBarT = Math.max(lastM15T, d.forming ? d.forming.time : 0);
    if (d.forming_h1) {
      lastFormingH1 = d.forming_h1;
      if (subMode === "htf") h1c.update(d.forming_h1);
    }
    loadCardRanges();
  }

  function startMarket(key) {
    lastMarket = key;
    firstLoad = true;
    lastM15Len = lastM15T = lastH1Len = lastBarT = 0;
    lastM15Bars = []; lastH1Bars = []; lastForming = null; lastFormingH1 = null;
    lastClosedCvd = 0; hasCvdData = false;
    barTimes.clear();
    setPriceLines({});
    setEvents({});
    curPlan = null;
    HEAT = null;
    tlSig = "";
    cardRangesSeq++;
    cardRanges = [];
    hoveredCardIds.clear();
    focusedCardId = "";
    lastCardRangeAt = 0;
    syncCardRangeUI();
  }

  /* ---------- 价位线（挂单/持仓）与事件标记 ---------- */
  let priceLines = [], plSig = "";
  function setPriceLines(s) {
    const lines = [];
    const p = s.position, o = s.pending;
    if (p) {
      lines.push([p.entry, C.entry, "入场"], [p.sl, C.sl, "止损"]);
      if (!s.ai_managed_exit) lines.push([p.tp1, C.tp, "TP1"]);
      if (p.fee_breakeven_price)
        lines.push([p.fee_breakeven_price, C.accent, "含费保本"]);
      if (s.ai_managed_exit && Number(p.ai_tp) > 0)
        lines.push([Number(p.ai_tp), C.tp, "AI动态止盈"]);
      if (!s.ai_managed_exit && p.tp2 && p.tp2 !== p.tp1) lines.push([p.tp2, C.tp, "TP2"]);
      if (o && o.side !== p.side && o.entry)
        lines.push([o.entry, C.sl, o.kind === "stop" ? "反向平仓(突破)" : o.kind === "market" ? "反向平仓(市价)" : "反向平仓(限价)"]);
    } else if (o) {
      lines.push([o.entry, C.entry, o.kind === "stop" ? "突破挂单" : o.kind === "market" ? "市价复投" : "限价挂单"], [o.sl, C.sl, "止损"]);
      if (!s.ai_managed_exit) {
        lines.push([o.tp1, C.tp, "TP1"]);
        if (o.tp2 && o.tp2 !== o.tp1) lines.push([o.tp2, C.tp, "TP2"]);
      }
    }
    const sig = JSON.stringify(lines);
    if (sig === plSig) return;
    plSig = sig;
    priceLines.forEach(l => m15c.removePriceLine(l));
    priceLines = lines.map(([price, color, title]) => m15c.createPriceLine({
      price, color, title, lineWidth: 1, lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true }));
  }

  let chartEvents = [], mkSig = "";
  function setEvents(s) {
    const steps = [...(s.history || []).slice(-3).flatMap(h => h.steps), ...(s.timeline || [])];
    const ev = [];
    for (const st of steps) {
      if (st.kind !== "decision" || !st.t) continue;
      if (st.action === "place_stop" || st.action === "place_limit")
        ev.push({ t: st.t, type: "order", side: st.side,
                  text: st.reverse_exit ? "平仓挂单" : (st.side === "buy" ? "挂多" : "挂空") });
      else if (st.action === "cancel" && st.applied !== false)
        ev.push({ t: st.t, type: "cancel", text: "撤单" });
      else if (st.action === "filled") ev.push({ t: st.t, type: "fill", text: "成交" });
      else if (st.action === "tp1_partial") ev.push({ t: st.t, type: "tp1", text: "TP1半仓" });
      else if (st.action === "auto_exit" || (st.action === "close" && st.applied !== false))
        ev.push({ t: st.t, type: "exit", text: st.outcome || "平仓" });
    }
    chartEvents = ev;
    const markers = ev.filter(e => barTimes.has(e.t)).map(e => ({
      time: e.t,
      position: e.type === "order" ? (e.side === "buy" ? "belowBar" : "aboveBar") : "aboveBar",
      color: e.type === "order" ? C.order : e.type === "cancel" ? C.cancel : e.type === "fill" ? C.fill : e.type === "tp1" ? C.tp1 : C.exit,
      shape: e.type === "order" ? (e.side === "buy" ? "arrowUp" : "arrowDown") : (e.type === "fill" || e.type === "cancel") ? "circle" : "square",
      text: e.text,
    })).sort((a, b) => a.time - b.time);
    const sig = JSON.stringify(markers);
    if (sig !== mkSig) { mkSig = sig; m15c.setMarkers(markers); }
  }

  /* ---------- 覆盖层：区间带 + 事件竖线 ---------- */
  const ov = $("m15Overlay"), octx = ov.getContext("2d");
  let curPlan = null;

  function timeToCoord(t, stepSec) {
    const bars = lastM15Bars;
    if (!bars.length || t === null || t === undefined) return null;
    const ts = m15.timeScale();
    let x = ts.timeToCoordinate(t);
    if (x !== null) return x;
    let lo = 0, hi = bars.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (bars[mid].time < t) lo = mid + 1; else hi = mid;
    }
    const spacing = ts.options().barSpacing || 8;
    const step = stepSec || 300;
    if (lo === 0) {
      const x0 = ts.timeToCoordinate(bars[0].time);
      return x0 === null ? null : x0 - ((bars[0].time - t) / step) * spacing;
    }
    if (lo >= bars.length) {
      const xl = ts.timeToCoordinate(bars[bars.length - 1].time);
      return xl === null ? null : xl + ((t - bars[bars.length - 1].time) / step) * spacing;
    }
    const xa = ts.timeToCoordinate(bars[lo - 1].time);
    const xb = ts.timeToCoordinate(bars[lo].time);
    if (xa === null || xb === null) return null;
    const frac = (t - bars[lo - 1].time) / Math.max(1, bars[lo].time - bars[lo - 1].time);
    return xa + frac * (xb - xa);
  }

  function drawOverlay() {
    const box = ov.getBoundingClientRect(), dpr = devicePixelRatio || 1;
    if (ov.width !== Math.round(box.width * dpr) || ov.height !== Math.round(box.height * dpr)) {
      ov.width = Math.round(box.width * dpr); ov.height = Math.round(box.height * dpr);
    }
    octx.setTransform(dpr, 0, 0, dpr, 0, 0);
    octx.clearRect(0, 0, box.width, box.height);
    const paneW = box.width - m15.priceScale("right").width();
    const paneH = box.height - m15.timeScale().height();
    octx.save(); octx.beginPath(); octx.rect(0, 0, paneW, paneH); octx.clip();
    octx.font = "600 10.5px JetBrains Mono, monospace";

    if (showCardRanges && cardRanges.length && lastM15Bars.length) {
      for (const c of cardRanges) {
        if (c.context_start_time == null || c.decision_time == null) continue;
        const step = c.interval_sec || 300;
        const x1 = timeToCoord(c.context_start_time, step);
        const xd = timeToCoord(c.decision_time, step);
        const xe = c.end_time != null ? timeToCoord(c.end_time, step) : xd;
        if (x1 === null || xd === null) continue;
        const color = CYCLE_COLOR[c.cycle] || "#fbbf24";
        const active = hoveredCardIds.has(c.id) || focusedCardId === c.id;
        const left = Math.min(x1, xd), width = Math.max(1, Math.abs(xd - x1));
        octx.globalAlpha = active ? 0.18 : 0.045;
        octx.fillStyle = color;
        octx.fillRect(left, 0, width, paneH);
        if (xe !== null && xe > xd) {
          octx.globalAlpha = active ? 0.09 : 0.022;
          octx.fillRect(xd, 0, xe - xd, paneH);
        }
        octx.strokeStyle = color;
        octx.lineWidth = active ? 1.6 : 1;
        octx.globalAlpha = active ? 0.95 : 0.28;
        octx.beginPath(); octx.moveTo(x1, 0); octx.lineTo(x1, paneH); octx.stroke();
        if (active) {
          octx.globalAlpha = 0.95;
          octx.setLineDash([4, 4]);
          octx.beginPath(); octx.moveTo(xd, 0); octx.lineTo(xd, paneH); octx.stroke();
          octx.setLineDash([]);
        }
        if (active) {
          octx.globalAlpha = 1;
          octx.fillStyle = color;
          octx.fillRect(left, 0, Math.max(2, width), 3);
        }
      }
      octx.globalAlpha = 1;
    }

    if (curPlan) {
      const band = (b, color, label, price) => {
        if (!b) return;
        const y1 = m15c.priceToCoordinate(b[1]), y2 = m15c.priceToCoordinate(b[0]);
        if (y1 === null || y2 === null) return;
        const g = octx.createLinearGradient(0, 0, paneW, 0);
        g.addColorStop(0, color + "08"); g.addColorStop(.6, color + "1c"); g.addColorStop(1, color + "30");
        octx.fillStyle = g; octx.fillRect(0, Math.min(y1, y2), paneW, Math.abs(y2 - y1));
        const yc = m15c.priceToCoordinate(price);
        if (yc !== null) {
          octx.strokeStyle = color; octx.globalAlpha = .85; octx.setLineDash([6, 4]); octx.lineWidth = 1.2;
          octx.beginPath(); octx.moveTo(0, yc); octx.lineTo(paneW, yc); octx.stroke(); octx.setLineDash([]);
          octx.globalAlpha = 1;
          const txt = `${label} ${price.toFixed(2)}`;
          const tw = octx.measureText(txt).width;
          octx.fillStyle = "rgba(5,9,16,0.85)";
          octx.fillRect(6, yc - 17, tw + 12, 15);
          octx.strokeStyle = color; octx.globalAlpha = .6; octx.lineWidth = 1;
          octx.strokeRect(6.5, yc - 16.5, tw + 11, 14);
          octx.globalAlpha = 1; octx.fillStyle = color;
          octx.fillText(txt, 12, yc - 6);
        }
      };
      band(curPlan.upper_band, C.res, "阻力", curPlan.upper);
      band(curPlan.lower_band, C.sup, "支撑", curPlan.lower);
    }

    for (const e of chartEvents) {
      const x = m15.timeScale().timeToCoordinate(e.t);
      if (x === null) continue;
      const color = e.type === "order" ? C.order : e.type === "cancel" ? C.cancel : e.type === "fill" ? C.fill : e.type === "tp1" ? C.tp1 : C.exit;
      octx.strokeStyle = color; octx.globalAlpha = .55; octx.setLineDash([3, 4]); octx.lineWidth = 1;
      octx.beginPath(); octx.moveTo(x, 0); octx.lineTo(x, paneH); octx.stroke(); octx.setLineDash([]);
      octx.globalAlpha = 1;
    }
    octx.restore();
    requestAnimationFrame(drawOverlay);
  }
  requestAnimationFrame(drawOverlay);

  function renderCardRangeTip(param) {
    const tip = $("cardRangeTip");
    if (!tip) return;
    const t = param && param.point && param.time != null ? Number(param.time) : NaN;
    if (!showCardRanges || !cardRanges.length || !Number.isFinite(t)) {
      tip.hidden = true;
      hoveredCardIds.clear();
      return;
    }
    const hits = cardRanges.filter(c =>
      c.context_start_time != null && c.decision_time != null &&
      t >= c.context_start_time && t <= (c.end_time ?? c.decision_time)
    ).sort((a, b) => b.decision_time - a.decision_time);
    hoveredCardIds = new Set(hits.map(c => c.id));
    if (!hits.length) { tip.hidden = true; return; }
    const shown = hits.slice(0, 6);
    const html = `<div class="crt-head">经验卡来源时间段 · 命中 ${hits.length} 张</div>` + shown.map(c => {
      const color = CYCLE_COLOR[c.cycle] || "#fbbf24";
      const bars = c.context_start_time && c.interval_sec
        ? Math.round((c.decision_time - c.context_start_time) / c.interval_sec) : null;
      const action = ACT[c.action] || c.action || "—";
      return `<div class="crt-card">
        <div class="crt-title"><i style="background:${color}"></i>${esc(c.cycle)} · ${esc(c.id)}</div>
        <div class="crt-row">来源样本 <b>${ymdhm(c.context_start_time)} → ${ymdhm(c.decision_time)}</b></div>
        <div class="crt-row">决策时点 <b>${ymdhm(c.decision_time)}</b>${bars ? `（${bars}×${esc(c.interval)}）` : ""}</div>
        <div class="crt-row">整局结束 <b>${c.end_time ? ymdhm(c.end_time) : "—"}</b> · ${esc(action)}${c.outcome ? " · " + esc(c.outcome) : ""}</div>
      </div>`;
    }).join("") + (hits.length > shown.length ? `<div class="crt-row">还有 ${hits.length - shown.length} 张，请在设置 → 经验卡库查看全部。</div>` : "");
    tip.innerHTML = html;
    tip.hidden = false;
    const rect = ov.parentElement.getBoundingClientRect();
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    let left = param.point.x + 14, top = param.point.y + 14;
    if (left + tw > rect.width - 8) left = param.point.x - tw - 14;
    if (top + th > rect.height - 8) top = param.point.y - th - 14;
    tip.style.left = Math.max(8, left) + "px";
    tip.style.top = Math.max(8, top) + "px";
  }
  m15.subscribeCrosshairMove(renderCardRangeTip);

  /* ---------- 挂单热力图 + 成交量分布（画在 K 线下面，K 线透明所以能透出来） ---------- */
  const hv = $("m15Heat"), hctx = hv.getContext("2d");
  let showHeat = localStorage.getItem("showHeat") !== "0";
  let showVP = localStorage.getItem("showVP") !== "0";
  let HEAT = null, heatSig = "";
  const lerp = (a, b, t) => Math.round(a + (b - a) * t);

  function applyHeatToggle(binance = true) {
    $("lgHeat").classList.toggle("off", !binance || !showHeat);
    $("lgVp").classList.toggle("off", !binance || !showVP);
    heatSig = "";
  }

  // 色阶上限：取所有格子挂单量的 95 分位，免得一堵大墙把别的都压暗
  function calcScale(cols) {
    const a = [];
    for (const cells of cols.values()) for (const c of cells) a.push(Math.abs(c[1]));
    if (!a.length) return 1;
    a.sort((x, y) => x - y);
    return a[Math.min(a.length - 1, Math.floor(a.length * 0.95))] || 1;
  }

  // 把所有列画成一张小图（一格一个像素），画到屏幕上时再拉伸，缩放拖动才不卡
  function buildHeatImg() {
    let t0 = Infinity, t1 = -Infinity, i0 = Infinity, i1 = -Infinity;
    for (const [t, cells] of HEAT.cols) {
      if (!cells.length) continue;
      if (t < t0) t0 = t; if (t > t1) t1 = t;
      for (const c of cells) { if (c[0] < i0) i0 = c[0]; if (c[0] > i1) i1 = c[0]; }
    }
    if (t0 === Infinity) return null;
    const nC = Math.round((t1 - t0) / HEAT.colSec) + 1, nR = i1 - i0 + 1;
    if (nC > 4000 || nR > 1500) return null;
    const cv = document.createElement("canvas"); cv.width = nC; cv.height = nR;
    const g = cv.getContext("2d"), img = g.createImageData(nC, nR), px = img.data;
    for (const [t, cells] of HEAT.cols) {
      const cx = Math.round((t - t0) / HEAT.colSec);
      for (const [i, v] of cells) {
        const o = ((i1 - i) * nC + cx) * 4;
        const k = Math.pow(Math.min(1, Math.abs(v) / HEAT.scale), 0.6);
        if (v > 0) { px[o] = lerp(14, 120, k); px[o + 1] = lerp(116, 255, k); px[o + 2] = lerp(144, 230, k); }
        else { px[o] = lerp(140, 255, k); px[o + 1] = lerp(30, 130, k); px[o + 2] = lerp(70, 150, k); }
        px[o + 3] = Math.round(255 * (0.08 + 0.62 * k));
      }
    }
    g.putImageData(img, 0, 0);
    return { cv, t0, nC, i0, i1 };
  }

  async function loadHeat() {
    if (!S || mutating || S.booting || !isBinanceSource(S.source)) return;
    try {
      const since = HEAT && HEAT.last ? HEAT.last - 2 * HEAT.colSec : 0;
      const current = view, d = await readView(`/api/heat?since=${since}`);
      if (!d || current !== view) return;
      if (d.booting || d.available === false || (S && !isBinanceSource(S.source))) { HEAT = null; return; }
      if (!HEAT || d.key !== HEAT.key) {         // 第一次、换品种、换周期、服务重启：从头来
        HEAT = { key: d.key, cols: new Map(), last: 0, ver: 0, img: null, ref: d.price || 0 };
        if (since !== 0) return loadHeat();   // 刚才只要了增量，现在要全量
      }
      HEAT.colSec = d.col_sec; HEAT.step = d.step; HEAT.bin = d.bin;
      for (const c of d.cols) { HEAT.cols.set(c.t, c.c); if (c.t > HEAT.last) HEAT.last = c.t; }
      HEAT.vp = d.vp; HEAT.depth = d.depth;
      if (!HEAT.ref && d.price) HEAT.ref = d.price;
      HEAT.scale = calcScale(HEAT.cols);
      HEAT.img = buildHeatImg();
      HEAT.ver++;
    } catch { /* 下次再试 */ }
  }

  function drawHeat() {
    requestAnimationFrame(drawHeat);
    const box = hv.getBoundingClientRect(), dpr = devicePixelRatio || 1;
    const W = Math.round(box.width * dpr), H = Math.round(box.height * dpr);
    const ts = m15.timeScale();
    const on = HEAT && lastBarT && (showHeat || showVP);
    let xc = null, spacing = 8, yA = null, yB = null;
    if (on) {
      xc = ts.timeToCoordinate(lastBarT);
      const x0 = ts.logicalToCoordinate(0), x1 = ts.logicalToCoordinate(1);
      if (x0 !== null && x1 !== null) spacing = x1 - x0;
      yA = m15c.priceToCoordinate(HEAT.ref); yB = m15c.priceToCoordinate(HEAT.ref + 50 * (HEAT.bin || 1));
    }
    const f = v => v === null ? "n" : v.toFixed(1);
    const sig = [W, H, on ? HEAT.ver : -1, f(xc), spacing.toFixed(2), f(yA), f(yB), showHeat, showVP].join("|");
    if (sig === heatSig) return;               // 什么都没变就不重画
    heatSig = sig;
    if (hv.width !== W || hv.height !== H) { hv.width = W; hv.height = H; }
    hctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    hctx.clearRect(0, 0, box.width, box.height);
    if (!on || xc === null) return;
    const paneW = box.width - m15.priceScale("right").width();
    const paneH = box.height - ts.height();
    hctx.save(); hctx.beginPath(); hctx.rect(0, 0, paneW, paneH); hctx.clip();
    const X = t => xc + (((t - lastBarT) / HEAT.step) - 0.5) * spacing;
    const bin = HEAT.bin;

    if (showHeat && HEAT.img) {
      const im = HEAT.img;
      const xL = X(im.t0), xR = X(im.t0 + im.nC * HEAT.colSec);
      const yT = m15c.priceToCoordinate((im.i1 + 1) * bin), yBt = m15c.priceToCoordinate(im.i0 * bin);
      if (yT !== null && yBt !== null && xR > xL && yBt > yT) {
        hctx.imageSmoothingEnabled = true;
        hctx.drawImage(im.cv, xL, yT, xR - xL, yBt - yT);
      }
    }

    if (showVP && HEAT.vp && HEAT.vp.rows.length) {
      const vp = HEAT.vp, vb = vp.bin;
      let vmax = 0; for (const r of vp.rows) if (r[1] > vmax) vmax = r[1];
      const maxW = Math.min(190, paneW * 0.17);
      for (const [i, v] of vp.rows) {
        const yT = m15c.priceToCoordinate((i + 1) * vb), yBt = m15c.priceToCoordinate(i * vb);
        if (yT === null || yBt === null) continue;
        const mid = (i + 0.5) * vb, w = maxW * v / vmax;
        hctx.fillStyle = (mid >= vp.val && mid <= vp.vah) ? "rgba(167,139,250,0.46)" : "rgba(167,139,250,0.20)";
        hctx.fillRect(paneW - w, yT + 0.5, w, Math.max(1, yBt - yT - 1));
      }
      const yp = m15c.priceToCoordinate(vp.poc);
      if (yp !== null) {
        hctx.strokeStyle = "rgba(251,191,36,0.75)"; hctx.lineWidth = 1; hctx.setLineDash([5, 4]);
        hctx.beginPath(); hctx.moveTo(0, yp); hctx.lineTo(paneW, yp); hctx.stroke(); hctx.setLineDash([]);
        hctx.font = "600 10.5px JetBrains Mono, monospace";
        const txt = `POC ${vp.poc.toFixed(2)}`, tw = hctx.measureText(txt).width;
        hctx.fillStyle = "rgba(5,9,16,0.85)"; hctx.fillRect(paneW - tw - 14, yp - 8, tw + 10, 15);
        hctx.fillStyle = "#fbbf24"; hctx.fillText(txt, paneW - tw - 9, yp + 3);
      }
    }
    hctx.restore();
  }
  requestAnimationFrame(drawHeat);
  applyHeatToggle();
  $("lgCards").onclick = () => {
    showCardRanges = !showCardRanges;
    localStorage.setItem(displayKey("showCardRanges"), showCardRanges ? "1" : "0");
    syncCardRangeUI();
  };

  /* ---------------- 状态 ---------------- */
  let lastPrice = null, S = null;
  const isBinanceSource = source => source === "binance_spot" || source === "binance";
  const marketLabels = { cn_futures: "CN FUTURES · 国内期货", binance_spot: "BINANCE · SPOT", binance: "BINANCE · PERP", mt5: "METATRADER 5", tradingview: "TRADINGVIEW" };
  let notifiedFeedFailure = "";
  const feedDialog = $("feedUnavailableDialog");
  const spotFallback = $("fallbackToSpot");
  const marketDialog = $('marketDialog');
  const sourceNames = { cn_futures: '国内期货', binance_spot: '币安现货', binance: '币安合约', tradingview: 'TradingView', mt5: 'MT5' };
  const marketKey = s => JSON.stringify([s.source, s.symbol, s.interval]);

  function resetView(id) {
    view.abort(); view = new AbortController();
    stream?.close(); stream = null;
    activeId = id; S = null; lastPrice = null; CFG = {}; cfgLoaded = false;
    startMarket('');
    [m15c, m15e, h1c, h1e, h1v].forEach(series => series.setData([]));
    baseTagTxt = highTagTxt = '';
    const preference = key => localStorage.getItem(displayKey(key)) ?? localStorage.getItem(key);
    subMode = preference('subMode') === 'htf' ? 'htf' : 'vol';
    showHeat = preference('showHeat') !== '0'; showVP = preference('showVP') !== '0';
    showCardRanges = preference('showCardRanges') !== '0';
    applySubMode();
    syncCardRangeUI();
    heatSig = ''; hctx.clearRect(0, 0, hv.width, hv.height); octx.clearRect(0, 0, ov.width, ov.height);
    liveSeg = null; segs.clear(); setLive(false); streamAtBottom = true;
    pane.innerHTML = '<div class="stream-empty" id="streamEmpty">等待当前市场的分析…</div>';
    $('summaryText').textContent = '等待第一次决策…';
    $('streamSub').textContent = '等待下一根';
    $('posDot').classList.remove('on');
    ['binanceStatus', 'decCards', 'tab-position', 'tab-timeline', 'tab-settings', 'hiTf', 'tfChip', 'marketSource',
      'baseTag', 'highTag', 'cdLabel'].forEach(id => $(id).replaceChildren());
    ['symName', 'price', 'cdNum'].forEach(id => $(id).textContent = '—');
    $('cdProg').style.strokeDashoffset = '119.4';
    const cdBox = $('cdNum').closest('.countdown');
    if (cdBox) cdBox.title = '距本根收盘';
    $('price').classList.remove('up', 'down'); $('toast').classList.remove('show');
    setAi({main: '切换中', sub: '正在刷新行情'});
    notifiedFeedFailure = '';
    [feedDialog, $('binanceAssistDialog'), $('leaveBinanceDialog'), marketDialog].forEach(d => { if (d.open) d.close(); });
  }

  function renderMarkets(data) {
    marketData = data;
    const list = $('marketList');
    const old = new Map([...list.children].map(el => [el.dataset.id, el]));
    $('marketCount').textContent = `${data.markets.length} / ${data.max_markets}`;
    for (const m of data.markets) {
      let card = old.get(m.id);
      if (!card) {
        card = document.createElement('div'); card.className = 'watch-card'; card.dataset.id = m.id;
        card.innerHTML = `<button type="button" class="watch-pick"></button><button type="button" class="watch-remove">×</button>`;
        list.append(card);
      }
      old.delete(m.id);
      const [pick, remove] = card.children;
      const selected = activeId === m.id;
      const reveal = selected && !card.classList.contains('active');
      card.classList.toggle('active', selected);
      pick.setAttribute('aria-pressed', String(selected));
      const phase = m.error ? '行情异常' : m.booting ? '连接中' : m.paused ? '已暂停' : m.busy ? (m.task || '分析中') : PHASE_NAME[m.phase] || '等待中';
      const price = m.price == null ? '—' : Number(m.price).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 8 });
      const name = `${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}`;
      pick.title = `${name} · ${m.error || phase}${m.last_action ? ' · 最近：' + (ACT[m.last_action] || m.last_action) : ''}`;
      pick.innerHTML = `<span><b>${esc(m.symbol)}</b>${esc(m.interval)}</span>
        <span><strong>${esc(price)}</strong><small class="${m.position ? 'watch-pos' : m.pending ? 'watch-order' : ''}">${m.position ? '持仓' : m.pending ? '挂单' : '空仓'}</small></span>
        <span><i class="${m.error ? 'watch-fail' : ''}">${esc(phase)}</i><small>${esc(sourceNames[m.source] || m.source)}</small></span>`;
      remove.disabled = data.markets.length <= 1;
      remove.title = remove.disabled ? '至少保留一个市场' : `移除 ${name}`;
      remove.setAttribute('aria-label', remove.title);
      if (reveal) card.scrollIntoView({block:'nearest', inline:'nearest'});
    }
    old.forEach(el => el.remove());
    if (marketDialog.open) updateEstimate();
  }

  async function loadMarkets() {
    if (!activeId || mutating) return;
    const version = marketVersion, current = view;
    const data = await readView('/api/markets');
    if (!data || !Array.isArray(data.markets) || version !== marketVersion || current !== view || mutating) return;
    if (data.active !== activeId) { loadState(); return; }
    renderMarkets(data);
  }

  async function changeMarkets(path, method, body) {
    if (!activeId || mutating) return;
    mutating = true; marketVersion++;
    $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = true;
    $('marketError').textContent = '';
    try {
      const res = await fetch('/api/markets' + path, { method, headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || '市场操作失败');
      if (marketDialog.open) marketDialog.close();
      if (data.active !== activeId) resetView(data.active);
      renderMarkets(data);
      if (body) toast(`已新增 ${data.added} 个市场，跳过重复 ${data.skipped} 个`);
    } catch (err) {
      const message = err.message || '市场操作失败，请重试';
      if (marketDialog.open) $('marketError').textContent = message;
      else toast(message);
    } finally {
      mutating = false;
      $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = false;
      loadState();
    }
  }

  $('marketList').onclick = e => {
    const card = e.target.closest('.watch-card');
    const m = card && marketData?.markets.find(item => item.id === card.dataset.id);
    if (!m || mutating) return;
    const path = '/' + encodeURIComponent(m.id);
    if (e.target.closest('.watch-remove')) {
      if (marketData.markets.length <= 1) return;
      const risk = m.position ? '当前有模拟持仓。' : m.pending ? '当前有模拟挂单。' : '';
      if (confirm(`确定移除 ${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}？\n${risk}移除后将停止监控该市场。`)) changeMarkets(path, 'DELETE');
    } else if (m.id !== activeId && e.target.closest('.watch-pick')) changeMarkets(path + '/select', 'POST');
  };
  $('marketList').addEventListener('wheel', e => {
    const list = e.currentTarget;
    if (e.ctrlKey || e.deltaX || list.scrollWidth <= list.clientWidth) return;
    list.scrollLeft += e.deltaY;
    e.preventDefault();
  }, { passive: false });

  function batchValues() {
    const source = $('marketSourceSelect').value;
    let text = $('marketSymbols').value;
    if (source !== 'mt5') text = text.toUpperCase();
    const symbols = [...new Set(text.split(/[\s,，]+/).filter(Boolean))];
    const intervals = [...$('marketIntervals').querySelectorAll('input:checked')].map(el => el.value);
    return {source, symbols, intervals};
  }
  function updateEstimate() {
    const {source, symbols, intervals} = batchValues();
    $('marketSymbols').placeholder = source === 'mt5' ? 'XAUUSD EURUSD'
      : source === 'tradingview' ? 'OANDA:XAUUSD, NASDAQ:AAPL'
      : source === 'cn_futures' ? 'RB0, AU0, IF0, SC0'
      : 'BTCUSDT, ETHUSDT';
    const slots = marketData.max_markets - marketData.markets.length;
    $('marketEstimate').textContent = `${symbols.length} 个品种 × ${intervals.length} 个周期 · 剩余 ${slots} 个名额。重复组合会跳过，添加后显示首个新市场。`;
  }
  $('marketAdd').onclick = async () => {
    if (!activeId || !marketData || mutating) return;
    const current = view;
    const cfg = await readView('/api/config');
    if (view !== current || mutating || !activeId) return;
    if (!cfg || !cfg.multi_market) return toast('暂时无法读取市场配置，请重试');
    $('marketSourceSelect').replaceChildren(...cfg.sources.map(([key, name]) => new Option(name, key)));
    $('marketSourceSelect').value = cfg.source;
    $('marketIntervals').replaceChildren(...cfg.intervals.map(iv => {
      const label = document.createElement('label'), input = document.createElement('input');
      input.type = 'checkbox'; input.value = iv; input.checked = iv === cfg.interval;
      label.append(input, iv); return label;
    }));
    $('marketSymbols').value = ''; $('marketError').textContent = '';
    updateEstimate(); marketDialog.showModal();
  };
  $('marketCancel').onclick = () => marketDialog.close();
  marketDialog.oncancel = e => { if (mutating) e.preventDefault(); };
  $('marketForm').oninput = () => { $('marketError').textContent = ''; updateEstimate(); };
  $('marketForm').onsubmit = e => {
    e.preventDefault();
    const {source, symbols, intervals} = batchValues();
    if (!symbols.length || !intervals.length) { $('marketError').textContent = '请填写品种并至少选择一个周期。'; return; }
    changeMarkets('', 'POST', { source, symbols: symbols.join(', '), intervals });
  };
  let warnedStreamRun = null;
  function updateFeedDialog(s) {
    const name = s.source === "tradingview" ? "TradingView" : s.source === "binance" ? "币安合约" : "";
    const timeout = isBinanceSource(s.source) && !s.connectivity_failed &&
      (s.stream_timeouts || []).some(k => k === 'trade' || k === 'depth');
    if (!timeout && (!s.connectivity_failed || !name)) {
      notifiedFeedFailure = "";
      if (feedDialog.open) feedDialog.close();
      return;
    }
    const key = JSON.stringify([s.source, s.symbol, s.interval, timeout ? 'stream' : 'feed', s.run_id]);
    if (key === notifiedFeedFailure) return;
    if (feedDialog.open) feedDialog.close();
    if (timeout && (warnedStreamRun === s.run_id || (s.run_id && localStorage.getItem('orderflowWarningRun') === s.run_id))) return;
    if (document.querySelector('dialog[open]')) return;
    $("feedUnavailableTitle").textContent = timeout ? '币安订单流连接超时' : `无法连接${name}行情`;
    $("feedUnavailableDesc").textContent = timeout
      ? '当前网络无法正常获取实时成交或订单簿深度数据，部分订单流辅助信息暂不可用。\n可能会导致分析不精确，影响关键决策。\n需要科学上网或使用云服务器才能正常获取实时成交或订单簿深度数据'
      : `当前网络暂时无法获取${name}行情。你可以切回币安现货继续看盘，或查看云服务器部署说明。`;
    spotFallback.textContent = timeout ? '关闭订单流辅助Ai分析功能' : '切换回币安现货数据源';
    spotFallback.dataset.action = timeout ? 'disableOrderflow' : 'switchToSpot';
    feedDialog.querySelector('.assist-dialog-note').textContent = timeout
      ? (activeId ? '关闭后，所有监控市场都将停用订单流和期权辅助。' : '关闭后将停用订单流和期权辅助。')
      : '切换数据源会结束当前模拟局。云服务器的可用性取决于部署地区和网络。';
    feedDialog.showModal();
    if (timeout) {
      warnedStreamRun = s.run_id;
      if (s.run_id) localStorage.setItem('orderflowWarningRun', s.run_id);
    }
    notifiedFeedFailure = key;
  }
  spotFallback.onclick = async () => {
    const disable = spotFallback.dataset.action === 'disableOrderflow';
    spotFallback.disabled = true;
    try {
      const r = await postCfg(disable ? { orderflow: false } : { source: "binance_spot" });
      if (r) {
        feedDialog.close();
        CFG = r.config;
        if ($("tab-settings").classList.contains("active")) await loadSettings(r.config);
      }
    } finally { spotFallback.disabled = false; }
  };
  $("feedCloudGuide").onclick = () => feedDialog.close();

  async function loadState() {
    if (mutating) return;
    const current = view, s = await readView('/api/state');
    if (!s || view !== current || mutating) return;
    const id = s.multi_market ? s.market_id : null;
    if (id !== activeId || (S && marketKey(S) !== marketKey(s))) resetView(id);
    $('marketStrip').hidden = !id;
    if (id && !marketTimer) marketTimer = setInterval(loadMarkets, 2000);
    if (!id && marketTimer) {
      clearInterval(marketTimer); marketTimer = null; marketData = null;
      $('marketList').replaceChildren();
    }
    const first = !S, ready = first || (S.booting && !s.booting);
    if (!S || S.source !== s.source) {
      $("marketSource").textContent = marketLabels[s.source] || "行情";
      applyHeatToggle(isBinanceSource(s.source));
    }
    S = s;
    if (first) {
      if (id) loadMarkets();
      connectStream();
      reloadIfSettings();
    }
    if (ready) { loadBars(); loadHeat(); loadCardRanges(true); }
    updateFeedDialog(s);
    if (!isBinanceSource(s.source) || s.booting) HEAT = null;
    if (s.booting) {
      lastPrice = null;
      $("symName").textContent = s.symbol || "—";
      $("tfChip").textContent = s.interval || "";
      $("hiTf").textContent = "";
      $("price").textContent = "—";
      $("cdNum").textContent = "--:--";
      $("cdProg").style.strokeDashoffset = "119.4";
      $("cdLabel").textContent = s.interval ? `${s.interval} 收盘` : "本根收盘";
      const cdBox = $("cdNum").closest(".countdown");
      if (cdBox) cdBox.title = s.interval ? `距本根 ${s.interval} 收盘` : "距本根收盘";
      $("aiPill").title = s.error || "正在连接行情…";
      setAi({ err: s.error || "正在连接行情…" });
      return;
    }
    $("aiPill").title = "";
    renderTop(s);
    curPlan = s.plan && s.ai.phase !== "skipping" ? s.plan : null;
    setPriceLines(s);
    setEvents(s);
    renderBinance(s.binance_execution); renderTrading(s.binance_execution);
    renderDecision(s); renderPosition(s); renderTimeline(s); renderSummary(s);
    if (s.error && !s.connectivity_failed) toast(s.error);
  }

  function renderTrading(x) {
    const host = $("tab-trading");
    if (!host) return;
    if (!S || !isBinanceSource(S.source) || !x || (!x.active && !x.configured)) {
      host.innerHTML = `<div class="card"><div class="card-h"><span class="card-t">TRADE · 交易资金</span></div><div class="muted small">仅币安数据源显示交易资金控制。</div></div>`;
      return;
    }
    const live = x.live === true || x.mode === "live";
    const title = live ? "BINANCE 实盘 · 交易资金" : "BINANCE TESTNET · 交易资金";
    const activeLeverage = x.leverage ?? "—";
    const nextLeverage = x.next_leverage ?? activeLeverage;
    const accountLeverage = x.account_leverage ?? "—";
    const activeMargin = Number(x.effective_margin_usdt ?? x.margin_usdt ?? 0);
    const nextMargin = Number(x.base_margin_usdt ?? x.margin_usdt ?? 0);
    const rollover = Number(x.rollover_profit_usdt || 0);
    const plannedMargin = Number(x.planned_margin_usdt ?? (nextMargin + rollover));
    const notional = Number(x.order_notional_usdt || 0);
    const capped = x.margin_capped_by_available;
    const available = x.usdt_available;
    const equity = x.usdt_equity ?? x.account_equity;
    const money = v => v == null ? "—" : Number(v).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2}) + " USDT";
    if ($("setBinanceMargin")) {
      $("tradeActiveLev").textContent = `${activeLeverage}x`;
      $("tradeNextLev").textContent = `${nextLeverage}x`;
      $("tradeAccountLev").textContent = `${accountLeverage}x`;
      $("tradeActiveMargin").textContent = money(activeMargin);
      $("tradeNextMargin").textContent = money(nextMargin);
      $("tradeRollover").textContent = money(rollover);
      $("tradePlannedMargin").textContent = money(plannedMargin);
      $("tradeNotional").textContent = money(notional);
      $("tradeAvailable").textContent = money(available);
      $("tradeEquity").textContent = money(equity);
      if ($("tradeSymbol")) $("tradeSymbol").textContent = x.symbol || "—";
      const input = $("setBinanceMargin");
      if (document.activeElement !== input && input.value !== nextMargin.toFixed(2)) input.value = nextMargin.toFixed(2);
      const levInput = $("setBinanceLev");
      if (levInput && document.activeElement !== levInput && levInput.value !== String(nextLeverage)) levInput.value = nextLeverage;
      return;
    }
    host.innerHTML = `<div class="card"><div class="card-h"><span class="card-t">${title}</span>
        <span class="muted small" id="tradeSymbol">${esc(x.symbol || "—")}</span></div>
      <div class="kv"><div><span>当前杠杆</span><b id="tradeActiveLev">${esc(activeLeverage)}x</b></div>
        <div><span>下次杠杆</span><b id="tradeNextLev">${esc(nextLeverage)}x</b></div>
        <div><span>账户杠杆</span><b id="tradeAccountLev">${esc(accountLeverage)}x</b></div>
        <div><span>本次有效保证金</span><b id="tradeActiveMargin">${esc(money(activeMargin))}</b></div>
        <div><span>下次基础保证金</span><b id="tradeNextMargin">${esc(money(nextMargin))}</b></div>
        <div><span>滚存利润</span><b id="tradeRollover">${esc(money(rollover))}</b></div>
        <div><span>下次计划保证金</span><b id="tradePlannedMargin">${esc(money(plannedMargin))}</b></div>
        <div><span>下单名义价值</span><b id="tradeNotional">${esc(money(notional))}</b></div>
        <div><span>USDT 可用</span><b id="tradeAvailable">${esc(money(available))}</b></div>
        <div><span>USDT 权益</span><b id="tradeEquity">${esc(money(equity))}</b></div></div>
      <div class="set-hint">保证金在下次挂单时生效；实际保证金仍会扣除手续费预留并受可用余额约束${capped ? "，上次已被可用余额封顶" : ""}。名义价值 = 实际保证金 × 杠杆。</div>
      <div class="settings-item">
        <div class="set-row"><label for="setBinanceLev">下次杠杆倍数</label>
          <div style="display:flex;align-items:center;gap:6px">
            <input class="txt" id="setBinanceLev" type="number" min="1" max="125" step="1"
                   value="${esc(nextLeverage)}" style="width:84px;text-align:center">
            <span>x</span>
            <button type="button" class="icon-btn" id="saveBinanceLev">保存</button>
          </div></div>
        <div class="set-hint">空仓且无挂单时保存后立即切换；有持仓或挂单时只保存为下次杠杆，等当前仓位结束后自动切换，不影响现有仓位。</div>
        <div class="set-hint" id="binanceLevMsg" role="status"></div>
      </div>
      <div class="settings-item">
        <div class="set-row"><label for="setBinanceMargin">下次持仓保证金</label>
          <div style="display:flex;align-items:center;gap:6px">
            <input class="txt" id="setBinanceMargin" type="number" min="1" max="10000" step="0.01"
                   value="${esc(nextMargin.toFixed(2))}" style="width:110px;text-align:center">
            <span>USDT</span>
            <button type="button" class="icon-btn" id="saveBinanceMargin">保存</button>
          </div></div>
        <div class="set-hint" id="binanceMarginMsg" role="status"></div>
      </div></div>`;
    const input = $("setBinanceMargin"), msg = $("binanceMarginMsg"), button = $("saveBinanceMargin");
    if (!input || !button) return;
    if (document.activeElement !== input && input.value !== nextMargin.toFixed(2)) input.value = nextMargin.toFixed(2);
    const saveMargin = async () => {
      const margin = Number(input.value);
      if (!Number.isFinite(margin) || margin < 1 || margin > 10000) {
        toast("请输入 1 到 10000 的保证金");
        input.focus();
        return;
      }
      button.disabled = true;
      msg.textContent = "保存中…";
      try {
        const response = await fetch("/api/binance-margin", {
          method: "POST", headers: {"content-type": "application/json"},
          body: JSON.stringify({
            margin_usdt: margin,
            symbol: (S && S.binance_execution && S.binance_execution.symbol) || x.symbol || "",
          }),
        });
        const data = await response.json();
        if (!response.ok || !data.ok) throw new Error(data.error || "保存失败");
        msg.textContent = data.message || "已保存";
        toast(data.message || "已保存下次持仓保证金");
        loadState();
      } catch (err) {
        msg.textContent = err.message || "保存失败";
        toast(msg.textContent);
      } finally {
        const currentButton = $("saveBinanceMargin");
        if (currentButton) currentButton.disabled = false;
      }
    };
    button.onclick = saveMargin;
    input.onkeydown = e => {
      if (e.key === "Enter") { e.preventDefault(); saveMargin(); }
    };
    const levInput = $("setBinanceLev"), levMsg = $("binanceLevMsg"), levButton = $("saveBinanceLev");
    if (levInput && levButton) {
      const saveLeverage = async () => {
        const leverage = Number(levInput.value);
        if (!Number.isInteger(leverage) || leverage < 1 || leverage > 125) {
          toast("请输入 1 到 125 的整数");
          levInput.focus();
          return;
        }
        levButton.disabled = true;
        levMsg.textContent = "保存中…";
        try {
          const response = await fetch("/api/binance-leverage", {
            method: "POST", headers: {"content-type": "application/json"},
            body: JSON.stringify({
              leverage,
              symbol: (S && S.binance_execution && S.binance_execution.symbol) || x.symbol || "",
            }),
          });
          const data = await response.json();
          if (!response.ok || !data.ok) throw new Error(data.error || "保存失败");
          levInput.value = data.next_leverage ?? leverage;
          levMsg.textContent = data.message || "已保存";
          toast(data.message || `已设置下次杠杆 ${leverage}x`);
          loadState();
        } catch (err) {
          levMsg.textContent = err.message || "保存失败";
          toast(levMsg.textContent);
        } finally {
          const currentButton = $("saveBinanceLev");
          if (currentButton) currentButton.disabled = false;
        }
      };
      levButton.onclick = saveLeverage;
      levInput.onkeydown = e => {
        if (e.key === "Enter") { e.preventDefault(); saveLeverage(); }
      };
    }
  }

  function setAi({ main, sub, cls = "", err }) {
    const pill = $("aiPill");
    pill.className = "ai-pill " + (err ? "err" : cls);
    $("aiMain").textContent = err ? "连接异常" : main;
    $("aiSub").textContent = err ? err.slice(0, 24) : sub;
  }

  // 设置页：把 ATR 倍数换算成当前点数，实时显示（ATR 每根变）
  function updateAtrPts(s) {
    const t1 = $("hintTp1Pts"), zn = $("hintZonePts");
    if (!t1 && !zn) return;          // 不在设置页
    const atr = s.atr;
    if (atr == null) {
      if (t1) t1.textContent = ""; if (zn) zn.textContent = "";
      return;
    }
    const mt = s.min_tp1_atr != null ? s.min_tp1_atr : (CFG.min_tp1_atr || 0);
    const am = s.atr_mult != null ? s.atr_mult : (CFG.atr_mult || 0);
    if (t1) t1.textContent = `当前 ATR≈${atr.toFixed(2)}，${mt}×ATR≈${(mt * atr).toFixed(1)} 点`;
    if (zn) zn.textContent = `当前区间带宽≈${(2 * am * atr).toFixed(1)} 点`;
  }

  function renderTop(s) {
    $("symName").textContent = s.symbol;
    $("tfChip").textContent = s.interval || "";
    $("hiTf").textContent = s.high_interval ? " · 大周期 " + s.high_interval : "";
    const pe = $("price");
    if (s.price != null) {
      pe.textContent = Number(s.price).toFixed(2);
      if (lastPrice !== null && s.price !== lastPrice) {
        pe.classList.remove("up", "down"); void pe.offsetWidth;
        pe.classList.add(s.price > lastPrice ? "up" : "down");
      }
      lastPrice = s.price;
    }
    const a = s.ai;
    if (a.paused) setAi({ main: "AI 已暂停", sub: "点击继续", cls: "paused" });
    else if (a.recovering) setAi({ main: "恢复模拟局", sub: `剩 ${a.recovering} 根 · 只执行原订单`, cls: "busy" });
    else if (a.busy) setAi({ main: "AI 思考中", sub: a.task, cls: "busy" });
    else {
      const sub = { waiting: "等价格碰区间", skipping: `铁丝网 · 跳过剩 ${a.skip_left} 根`,
                    engaged: "下一根收盘决策", planning: "准备开局" }[a.phase] || a.phase;
      setAi({ main: a.phase === "skipping" ? "AI 观望" : "AI 待命", sub });
    }
    const tfSec = s.tf_sec || 900;
    const hasCd = s.countdown != null && isFinite(s.countdown);
    if (hasCd) {
      const clamped = Math.max(0, Math.min(tfSec, s.countdown));
      $("cdNum").textContent = fmtCountdown(s.countdown);
      $("cdProg").style.strokeDashoffset = (119.4 * clamped / tfSec).toFixed(1);
    } else {
      $("cdNum").textContent = "--:--";
      $("cdProg").style.strokeDashoffset = "119.4";
    }
    baseTagTxt = (s.interval || "").toUpperCase();
    highTagTxt = (s.high_interval || "").toUpperCase();
    $("baseTag").textContent = baseTagTxt;
    $("highTag").textContent = subMode === "vol" ? baseTagTxt : highTagTxt;
    $("cdLabel").textContent = s.interval ? `${s.interval} 收盘` : "本根收盘";
    const cdBox = $("cdNum").closest(".countdown");
    if (cdBox) cdBox.title = s.interval ? `距本根 ${s.interval} 收盘` : "距本根收盘";
    const cd = hasCd ? `${fmtCountdown(s.countdown)} 后收盘` : "";
    $("streamSub").textContent = a.paused ? "已暂停" : a.busy ? `分析中 · ${a.task}` : (cd ? `等待下一根 · ${cd}` : "等待下一根");
    updateAtrPts(s);
  }

  const PHASE = {
    planning: ["◎", "开局判周期", "AI 正在结合主图和大周期，判断周期并给出支撑阻力"],
    skipping: ["⏸", "跳过铁丝网", "行情没有清晰结构，AI 选择先观望"],
    waiting: ["◇", "等待价格碰到区间", "价格进入支撑或阻力带后，开始逐根决策"],
    engaged: ["◆", "逐根决策中", "每根主图 K 线收盘后，AI 决定挂单、撤单或持有"],
    done: ["✓", "本局结束", "马上开始下一局"],
  };

  function cycleChip(c) {
    return c ? `<span class="cyc" style="background:${CYCLE_COLOR[c] || "#5eead4"}">${esc(c)}</span>` : "";
  }
  function actBadge(st) {
    const a = st.action;
    if (st.add && a === "filled") {
      return `<span class="badge b-fill">同向加仓成交 · ${Number(st.units || 1)} 批</span>`;
    }
    if (st.reverse_exit) {
      const kind = a === "place_stop" ? "突破" : "限价";
      return `<span class="badge b-order">${st.manual ? '手动 · ' : ''}反向平仓(${kind})</span>`;
    }
    let cls = "b-hold";
    if (a === "place_stop" || a === "place_limit") cls = st.side === "buy" ? "b-buy" : "b-sell";
    else if (a === "filled") cls = "b-fill"; else if (a === "tp1_partial") cls = "b-tp1"; else if (a === "auto_exit") cls = "b-exit";
    else if (a === "cancel") cls = "b-cancel";
    else if (a === "close") cls = "b-exit";
    else if (a === "modify") cls = "b-order";
    const side = (a === "place_stop" || a === "place_limit") ? (st.side === "buy" ? " · 多" : " · 空") : "";
    const status = st.applied === false && a !== 'hold' ? ' · 未执行' : '';
    return `<span class="badge ${cls}">${st.manual ? '手动 · ' : ''}${ACT[a] || a}${side}${status}</span>`;
  }
  const rr = st => (st.entry && st.sl && st.tp1) ? (Math.abs(st.tp1 - st.entry) / Math.abs(st.entry - st.sl)).toFixed(2) : "—";

  function renderDecision(s) {
    const ph = PHASE[s.ai.phase] || PHASE.planning;
    let h = `<div class="card"><div class="card-h"><span class="card-t">STAGE · 阶段</span>
      <span class="muted small mono">${s.episode.restored ? '已恢复 · ' : ''}${esc(s.episode.id || "")}</span></div>
      <div class="phase"><div class="phase-ico">${ph[0]}</div><div>
      <div class="phase-main">${ph[1]}${s.ai.phase === "skipping" ? ` · 剩 ${s.ai.skip_left} 根` : ""}</div>
      <div class="phase-sub">${ph[2]}</div></div></div></div>`;
    const p = s.plan;
    if (p && s.ai.phase !== "skipping") {
      h += `<div class="card"><div class="card-h"><span class="card-t">ZONE · 区间</span>${cycleChip(p.cycle)}</div>
        <div class="kv"><div><span>阻力</span><b class="c-res">${fx(p.upper)}</b></div>
        <div><span>支撑</span><b class="c-sup">${fx(p.lower)}</b></div>
        <div><span>阻力带</span><b class="small">${p.upper_band ? fx(p.upper_band[0]) + " – " + fx(p.upper_band[1]) : "—"}</b></div>
        <div><span>支撑带</span><b class="small">${p.lower_band ? fx(p.lower_band[0]) + " – " + fx(p.lower_band[1]) : "—"}</b></div></div>
        ${p.reason ? `<div class="reason">${esc(p.reason)}</div>` : ""}</div>`;
    }
    const d = s.last_decision;
    if (d) {
      h += `<div class="card"><div class="card-h"><span class="card-t">DECISION · 最新决策</span>
        <span class="muted small mono">${d.settled_at ? mdhm(d.settled_at) : (d.t ? mdhm(d.t + s.tf_sec) : "")}</span></div>
        <div>${actBadge(d)} ${cycleChip(d.cycle)}</div>`;
      if (d.action === "tp1_partial" && d.exit) h += `<div class="kv"><div><span>平半仓价</span><b class="c-tp">${fx(d.exit)}</b></div>
        <div><span>已锁收益</span><b class="c-tp">${d.realized_R ? "+" + Number(d.realized_R).toFixed(2) + "R" : "—"}</b></div>
        <div><span>剩余止损</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>剩余 TP2</span><b class="c-tp">${fx(d.tp2)}</b></div></div>`;
      else if (d.reverse_exit && d.entry) h += `<div class="kv"><div><span>平仓触发价</span><b class="c-sl">${fx(d.entry)}</b></div>
        <div><span>方式</span><b>${d.action === "place_stop" ? "突破触发·仅平仓" : "限价触发·仅平仓"}</b></div></div>`;
      else if (d.action === "close" && d.applied !== false && d.exit)
        h += `<div class="kv"><div><span>平仓价</span><b class="c-tp">${fx(d.exit)}</b></div>
        <div><span>结果</span><b>${esc(d.outcome || "浮盈平仓")}</b></div></div>`;
      else if (d.entry) h += `<div class="kv"><div><span>入场</span><b class="c-entry">${fx(d.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(d.sl)}</b></div>
        ${s.ai_managed_exit ? `<div><span>止盈方式</span><b>AI 越保本线后画动态止盈线</b></div>` :
        `<div><span>TP1</span><b class="c-tp">${fx(d.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(d.tp2)}</b></div>
        <div><span>TP1 盈亏比</span><b>${rr(d)}</b></div>`}</div>`;
      if (d.reason) h += `<div class="reason">${esc(d.reason)}</div>`;
      h += `</div>`;
    }
    $("decCards").innerHTML = h;
  }

  function renderBinance(x) {
    const host = $("binanceStatus");
    if (!host) return;
    if (!S || !isBinanceSource(S.source) || !x || (!x.active && !x.configured)) { host.innerHTML = ""; return; }
    const live = x.live === true || x.mode === "live";
    const online = x.active && x.connected;
    const badge = !x.active ? `<span class="badge b-hold">${live ? "实盘未启用" : "未启用"}</span>`
      : online ? `<span class="badge ${live ? "b-sell" : "b-buy"}">${live ? "实盘已连接" : "已连接"}</span>`
      : '<span class="badge b-tp1">连接中</span>';
    const side = x.position_side === "buy" ? "多" : x.position_side === "sell" ? "空" : "";
    const qty = Number(x.position_contracts).toLocaleString("en-US", {maximumFractionDigits: 6});
    const pos = side
      ? `${side} ${qty} ${esc(x.symbol || "")}${x.position_avg_px ? " · 均价 " + fx(x.position_avg_px) : ""}`
      : Number(x.entry_orders || 0) > 0
        ? `入场挂单${x.entry_price ? " @ " + fx(x.entry_price) : ""} · 等待成交`
        : "空仓";
    const usdtEq = x.usdt_equity ?? x.account_equity;
    const equity = usdtEq == null ? "—" : Number(usdtEq).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2}) + " USDT";
    const activeMargin = x.effective_margin_usdt ?? x.margin_usdt;
    const lastNetPnl = x.last_closed_net_pnl;
    const rollover = Number(x.rollover_profit_usdt || 0);
    const rolloverNote = lastNetPnl == null ? ""
      : `；上次平仓净收益 ${Number(lastNetPnl) >= 0 ? "+" : ""}${Number(lastNetPnl).toFixed(4)} USDT，取正收益的一半 ${rollover.toFixed(4)} USDT 加入保证金${x.margin_capped_by_available ? "（本次已按可用余额封顶）" : ""}`;
    const size = x.active
      ? `保证金 ${Number(activeMargin).toFixed(2)} USDT × ${x.leverage}x · 名义 ${Number(x.order_notional_usdt || 0).toFixed(2)} USDT`
      : "—";
    const marginType = x.margin_type === "isolated" ? "逐仓" : x.margin_type === "cross" ? "全仓" : "—";
    const prot = !x.position_side ? (Number(x.entry_orders || 0) > 0
      ? "等待入场挂单成交" : "空仓") : x.protection_state === "active"
      ? "SL / TP 保护单已挂" : x.protection_state === "sl_only" ? "仅 SL 已挂"
      : x.protection_state === "missing" ? "保护单缺失" : "同步中";
    const liq = x.liquidation_price ? fx(x.liquidation_price) : (x.position_side ? "远离" : "—");
    const last = x.last_order_action ? `${x.last_order_action}${x.last_order_id ? " · " + x.last_order_id : ""}` : "等待策略信号";
    const err = x.last_error ? `<div class="reason" style="color:#fb7185">${esc(x.last_error)}</div>` : "";
    const title = live ? "BINANCE 实盘 · 合约执行" : "BINANCE TESTNET · 模拟盘执行";
    const venue = live ? "币安合约实盘" : "币安合约测试网";
    const stopCap = x.max_stop_pct
      ? `；止损距入场硬上限 ${(Number(x.max_stop_pct) * 100).toFixed(2)}%（约 ${(Number(x.order_notional_usdt || 0) * Number(x.max_stop_pct || 0)).toFixed(2)} USDT）`
      : "";
    host.innerHTML = `<div class="card"><div class="card-h"><span class="card-t">${title}</span>${badge}</div>
      <div class="kv"><div><span>信号 K 线</span><b>${esc(x.signal_source === "binance_spot" ? "币安现货" : "币安合约")}</b></div>
      <div><span>币安合约</span><b>${esc(x.symbol || "—")}</b></div>
      <div><span>USDT 权益</span><b>${equity}</b></div>
      <div><span>币安持仓</span><b>${esc(pos)}</b></div>
      <div><span>单次规模</span><b>${esc(size)}</b></div>
      <div><span>保证金模式</span><b>${esc(marginType)}</b></div>
      <div><span>保护单</span><b>${esc(prot)}</b></div>
      <div><span>强平价</span><b>${esc(liq)}</b></div>
      <div><span>最近同步</span><b class="small">${esc(last)}</b></div></div>
      <div class="muted small">K线和交易信号来自币安公开行情；每次策略信号按动态保证金 ${esc(Number(activeMargin).toFixed(2))} USDT（基础 ${esc(Number(x.base_margin_usdt ?? x.margin_usdt).toFixed(2))} USDT + 上次完整平仓净利润正值的 50%${esc(rolloverNote)}；${esc(x.leverage)}x 后名义约 ${esc(Number(x.order_notional_usdt || 0).toFixed(2))} USDT）在${venue}挂入场单等待成交，成交后挂止损/止盈保护单；亏损时不追加、不减少基础保证金，并受可用余额约束。${esc(x.leverage)}x 下会校验强平价必须晚于策略止损${stopCap}。</div>${err}</div>`;
  }

  /* ---------------- AI 实时分析（SSE 流式 + 打字机） ---------------- */
  const PHASE_NAME = { planning: "开局判周期", skipping: "重新判周期", waiting: "等待入场",
                       engaged: "逐根决策", plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" };
  const segs = new Map();            // id -> 段
  let streamAtBottom = true, liveSeg = null;
  const pane = $("streamPane");
  pane.addEventListener("scroll", () => { streamAtBottom = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 40; }, { passive: true });

  // 从流到一半的 JSON 里取字段（不等它完整）
  function partialStr(raw, key) {
    const m = raw.match(new RegExp(`"${key}"\\s*:\\s*"`));
    if (!m) return null;
    let i = m.index + m[0].length, out = "";
    while (i < raw.length) {
      const ch = raw[i];
      if (ch === "\\") {
        const nx = raw[i + 1]; if (nx === undefined) break;
        out += nx === "n" ? "\n" : nx === "t" ? "  " : nx; i += 2; continue;
      }
      if (ch === '"') break;
      out += ch; i++;
    }
    return out;
  }
  const partialNum = (raw, key) => { const m = raw.match(new RegExp(`"${key}"\\s*:\\s*(-?\\d+(?:\\.\\d+)?)\\s*[,}]`)); return m ? Number(m[1]) : null; };

  function chipsHtml(raw, phase) {
    const out = [];
    // plan(开局判周期)阶段 AI 写的只是"设想的交易计划"，引擎还没到下单阶段，加标注避免误以为已挂单
    if (phase === "plan" && /"action"\s*:\s*"(place_stop|place_limit)"/.test(raw)) {
      out.push('<span class="badge" style="background:rgba(251,191,36,.18);color:#fbbf24">设想 · 未下单</span>');
    }
    const cyc = partialStr(raw, "cycle");
    const act = partialStr(raw, "action");
    if (act !== null && raw.includes('"action"') && /"action"\s*:\s*"[^"]*"/.test(raw)) {
      const side = /"side"\s*:\s*"[^"]*"/.test(raw) ? partialStr(raw, "side") : "";
      const cls = act === "place_stop" || act === "place_limit" ? (side === "buy" ? "b-buy" : "b-sell") : "b-hold";
      out.push(`<span class="badge ${cls}">${ACT[act] || act}${side ? (side === "buy" ? " · 多" : " · 空") : ""}</span>`);
    }
    if (cyc && /"cycle"\s*:\s*"[^"]*"/.test(raw)) out.push(cycleChip(cyc));
    const skipV = partialNum(raw, "skip");
    const skipping = skipV !== null && skipV > 0;
    const nums = skipping
      ? [["skip", "跳过", ""]]
      : [["upper", "阻力", "c-res"], ["lower", "支撑", "c-sup"], ["entry", "入场", "c-entry"],
         ["sl", "止损", "c-sl"], ["tp1", "TP1", "c-tp"], ["tp2", "TP2", "c-tp"], ["skip", "跳过", ""]];
    for (const [k, label, cls] of nums) {
      const v = partialNum(raw, k);
      if (v === null || (v === 0 && k !== "skip") || (k === "skip" && !v)) continue;
      out.push(`<span class="chip"><span>${label}</span><b class="${cls}">${k === "skip" ? v + " 根" : v.toFixed(2)}</b></span>`);
    }
    return out.join("");
  }

  function makeSeg(d, instant) {
    pane.querySelector("#streamEmpty")?.remove();
    const el = document.createElement("div");
    el.className = "seg";
    el.innerHTML = `<div class="seg-sep">${d.t ? hm(d.t) : ""} · <b>${PHASE_NAME[d.phase] || d.phase || "分析"}</b></div>
      <div class="think" style="display:none"><span class="think-tag">THINKING · 思考</span><div class="think-txt"></div></div>
      <div class="ana-chips"></div><div class="ana"></div>`;
    pane.appendChild(el);
    const g = { id: d.id, el, think: el.querySelector(".think"), thinkTxt: el.querySelector(".think-txt"),
                chips: el.querySelector(".ana-chips"), ana: el.querySelector(".ana"), phase: d.phase,
                rRaw: "", cRaw: "", rShown: 0, aShown: 0, chipSig: "", done: false };
    segs.set(d.id, g);
    while (segs.size > 8) { const [k, v] = segs.entries().next().value; v.el.remove(); segs.delete(k); }
    feedSeg(g, d.reasoning || "", d.content || "");
    if (instant) { g.rShown = g.rRaw.length; g.aShown = 1e9; }
    if (d.done) g.done = true;
    return g;
  }
  function feedSeg(g, r, c) { g.rRaw += r; g.cRaw += c; }

  // 打字机：每帧把显示长度往真实长度推进，积压越多推得越快
  function typeLoop() {
    for (const g of segs.values()) {
      const rTarget = g.rRaw.length;
      if (g.rShown < rTarget) {
        g.rShown = Math.min(rTarget, g.rShown + Math.max(2, Math.ceil((rTarget - g.rShown) / 10)));
      }
      if (g.rShown > 0) {
        g.think.style.display = "";
        g.thinkTxt.textContent = g.rRaw.slice(Math.max(0, g.rShown - 900), g.rShown);
        g.thinkTxt.classList.toggle("long", g.thinkTxt.scrollHeight > g.thinkTxt.clientHeight + 2);
        g.thinkTxt.scrollTop = g.thinkTxt.scrollHeight;
      }
      const reason = partialStr(g.cRaw, "reason") ?? "";
      if (g.aShown < reason.length) g.aShown = Math.min(reason.length, g.aShown + Math.max(1, Math.ceil((reason.length - g.aShown) / 14)));
      const shown = reason.slice(0, g.aShown);
      const live = !g.done || g.aShown < reason.length;
      const caret = live && g === liveSeg ? '<span class="caret"></span>' : "";
      const html = esc(shown) + caret;
      if (g.ana.__h !== html) { g.ana.innerHTML = html; g.ana.__h = html; }
      const sig = g.cRaw.length;
      if (sig !== g.chipSig) { g.chipSig = sig; const ch = chipsHtml(g.cRaw, g.phase); if (g.chips.__h !== ch) { g.chips.innerHTML = ch; g.chips.__h = ch; } }
    }
    if (streamAtBottom) pane.scrollTop = pane.scrollHeight;
    requestAnimationFrame(typeLoop);
  }
  requestAnimationFrame(typeLoop);

  function setLive(on) { $("streamBox").classList.toggle("live", on); }

  function connectStream() {
    stream?.close();
    const es = stream = new EventSource("/api/stream");
    const on = (type, handler) => es.addEventListener(type, e => {
      if (stream === es) handler(e);
    });
    on("snapshot", e => {
      const d = JSON.parse(e.data);
      pane.querySelectorAll(".seg").forEach(x => x.remove()); segs.clear();
      for (const x of d.log) if (!segs.has(x.id)) makeSeg(x, true);
      const cur = d.cur;
      if (cur && cur.id && !segs.has(cur.id) && (cur.reasoning || cur.content || !cur.done)) { liveSeg = makeSeg(cur, true); }
      setLive(!!(cur && !cur.done));
    });
    on("start", e => {
      const d = JSON.parse(e.data);
      if (d.done && !d.reasoning && !d.content) return;   // 切换时的空段，不显示
      liveSeg = segs.get(d.id) || makeSeg(d, false);
      setLive(!d.done);
    });
    on("delta", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (!g) return;
      feedSeg(g, d.reasoning || "", d.content || "");
      setLive(true);
    });
    on("end", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (g) g.done = true;
      setLive(false);
    });
    es.onerror = () => {
      if (stream !== es) return;
      setLive(false);
      if (activeId) loadState();
    };
  }

  function renderPosition(s) {
    const p = s.position, o = s.pending;
    $("posDot").classList.toggle("on", !!(p || o));
    let h;
    if (p) {
      const R = p.float_R ?? 0;
      const aiExit = !!s.ai_managed_exit;
      const aiTp = aiExit && Number(p.ai_tp) > 0 ? Number(p.ai_tp) : null;
      const hiRef = aiExit ? (aiTp || p.fee_breakeven_price || p.entry) : p.tp2;
      const lo = Math.min(p.sl, hiRef, p.entry), hi = Math.max(p.sl, hiRef, p.entry);
      const pos = v => ((v - lo) / ((hi - lo) || 1) * 100).toFixed(1);
      const buy = p.side === "buy";
      h = `<div class="card"><div class="card-h"><span class="card-t">POSITION · 模拟持仓</span>
        <span class="badge ${buy ? "b-buy" : "b-sell"}">${buy ? "多单" : "空单"}${s.tentative_fill ? " · 已成交(收盘确认)" : ""}</span></div>
        <div class="muted small">浮动盈亏</div>
        <div class="bigR" style="color:${R >= 0 ? C.up : C.down}">${R >= 0 ? "+" : ""}${R.toFixed(2)} R</div>
        <div class="bar-track" style="background:linear-gradient(90deg, ${buy ? "rgba(255,92,122,.5), rgba(255,255,255,.06) 40%, rgba(46,230,182,.5)" : "rgba(46,230,182,.5), rgba(255,255,255,.06) 60%, rgba(255,92,122,.5)"})">
          <span class="bar-mark" style="left:${pos(s.price)}%"></span>
          <span class="bar-lbl" style="left:${pos(p.sl)}%;color:${C.sl}">SL</span>
          <span class="bar-lbl" style="left:${pos(p.entry)}%;color:${C.entry}">入场</span>
          ${aiExit ? (p.fee_breakeven_price ? `<span class="bar-lbl" style="left:${pos(p.fee_breakeven_price)}%;color:${C.accent}">保本</span>` : "") + (aiTp ? `<span class="bar-lbl" style="left:${pos(aiTp)}%;color:${C.tp}">AI止盈</span>` : "") :
          `<span class="bar-lbl" style="left:${pos(p.tp1)}%;color:${C.tp}">TP1</span>
          <span class="bar-lbl" style="left:${pos(p.tp2)}%;color:${C.tp}">TP2</span>`}</div>
        <div class="kv"><div><span>入场</span><b class="c-entry">${fx(p.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(p.sl)}</b></div>
        ${aiExit ? (p.fee_breakeven_price ? `<div><span>含费保本线</span><b class="c-tp">${fx(p.fee_breakeven_price)}</b></div>` : "") + (aiTp ? `<div><span>AI 动态止盈线</span><b class="c-tp">${fx(aiTp)}</b></div><div><span>越线重画次数</span><b>${Number(p.ai_tp_cross_count || 0)}</b></div>` : "") :
        `<div><span>TP1</span><b class="c-tp">${fx(p.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(p.tp2)}</b></div>`}
        <div><span>每 R 风险</span><b>${fx(p.risk)}</b></div>
        <div><span>合并批次</span><b>${Number(p.units || 1)} 批</b></div>
        <div><span>止盈方式</span><b>${aiExit ? (aiTp ? "AI 动态止盈线（触价全平）" : "等待越过含费保本线后 AI 画线") : "TP1 整笔全平"}</b></div>
        ${(o && o.side === p.side && o.entry) ? `<div><span>同向加仓挂单</span><b class="c-entry">${fx(o.entry)} (${o.kind === "stop" ? "突破" : o.kind === "market" ? "市价" : "限价"})</b></div>` : ""}
        ${(o && o.side !== p.side && o.entry) ? `<div><span>反向平仓</span><b class="c-sl">${fx(o.entry)} (${o.kind === "stop" ? "突破" : o.kind === "market" ? "市价" : "限价"})</b></div>` : ""}</div>
        <div class="muted small">${aiExit ? "价格越过含费保本线时，AI 根据当时行情画一条可执行的动态止盈线；回落到保本线下方会撤掉旧线，再次越线时结合上次越线行情重画。价格触及新线即全平。" : "止盈止损及反向平仓触价即实时结算（不等收盘）；TP1 命中整笔全平，随后由 AI 重新判断方向并以相同保证金挂新单，等待触发后再成交。"}</div></div>`;
    } else if (o) {
      const dist = s.price != null ? (o.entry - s.price) : null;
      h = `<div class="card"><div class="card-h"><span class="card-t">ORDER · 挂单中</span>
        <span class="badge ${o.side === "buy" ? "b-buy" : "b-sell"}">${o.kind === "stop" ? "突破单" : o.kind === "market" ? "市价复投" : "限价单"} · ${o.side === "buy" ? "多" : "空"}</span></div>
        <div class="kv"><div><span>挂单价</span><b class="c-entry">${fx(o.entry)}</b></div>
        <div><span>距现价</span><b>${dist == null ? "—" : (dist >= 0 ? "+" : "") + dist.toFixed(2)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(o.sl)}</b></div>
        ${s.ai_managed_exit ? `<div><span>止盈方式</span><b>成交后越过保本线再画 AI 止盈线</b></div>` :
        `<div><span>TP1 / TP2</span><b class="c-tp small">${fx(o.tp1)} / ${fx(o.tp2)}</b></div>`}</div>
        <div class="muted small">每根收盘 AI 可以撤单或改价。</div></div>`;
    } else {
      h = `<div class="card"><div class="empty">空仓 · 没有挂单</div></div>`;
    }
    $("tab-position").innerHTML = h;
  }

  function tlItem(st) {
    let time = st.settled_at ? hm(st.settled_at) : (st.t ? hm(st.kind === "decision" ? st.t + S.tf_sec : st.t) : "--:--");
    let line, detail = "";
    if (st.kind === "event") {
      line = `<span class="badge b-ev">${EVT[st.event] || st.event}</span>` +
        (st.event === "skip" ? `跳过 ${st.n} 根`
          : st.event === "skip_interrupt" ? "单根振幅或区间突破超过 2×ATR"
          : `${cycleChip(st.cycle)} 阻力 ${fx(st.upper)} · 支撑 ${fx(st.lower)}`);
      detail = st.reason ? `<div class="reason">${esc(st.reason)}</div>` : "";
    } else {
      line = actBadge(st);
      if (st.action === "filled") line += `@ ${fx(st.filled_at)}`;
      else if (st.action === "tp1_partial") line += `@ ${fx(st.exit)}${st.realized_R ? ` <span class="mono small c-tp">+${Number(st.realized_R).toFixed(2)}R</span>` : ""}`;
      else if (st.action === "auto_exit") line += `${esc(st.outcome || "")} @ ${fx(st.exit)}`;
      else if (st.action === "close" && st.applied !== false) line += `${esc(st.outcome || "")} @ ${fx(st.exit)}`;
      else if (st.reverse_exit && st.entry) line += `<span class="mono small">@ ${fx(st.entry)} · 仅平仓</span>`;
      else if (st.entry) line += `<span class="mono small">${fx(st.entry)} / SL ${fx(st.sl)}</span>`;
      else line += `<span class="muted small">${esc((st.reason || "").slice(0, 26))}</span>`;
      if (st.reason) detail = `<div class="reason">${esc(st.reason)}</div>`;
    }
    return `<div class="tl-item"><div class="tl-time">${time}</div><div><div class="tl-line">${line}</div>
      <div class="tl-detail">${detail}</div></div></div>`;
  }

  let tlSig = "";
  function renderTimeline(s) {
    const sig = JSON.stringify([s.timeline.length, s.history.length, s.episode.id]);
    if (sig === tlSig) return;
    tlSig = sig;
    let h = `<div class="tl-ep"><span>当前 · ${esc(s.episode.id || "—")}</span></div>`;
    h += s.timeline.length ? [...s.timeline].reverse().map(tlItem).join("") : `<div class="empty">还没有动作</div>`;
    for (const ep of [...s.history].reverse()) {
      const R = ep.R == null ? "—" : (ep.R >= 0 ? "+" : "") + ep.R.toFixed(2) + "R";
      h += `<div class="tl-ep"><span>${esc(ep.episode_id)} · ${esc(ep.outcome || "")}</span>
        <span style="color:${ep.R > 0 ? C.up : ep.R < 0 ? C.down : "inherit"}">${R}</span></div>`;
      h += [...ep.steps].reverse().filter(x => !(x.kind === "decision" && x.action === "hold")).map(tlItem).join("");
    }
    const box = $("tab-timeline");
    box.innerHTML = h;
    box.querySelectorAll(".tl-item").forEach(el => el.addEventListener("click", () => el.classList.toggle("open")));
  }

  function renderSummary(s) {
    const d = s.last_decision;
    if (!d) return;
    let t = `${d.settled_at ? hm(d.settled_at) : (d.t ? hm(d.t + s.tf_sec) : "")} · ${ACT[d.action] || d.action}`;
    if (d.side) t += d.side === "buy" ? " 多" : " 空";
    if (d.entry) t += ` @${fx(d.entry)}`;
    else if ((d.action === "tp1_partial" || (d.action === "close" && d.applied !== false)) && d.exit)
      t += ` @${fx(d.exit)}`;
    if (d.reason) t += ` · ${d.reason}`;
    $("summaryText").textContent = t;
  }

  /* ---------------- 币安虚拟盘收益 ---------------- */
  const PNL_INCOME_LABEL = {
    TRANSFER: "转入/转出", INTERNAL_TRANSFER: "内部划转",
    CROSS_COLLATERAL_TRANSFER: "跨保证金划转",
    REALIZED_PNL: "已实现盈亏", COMMISSION: "手续费",
    FUNDING_FEE: "资金费", INSURANCE_CLEAR: "强制平仓清算",
    OPTIONS_PREMIUM_FEE: "期权权利金", OPTIONS_SETTLE_PROFIT: "期权结算",
    COMMISSION_REBATE: "手续费返佣", REFERRAL_KICKBACK: "推荐返佣",
  };
  let pnlRequestId = 0;
  const pnlSigned = (v, digits = 4) => {
    if (v === null || v === undefined || !isFinite(Number(v))) return "—";
    const n = Number(v);
    return `${n > 0 ? "+" : n < 0 ? "-" : ""}${Math.abs(n).toFixed(digits)}`;
  };
  const pnlMoney = (v, digits = 2) => {
    if (v === null || v === undefined || !isFinite(Number(v))) return "—";
    return Number(v).toLocaleString("en-US", {
      minimumFractionDigits: digits, maximumFractionDigits: digits,
    });
  };
  const pnlTime = ms => {
    if (!ms) return "—";
    const d = new Date(Number(ms));
    if (Number.isNaN(d.getTime())) return "—";
    const p = n => String(n).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  };
  const pnlClass = v => Number(v) > 0 ? "pos" : Number(v) < 0 ? "neg" : "";
  const signedMoney = v => {
    if (v === null || v === undefined || !isFinite(Number(v))) return "—";
    const n = Number(v);
    return `${n > 0 ? "+" : n < 0 ? "-" : ""}¥${Math.abs(n).toLocaleString("en-US", {
      minimumFractionDigits: 2, maximumFractionDigits: 2,
    })}`;
  };

  function renderPaperPnl(d) {
    const box = $("tab-pnl");
    if (!box) return;
    if (!d || d.ok === false) {
      box.innerHTML = `<div class="card"><div class="card-h"><span class="card-t">模拟券商 · 国内期货模拟盘</span></div>
        <div class="reason" style="color:#fb7185">${esc((d && d.error) || "暂时无法读取模拟券商收益")}</div>
        <div class="set-row" style="justify-content:flex-end"><button class="icon-btn" id="refreshPnl">重试</button></div></div>`;
      const btn = $("refreshPnl");
      if (btn) btn.onclick = () => loadPnl(true);
      return;
    }
    const total = Number(d.total_pnl || 0);
    const pos = d.position;
    const position = pos ? `
      <div class="pnl-grid">
        <div class="pnl-stat"><span>方向 / 批次</span><b>${pos.side === "buy" ? "做多" : "做空"} · ${pnlMoney(pos.units, 2)} 批</b></div>
        <div class="pnl-stat"><span>合并入场 / 当前价</span><b>${pnlMoney(pos.entry, 2)} / ${pnlMoney(pos.price, 2)}</b></div>
        <div class="pnl-stat"><span>剩余浮动盈亏</span><b class="${pnlClass(pos.unrealized_pnl)}">${signedMoney(pos.unrealized_pnl)}</b></div>
        <div class="pnl-stat"><span>已锁定盈亏</span><b class="${pnlClass(pos.locked_pnl)}">${signedMoney(pos.locked_pnl)}</b></div>
      </div>` : `<div class="empty">当前空仓，等待模拟券商成交。</div>`;
    const rows = (d.recent_trades || []).map(row => `<tr>
      <td>${pnlTime(row.time)}</td>
      <td>${esc(row.symbol || "")} · ${esc(row.interval || "")}</td>
      <td title="${esc(row.outcome || "")}">${esc((row.outcome || "已平仓").slice(0, 10))}</td>
      <td class="num">${pnlSigned(row.result_R, 3)}R</td>
      <td class="num ${pnlClass(row.pnl)}">${signedMoney(row.pnl)}</td></tr>`).join("")
      || `<tr><td colspan="5" class="muted">暂无已结束的模拟交易</td></tr>`;
    box.innerHTML = `
      <div class="card">
        <div class="card-h"><span class="card-t">模拟券商 · 国内期货模拟盘</span>
          <span class="muted small">CNY · 内部记账</span></div>
        <div class="pnl-value ${pnlClass(total)}">${signedMoney(total)}<span class="pnl-unit">CNY</span></div>
        <div class="pnl-sub">
          <span class="badge ${total > 0 ? "b-buy" : total < 0 ? "b-sell" : "b-hold"}">累计收益率 ${pnlSigned(d.return_pct, 4)}%</span>
          <span class="muted small">更新于 ${pnlTime(d.updated_at)}</span>
          <button class="icon-btn pnl-refresh" id="refreshPnl">刷新</button>
        </div>
        <div class="pnl-grid">
          <div class="pnl-stat"><span>账户权益</span><b>¥${pnlMoney(d.equity, 2)}</b></div>
          <div class="pnl-stat"><span>初始资金</span><b>¥${pnlMoney(d.initial_capital, 2)}</b></div>
          <div class="pnl-stat"><span>已实现盈亏</span><b class="${pnlClass(d.realized_pnl)}">${signedMoney(d.realized_pnl)}</b></div>
          <div class="pnl-stat"><span>当前浮动盈亏</span><b class="${pnlClass(d.unrealized_pnl)}">${signedMoney(d.unrealized_pnl)}</b></div>
        </div>
      </div>
      <div class="card">
        <div class="card-h"><span class="card-t">模拟持仓</span>
          <span class="muted small">${esc(d.position ? `${d.position.symbol} · ${d.position.interval}` : "")}</span></div>
        ${position}
      </div>
      <div class="card">
        <div class="card-h"><span class="card-t">模拟券商成交记录</span>
          <span class="muted small">${d.trade_count || 0} 笔 · ${d.wins || 0} 胜 ${d.losses || 0} 负 ${d.flats || 0} 平</span></div>
        <table class="pnl-flow">
          <thead><tr><th>时间</th><th>合约</th><th>结果</th><th class="num">R</th><th class="num">盈亏</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      <div class="card"><div class="set-hint">${esc(d.note || "")}</div></div>`;
    const btn = $("refreshPnl");
    if (btn) btn.onclick = () => loadPnl(true);
  }

  function renderPnl(d) {
    if (d && d.kind === "paper_broker") {
      renderPaperPnl(d);
      return;
    }
    const box = $("tab-pnl");
    if (!box) return;
    const live = d && (d.live === true || d.mode === "live");
    if (!d || d.ok === false) {
      const title = live ? "BINANCE 实盘 · 累计收益" : "BINANCE TESTNET · 累计收益";
      box.innerHTML = `<div class="card"><div class="card-h"><span class="card-t">${title}</span></div>
        <div class="reason" style="color:#fb7185">${esc((d && d.error) || "暂时无法读取币安合约收益")}</div>
        <div class="set-row" style="justify-content:flex-end"><button class="icon-btn" id="refreshPnl">重试</button></div></div>`;
      const btn = $("refreshPnl");
      if (btn) btn.onclick = () => loadPnl(true);
      return;
    }
    const cumulative = Number(d.cumulative_pnl || 0);
    const returnPct = d.return_pct === null || d.return_pct === undefined
      ? "—" : `${pnlSigned(d.return_pct, 4)}%`;
    const stale = d.stale ? `<span class="badge b-sell">缓存数据</span>` : "";
    const title = live ? "BINANCE 实盘 · 累计收益" : "BINANCE TESTNET · 累计收益";
    const accountLabel = live ? "实盘账户" : "模拟盘";
    const rows = (d.recent_income || []).map(row => {
      const amount = Number(row.income || 0);
      const label = PNL_INCOME_LABEL[row.income_type] || row.income_type || "其他";
      const note = row.symbol || row.info || "账户";
      return `<tr>
        <td>${pnlTime(row.time)}</td>
        <td title="${esc(row.info || "")}">${esc(label)}</td>
        <td title="${esc(note)}">${esc(note)}</td>
        <td class="num ${pnlClass(amount)}">${pnlSigned(amount, 6)}</td></tr>`;
    }).join("") || `<tr><td colspan="4" class="muted">暂无资金流水</td></tr>`;
    box.innerHTML = `
      <div class="card">
        <div class="card-h"><span class="card-t">${title}</span>
          <span class="muted small">${stale}${accountLabel}</span></div>
        <div class="pnl-value ${pnlClass(cumulative)}">${pnlSigned(cumulative, 4)}<span class="pnl-unit">USDT</span></div>
        <div class="pnl-sub">
          <span class="badge ${cumulative > 0 ? "b-buy" : cumulative < 0 ? "b-sell" : "b-hold"}">收益率 ${returnPct}</span>
          <span class="muted small">更新于 ${pnlTime(d.updated_at)}</span>
          <button class="icon-btn pnl-refresh" id="refreshPnl">刷新</button>
        </div>
        <div class="pnl-grid">
          <div class="pnl-stat"><span>账户权益</span><b>${pnlMoney(d.equity)} USDT</b></div>
          <div class="pnl-stat"><span>钱包余额</span><b>${pnlMoney(d.wallet_balance)} USDT</b></div>
          <div class="pnl-stat"><span>可用余额</span><b>${pnlMoney(d.available)} USDT</b></div>
          <div class="pnl-stat"><span>净转入</span><b>${pnlMoney(d.net_deposits)} USDT</b></div>
        </div>
      </div>
      <div class="card">
        <div class="card-h"><span class="card-t">PNL · 收益构成</span>
          <span class="muted small">${esc(d.symbol || "")}</span></div>
        <div class="pnl-grid">
          <div class="pnl-stat"><span>已实现盈亏</span><b class="${pnlClass(d.realized_pnl)}">${pnlSigned(d.realized_pnl, 4)}</b></div>
          <div class="pnl-stat"><span>当前浮动盈亏</span><b class="${pnlClass(d.unrealized_pnl)}">${pnlSigned(d.unrealized_pnl, 4)}</b></div>
          <div class="pnl-stat"><span>手续费</span><b class="${pnlClass(d.commission)}">${pnlSigned(d.commission, 4)}</b></div>
          <div class="pnl-stat"><span>资金费</span><b class="${pnlClass(d.funding_fee)}">${pnlSigned(d.funding_fee, 4)}</b></div>
          <div class="pnl-stat"><span>其他账户收支</span><b class="${pnlClass(d.other_income)}">${pnlSigned(d.other_income, 4)}</b></div>
          <div class="pnl-stat"><span>已实现净收入</span><b class="${pnlClass(d.trading_income)}">${pnlSigned(d.trading_income, 4)}</b></div>
        </div>
      </div>
      <div class="card">
        <div class="card-h"><span class="card-t">FLOW · 最近资金流水</span>
          <span class="muted small">${esc(d.income_count || 0)} 条</span></div>
        <table class="pnl-flow">
          <thead><tr><th>时间</th><th>类型</th><th>合约/备注</th><th class="num">金额</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      <div class="card"><div class="set-hint">${esc(d.note || "")}</div></div>`;
    const btn = $("refreshPnl");
    if (btn) btn.onclick = () => loadPnl(true);
  }

  async function loadPnl(force = false) {
    const box = $("tab-pnl");
    if (!box) return;
    const id = ++pnlRequestId;
    const paper = CFG.source === "cn_futures";
    const title = paper ? "模拟券商 · 国内期货模拟盘" : "BINANCE 合约 · 累计收益";
    if (!box.dataset.loaded) {
      box.dataset.loaded = "1";
      box.innerHTML = `<div class="card"><div class="empty">正在读取币安合约累计收益…</div></div>`;
    }
    try {
      const response = await fetch(`/api/pnl${force ? "?force=1" : ""}`, { cache: "no-store" });
      if (!response.ok) throw new Error("收益接口请求失败");
      const data = await response.json();
      if (id !== pnlRequestId || !box.isConnected) return;
      renderPnl(data);
    } catch {
      if (id !== pnlRequestId || !box.isConnected) return;
      box.innerHTML = `<div class="card"><div class="card-h"><span class="card-t">${title}</span></div>
        <div class="reason" style="color:#fb7185">读取币安合约收益失败，请检查服务器网络或 API 配置。</div>
        <div class="set-row" style="justify-content:flex-end"><button class="icon-btn" id="refreshPnl">重试</button></div></div>`;
      const btn = $("refreshPnl");
      if (btn) btn.onclick = () => loadPnl(true);
    }
  }

  /* ---------------- 设置页 ---------------- */
  let cfgLoaded = false, CFG = {};
  function bindCardSummary() {
    const summary = $("cardsSummary");
    let requestId = 0;
    const load = async () => {
      const id = ++requestId;
      summary.textContent = "正在读取经验卡…";
      try {
        const response = await fetch(`/api/experience-cards`, { cache: "no-store" });
        if (!response.ok) throw new Error("经验卡请求失败");
        const data = await response.json();
        if (id !== requestId || !summary.isConnected) return;
        summary.innerHTML = `<table><caption>各市场周期经验卡库存</caption><thead><tr>
          <th scope="col">市场周期</th><th scope="col">总数</th><th scope="col">正向</th><th scope="col">负向</th><th scope="col">其他</th>
          </tr></thead><tbody>${data.cycles.map(row => `<tr>
          <th scope="row">${esc(row.cycle)}</th><td>${esc(row.total)}</td><td>${esc(row.wins)}</td><td>${esc(row.losses)}</td><td>${esc(row.other)}</td></tr>`).join("")}</tbody></table>`;
      } catch {
        if (id === requestId && summary.isConnected) summary.textContent = "读取经验卡失败，请点击刷新重试。";
      }
    };
    $("refreshCards").onclick = () => { load(); loadCardRanges(true); };
    const supportBtn = $("supportAuthor");
    if (supportBtn) supportBtn.onclick = showSupportDialog;
    load();
    if (S && !S.booting) loadCardRanges(true);
  }

  function showSupportDialog() {
    document.getElementById("supportMask")?.remove();
    const mask = document.createElement("div");
    mask.id = "supportMask";
    mask.className = "support-mask";
    mask.innerHTML = `
      <div class="support-dialog">
        <button type="button" class="support-close" aria-label="关闭">×</button>
        <div class="support-title">支持作者 · 获取完整经验库</div>
        <div class="support-body">
          <p>可以联系作者本人 QQ：<b>564020069</b>，也就是群管理员<b>"远程部署-咨询请付费"</b>。</p>
          <p>赞助 <b class="support-price">66 元</b> 后即可获得作者本人完整经验库：里面有作者从 2000 条经验卡中严选出来的 <b>300 张经验卡</b>（每个市场周期盈利和亏损各 30 张，覆盖了行情的各种情况）。</p>
          <p>经过多次对照实验后发现，在相同行情下，使用了完整经验库的比没使用经验库的<b>胜率高 11%</b>，且<b>盈亏比更高</b>。</p>
          <p>实测：自己想跑收集到这么多经验卡的话，Token费用远远不止66元。。。</p>
        </div>
      </div>`;
    document.body.appendChild(mask);
    const close = () => mask.remove();
    mask.addEventListener("click", e => { if (e.target === mask) close(); });
    mask.querySelector(".support-close").onclick = close;
  }

  async function loadSettings(config) {
    const current = view;
    const cfg = config || await readView('/api/config');
    if (view !== current || !cfg || !matchesView(cfg)) return;
    CFG = cfg;
    let binanceExec = null;
    try {
      const response = await fetch('/api/state', {cache: 'no-store'});
      const state = response.ok ? await response.json() : null;
      if (view !== current) return;
      binanceExec = state && state.binance_execution;
    } catch {}
    const isBinance = isBinanceSource(CFG.source);
    const isFutures = CFG.source === "binance";
    const isMT5 = CFG.source === "mt5";
    const isCN = CFG.source === "cn_futures";
    const sourceHint = isFutures ? "币安合约（U 本位永续）公开行情，无需 API Key。"
      : isBinance ? "默认使用币安官方现货公共行情端点直连，无需 API Key 或代理。"
      : isMT5 ? "MT5 读取本机已登录的终端；取不到行情时不会回退到币安。"
      : isCN ? "国内期货公开行情（新浪财经）：实时报价 + 分钟 K 线，无需 API Key 或代理。期货有日盘/夜盘，休市时显示最后收盘数据。"
      : "TradingView 使用匿名行情，需安装 tvDatafeed。部分品种可能延迟或不可用。";
    const symbolHint = isBinance ? `输入币安${isFutures ? "合约" : "现货"}代码（如 ${isFutures ? "XRPUSDT" : "XAUTUSDT"}）。`
      : isMT5 ? "可填 XAUUSD 自动匹配经纪商后缀；多个匹配时请填完整名称，如 XAUUSD.E。"
      : isCN ? "输入新浪国内期货代码（如 RB0 螺纹主连、AU0 沪金主连、IF0 沪深300主连，或具体合约 RB2705）；也可写 SHFE:RB0。"
      : "按 交易所:品种 输入，如 OANDA:XAUUSD 或 NASDAQ:AAPL。";
    const auxDisabled = isBinance ? "" : "disabled";
    const assistSwitch = (id, name, checked, available, restriction) => available
      ? `<label class="switch"><input type="checkbox" id="${id}" aria-label="${name}" ${checked ? "checked" : ""}><span class="slider"></span></label>`
      : `<button type="button" class="switch assist-gate" id="${id}" aria-label="${name}（${restriction}）" aria-haspopup="dialog"><span class="slider" aria-hidden="true"></span></button>`;
    const sa = CFG.sources.map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
    const iv = CFG.intervals.map(x => `<option value="${x}">${x}</option>`).join("");
    const symbolOptions = CFG.presets.map(x => `<option value="${esc(x)}"></option>`).join("");
    const binanceLeverage = binanceExec ? (binanceExec.next_leverage ?? binanceExec.leverage ?? 5) : 5;
    const activeLeverage = binanceExec ? (binanceExec.leverage ?? "—") : "—";
    const accountLeverage = binanceExec ? (binanceExec.account_leverage ?? "—") : "—";
    $("tab-settings").innerHTML = `
      ${activeId ? `<div class="set-hint">当前市场：${esc(sourceNames[CFG.source] || CFG.source)} · ${esc(CFG.symbol)} · ${esc(CFG.interval)}。品种和周期设置只修改此市场。</div>` : ''}
      <div class="card"><div class="card-h"><span class="card-t">ASSIST · AI 辅助数据</span>
        <span class="muted small">仅币安可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label>用订单流/期权数据辅助Ai判断</label>
            ${assistSwitch("setOF", "用订单流和期权数据辅助 AI 判断", CFG.orderflow, isBinance, "仅币安可用")}</div>
          <div class="set-hint">现货和合约模式都可开启。数据来自同品种的币安合约及期权接口，包括持仓量、主动买卖比、多空比和期权墙/IV。现货模式下仅作辅助参考，不改变主图行情；取不到的部分自动跳过。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>用挂单热力图/成交量分布图辅助Ai判断</label>
            ${assistSwitch("setHeatAI", "用挂单热力图和成交量分布辅助 AI 判断", CFG.heat_ai, isBinance, "仅币安可用")}</div>
          <div class="set-hint">勾选后，把挂单热力图和成交量分布变成数字发给 AI：挂单墙（含已持续多久、较前 5 分钟的变化）、现价上下 1 个 ATR 内的买卖挂单量比，以及成交量分布（POC、价值区、现价位置、高/低成交量价位）。和上面的开关各管各的；图上显不显示由下面"图上显示"管。</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">SOURCE · 数据源</span></div>
        <div class="set-row"><label for="setSource">数据源</label><select class="sel source-control" id="setSource">${sa}</select></div>
        <div class="set-hint">${sourceHint}</div>
        ${isBinance ? `<div class="set-row settings-actions">
          <span class="set-label">还没有注册币安账号？</span>
          <a class="icon-btn source-control source-register" href="/static/binance-guide/index.html" target="_blank" rel="noopener noreferrer">注册币安账户</a>
        </div>` : ""}</div>

      <div class="card"><div class="card-h"><span class="card-t">MARKET · 品种与周期</span></div>
        <form class="set-row" id="symbolForm">
          <label for="setSym">品种</label>
          <input class="txt" id="setSym" list="symbolOptions" maxlength="${isBinance ? 20 : 64}" autocomplete="off" spellcheck="false" required style="flex:1;min-width:0">
          <datalist id="symbolOptions">${symbolOptions}</datalist>
          <button type="submit" class="icon-btn" id="applySymbol">应用并决策</button>
        </form>
        <div class="set-row"><label>当前周期</label><select class="sel w" id="setTf">${iv}</select></div>
        <div class="set-row"><label>大周期</label><span class="set-val" id="setHigh">${CFG.high_interval}（自动）</span></div>
        <div class="set-hint settings-footer">可选常用品种，也可手动${symbolHint}切换市场会结束当前模拟局。「应用并决策」可在等待区间时提前决策，通过校验后创建模拟挂单，后续触价才成交。暂停、跳过或本根已处理时不重复执行。</div></div>

      <div class="card experience-cards"><div class="card-h"><span class="card-t">CARDS · 经验卡库</span>
        <button type="button" class="icon-btn" id="refreshCards">刷新</button></div>
        <div id="cardsSummary" class="cards-summary" role="status">正在读取经验卡…</div>
        <div id="cardRangeList" class="cards-range-list"></div>
        <button type="button" class="support-btn" id="supportAuthor">支持作者 · 获取完整经验库</button>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">MODEL · 模型</span>
        <span class="muted small">${CFG.model && CFG.model.is_custom ? "自定义" : "默认网关"}</span></div>
        <div class="set-row"><label>API URL</label>
          <input class="txt w" id="setBase" placeholder="https://.../v1" value="${esc(CFG.model ? CFG.model.base : "")}"></div>
        <div class="set-row"><label>模型名</label>
          <input class="txt w" id="setModel" placeholder="填写接口支持的型号" value="${esc(CFG.model ? CFG.model.model : "")}"></div>
        <div class="set-row"><label>API Key</label>
          <input class="txt w" id="setKey" type="password" autocomplete="off"
                 placeholder="${CFG.model && CFG.model.has_key ? esc(CFG.model.key_mask) + "（留空=不改）" : "填入你的 Key"}"></div>
        <div class="set-row settings-actions" style="flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="openTokenGuide" aria-haspopup="dialog">获取无限分析白嫖Token功能</button>
          <span class="muted small" id="modelMsg" role="status" style="margin-left:auto"></span>
          <button class="icon-btn" id="saveModel">
            <svg viewBox="0 0 24 24"><path d="M5 13l4 4L19 7"/></svg>保存模型</button></div>
        <div class="set-hint settings-footer">填写 API 基础地址，不带 /chat/completions；留空使用默认接口。切换地址时请填写对应的 Key。Key 仅保存在本地，保存后下次调用生效。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">RULES · 规则参数</span></div>
        <div class="settings-item">
          <div class="set-row"><label>TP1 最小盈利</label>
            <div class="stepper"><button data-f="min_tp1_atr" data-d="-0.5">−</button>
            <b id="vMinTp1">${CFG.min_tp1_atr}</b><span>ATR</span>
            <button data-f="min_tp1_atr" data-d="0.5">+</button></div></div>
          <div class="set-hint">AI 给的 TP1 不到这么多 ATR，程序打回让它重挑，最多 ${CFG.min_tp1_retry} 次。<span id="hintTp1Pts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>区间宽度</label>
            <div class="stepper"><button data-f="atr_mult" data-d="-0.25">−</button>
            <b id="vAtr">${CFG.atr_mult}</b><span>ATR</span>
            <button data-f="atr_mult" data-d="0.25">+</button></div></div>
          <div class="set-hint">支撑/阻力各上下加减这么多 ATR 形成区间带。<span id="hintZonePts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>每侧发经验卡</label>
            <div class="stepper"><button data-f="cards_per_side" data-d="-5">−</button>
            <b id="vCards">${CFG.cards_per_side}</b><span>张</span>
            <button data-f="cards_per_side" data-d="5">+</button></div></div>
          <div class="set-hint">每次决策的正向、负向案例各自上限。新卡按动作相对不动的模拟净差分类，旧版 V2 仅按整局盈亏补充。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setPyramidAdd">持仓期间同向加仓</label>
            <label class="switch"><input type="checkbox" id="setPyramidAdd" aria-label="持仓期间同向加仓" ${CFG.pyramid_add ? "checked" : ""}><span class="slider"></span></label></div>
          <div class="set-hint">开启后，持仓期间出现同方向信号会再挂一笔 10 USDT 保证金的加仓单，成交后与原仓位按等额批次合并，并共享原止损止盈；关闭后新的同向加仓信号会被忽略，尚未成交的同向加仓挂单会撤销，原持仓的止损、止盈和反向平仓触发单不受影响。TP1 已平半仓后始终不再加仓。此开关对所有监控市场统一生效。</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上显示</span></div>
        <div class="set-row"><label>副图显示</label>
          <select class="sel w" id="setSub">
            <option value="vol">成交量</option><option value="htf">大周期 K 线</option></select></div>
        <div class="set-hint">主图下面那一格。默认成交量；也可以换成大周期（${CFG.high_interval}）K 线看大方向。只改显示，不影响 AI。</div>
        <div class="settings-item">
          <div class="set-row"><label for="setCardRanges">经验卡区间</label>
            <label class="switch"><input type="checkbox" id="setCardRanges" aria-describedby="setCardRangesHint" ${showCardRanges ? "checked" : ""}><span class="slider"></span></label></div>
          <div class="set-hint" id="setCardRangesHint">主图叠加当前市场经验卡的来源样本区间，并标出决策后的后续区间；悬停 K 线查看卡片详情，点击图例也可切换。</div>
        </div></div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上叠加</span><span class="muted small">仅币安可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label for="setHeat">挂单热力图</label>
            <label class="switch"><input type="checkbox" id="setHeat" aria-describedby="setHeatHint" ${isBinance && showHeat ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setHeatHint">画在 K 线下面。青色是买单，红色是卖单，越亮挂单越多。币安不给历史挂单，从服务启动那刻起攒；只覆盖现价附近。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setVP">成交量分布</label>
            <label class="switch"><input type="checkbox" id="setVP" aria-describedby="setVPHint" ${isBinance && showVP ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setVPHint">靠右的紫色横条，近 72 小时，按 1 分钟 K 线估算。金色虚线是 POC（成交最多的价位），亮条是 70% 价值区。</div>
        </div>
      </div>

      <details class="blk"><summary>查看最近一次发给 AI 的内容</summary>
        <div style="padding:8px"><button class="icon-btn" id="traceBtn2">
          <svg viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/></svg>加载</button>
          <div id="traceBody" class="muted small" style="margin-top:8px">点"加载"查看</div></div>
      </details>

      <div class="card"><div class="card-h"><span class="card-t">飞书通知</span>
        <span class="muted small" id="feishuStatus">${CFG.feishu_configured ? "已配置" : "未配置"}</span></div>
        <div class="set-row"><label for="setFeishu">Webhook URL</label>
          <input class="txt w" id="setFeishu" type="password" autocomplete="off" spellcheck="false"
                 placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/…"></div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button class="icon-btn" id="clearFeishu" ${CFG.feishu_configured ? "" : "disabled"}>关闭通知</button>
          <button class="icon-btn" id="saveFeishu">保存</button>
          <button type="button" class="icon-btn" id="testFeishu" ${CFG.feishu_configured ? "" : "disabled"}>发送测试</button></div>
        <div class="set-hint" id="feishuTestResult" role="status" hidden></div>
        <div class="set-hint settings-footer">测试使用已保存的 Webhook URL。实时模拟挂单/更新、挂单成交、修改止盈止损、半仓止盈及平仓时发送纯文本通知，不发图片。只需要飞书自定义机器人的 Webhook URL；不支持签名校验。</div></div>`;

    $("setSource").value = CFG.source; $("setSym").value = CFG.symbol; $("setTf").value = CFG.interval;
    const applyMarket = async (body) => {
      const controls = [$("setSource"), $("setSym"), $("applySymbol"), $("setTf")];
      controls.forEach(el => { el.disabled = true; });
      const r = await postCfg(body);
      if (current !== view || !controls[0].isConnected) return;
      await loadSettings(r ? r.config : CFG);
    };
    $("setSource").onchange = ({ target: select }) => {
      const source = select.value;
      if (!isBinanceSource(CFG.source) || isBinanceSource(source)) return applyMarket({ source });
      const dialog = $("leaveBinanceDialog");
      $("leaveBinanceTarget").textContent = select.selectedOptions[0].textContent;
      select.value = CFG.source; // 保留原选择，取消或 Esc 均不提交设置。
      $("keepBinance").onclick = () => dialog.close();
      $("confirmLeaveBinance").onclick = () => {
        dialog.close();
        select.value = source;
        return applyMarket({ source });
      };
      dialog.showModal();
    };
    $("symbolForm").onsubmit = (e) => {
      e.preventDefault();
      if ($("applySymbol").disabled) return;
      const input = $("setSym");
      let symbol = input.value.trim();
      if (!symbol) { toast("请输入品种代码"); input.focus(); return; }
      if (!isMT5) symbol = symbol.toUpperCase();
      input.value = symbol;
      return applyMarket({ symbol, analyze_now: true });
    };
    $("setTf").onchange = () => applyMarket({ interval: $("setTf").value });
    $("tab-settings").querySelectorAll(".stepper button").forEach(b => b.onclick = async () => {
      const f = b.dataset.f, d = parseFloat(b.dataset.d);
      const cur = Number(CFG[f]) + d;
      const r = await postCfg({ [f]: cur });
      if (r) { CFG = r.config; const el = { min_tp1_atr: "vMinTp1", atr_mult: "vAtr", cards_per_side: "vCards" }[f]; if (el) $(el).textContent = CFG[f]; }
    });
    $("setPyramidAdd").onchange = async () => {
      const control = $("setPyramidAdd");
      const r = await postCfg({ pyramid_add: control.checked });
      if (r) CFG = r.config; else control.checked = !control.checked;
    };
    if ($("saveBinanceLev")) {
      const input = $("setBinanceLev"), msg = $("binanceLevMsg");
      const saveLeverage = async () => {
        const leverage = Number(input.value);
        if (!Number.isInteger(leverage) || leverage < 1 || leverage > 125) {
          toast("请输入 1 到 125 的整数");
          input.focus();
          return;
        }
        const button = $("saveBinanceLev");
        button.disabled = true;
        msg.textContent = "保存中…";
        try {
          const response = await fetch("/api/binance-leverage", {
            method: "POST", headers: {"content-type": "application/json"},
            body: JSON.stringify({leverage}),
          });
          const data = await response.json();
          if (!response.ok || !data.ok) throw new Error(data.error || "保存失败");
          input.value = data.next_leverage ?? leverage;
          msg.textContent = data.message || "已保存";
          if ($("binanceLevState")) {
            $("binanceLevState").textContent = `当前 ${data.leverage ?? "—"}x · 账户 ${data.account_leverage ?? "—"}x`;
          }
          toast(data.message || `已设置下次杠杆 ${leverage}x`);
          loadState();
        } catch (err) {
          msg.textContent = err.message || "保存失败";
          toast(msg.textContent);
        } finally {
          const currentButton = $("saveBinanceLev");
          if (currentButton) currentButton.disabled = false;
        }
      };
      $("saveBinanceLev").onclick = saveLeverage;
      input.onkeydown = (e) => {
        if (e.key === "Enter") { e.preventDefault(); saveLeverage(); }
      };
    }
    for (const [id, key, available, target, label, message] of [
      ["setOF", "orderflow", isBinance, "binance_spot", "币安现货", "此辅助使用币安合约和期权接口，在币安现货与合约模式下均可开启。"],
      ["setHeatAI", "heat_ai", isBinance, "binance_spot", "币安现货", "挂单热力图和成交量分布需要币安订单簿与成交量数据。"],
    ]) {
      const control = $(id);
      if (available) {
        control.onchange = async () => {
          const r = await postCfg({ [key]: control.checked });
          if (r) CFG = r.config;
        };
      } else {
        control.onclick = () => {
          const dialog = $("binanceAssistDialog");
          $("binanceAssistTitle").textContent = "这项 AI 辅助功能仅支持币安";
          $("binanceAssistDesc").textContent = `${message} 请先切换数据源，再打开对应开关。`;
          const btn = $("switchToBinance");
          btn.textContent = `切换数据源到${label}`;
          btn.onclick = () => {
            dialog.close();
            return applyMarket({ source: target });
          };
          if (!dialog.open) dialog.showModal();
        };
      }
    }
    $("setSub").value = subMode;
    $("setSub").onchange = () => {
      subMode = $("setSub").value === "htf" ? "htf" : "vol";
      localStorage.setItem(displayKey("subMode"), subMode); applySubMode();
    };
    $("setCardRanges").onchange = () => {
      showCardRanges = $("setCardRanges").checked;
      localStorage.setItem(displayKey("showCardRanges"), showCardRanges ? "1" : "0");
      syncCardRangeUI();
    };
    $("setHeat").onchange = () => {
      showHeat = $("setHeat").checked; localStorage.setItem(displayKey("showHeat"), showHeat ? "1" : "0"); applyHeatToggle();
    };
    $("setVP").onchange = () => {
      showVP = $("setVP").checked; localStorage.setItem(displayKey("showVP"), showVP ? "1" : "0"); applyHeatToggle();
    };
    $("openTokenGuide").onclick = () => $("tokenGuideDialog").showModal();
    $("saveModel").onclick = async () => {
      const msg = $("modelMsg"); msg.textContent = "保存中…";
      const r = await postCfg({ model: {
        base: $("setBase").value.trim(),
        model: $("setModel").value.trim(),
        key: $("setKey").value,          // 留空=后端不改
      }});
      if (r) {
        CFG = r.config; $("setKey").value = "";
        const m = CFG.model || {};
        $("setKey").placeholder = m.has_key ? (m.key_mask + "（留空=不改）") : "填入你的 Key";
        msg.textContent = "已保存";
        setTimeout(() => { msg.textContent = ""; }, 2500);
      } else { msg.textContent = ""; }
    };
    const updateFeishu = async (url) => {
      const save = $("saveFeishu"), clear = $("clearFeishu"), test = $("testFeishu");
      save.disabled = clear.disabled = test.disabled = true;
      $("feishuTestResult").hidden = true;
      const r = await postCfg({ feishu_webhook_url: url });
      if (r) {
        CFG = r.config;
        $("setFeishu").value = "";
        $("feishuStatus").textContent = CFG.feishu_configured ? "已配置" : "未配置";
      }
      save.disabled = false;
      clear.disabled = test.disabled = !CFG.feishu_configured;
    };
    $("saveFeishu").onclick = () => {
      const url = $("setFeishu").value.trim();
      if (!url) { toast("请填写飞书 Webhook URL"); return; }
      updateFeishu(url);
    };
    $("clearFeishu").onclick = () => updateFeishu("");
    $("testFeishu").onclick = async () => {
      const test = $("testFeishu"), save = $("saveFeishu"), clear = $("clearFeishu");
      const status = $("feishuTestResult");
      status.hidden = false;
      if ($("setFeishu").value.trim()) {
        status.textContent = "请先保存新填入的 Webhook URL，再发送测试。";
        return;
      }
      test.disabled = save.disabled = clear.disabled = true;
      status.textContent = "正在发送测试消息…";
      try {
        const response = await fetch("/api/feishu/test", {
          method: "POST", headers: { "content-type": "application/json" }, body: "{}",
        });
        const result = await response.json();
        status.textContent = result.ok ? "测试消息已发送，请查看飞书群。" : (result.error || "发送测试失败");
      } catch {
        status.textContent = "发送测试失败，请检查服务连接。";
      } finally {
        save.disabled = false;
        clear.disabled = test.disabled = !CFG.feishu_configured;
      }
    };
    $("traceBtn2").onclick = loadTrace;
    bindCardSummary();
    cfgLoaded = true;
  }
  async function postCfg(body) {
    if (mutating) return null;
    const current = view;
    try {
      const r = await (await fetch("/api/config", { method: "POST", headers: { "content-type": "application/json", ...marketHeaders() }, body: JSON.stringify(body) })).json();
      if (current !== view || !matchesView(r.config || {})) return null;
      if (!r.ok) { toast(r.error || "设置失败"); return null; }
      toast("已更新：" + (r.changed || []).join("、"));
      if (activeId) { loadState(); loadMarkets(); }
      return r;
    } catch { if (view === current) toast("设置失败"); return null; }
  }

  async function loadTrace() {
    $("traceBody").innerHTML = `<div class="muted small">加载中…</div>`;
    const current = view, t = await readView('/api/trace');
    if (current !== view || !$('traceBody')) return;
    if (!t || !t.user) { $("traceBody").innerHTML = `<div class="empty">还没有发给 AI 的内容</div>`; return; }
    const blk = (title, body, open) => `<details class="blk"${open ? " open" : ""}><summary>${title}（${(body || "").length} 字）</summary><pre>${esc(body || "（空）")}</pre></details>`;
    const nCards = (t.cards_text || "").split("[例").length - 1;
    const phase = { plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" }[t.phase];
    const endLabels = { done: "收到 [DONE]", eof: "流结束，未收到 [DONE]", response: "收到非流式响应", error: "请求异常" };
    const diagnostics = Array.isArray(t.attempts) && t.attempts.length ? t.attempts.map(a => {
      const end = endLabels[a.termination] || "未知";
      const parsed = a.json_parsed ? "JSON 解析成功" : "未取得有效 JSON";
      return `第 ${a.attempt} 次：结束原因 ${a.finish_reason ?? "接口未提供"}（${end}）\n`
        + `思考 ${a.reasoning_chars} 字符 · 正文 ${a.content_chars} 字符 · ${parsed}`
        + (a.error_type ? ` · ${a.error_type}` : "");
    }).join("\n\n") : "本次调用没有诊断记录。";
    $("traceBody").innerHTML =
      `<div class="muted small" style="margin-bottom:8px">阶段：${esc(phase || "未知")}</div>` +
      blk("模型调用诊断", diagnostics, true) +
      blk("AI 原始输出", t.raw_output, true) +
      blk(`经验卡（${nCards} 张）`, t.cards_text) +
      blk("当前行情 + 持仓（user）", t.user) +
      blk("人设 + 全部参考资料（system）", t.system);
  }

  let toastTimer;
  function toast(msg) {
    const el = $("toast");
    el.textContent = msg; el.classList.add("show");
    clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove("show"), 4000);
  }

  /* ---------------- 交互 ---------------- */
  $("tabs").addEventListener("click", e => {
    const b = e.target.closest(".tab"); if (!b) return;
    const tabs = [...document.querySelectorAll(".tab")];
    tabs.forEach(x => x.classList.toggle("active", x === b));
    $("tabThumb").style.transform = `translateX(${tabs.indexOf(b) * 100}%)`;
    document.querySelectorAll(".tab-page").forEach(x => x.classList.toggle("active", x.id === "tab-" + b.dataset.tab));
    if (b.dataset.tab === "settings") loadSettings();
    if (b.dataset.tab === "pnl") loadPnl(true);
  });
  // 顶栏下拉与设置页同步
  async function reloadIfSettings() { if ($("tab-settings").classList.contains("active")) loadSettings(); }
  $("sideBtn").onclick = () => $("main").classList.toggle("no-side");
  $("h1Btn").onclick = () => $("h1Panel").classList.toggle("folded");
  $("fitBtn").onclick = () => m15.timeScale().scrollToRealTime();
  $("aiPill").onclick = async () => {
    if (!S || mutating) return;
    const current = view;
    try {
      const res = await fetch('/api/toggle', { method: 'POST', headers: marketHeaders() });
      if (!res.ok && view === current) toast('暂停或继续失败，请确认当前市场');
      if (view === current) { loadState(); if (activeId) loadMarkets(); }
    } catch { if (view === current) toast('服务未连接'); }
  };

  loadState();
  setInterval(loadState, 1000);
  setInterval(loadBars, 1000);
  setInterval(loadHeat, 3000);
  setInterval(() => {
    if ($("tab-pnl") && $("tab-pnl").classList.contains("active")) loadPnl(false);
  }, 5000);
})();
