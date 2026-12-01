"""Dedicated current-evaluation consumer. No historical maintenance imports."""
from .celery_app import celery_app


@celery_app.task(name='app.tasks.mtf_live.evaluate', acks_late=True,
                 reject_on_worker_lost=True, soft_time_limit=180, time_limit=210)
def evaluate(uid, symbol, generation):
    from .compute_indicators import _run_async
    async def run():
        from ..database import CeleryAsyncSessionLocal
        from ..services.mtf_live_jobs import evaluate as evaluate_current
        async with CeleryAsyncSessionLocal() as db:
            return await evaluate_current(db,uid,symbol,generation)
    return _run_async(run())
