"""Dedicated research process with public exchange access only.

Use a research database role restricted to the study tables and read-only config.
No Celery or trading broker is used. No operational tasks are imported.
"""
import asyncio
import logging
import os
from sqlalchemy import text
from app.mtf_patterns.repository import sessions
from .contracts import StudyConfig
from .collector import capture
from .labels import resolve_pending

log=logging.getLogger(__name__)

async def tick():
    engine,Session=sessions()
    try:
        async with Session() as db:
            privileged=(await db.execute(text("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname=current_user"))).scalar_one()
            if privileged:raise RuntimeError("RESTRICTED_RESEARCH_DATABASE_ROLE_REQUIRED")
            for table in ("trades","orders","exchange_connections","profiles","pipeline_watchlists"):
                exists=(await db.execute(text("SELECT to_regclass(:table)"),dict(table=table))).scalar_one()
                if exists:
                    forbidden="SELECT,INSERT,UPDATE,DELETE" if table=="exchange_connections" else "INSERT,UPDATE,DELETE"
                    for privilege in forbidden.split(","):
                        allowed=(await db.execute(text("SELECT has_table_privilege(current_user,:table,:privilege)"),dict(table=table,privilege=privilege))).scalar_one()
                        if allowed:raise RuntimeError("OPERATIONAL_DATABASE_ACCESS_DENIED:"+table)
            rows=(await db.execute(text("SELECT user_id,config_json FROM config_profiles WHERE config_type='mtf_study_v1' AND pool_id IS NULL AND is_active IS TRUE AND config_json->>'enabled'='true'"))).mappings().all()
        for row in rows:
            try:
                cfg=StudyConfig.model_validate(row["config_json"])
                async with Session() as db:
                    result=await capture(db,row["user_id"],cfg)
                    log.info("study capture %s",result)
                    await resolve_pending(db,row["user_id"],cfg)
                    from .analysis import refresh_report
                    await refresh_report(db,row['user_id'],cfg)
                    from .inference import refresh_prediction
                    await refresh_prediction(db,row['user_id'],cfg)
            except Exception:
                log.exception("study capture failed")
    finally:await engine.dispose()

async def main():
    if os.environ.get("RECOVERY_OBSERVATION_ONLY")!="1":raise RuntimeError("OBSERVATION_ONLY_REQUIRED")
    if not (os.environ.get("GIT_COMMIT_SHA") or os.environ.get("RAILWAY_GIT_COMMIT_SHA")):raise RuntimeError("RELEASE_COMMIT_REQUIRED")
    while True:
        try:await tick()
        except Exception:log.exception("study worker failed")
        await asyncio.sleep(float(os.environ.get("MTF_STUDY_POLL_SECONDS","60")))

if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
