"""Shared deterministic frames only. Approval, flow, book and ARMED are never cached."""
import asyncio
from copy import deepcopy
import json
import time
from uuid import uuid4

from .mtf_chart_engine import closed_candles
from .profile_runtime_config import canonical_hash

VERSION = 'mtf_closed_frames_v1'
_RELEASE = "if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end"


def cache_identity(uid, symbol, raw, cfg, cutoff, include_display):
    # Ingestion timestamps and an evolving open candle are not numeric inputs.
    domain = {tf: [{k: c[k] for k in ('time','open','high','low','close','volume','is_closed') if k in c}
                   for c in closed_candles(rows,tf,cutoff)] for tf,rows in raw.items()}
    return canonical_hash(dict(user=str(uid),market='spot',symbol=symbol,version=VERSION,
        config=cfg.model_dump(exclude={'presentation','pump_flow','live_processing'}),
        cutoff=cutoff,closed=domain,display=include_display))


async def calculate(uid, symbol, raw, cfg, cutoff, *, include_display):
    from .redis_client import get_async_redis
    from .mtf_chart_v3 import calculate_frames, _CACHE
    key = 'mtf:frames:'+cache_identity(uid,symbol,raw,cfg,cutoff,include_display)
    redis = await get_async_redis() if cfg.live_processing.enabled else None
    if redis is None:
        if cfg.live_processing.enabled:
            raise RuntimeError('CALCULATION_CACHE_UNAVAILABLE')
        # Compatibility path before rollout; no authorization is reused here.
        if key not in _CACHE:
            _CACHE[key] = await asyncio.to_thread(calculate_frames,raw,cfg,cutoff,include_display=include_display)
            while len(_CACHE) > cfg.max_assets_per_watchlist:
                _CACHE.popitem(last=False)
        return deepcopy(_CACHE[key])
    lock = key+':lock'
    latest = 'mtf:frames-latest:'+canonical_hash(dict(user=str(uid),symbol=symbol,market='spot',
        version=VERSION,config=cfg.model_dump(exclude={'presentation','pump_flow','live_processing'}),display=include_display))
    token = str(uuid4())
    deadline = time.monotonic()+cfg.live_processing.calculation_lock_seconds
    while True:
        cached = await redis.get(key)
        if cached:
            return json.loads(cached)
        if await redis.set(lock,token,nx=True,ex=cfg.live_processing.calculation_lock_seconds):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('CALCULATION_IN_PROGRESS')
        await asyncio.sleep(min(0.1,cfg.live_processing.retry_seconds))
    async def renew():
        while True:
            await asyncio.sleep(cfg.live_processing.calculation_lock_seconds/3)
            renewed = await redis.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('expire',KEYS[1],ARGV[2]) else return 0 end",
                1,lock,token,cfg.live_processing.calculation_lock_seconds)
            if not renewed:
                return
    heartbeat = asyncio.create_task(renew())
    try:
        previous_key = await redis.get(latest)
        previous = await redis.get(previous_key) if previous_key else None
        result = await asyncio.to_thread(calculate_frames,raw,cfg,cutoff,include_display=include_display,
            reuse_frames=json.loads(previous)[0] if previous else None)
        # A worker that lost its lease cannot overwrite a successor's result.
        if await redis.get(lock) in (token,token.encode()):
            await redis.set(key,json.dumps(result,allow_nan=False),ex=cfg.live_processing.cache_seconds)
            await redis.set(latest,key,ex=cfg.live_processing.cache_seconds)
        return result
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat,return_exceptions=True)
        await redis.eval(_RELEASE,1,lock,token)
