"""实战看盘服务。启动：python -m web.server  然后打开 http://127.0.0.1:8777/

只绑定 127.0.0.1。/replay/ 下是原来的回放器（viz 目录）。
"""
from __future__ import annotations
import sys
from uuid import uuid4
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from sim import config as C
from sim.config import CYCLES
from web.card_browser import browse_cards, card_ranges
from web.live import LiveEngine, saved_market
from web import binance_broker as BNB

if BNB.BRIDGE.config.get("live"):
    C.MAX_STOP_PCT = BNB.BRIDGE.config.get("max_stop_pct")

STATIC = Path(__file__).resolve().parent / "static"
BINANCE_GUIDE = STATIC / "binance-guide"
CLOUD_GUIDE = STATIC / "cloud-guide"
VIZ = ROOT / "viz"
PORT = 8777
RUN_ID = uuid4().hex

app = FastAPI(title="Self-Evolving Trader Live")
manager = None
if C.MULTI_MARKET_ENABLED:
    from web.markets import MarketManager
    manager = MarketManager()
else:
    symbol, interval, source = saved_market()
    engine = LiveEngine(symbol, interval, source=source)


@app.on_event("startup")
def _start():
    import threading
    threading.Thread(target=(manager or engine).start, daemon=True).start()


@app.on_event('shutdown')
def _stop():
    (manager or engine).stop()


if manager is not None:
    @app.get('/api/markets')
    def api_markets():
        return manager.list_markets()

    @app.post('/api/markets')
    async def api_add_markets(req: Request):
        return await run_in_threadpool(manager.add, await req.json())

    @app.post('/api/markets/{market_id}/select')
    def api_select_market(market_id: str):
        return manager.select(market_id)

    @app.delete('/api/markets/{market_id}')
    def api_remove_market(market_id: str):
        return manager.remove(market_id)


def _read(method, *args):
    if manager is not None:
        data = manager.read(method, *args)
    else:
        data = getattr(engine, method)(*args)
        if method in ('state', 'get_config'):
            data = dict(data, multi_market=False)
    if method == 'state':
        data['run_id'] = RUN_ID
    return JSONResponse(data)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/state")
def api_state():
    return _read('state')


@app.get("/api/bars")
def api_bars():
    return _read('bars')


@app.get("/api/heat")
def api_heat(since: int = 0):
    return _read('heat_payload', since)


@app.get("/api/trace")
def api_trace():
    return _read('trace')


@app.post("/api/toggle")
def api_toggle(req: Request):
    if manager is not None:
        return JSONResponse(manager.toggle(req.headers.get('x-market-id')))
    return JSONResponse({"paused": engine.toggle_pause()})


@app.post("/api/switch")
async def api_switch(req: Request):
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'), switch_only=True)
    return JSONResponse(engine.request_switch(body.get("symbol"), body.get("interval"), body.get("source")))


@app.get("/api/config")
def api_config():
    return _read('get_config')


@app.post("/api/config")
async def api_set_config(req: Request):
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'))
    result = engine.set_config(body)
    if result.get('config') is not None:
        result['config']['multi_market'] = False
    return JSONResponse(result)


@app.get("/api/experience-cards")
def api_experience_cards(source: str = "backtest", cycle: str = CYCLES[0], page: int = Query(1, ge=1)):
    if source not in ("backtest", "live") or cycle not in CYCLES:
        return JSONResponse({"error": "无效的经验卡来源或市场周期"}, status_code=400)
    return JSONResponse(browse_cards(source, cycle, page), headers={"Cache-Control": "no-store"})


@app.get("/api/experience-card-ranges")
def api_experience_card_ranges(source: str = "", symbol: str = "", interval: str = ""):
    cards = card_ranges(
        source=source or None,
        symbol=symbol or None,
        interval=interval or None,
    )
    return JSONResponse({"cards": cards}, headers={"Cache-Control": "no-store"})


@app.get("/api/binance-pnl")
def api_binance_pnl(force: bool = False):
    return JSONResponse(
        BNB.BRIDGE.pnl_summary(force=force),
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/binance-leverage")
async def api_binance_leverage(req: Request):
    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "请求格式无效"}, status_code=400)
    leverage = body.get("leverage") if isinstance(body, dict) else None
    symbol = body.get("symbol") if isinstance(body, dict) else None
    result = await run_in_threadpool(BNB.BRIDGE.set_next_leverage, leverage, symbol)
    return JSONResponse(
        result,
        status_code=200 if result.get("ok") else 400,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/binance-margin")
async def api_binance_margin(req: Request):
    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "请求格式无效"}, status_code=400)
    margin = body.get("margin_usdt") if isinstance(body, dict) else None
    symbol = body.get("symbol") if isinstance(body, dict) else None
    result = await run_in_threadpool(BNB.BRIDGE.set_next_margin, margin, symbol)
    return JSONResponse(
        result,
        status_code=200 if result.get("ok") else 400,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/binance/replay-failed-entry")
async def api_binance_replay_failed_entry(req: Request):
    """仅允许服务器本机恢复被拒入场单，避免公网接口触发实盘下单。"""
    client_host = req.client.host if req.client is not None else ""
    if client_host not in {"127.0.0.1", "::1"}:
        return JSONResponse({"ok": False, "error": "只允许从服务器本机调用"}, status_code=403)
    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "请求格式无效"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "请求格式无效"}, status_code=400)
    market_id = str(body.get("market_id") or "")
    episode_id = str(body.get("episode_id") or "")
    target = manager.engines.get(market_id) if manager is not None else engine
    if target is None or not episode_id:
        return JSONResponse({"ok": False, "error": "市场或局编号无效"}, status_code=400)
    result = await run_in_threadpool(target.replay_failed_entry, episode_id)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@app.get("/api/pnl")
def api_pnl(force: bool = False):
    target = manager.selected()[1] if manager is not None else engine
    return JSONResponse(
        BNB.BRIDGE.pnl_summary(force=force),
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/feishu/test")
def api_feishu_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从飞书通知设置中发起测试"}, status_code=415)
    target = manager.selected()[1] if manager is not None else engine
    return JSONResponse(target.test_feishu())


@app.get("/api/stream")
def api_stream():
    """AI 实时分析：SSE 流式推送（思考 + 正文增量）。"""
    return StreamingResponse((manager or engine).stream_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
if BINANCE_GUIDE.exists():
    app.mount("/binance-guide", StaticFiles(directory=BINANCE_GUIDE, html=True), name="binance-guide")
if CLOUD_GUIDE.exists():
    app.mount("/cloud-guide", StaticFiles(directory=CLOUD_GUIDE, html=True), name="cloud-guide")
if VIZ.exists():
    app.mount("/replay", StaticFiles(directory=VIZ, html=True), name="replay")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
