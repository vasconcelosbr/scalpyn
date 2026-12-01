"""Real PostgreSQL outbox transactions and publication fences; no live orders."""
import asyncio
from datetime import datetime, timezone, timedelta
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
from app.services import mtf_live_jobs as jobs
from app.services.profile_runtime_config import canonical_hash


class DB:
    def __init__(self,session): self.session=session
    async def scalar(self,*a,**kw): return self.session.scalar(*a,**kw)
    async def execute(self,*a,**kw): return self.session.execute(*a,**kw)
    async def commit(self): self.session.commit()
    async def rollback(self): self.session.rollback()


@pytest.fixture
def store():
    url=os.environ.get('MTF_TEST_DATABASE_URL')
    if not url: pytest.skip('MTF_TEST_DATABASE_URL required')
    assert 'mtf_chart_test' in url
    engine=sa.create_engine(url)
    schema='live_'+uuid4().hex
    with engine.begin() as db:
        db.execute(sa.text(f'CREATE SCHEMA {schema}'))
        db.execute(sa.text(f'SET LOCAL search_path TO {schema},public'))
        db.execute(sa.text('CREATE TABLE users(id uuid PRIMARY KEY)'))
        db.execute(sa.text('CREATE TABLE profiles(id uuid PRIMARY KEY,user_id uuid,config jsonb,is_active bool)'))
        db.execute(sa.text('CREATE TABLE config_profiles(id uuid PRIMARY KEY,user_id uuid,pool_id uuid,config_type text,config_json jsonb,is_active bool,created_at timestamptz,updated_at timestamptz)'))
        db.execute(sa.text('CREATE TABLE source_decisions(id uuid PRIMARY KEY,user_id uuid,symbol text)'))
        path=Path(__file__).parents[1]/'alembic/versions/257_mtf_live_evaluation_jobs.py'
        spec=importlib.util.spec_from_file_location('mtf_live_migration',path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with Operations.context(MigrationContext.configure(db)):
            module.upgrade();module.upgrade()
    def session():
        db=Session(engine)
        db.execute(sa.text(f'SET search_path TO {schema},public'));db.commit()
        return db
    yield session
    with engine.begin() as db: db.execute(sa.text(f'DROP SCHEMA {schema} CASCADE'))
    engine.dispose()


def seed(store):
    uid,profile=uuid4(),uuid4()
    cfg=MTFChartConfig.model_validate(experimental_preset())
    cfg.live_processing.enabled=True
    cfg.monitored_watchlists=['l3-consolidated']
    with store() as db:
        db.execute(sa.text('INSERT INTO users VALUES(:uid)'),{'uid':uid})
        db.execute(sa.text("INSERT INTO config_profiles(id,user_id,pool_id,config_type,config_json,is_active) VALUES(:id,:uid,NULL,'mtf_analysis',CAST(:cfg AS jsonb),true)"),
                   dict(id=uuid4(),uid=uid,cfg=cfg.model_dump_json()))
        db.execute(sa.text("INSERT INTO profiles VALUES(:id,:uid,'{}',true)"),dict(id=profile,uid=uid))
        db.commit()
    return uid,profile,cfg


def test_atomicity_generation_and_tenant_isolation(store):
    uid,_,_=seed(store);other,_,_=seed(store)
    with store() as db:
        db.execute(sa.text("INSERT INTO source_decisions VALUES(:id,:uid,'ENA_USDT')"),dict(id=uuid4(),uid=uid))
        assert asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','a','APPROVED'))==1
        db.rollback()
        assert db.scalar(sa.text('SELECT count(*) FROM source_decisions'))==0
        assert db.scalar(sa.text('SELECT count(*) FROM mtf_live_evaluation_jobs'))==0
        assert asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','a','APPROVED'))==1
        assert asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','a','DUPLICATE')) is None
        assert asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','b','REJECTED'))==2
        assert asyncio.run(jobs.request(DB(db),other,'ENA_USDT','b','APPROVED'))==1
        db.commit()
        assert db.scalar(sa.text('SELECT count(*) FROM mtf_live_evaluation_jobs'))==2


def test_broker_only_after_commit_and_failed_publication_recovers(store,monkeypatch):
    from app.tasks.celery_app import celery_app
    uid,_,_=seed(store)
    with store() as db:
        asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','a','APPROVED'));db.commit()
        def broker(*args,**kwargs):
            with store() as observer:
                assert observer.scalar(sa.text('SELECT dispatched_at IS NOT NULL FROM mtf_live_evaluation_jobs'))
            raise ConnectionError('broker down')
        monkeypatch.setattr(celery_app,'send_task',Mock(side_effect=broker))
        assert asyncio.run(jobs.dispatch_pending(DB(db),uid))==0
        row=db.execute(sa.text('SELECT * FROM mtf_live_evaluation_jobs')).mappings().one()
        assert row['lease_until'] is None and row['status']=='PENDING' and row['error']=='BROKER_UNAVAILABLE'
        db.execute(sa.text('UPDATE mtf_live_evaluation_jobs SET available_at=now()'));db.commit()
        celery_app.send_task.side_effect=None
        assert asyncio.run(jobs.dispatch_pending(DB(db),uid))==1
        assert asyncio.run(jobs.dispatch_pending(DB(db),uid))==0
        db.execute(sa.text("UPDATE mtf_live_evaluation_jobs SET status='RUNNING',lease_until=now()-interval '1 second'"));db.commit()
        assert asyncio.run(jobs.dispatch_pending(DB(db),uid))==1


@pytest.mark.parametrize('change',['unchanged','generation','config','approval','profile','expiry','representative','attempt'])
def test_final_publication_fences_stale_work(store,monkeypatch,change):
    from app.services import l3_profile_consolidation as consolidation, mtf_profile_score as score
    uid,pid,cfg=seed(store)
    now=datetime.now(timezone.utc)
    frozen=dict(source='profile_score_v1',available=True,valid_until=(now+timedelta(minutes=1)).isoformat(),
                evaluated_at=now.isoformat(),profile_id=str(pid),total=71,gate_passed=True)
    member=dict(symbol='ENA_USDT',profile_id=str(pid))
    data={'analysis':dict(profile_hash=canonical_hash({}),score=frozen,candle_close_at_utc=now.isoformat())}
    monkeypatch.setattr(consolidation,'load_l3_profile_consolidation',AsyncMock(return_value={'items':[member]}))
    monkeypatch.setattr(score,'enrich_member_scores',AsyncMock(return_value=[{**member,'profile_score':frozen}]))
    # Use actual compatibility validator; unavailable/expired input must fail closed.
    with store() as db:
        asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','a','APPROVED'))
        db.execute(sa.text("UPDATE mtf_live_evaluation_jobs SET status='RUNNING',attempts=1"));db.commit()
        if change=='generation':
            asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','b','REJECTED'))
        elif change=='config':
            db.execute(sa.text("UPDATE config_profiles SET config_json=jsonb_set(config_json,'{live_processing,enabled}','false')"))
        elif change=='approval': consolidation.load_l3_profile_consolidation.return_value={'items':[]}
        elif change=='representative': consolidation.load_l3_profile_consolidation.return_value={'items':[{**member,'profile_id':str(uuid4())}]}
        elif change=='profile': db.execute(sa.text("UPDATE profiles SET config=jsonb_build_object('edited',true)"))
        elif change=='expiry': frozen['valid_until']=(now-timedelta(seconds=1)).isoformat()
        elif change=='attempt': db.execute(sa.text('UPDATE mtf_live_evaluation_jobs SET attempts=2'))
        db.commit()
        if change=='unchanged':
            asyncio.run(jobs.final_guard(DB(db),uid,'ENA_USDT',1,1,cfg,data,member))
        else:
            with pytest.raises(jobs.Superseded):
                asyncio.run(jobs.final_guard(DB(db),uid,'ENA_USDT',1,1,cfg,data,member))
        db.rollback()


def test_rollback_disables_running_generations_atomically(store):
    uid,_,cfg=seed(store)
    with store() as db:
        asyncio.run(jobs.request(DB(db),uid,'ENA_USDT','a','APPROVED'));db.commit()
        cfg.live_processing.enabled=False
        asyncio.run(jobs.config_changed(DB(db),uid,cfg))
        row=db.execute(sa.text('SELECT generation,status FROM mtf_live_evaluation_jobs')).one()
        assert row==(2,'CANCELLED')
        db.rollback()
        assert db.execute(sa.text('SELECT generation,status FROM mtf_live_evaluation_jobs')).one()==(1,'PENDING')


def test_dedicated_routes_never_share_history(monkeypatch):
    from app.tasks.celery_app import TASK_ROUTES,_configured_task_modules
    assert TASK_ROUTES['app.tasks.mtf_live.evaluate']['queue']=='mtf_live'
    assert TASK_ROUTES['app.tasks.mtf_live_control.tick']['queue']=='mtf_control'
    for queue,module in [('mtf_live','app.tasks.mtf_live'),('mtf_control','app.tasks.mtf_live_control')]:
        monkeypatch.setenv('WORKER_QUEUES',queue)
        assert _configured_task_modules()==(module,)
        monkeypatch.setenv('WORKER_QUEUES',queue+',mtf_history')
        with pytest.raises(ValueError): _configured_task_modules()


def test_live_observation_replay_and_shadow_request_rollback_together(store,monkeypatch):
    from app.services import mtf_history as history, shadow_observation_jobs as shadow
    from app.schemas.mtf_history import HistoryConfig
    from test_mtf_history import sample
    import httpx
    uid,pid,cfg=seed(store)
    with store() as db:
        for name in ('248_mtf_history','252_mtf_signal_replay','256_shadow_observation_jobs'):
            path=Path(__file__).parents[1]/f'alembic/versions/{name}.py'
            spec=importlib.util.spec_from_file_location(name,path)
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            with Operations.context(MigrationContext.configure(db.connection())): module.upgrade()
        db.execute(sa.text('CREATE TABLE indicators(time timestamptz,symbol text,timeframe text,market_type text,scheduler_group text,indicators_json jsonb)'))
        db.commit()
        at=datetime.now(timezone.utc).replace(second=0,microsecond=0)
        data=sample()
        data['analysis'].update(status='ARMED',observed_at_utc=at.isoformat(),evaluated_at_utc=at.isoformat(),
            candle_close_at_utc=at.isoformat(),candle_closed_5m=(at-timedelta(minutes=5)).isoformat(),
            score={'available':True,'evaluated_at':at.isoformat(),'valid_until':(at+timedelta(minutes=5)).isoformat()})
        data['frames']['5m']['candles'][0]['time']=at.timestamp()-300
        data['frames']['5m']['indicators']['rsi'][0]['time']=at.timestamp()-300
        monkeypatch.setattr(history.chart,'chart_data',AsyncMock(return_value=data))
        monkeypatch.setattr(history.chart,'load_config',AsyncMock(return_value=cfg))
        monkeypatch.setattr(history.config_service,'get_config',AsyncMock(return_value=HistoryConfig().model_dump()))
        client=AsyncMock();client.__aenter__.return_value=client
        from types import SimpleNamespace
        client.get.return_value=SimpleNamespace(raise_for_status=lambda:None,json=lambda:[{'last':'100'}])
        monkeypatch.setattr(httpx,'AsyncClient',lambda **kw:client)
        original=shadow.record
        async def fail_after_record(*args,**kwargs):
            await original(*args,**kwargs)
            raise RuntimeError('failure before commit')
        monkeypatch.setattr(shadow,'record',fail_after_record)
        member={'symbol':'ETH_USDT','profile_id':str(pid)}
        async def capture():
            return await history.capture(DB(db),uid,'l3-consolidated',member,at.isoformat(),
                live_generation=1,publication_guard=AsyncMock(),commit=False)
        with pytest.raises(RuntimeError,match='failure before commit'):
            asyncio.run(capture())
        db.rollback()
        for table in ('mtf_history_observations','mtf_replay_contexts','shadow_observation_jobs'):
            assert db.scalar(sa.text(f'SELECT count(*) FROM {table}'))==0
        monkeypatch.setattr(shadow,'record',original)
        oid=asyncio.run(capture());db.commit()
        for table in ('mtf_history_observations','mtf_replay_contexts','shadow_observation_jobs'):
            assert db.scalar(sa.text(f'SELECT count(*) FROM {table}'))==1
        assert db.scalar(sa.text("SELECT payload->'replay_inputs' IS NOT NULL FROM mtf_history_observations WHERE id=:id"),{'id':oid})
        assert asyncio.run(capture()) is False


def test_rejected_universe_never_queues_and_revocation_is_atomic(store,monkeypatch):
    from app.services import l3_profile_consolidation as consolidation
    from app.tasks.celery_app import celery_app
    uid,pid,cfg=seed(store)
    member=dict(symbol='ENA_USDT',profile_id=str(pid),decision_id=1,status='APPROVED')
    load=AsyncMock(return_value={'items':[],'awaiting_data_items':[]})
    monkeypatch.setattr(consolidation,'load_l3_profile_consolidation',load)
    monkeypatch.setattr(celery_app,'send_task',Mock())
    with store() as db:
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg,symbols=['ENA_USDT','BTC_USDT']))==0
        assert db.scalar(sa.text('SELECT count(*) FROM mtf_live_evaluation_jobs'))==0
        load.return_value={'items':[],'awaiting_data_items':[member]}
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg,symbols=['ENA_USDT']))==0
        load.return_value={'items':[member],'awaiting_data_items':[]}
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg))==1
        db.execute(sa.text("UPDATE mtf_live_evaluation_jobs SET status='RUNNING',attempts=1"));db.commit()
        load.return_value={'items':[],'awaiting_data_items':[]}
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg))==1
        row=db.execute(sa.text('SELECT * FROM mtf_live_evaluation_jobs')).mappings().one()
        assert row['generation']==2 and row['status']=='CANCELLED' and row['lease_until'] is None
        assert row['error']=='PROFILE_NOT_APPROVED' and row['superseded_count']==1
        db.rollback()
        assert db.scalar(sa.text('SELECT status FROM mtf_live_evaluation_jobs'))=='RUNNING'
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg))==1
        db.commit()
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg))==0
        assert asyncio.run(jobs.dispatch_pending(DB(db),uid))==0
        celery_app.send_task.assert_not_called()
        # A renewed approval creates a fresh generation normally.
        load.return_value={'items':[member],'awaiting_data_items':[]}
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg))==1
        row=db.execute(sa.text('SELECT * FROM mtf_live_evaluation_jobs')).mappings().one()
        assert row['generation']==3 and row['status']=='PENDING'

        load.return_value={'items':[],'awaiting_data_items':[member]}
        assert asyncio.run(jobs.reconcile(DB(db),uid,cfg=cfg))==1
        row=db.execute(sa.text('SELECT * FROM mtf_live_evaluation_jobs')).mappings().one()
        assert row['generation']==4 and row['status']=='CANCELLED'
        assert row['error']=='PROFILE_DATA_PENDING'
