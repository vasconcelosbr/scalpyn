"""Fast, isolated delivery of committed observations to the normal Shadow flow."""
from .celery_app import celery_app


@celery_app.task(name='app.tasks.shadow_observation.capture', acks_late=True,
                 reject_on_worker_lost=True, soft_time_limit=60, time_limit=90)
def capture(observation_id):
    from .compute_indicators import _run_async
    async def run():
        from ..database import CeleryAsyncSessionLocal
        from ..services.shadow_observation_jobs import process
        async with CeleryAsyncSessionLocal() as db:
            async with db.begin():
                return await process(db, observation_id)
    return _run_async(run())


@celery_app.task(name='app.tasks.shadow_observation.dispatch', acks_late=False,
                 soft_time_limit=30, time_limit=45)
def dispatch():
    from .compute_indicators import _run_async
    async def run():
        from ..database import CeleryAsyncSessionLocal
        from ..services.shadow_observation_jobs import dispatch_pending
        async with CeleryAsyncSessionLocal() as db:
            return await dispatch_pending(db)
    return _run_async(run())
