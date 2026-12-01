"""Authenticated live MTF diagnostics; isolated from the observer and orders."""
import asyncio
import json
import logging
import time
from uuid import UUID

import jwt
import websockets
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..config import settings
from ..database import AsyncSessionLocal
from ..services import mtf_chart_service as chart
from ..services.mtf_live_preview import LivePreview, gate_candle
from ..services.profile_runtime_config import canonical_hash
from ..websocket.gate_ws_client import SPOT_WS_URL

router = APIRouter()
log = logging.getLogger(__name__)


async def authorized_seed(uid, request):
    async with AsyncSessionLocal() as db:
        cfg = await chart.load_config(db, uid)
        members = await chart.display_members(db, uid, request['watchlist_id'])
        member = next((m for m in members if m['symbol'] == request['symbol']), None)
        if member is None:
            raise ValueError('ASSET_NO_LONGER_IN_WATCHLIST')
        profile = member.get('profile_id')
        if request.get('profile_id') and str(request['profile_id']) != str(profile):
            raise ValueError('REFERENCE_PROFILE_CHANGED')
        if cfg.live_processing.progressive_ui and request['watchlist_id']=='l3-consolidated' and cfg.schema_version=='mtf_chart_v3':
            from sqlalchemy import text
            from ..services.mtf_progressive_read import evaluation, candles
            official = await evaluation(db,uid,request['symbol'],profile)
            if official['analysis'] is None:
                raise ValueError('OFFICIAL_EVALUATION_PENDING')
            frozen = await db.scalar(text('''SELECT payload->'replay_inputs' FROM mtf_history_observations
                WHERE user_id=:uid AND id=CAST(:id AS uuid)'''),
                dict(uid=uid,id=official['observation']['observation_id']))
            if not frozen:
                raise ValueError('PREVIEW_INPUTS_UNAVAILABLE')
            seed = await candles(db,uid,request['symbol'],request['watchlist_id'],profile,cfg)
            seed['analysis'] = official['analysis']
            seed['indicator_config'] = {k:i.model_dump() for k,i in cfg.indicators.items()}
            for tf,frame in seed['frames'].items():
                frame.update({k:v for k,v in frozen['frames'].get(tf,{}).items() if k!='candles'})
                frame['indicators'] = {key.split('.',1)[1]:[{k:p[k] for k in ('time','value')} for p in points]
                    for key,points in frozen['rule_series'].items()
                    if key.startswith('indicators.') and points and points[-1]['timeframe']==tf}
        else:
            seed = await chart.chart_data(db, uid, request['symbol'], profile, cfg,
                                         watchlist_id=member.get('watchlist_id') or request['watchlist_id'],include_preview=False)
        families, windows = None, None
        if cfg.schema_version != 'mtf_chart_v3':
            _, _, _, families, _ = await chart.profile_context(db, uid, profile)
            windows = {tf: chart.calculation_window(seed['indicator_config'], tf) for tf in seed['frames']}
        return LivePreview(seed, cfg, families=families, windows=windows)


