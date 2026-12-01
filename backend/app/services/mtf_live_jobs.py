"""MTF_LIVE_GENERATION_FENCE: one durable current request per tenant/symbol.

No broker publication before commit. No market I/O while holding the final
publication locks. Decisions, not Shadow execution permissions, choose members.
"""
from datetime import datetime, timezone
import logging
import json
import time
from uuid import UUID

from sqlalchemy import select, text

from ..models.config_profile import ConfigProfile
from ..schemas.mtf_chart import MTFChartConfig
from .profile_runtime_config import canonical_hash

log = logging.getLogger(__name__)


class Superseded(Exception):
    pass


async def current_config(db, uid, *, lock=False):
    query = select(ConfigProfile.config_json).where(
        ConfigProfile.user_id == uid, ConfigProfile.pool_id.is_(None),
        ConfigProfile.config_type == 'mtf_analysis', ConfigProfile.is_active.is_(True))
    if lock:
        query = query.with_for_update(read=True)
    raw = await db.scalar(query)
    return MTFChartConfig.model_validate(raw) if raw else None


def enabled(cfg):
    return bool(cfg and cfg.enabled and cfg.live_processing.enabled
                and 'l3-consolidated' in cfg.monitored_watchlists)


async def request(db, uid, symbol, fingerprint, reason):
    """Caller owns the transaction, including the source decision/config write."""
    return await db.scalar(text('''INSERT INTO mtf_live_evaluation_jobs
        (user_id,symbol,fingerprint,reason) VALUES(:uid,:symbol,:fingerprint,:reason)
        ON CONFLICT(user_id,symbol) DO UPDATE SET
          generation=mtf_live_evaluation_jobs.generation+1,
          superseded_count=mtf_live_evaluation_jobs.superseded_count+
            CASE WHEN mtf_live_evaluation_jobs.status IN ('PENDING','RUNNING','UNAVAILABLE') THEN 1 ELSE 0 END,
          fingerprint=excluded.fingerprint,reason=excluded.reason,status='PENDING',
          requested_at=clock_timestamp(),available_at=clock_timestamp(),dispatched_at=NULL,started_at=NULL,
          finished_at=NULL,lease_until=NULL,attempts=0,error=NULL,timings='{}'
        WHERE mtf_live_evaluation_jobs.fingerprint<>excluded.fingerprint
        RETURNING generation'''), dict(uid=uid,symbol=symbol,fingerprint=fingerprint,reason=reason))


async def reconcile(db, uid, *, symbols=None, cfg=None, reason='SOURCE_CHANGED'):
    from .l3_profile_consolidation import load_l3_profile_consolidation
    from .mtf_chart_engine import TF_SECONDS
    cfg = cfg or await current_config(db, uid)
    if not enabled(cfg):
        return 0
    display = await load_l3_profile_consolidation(db, user_id=uid)
    members = {i['symbol']: i for i in display['items']}
    awaiting = {i['symbol'] for i in display['awaiting_data_items']}
    previous = (await db.execute(text('SELECT symbol FROM mtf_live_evaluation_jobs WHERE user_id=:uid'),
                                 {'uid': uid})).scalars().all()
    wanted = set(symbols) if symbols is not None else set(members) | set(previous)
    now = int(time.time())
    # Every required close is a new request; the evaluator verifies source data.
    closes = {tf: now-now % TF_SECONDS[tf] for tf in cfg.active_timeframes()}
    count = 0
    for symbol in sorted(wanted):
        member = members.get(symbol)
        fingerprint = canonical_hash(dict(config=cfg.engine_dump(), closes=closes if member else None,
            member={k: member.get(k) for k in ('profile_id','watchlist_id','decision_id','status')} if member else None,
            awaiting_data=symbol in awaiting))
        if member is None:
            # MTF_LIVE_CANCEL_WITHOUT_QUEUE: rejected universe rows must not
            # consume current-evaluation capacity. Fence existing work in the
            # source transaction; never create jobs for never-approved symbols.
            if symbol in previous:
                cancelled = await db.scalar(text('''UPDATE mtf_live_evaluation_jobs SET
                    generation=generation+1,fingerprint=:fingerprint,status='CANCELLED',
                    reason=:reason,error=:error,lease_until=NULL,
                    finished_at=clock_timestamp(),
                    superseded_count=superseded_count+CASE
                        WHEN status IN ('PENDING','RUNNING','UNAVAILABLE') THEN 1 ELSE 0 END
                    WHERE user_id=:uid AND symbol=:symbol AND fingerprint<>:fingerprint
                    RETURNING generation'''),dict(uid=uid,symbol=symbol,fingerprint=fingerprint,reason=reason,
                        error='PROFILE_DATA_PENDING' if symbol in awaiting else 'PROFILE_NOT_APPROVED'))
                count += int(cancelled is not None)
            continue
        count += int(await request(db, uid, symbol, fingerprint, reason) is not None)
    return count


