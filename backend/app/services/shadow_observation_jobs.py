"""SHADOW_OBSERVATION_OUTBOX: prospective, durable simulation requests.

The observation is evidence, never permission to place a real order. Consumers
revalidate the latest membership and use the existing locked Shadow writer.
"""
from datetime import datetime, timedelta, timezone
import logging
import os
from uuid import UUID

from sqlalchemy import text

logger = logging.getLogger(__name__)
TASK = 'app.tasks.shadow_observation.capture'


def lease_seconds():
    # Delivery mechanics only; never a strategy validity override.
    return max(120, int(os.getenv('SHADOW_OBSERVATION_DISPATCH_LEASE_SECONDS', '120')))


async def record(db, *, observation_id, user_id, watchlist_id, symbol, payload, cfg):
    from .mtf_history import utc
    from .mtf_chart_service import TF_SECONDS
    analysis = payload['analysis']
    if watchlist_id != 'l3-consolidated' or payload['quality'] != 'current' or analysis['status'] not in ('ARMED', 'TRIGGERED'):
        return False
    score = analysis.get('score') or {}
    if not score.get('available') or not score.get('valid_until') or not analysis.get('candle_close_at_utc'):
        return False
    expires = min(utc(payload['observed_at']), utc(analysis['candle_close_at_utc'])) + timedelta(
        seconds=cfg.stale_tf_multiplier * TF_SECONDS[cfg.stage('trigger')])
    expires = min(expires, utc(score['valid_until']))
    await db.execute(text('''INSERT INTO shadow_observation_jobs(observation_id,user_id,symbol,expires_at)
        VALUES(:oid,:uid,:symbol,:expires) ON CONFLICT DO NOTHING'''),
        dict(oid=observation_id, uid=user_id, symbol=symbol, expires=expires))
    return True


async def dispatch_pending(db, observation_ids=None):
    """Commit the lease before publishing. Lost messages are recoverable."""
    rows = (await db.execute(text('''SELECT observation_id FROM shadow_observation_jobs
        WHERE status='PENDING' AND available_at<=now()
        AND (:all_jobs OR observation_id=ANY(CAST(:ids AS uuid[])))
        AND (dispatched_at IS NULL OR dispatched_at<now()-make_interval(secs=>:lease))
        ORDER BY available_at,created_at LIMIT :batch FOR UPDATE SKIP LOCKED'''),
        dict(all_jobs=observation_ids is None, ids=observation_ids or [], lease=lease_seconds(),
             batch=max(1, int(os.getenv('SHADOW_OBSERVATION_DISPATCH_BATCH_SIZE', '100')))))).scalars().all()
    for oid in rows:
        await db.execute(text('UPDATE shadow_observation_jobs SET dispatched_at=now() WHERE observation_id=:id'), {'id':oid})
    await db.commit()
    from ..tasks.task_dispatch import enqueue
    for index, oid in enumerate(rows):
        try:
            enqueue(TASK, dedup_key='shadow-observation:'+str(oid), ttl_seconds=lease_seconds(), args=(str(oid),))
        except Exception:
            # Known publish failures need not wait for the lost-message lease.
            # Keep already published jobs leased; retry only the unsent tail.
            await db.execute(text('''UPDATE shadow_observation_jobs SET dispatched_at=NULL
                WHERE observation_id=ANY(CAST(:ids AS uuid[])) AND status='PENDING' '''),
                {'ids':rows[index:]})
            await db.commit()
            raise
    return len(rows)


async def process(db, observation_id):
    """The trade and consumed job commit together. Crashes roll both back."""
    from .shadow_approved_source import capture_one
    from .shadow_entry_capture import EntryCapturePending
    from .shadow_entry_quote import EntryQuoteUnavailable
    from .shadow_trade_service import load_shadow_creation_config
    oid = UUID(str(observation_id))
    job = (await db.execute(text('''SELECT * FROM shadow_observation_jobs
        WHERE observation_id=:id AND status='PENDING' AND available_at<=now()
        FOR UPDATE SKIP LOCKED'''), {'id':oid})).mappings().first()
    if not job:
        return 'ALREADY_CLAIMED_OR_PROCESSED'
    now = datetime.now(timezone.utc)
    status, reason, trade_id = 'SKIPPED', 'OBSERVATION_EXPIRED', None
    if now < job['expires_at']:
        try:
            # Roll back a partially built trade on missing evidence while
            # retaining the job lock and its diagnostic in the outer transaction.
            async with db.begin_nested():
                config = await load_shadow_creation_config(job['user_id'])
                diagnostic = {}
                trade_id = await capture_one(db, user_id=job['user_id'], symbol=job['symbol'],
                    observation_id=oid, user_config=config, diagnostic=diagnostic)
                status = 'CAPTURED' if trade_id else 'SKIPPED'
                reason = 'CAPTURED' if trade_id else diagnostic.get('reason', 'SHADOW_WRITER_DECLINED')
        except EntryCapturePending as exc:
            reason = ','.join(exc.reasons)
            # An observation cannot become latest again. Other transient data
            # gaps can retry only within the original persisted deadline.
            status = 'SKIPPED' if 'SHADOW_SIGNAL_OBSERVATION_NO_LONGER_CURRENT' in exc.reasons else 'PENDING'
        except EntryQuoteUnavailable as exc:
            status, reason = 'PENDING', str(exc)
        except Exception:
            logger.exception('SHADOW_OBSERVATION_CAPTURE_FAILED observation=%s', oid)
            # Detailed exception stays in bounded worker logs, not user data.
            status, reason = 'PENDING', 'CAPTURE_ERROR'
    await db.execute(text('''UPDATE shadow_observation_jobs SET status=:status,reason=:reason,
        shadow_id=:trade,attempts=attempts+1,dispatched_at=NULL,
        available_at=now()+make_interval(secs=>:retry),
        processed_at=CASE WHEN :status='PENDING' THEN NULL ELSE now() END
        WHERE observation_id=:id'''), dict(id=oid, status=status, reason=reason, trade=trade_id,
        retry=max(1, int(os.getenv('SHADOW_OBSERVATION_RETRY_SECONDS', '30')))))
    logger.info('SHADOW_OBSERVATION_RESULT observation=%s user=%s symbol=%s status=%s reason=%s trade=%s',
                oid, job['user_id'], job['symbol'], status, reason, trade_id)
    return status
