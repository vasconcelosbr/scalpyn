"""Independent read paths: current validated decision and first-paint candles."""
import asyncio
import time
from sqlalchemy import text
from . import mtf_chart_service as chart
from .profile_runtime_config import canonical_hash


async def evaluation(db, uid, symbol, profile_id=None):
    from .l3_armed_observation import load_l3_armed_display
    display = await load_l3_armed_display(db,user_id=uid,include_analysis=True)
    member = next((i for i in display['items'] + display['awaiting_data_items'] if i['symbol'] == symbol),None)
    job = (await db.execute(text('''SELECT generation,status,reason,error,requested_at,
        dispatched_at,started_at,finished_at,observation_id,timings
        FROM mtf_live_evaluation_jobs WHERE user_id=:uid AND symbol=:symbol'''),
        dict(uid=uid,symbol=symbol))).mappings().first()
    cfg = await chart.load_config(db,uid)
    result = dict(symbol=symbol,profile_id=member.get('profile_id') if member else None,
        config_hash=canonical_hash(cfg.engine_dump()),generation=job['generation'] if job else None,
        processing=dict(job) if job else None,as_of=display['as_of'],analysis=None,
        state='pending',reason_codes=[],valid_until=None,observation=None)
    if member is None:
        return {**result,'state':'removed','reason_codes':['ASSET_NO_LONGER_IN_WATCHLIST']}
    if profile_id and str(profile_id) != str(member.get('profile_id')):
        return {**result,'state':'pending','reason_codes':['REFERENCE_PROFILE_CHANGED']}
    reading = member.get('mtf') or {}
    result.update(observation=reading,reason_codes=reading.get('reason_codes',[]),
                  valid_until=reading.get('valid_until'))
    analysis = display['analyses'].get(symbol)
    if analysis is not None:
        # Frozen approval expiry is never replaced by a renewed decision deadline.
        deadlines = [d for d in (result['valid_until'],(analysis.get('score') or {}).get('valid_until')) if d]
        from .mtf_history import utc
        result.update(analysis=analysis,state='ready' if analysis['status'] in ('ARMED','TRIGGERED') else 'condition_not_met',
                      valid_until=min(deadlines,key=utc) if deadlines else None)
    elif reading.get('data_state') == 'stale':
        result['state'] = 'expired'
    elif job:
        result['state'] = {'RUNNING':'calculating','UNAVAILABLE':'source_unavailable',
                           'CANCELLED':'expired','COMPLETE':'source_unavailable'}.get(job['status'],'pending')
        if job['error'] == 'PROFILE_DATA_PENDING':
            result['state'] = 'source_unavailable'
        if job['error']:
            result['reason_codes'] = [*result['reason_codes'],job['error']]
    return result


async def candles(db, uid, symbol, watchlist_id, profile_id, cfg):
    members = await chart.display_members(db,uid,watchlist_id)
    member = next((i for i in members if i['symbol'] == symbol),None)
    if member is None:
        raise ValueError('ASSET_NO_LONGER_IN_WATCHLIST')
    if profile_id and str(profile_id) != str(member.get('profile_id')):
        raise ValueError('REFERENCE_PROFILE_CHANGED')
    await db.rollback()  # No connection held during market reads.
    tfs = cfg.active_timeframes()
    raw = await asyncio.gather(*(chart.market_candles(symbol,tf,cfg) for tf in tfs))
    now = time.time()
    from .mtf_chart_engine import iso, TF_SECONDS
    return dict(symbol=symbol,profile={'id':str(member['profile_id'])} if member.get('profile_id') else None,
        config_hash=canonical_hash(cfg.engine_dump()),as_of=iso(now),indicator_config={},
        price_format=await chart.pair_price_format(symbol,cfg),
        frames={tf:dict(candles=[dict(c,closed=c.get('is_closed') is True and c['time']+TF_SECONDS[tf]<=now)
                                for c in rows],indicators={},pivots=[],patterns=[],zones=[],atr=None,
                        source='gate.io') for tf,rows in zip(tfs,raw)})