async def config_changed(db, uid, cfg):
    # Invalidates even RUNNING generations during rollback, atomically with config.
    await db.execute(text('''UPDATE mtf_live_evaluation_jobs SET generation=generation+1,
        status='CANCELLED',reason='CONFIG_CHANGED',fingerprint='',lease_until=NULL,
        finished_at=now() WHERE user_id=:uid'''), {'uid': uid})
    return await reconcile(db, uid, cfg=cfg, reason='CONFIG_CHANGED') if enabled(cfg) else 0


async def dispatch_pending(db, uid=None):
    """Lightweight leasing only. A failed publish releases only its generation."""
    users = [uid] if uid else (await db.execute(select(ConfigProfile.user_id).where(
        ConfigProfile.config_type == 'mtf_analysis', ConfigProfile.pool_id.is_(None),
        ConfigProfile.is_active.is_(True)))).scalars().all()
    sent = 0
    for user in set(users):
        cfg = await current_config(db, user)
        if not enabled(cfg):
            continue
        settings = cfg.live_processing
        rows = (await db.execute(text('''SELECT symbol,generation FROM mtf_live_evaluation_jobs
            WHERE user_id=:uid AND status IN ('PENDING','RUNNING','UNAVAILABLE')
              AND available_at<=now() AND (lease_until IS NULL OR lease_until<=now())
            ORDER BY requested_at LIMIT :batch FOR UPDATE SKIP LOCKED'''),
            dict(uid=user,batch=settings.dispatch_batch))).mappings().all()
        for row in rows:
            await db.execute(text('''UPDATE mtf_live_evaluation_jobs SET dispatched_at=now(),
                status='PENDING',lease_until=now()+make_interval(secs=>:lease)
                WHERE user_id=:uid AND symbol=:symbol AND generation=:generation'''),
                dict(row,uid=user,lease=settings.lease_seconds))
        await db.commit()
        for row in rows:
            try:
                from ..tasks.celery_app import celery_app
                celery_app.send_task('app.tasks.mtf_live.evaluate', args=[str(user),row['symbol'],row['generation']])
                sent += 1
            except Exception:
                await db.execute(text('''UPDATE mtf_live_evaluation_jobs SET lease_until=NULL,
                    available_at=now()+make_interval(secs=>:retry),error='BROKER_UNAVAILABLE'
                    WHERE user_id=:uid AND symbol=:symbol AND generation=:generation AND status='PENDING' '''),
                    dict(row,uid=user,retry=settings.retry_seconds))
                await db.commit()
                log.exception('MTF_LIVE_BROKER_PENDING user=%s symbol=%s', user, row['symbol'])
    return sent


async def publish_after_commit(db, uid):
    try:
        await dispatch_pending(db, uid)
    except Exception:
        await db.rollback()
        log.exception('MTF_LIVE_DISPATCH_DEFERRED user=%s', uid)


