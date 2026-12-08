"""Exercise new PostgreSQL storage plus public collection in a disposable local DB."""
import asyncio,importlib.util,json,os,pathlib,uuid
from sqlalchemy import create_engine,text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.mtf_study.contracts import StudyConfig
from app.mtf_study.collector import capture,envelope
from unittest.mock import patch,AsyncMock
from app.mtf_study.repository import replay,funnel

async def main():
    url=os.environ["MTF_STUDY_TEST_DB_URL"];parsed=make_url(url)
    assert parsed.host in ("127.0.0.1","localhost") and parsed.database=="mtf_study_test"
    sync=create_engine(url)
    spec=importlib.util.spec_from_file_location("migration",pathlib.Path(__file__).parents[1]/"alembic/versions/259_mtf_spot_study.py")
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    uid=uuid.uuid4();schema="capture_"+uuid.uuid4().hex
    with sync.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        conn.execute(text("CREATE TABLE IF NOT EXISTS users(id uuid PRIMARY KEY)"))
        if conn.execute(text("SELECT to_regclass('mtf_study_versions')")).scalar_one() is None:
            with Operations.context(MigrationContext.configure(conn)):migration.upgrade()
        conn.execute(text("INSERT INTO users VALUES(:uid)"),dict(uid=uid))
    sync.dispose()
    engine=create_async_engine(parsed.set(drivername="postgresql+asyncpg"),connect_args={"server_settings":{"search_path":schema}});Session=async_sessionmaker(engine)
    cfg=StudyConfig(enabled=True)
    async with Session() as db:
        unavailable=envelope(cfg.contract['instrument'],None,0,'LOCAL_PROFILE_FIXTURE_UNAVAILABLE')
        with patch('app.mtf_study.collector.active_reference',new=AsyncMock(return_value=unavailable)),patch('app.mtf_study.collector.research_costs',new=AsyncMock(return_value=unavailable)):
            result=await capture(db,uid,cfg)
        verify=await replay(db,uid,result["id"],cfg)
        saved=(await db.execute(text('SELECT observed_bucket FROM mtf_study_decisions WHERE id=:id'),dict(id=result['id']))).scalar_one()
        with patch('app.mtf_study.collector.time.time',return_value=saved+1):
            duplicate=await capture(db,uid,cfg)
        counts=await funnel(db,uid,cfg.spec_hash())
        from app.mtf_study.analysis import refresh_report
        from app.mtf_study.inference import refresh_prediction
        await refresh_report(db,uid,cfg)
        await refresh_prediction(db,uid,cfg)
        await refresh_prediction(db,uid,cfg)
        predictions=(await db.execute(text("SELECT payload FROM mtf_study_snapshots WHERE user_id=:uid AND source='study_prediction'"),dict(uid=uid))).scalars().all()
        assert len(predictions)==1
        assert predictions[0]['value']['probability']['status']=='UNAVAILABLE'
        assert predictions[0]['value']['decision_run_id']==verify['run_id']
        print(json.dumps({"local_database_only":True,"profile_fixture":"UNAVAILABLE","public_market":"spot","capture":result,"replay":verify,"duplicate":duplicate,"counts":counts,"prediction_idempotent":True,"prediction":predictions[0]['value']['probability']},default=str,indent=2))
        assert verify["identical"] is True
        assert duplicate["status"]=="ALREADY_CAPTURED"
        assert counts["decisions"]==1
    await engine.dispose()

if __name__=="__main__":asyncio.run(main())
