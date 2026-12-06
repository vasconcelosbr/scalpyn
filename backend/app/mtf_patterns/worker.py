"""Dedicated Celery application. Run research and current consumers separately."""

import asyncio
import os
from uuid import UUID
from celery import Celery
from sqlalchemy import text
from .repository import sessions
from .runtime import broker_isolated

broker = os.environ.get("MTF_PATTERNS_BROKER_URL")
if not broker or not broker_isolated():
    raise RuntimeError("ISOLATED_MTF_PATTERNS_BROKER_REQUIRED")
app = Celery("mtf_patterns", broker=broker)
app.conf.update(
    task_ignore_result=True,
    task_serializer="json",
    accept_content=["json"],
    worker_prefetch_multiplier=1,
    task_acks_late=False,
    task_reject_on_worker_lost=False,
    broker_pool_limit=1,
    task_soft_time_limit=int(os.environ.get("MTF_PATTERNS_JOB_SECONDS", "600")) - 10,
    task_time_limit=int(os.environ.get("MTF_PATTERNS_JOB_SECONDS", "600")),
    task_routes={
        "mtf_patterns.analyze": {"queue": "mtf_patterns_current"},
        "mtf_patterns.calibrate": {"queue": "mtf_patterns_research"},
        "mtf_patterns.dispatch": {"queue": "mtf_patterns_control"},
    },
    beat_schedule={
        "dispatch": {
            "task": "mtf_patterns.dispatch",
            "schedule": float(os.environ.get("MTF_PATTERNS_DISPATCH_SECONDS", "5")),
        }
    },
)


@app.task(name="mtf_patterns.analyze")
def analyze(request_id):
    from .service import process

    asyncio.run(process(UUID(request_id)))


@app.task(name="mtf_patterns.calibrate")
def calibrate(request_id):
    from .service import process

    asyncio.run(process(UUID(request_id)))


async def dispatch_pending():
    engine, Session = sessions()
    try:
        async with Session() as db:
            # This feature flag is the emergency circuit breaker; no operational jobs are touched.
            if (
                os.environ.get("MTF_PATTERNS_ENABLED", "0") != "1"
                or os.environ.get("MTF_PATTERNS_PAUSE_ALL", "0") == "1"
            ):
                return
            await db.execute(
                text(
                    "UPDATE mtf_pattern_requests SET status=CASE WHEN attempts>=:attempts THEN 'UNAVAILABLE' ELSE 'PENDING' END,lease_id=NULL,error='WORKER_LEASE_EXPIRED' WHERE status IN ('QUEUED','RUNNING') AND lease_until<now()"
                ),
                dict(attempts=int(os.environ.get("MTF_PATTERNS_MAX_ATTEMPTS", "2"))),
            )
            # Audit datasets/models stay pinned. Expired request metadata cascades only its own snapshots/events.
            await db.execute(
                text(
                    """DELETE FROM mtf_pattern_requests WHERE id IN (
                SELECT r.id FROM mtf_pattern_requests r WHERE r.status IN ('COMPLETE','UNAVAILABLE','CANCELLED')
                AND coalesce(r.finished_at,r.requested_at)<now()-make_interval(days=>coalesce((r.study->'processing'->>'retention_days')::int,30))
                AND NOT EXISTS(SELECT 1 FROM mtf_pattern_models m WHERE m.id=r.id)
                ORDER BY r.requested_at LIMIT :limit)"""
                ),
                dict(limit=int(os.environ.get("MTF_PATTERNS_PRUNE_BATCH", "100"))),
            )
            rows = (
                (
                    await db.execute(
                        text(
                            "SELECT id,kind FROM mtf_pattern_requests WHERE status='PENDING' AND available_at<=now() AND (:research OR kind='ANALYZE') ORDER BY requested_at FOR UPDATE SKIP LOCKED LIMIT :limit"
                        ),
                        dict(
                            research=os.environ.get("MTF_PATTERNS_PAUSE_RESEARCH", "0")
                            != "1",
                            limit=int(
                                os.environ.get("MTF_PATTERNS_DISPATCH_BATCH", "4")
                            ),
                        ),
                    )
                )
                .mappings()
                .all()
            )
            for row in rows:
                await db.execute(
                    text(
                        "UPDATE mtf_pattern_requests SET status='QUEUED',lease_until=now()+make_interval(secs=>:lease) WHERE id=:id"
                    ),
                    dict(
                        id=row["id"],
                        lease=int(os.environ.get("MTF_PATTERNS_JOB_SECONDS", "600")),
                    ),
                )
            await db.commit()
        for row in rows:
            try:
                app.send_task(
                    (
                        "mtf_patterns.calibrate"
                        if row["kind"] == "CALIBRATE"
                        else "mtf_patterns.analyze"
                    ),
                    args=[str(row["id"])],
                )
            except Exception:
                async with Session() as db:
                    await db.execute(
                        text(
                            "UPDATE mtf_pattern_requests SET status='PENDING',lease_until=NULL,available_at=now()+make_interval(secs=>:retry) WHERE id=:id AND status='QUEUED'"
                        ),
                        dict(
                            id=row["id"],
                            retry=int(
                                os.environ.get("MTF_PATTERNS_RETRY_SECONDS", "30")
                            ),
                        ),
                    )
                    await db.commit()
                raise
    finally:
        await engine.dispose()


@app.task(name="mtf_patterns.dispatch")
def dispatch():
    asyncio.run(dispatch_pending())