async def final_guard(db, uid, symbol, generation, attempt, original_cfg, data, member):
    from .l3_profile_consolidation import load_l3_profile_consolidation
    from .mtf_profile_score import enrich_member_scores, observation_score_compatible
    from ..models.profile import Profile
    # Config writer takes this lock before invalidating jobs. Always same order.
    cfg = await current_config(db, uid, lock=True)
    if not enabled(cfg) or cfg.engine_dump() != original_cfg.engine_dump():
        raise Superseded('CONFIG_CHANGED')
    row = (await db.execute(text('''SELECT generation,status,attempts FROM mtf_live_evaluation_jobs
        WHERE user_id=:uid AND symbol=:symbol FOR UPDATE'''),dict(uid=uid,symbol=symbol))).mappings().first()
    if not row or row['generation'] != generation or row['status'] != 'RUNNING' or row['attempts'] != attempt:
        raise Superseded('GENERATION_CHANGED')
    # Prevent profile edits between validation and the observation commit.
    profile_config = await db.scalar(select(Profile.config).where(
        Profile.user_id == uid, Profile.id == UUID(str(member['profile_id'])),
        Profile.is_active.is_(True)).with_for_update(read=True))
    if profile_config is None or canonical_hash(profile_config) != data['analysis']['profile_hash']:
        raise Superseded('PROFILE_CHANGED')
    display = await load_l3_profile_consolidation(db, user_id=uid)
    current = next((i for i in display['items'] if i['symbol'] == symbol), None)
    if not current or str(current['profile_id']) != str(member['profile_id']):
        raise Superseded('APPROVAL_OR_REPRESENTATIVE_CHANGED')
    from .seed_service import DEFAULT_SCORE
    score_config = await db.scalar(select(ConfigProfile.config_json).where(
        ConfigProfile.user_id == uid,ConfigProfile.pool_id.is_(None),
        ConfigProfile.config_type == 'score',ConfigProfile.is_active.is_(True)).with_for_update(read=True))
    now = datetime.now(timezone.utc)
    current = (await enrich_member_scores(db,user_id=uid,items=[current],cfg=cfg,now=now,
                                         score_config=score_config or DEFAULT_SCORE))[0]
    if not observation_score_compatible(data['analysis'].get('score') or {}, current['profile_score'], now):
        raise Superseded('APPROVAL_CHANGED_OR_EXPIRED')
    from .mtf_chart_engine import TF_SECONDS
    from .mtf_history import utc
    closed = utc(data['analysis'].get('candle_close_at_utc'))
    if not closed or (now-closed).total_seconds() >= cfg.stale_tf_multiplier*TF_SECONDS[cfg.stage('trigger')]:
        raise Superseded('CANDLE_EXPIRED')
    trigger_seconds = TF_SECONDS[cfg.stage('trigger')]
    if closed.timestamp() < int(now.timestamp())//trigger_seconds*trigger_seconds:
        raise RuntimeError('TRIGGER_CLOSE_SOURCE_PENDING')
    for tf, frame in data.get('frames',{}).items():
        seconds = TF_SECONDS[tf]
        expected = int(closed.timestamp())//seconds*seconds
        rows = frame.get('candles',[])
        if not rows or rows[-1]['time']+seconds < expected:
            raise RuntimeError('CLOSED_CANDLE_SOURCE_PENDING:'+tf)


