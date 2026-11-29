"""MTF_HISTORY_RETENTION: bounded owner-scoped deletion, never trading data."""
import time
from uuid import UUID
from sqlalchemy import text
from ..schemas.mtf_history import HistoryConfig

async def prune_batch(db, uid):
    uid = UUID(str(uid))
    await db.execute(text("SET LOCAL statement_timeout='15s'"))
    await db.execute(text("SET LOCAL lock_timeout='1s'"))
    # Read durable config each batch; never act on an old cached authorization.
    raw = await db.scalar(text("""SELECT config_json FROM config_profiles WHERE user_id=:uid
      AND config_type='mtf_history' AND pool_id IS NULL AND is_active IS TRUE
      ORDER BY updated_at DESC NULLS LAST,id DESC LIMIT 1 FOR SHARE"""), {'uid':uid})
    cfg = HistoryConfig.model_validate(raw or {})
    if not cfg.retention_enabled:
        return {'deleted':0,'outcomes_deleted':0,'status':'disabled'}
    if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key,0))"),{'key':'mtf-retention:'+str(uid)}):
        return {'deleted':0,'outcomes_deleted':0,'status':'busy'}
    cutoff = await db.scalar(text('SELECT transaction_timestamp()-make_interval(days=>:days)'),{'days':cfg.retention_days})
    ids = (await db.execute(text("""SELECT id FROM mtf_history_observations WHERE user_id=:uid
      AND observed_at<:cutoff ORDER BY observed_at,id LIMIT :limit FOR UPDATE SKIP LOCKED"""),
      {'uid':uid,'cutoff':cutoff,'limit':cfg.retention_batch_rows})).scalars().all()
    if not ids:
        return {'deleted':0,'outcomes_deleted':0,'status':'empty','cutoff':cutoff.isoformat()}
    await db.execute(text("SELECT set_config('app.mtf_retention_user',:uid,true)"),{'uid':str(uid)})
    params={'ids':ids,'uid':uid,'cutoff':cutoff}
    children=await db.execute(text('DELETE FROM mtf_history_outcomes WHERE observation_id=ANY(CAST(:ids AS uuid[]))'),params)
    parents=await db.execute(text('DELETE FROM mtf_history_observations WHERE id=ANY(CAST(:ids AS uuid[])) AND user_id=:uid AND observed_at<:cutoff'),params)
    return {'deleted':parents.rowcount,'outcomes_deleted':children.rowcount,'status':'completed','cutoff':cutoff.isoformat()}

async def scheduled_retention():
    from ..database import CeleryAsyncSessionLocal
    results=[]
    async with CeleryAsyncSessionLocal() as db:
        users=(await db.execute(text("""SELECT DISTINCT user_id FROM config_profiles WHERE config_type='mtf_history'
          AND pool_id IS NULL AND is_active IS TRUE AND config_json->>'retention_enabled'='true'"""))).scalars().all()
        await db.rollback()
        for uid in users:
            raw=await db.scalar(text("SELECT config_json FROM config_profiles WHERE user_id=:uid AND config_type='mtf_history' AND pool_id IS NULL AND is_active IS TRUE ORDER BY updated_at DESC NULLS LAST,id DESC LIMIT 1"),{'uid':uid})
            policy=HistoryConfig.model_validate(raw or {})
            limit=policy.retention_max_batches
            started=time.monotonic()
            await db.rollback()
            for _ in range(limit):
                if time.monotonic()-started >= policy.retention_max_runtime_seconds: break
                try:
                    result=await prune_batch(db,uid)
                    await db.commit()
                    results.append({'user_id':str(uid),**result})
                    if not result['deleted']: break
                except Exception:
                    await db.rollback()
                    raise
    return results
