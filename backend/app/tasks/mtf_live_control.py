"""Lightweight recovery and close/config reconciliation, isolated from history."""
from .celery_app import celery_app


@celery_app.task(name='app.tasks.mtf_live_control.tick', acks_late=False,
                 soft_time_limit=45, time_limit=50)
def tick():
    from .compute_indicators import _run_async
    return _run_async(tick_async())


async def tick_async():
    from sqlalchemy import select
    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    from ..services import mtf_live_jobs as jobs
    from ..services.redis_client import get_async_redis
    redis = await get_async_redis()
    # Bound overlap across beat retries/control processes. Durable jobs survive.
    if redis and not await redis.set('mtf-live-control:tick', '1', nx=True, ex=1):
        return {'skipped': True}
    async with CeleryAsyncSessionLocal() as db:
        users = (await db.execute(select(ConfigProfile.user_id).where(
            ConfigProfile.config_type == 'mtf_analysis',ConfigProfile.pool_id.is_(None),
            ConfigProfile.is_active.is_(True)))).scalars().all()
        for uid in set(users):
            cfg = await jobs.current_config(db,uid)
            if not jobs.enabled(cfg):
                continue
            if not redis or await redis.set(f'mtf-live-control:reconcile:{uid}', '1', nx=True,
                                             ex=cfg.live_processing.reconcile_seconds):
                await jobs.reconcile(db,uid,cfg=cfg)
            await db.commit()
        return {'published': await jobs.dispatch_pending(db)}