@router.websocket('/api/mtf/stream')
async def stream(ws: WebSocket):
    await ws.accept()
    try:
        # Credentials stay in the first frame, never in URLs or proxy logs.
        request = await asyncio.wait_for(ws.receive_json(), timeout=10)
        claims = jwt.decode(request['token'], settings.JWT_SECRET, algorithms=['HS256'],
                            options={'require': ['exp', 'sub']})
        if claims.get('type') != 'access':
            raise ValueError('INVALID_TOKEN_TYPE')
        uid = UUID(claims['sub'])
        live = await authorized_seed(uid, request)
        checked_at = time.monotonic()

        async def produce():
            nonlocal checked_at
            async with websockets.connect(SPOT_WS_URL) as gate:
                for tf in live.raw:
                    await gate.send(json.dumps(dict(time=int(time.time()), channel='spot.candlesticks',
                                                    event='subscribe', payload=[tf, request['symbol']])))
                pending = {}
                changed = asyncio.Event()

                async def receive_latest():
                    async for raw in gate:
                        message = json.loads(raw)
                        if message.get('error'):
                            raise ValueError('MARKET_STREAM_REJECTED')
                        parsed = gate_candle(message, request['symbol'], live.raw, time.time())
                        if parsed:
                            tf, _, stamp = parsed
                            if tf not in pending or stamp > pending[tf][0]:
                                pending[tf] = (stamp, message)
                                changed.set()
                    raise ConnectionError('MARKET_STREAM_CLOSED')

                reader = asyncio.create_task(receive_latest())
                try:
                    await project_latest(pending, changed, reader)
                finally:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)

        async def project_latest(pending, changed, reader):
            nonlocal checked_at
            while True:
                waiter = asyncio.create_task(changed.wait())
                try:
                    done, _ = await asyncio.wait([waiter, reader], return_when=asyncio.FIRST_COMPLETED)
                    if reader in done:
                        reader.result()
                finally:
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
                changed.clear()
                now = time.time()
                if now >= claims['exp']:
                    await ws.close(code=1008)
                    return
                if time.monotonic() - checked_at >= live.cfg.poll_seconds:
                    async with AsyncSessionLocal() as db:
                        cfg = await chart.load_config(db, uid)
                        members = await chart.display_members(db, uid, request['watchlist_id'])
                        if (canonical_hash(cfg.engine_dump()) != live.seed['analysis']['config_hash']
                                or not any(m['symbol'] == request['symbol'] for m in members)):
                            await ws.send_json({'type': 'resync'})
                            return
                        member = next(m for m in members if m['symbol'] == request['symbol'])
                        if str(member.get('profile_id')) != str(live.seed['analysis'].get('profile_id')):
                            await ws.send_json({'type': 'resync'})
                            return
                        profile_id = member.get('profile_id')
                        profile, indicators, identity, _, _ = await chart.profile_context(db, uid, profile_id)
                        _, identity = chart.effective_indicators(indicators, identity, cfg)
                        if (str(profile_id or '') != str(live.seed['analysis'].get('profile_id') or '')
                                or (canonical_hash(profile.config) if profile else None) != live.seed['analysis'].get('profile_hash')
                                or (cfg.schema_version != 'mtf_chart_v3' and identity['config_hash'] != live.seed['analysis']['indicator_identity']['config_hash'])):
                            await ws.send_json({'type': 'resync'})
                            return
                        # Preserve the independent source clocks of flow and book data.
                        from ..services.mtf_pump_flow import load_context
                        from ..services.mtf_chart_engine import iso
                        live.seed['analysis']['pump_flow'] = await load_context(db, uid, request['symbol'], iso(now), cfg.pump_flow)
                    from ..services.market_data_service import market_data_service
                    book = await market_data_service.fetch_orderbook_metrics(request['symbol'])
                    live.seed['analysis']['spread_pct'] = book.get('spread_pct') if book.get('market_data_source') in ('gate', 'gate.io') else None
                    checked_at = time.monotonic()
                # Bounded latest-value mailbox, not an ever-growing event queue.
                # Receiver keeps replacing pending candles while CPU projection runs.
                messages = [item[1] for item in pending.values()]
                pending.clear()
                update = await asyncio.to_thread(live.update_batch, messages, time.time())
                if update:
                    await ws.send_json(update)
                    if update['type'] == 'resync':
                        # The close notification invalidates only the REST read cache;
                        # websocket values never become official candle evidence.
                        for key in list(chart._market_cache):
                            if key[0] == request['symbol']:
                                chart._market_cache.pop(key, None)
                        return

        async def disconnected():
            while True:
                await ws.receive_text()

        # Closing a browser tab must cancel the exchange subscription immediately.
        tasks = [asyncio.create_task(produce()), asyncio.create_task(disconnected())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception as exc:
        # Never log the authentication frame or credentials.
        log.info('MTF stream ended: %s', type(exc).__name__)
    finally:
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