async def evaluate(db, uid, symbol, generation):
    from . import mtf_chart_service as chart, mtf_history as history
    from .l3_profile_consolidation import load_l3_profile_consolidation
    uid = UUID(str(uid))
    params = dict(uid=uid,symbol=symbol,generation=generation)
    cfg = await current_config(db, uid)
    if not enabled(cfg):
        return 'DISABLED'
    claimed = (await db.execute(text('''UPDATE mtf_live_evaluation_jobs SET status='RUNNING',
        started_at=now(),attempts=attempts+1,lease_until=now()+make_interval(secs=>:lease)
        WHERE user_id=:uid AND symbol=:symbol AND generation=:generation AND status='PENDING'
        RETURNING attempts,requested_at,started_at'''),dict(params,lease=cfg.live_processing.lease_seconds))).mappings().first()
    await db.commit()
    if claimed is None:
        return 'SUPERSEDED_OR_CLAIMED'
    params['attempt'] = claimed['attempts']
    started = time.monotonic()
    try:
        display = await load_l3_profile_consolidation(db,user_id=uid)
        member = next((i for i in display['items'] if i['symbol'] == symbol), None)
        if member is None:
            raise Superseded('PROFILE_NOT_APPROVED')
        scheduled = datetime.now(timezone.utc).isoformat()
        # A close request must see the exchange's new closed candle, not the
        # previous process-local polling snapshot. The shared calculation cache
        # remains content-addressed and can still reuse unchanged closed inputs.
        for key in list(chart._market_cache):
            if key[0] in (symbol,'BTC_USDT'):
                chart._market_cache.pop(key,None)
        async def guard(data):
            await final_guard(db,uid,symbol,generation,claimed['attempts'],cfg,data,member)
        # capture keeps the final fence, replay, observation and Shadow outbox
        # in this same transaction. Broker delivery occurs only after commit.
        metadata = {}
        oid = await history.capture(db,uid,'l3-consolidated',member,scheduled,
            live_generation=generation,publication_guard=guard,commit=False,result_metadata=metadata)
        metadata['timings']['queue_seconds'] = (claimed['started_at']-claimed['requested_at']).total_seconds()
        metadata['timings']['request_to_publication_seconds'] = (datetime.now(timezone.utc)-claimed['requested_at']).total_seconds()
        await db.execute(text('''UPDATE mtf_live_evaluation_jobs SET status=:status,
            observation_id=:oid,finished_at=clock_timestamp(),lease_until=NULL,error=:error,
            available_at=clock_timestamp()+make_interval(secs=>:retry),
            timings=CAST(:timings AS jsonb)||jsonb_build_object('total_seconds',CAST(:elapsed AS double precision),
              'queue_seconds',EXTRACT(EPOCH FROM started_at-requested_at))
            WHERE user_id=:uid AND symbol=:symbol AND generation=:generation'''),
            dict(params,oid=oid,elapsed=time.monotonic()-started,
                 status='COMPLETE' if metadata['quality']=='current' else 'UNAVAILABLE',
                 error=','.join(metadata['data_reasons']) or None,retry=cfg.live_processing.retry_seconds,
                 timings=json.dumps(metadata['timings'])))
        commit_started = time.monotonic()
        await db.commit()
        metadata['timings']['commit_seconds'] = time.monotonic()-commit_started
        metadata['timings']['request_to_publication_seconds'] = (datetime.now(timezone.utc)-claimed['requested_at']).total_seconds()
        log.info('MTF_LIVE_PUBLISHED %s',json.dumps(dict(user=str(uid),symbol=symbol,generation=generation,
            observation_id=str(oid),elapsed_seconds=time.monotonic()-started,**metadata)))
        from .shadow_observation_jobs import dispatch_pending as shadow_dispatch
        try:
            await shadow_dispatch(db,[oid])
        except Exception:
            await db.rollback()
            log.exception('MTF_LIVE_SHADOW_DELIVERY_PENDING observation=%s',oid)
        return 'COMPLETE'
    except Exception as exc:
        await db.rollback()
        superseded = isinstance(exc,Superseded)
        await db.execute(text('''UPDATE mtf_live_evaluation_jobs SET status=:status,error=:error,
            lease_until=NULL,finished_at=now(),available_at=now()+make_interval(secs=>:retry)
            WHERE user_id=:uid AND symbol=:symbol AND generation=:generation
              AND status='RUNNING' AND attempts=:attempt'''),
            dict(params,status='CANCELLED' if superseded else 'UNAVAILABLE',error=str(exc)[:500],
                 retry=cfg.live_processing.retry_seconds))
        await db.commit()
        if not superseded:
            log.exception('MTF_LIVE_SOURCE_OR_CALCULATION_UNAVAILABLE user=%s symbol=%s',uid,symbol)
        return 'SUPERSEDED' if superseded else 'UNAVAILABLE'
