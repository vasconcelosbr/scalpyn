"""Real PostgreSQL transactions, real Shadow writer; no broker or exchange writes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa

from app.services import shadow_observation_jobs as jobs, shadow_approved_source as source
from app.services import shadow_trade_service as writer
from app.services.shadow_entry_capture import EntryCapturePending
from app.services.shadow_entry_quote import EntryQuoteUnavailable
from app.models.shadow_trade import ShadowTrade
from app.models.backoffice import DecisionLog
from test_shadow_consolidated_armed import store, market, seed, config, Adapter


def setup(store, monkeypatch, *, expired=False):
    uid, item = seed(store)
    oid = UUID(item['mtf']['observation_id'])
    with store() as db:
        db.execute(sa.text('INSERT INTO mtf_history_observations VALUES(:id)'), {'id':oid})
        db.execute(sa.text('''INSERT INTO shadow_observation_jobs(observation_id,user_id,symbol,expires_at)
            VALUES(:id,:uid,:symbol,:expires)'''), dict(id=oid, uid=uid, symbol=item['symbol'],
            expires=datetime.now(timezone.utc)+timedelta(minutes=-1 if expired else 5)))
        db.commit()
    monkeypatch.setattr(writer, 'load_shadow_creation_config', AsyncMock(return_value=config()))
    monkeypatch.setattr(source, 'current_observation', AsyncMock(return_value=(item, {
        'status':'ARMED', 'plan':None, 'simulation_ready':False, 'score':{'decision_id':'123'}})))
    return uid, item, oid


def run(store, oid):
    with store() as db:
        result = asyncio.run(jobs.process(Adapter(db), oid))
        db.commit()
        return result


def test_committed_observation_captures_once_with_equivalent_new_decision(store, market, monkeypatch):
    uid, item, oid = setup(store, monkeypatch)
    with store() as db:
        original = db.get(DecisionLog, 123)
        db.add(DecisionLog(id=124,user_id=uid,symbol=original.symbol,profile_id=original.profile_id,
            profile_version=original.profile_version,created_at=original.created_at,metrics=deepcopy(original.metrics)))
        db.commit()
    item['decision_id'] = 124
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _:run(store, oid), range(2)))
    assert results.count('CAPTURED') == 1
    assert run(store, oid) == 'ALREADY_CLAIMED_OR_PROCESSED'
    with store() as db:
        trade = db.scalars(sa.select(ShadowTrade)).one()
        assert trade.config_snapshot['entry_capture']['reference_decision_id'] == 123
        assert trade.config_snapshot['l3_consolidated']['latest_approval_decision_id'] == 124
        assert trade.config_snapshot['entry_capture']['indicators']['rsi']['value'] == 50
        assert trade.source == 'L3_CONSOLIDATED'
        job = db.execute(sa.text('SELECT * FROM shadow_observation_jobs')).mappings().one()
        assert job['shadow_id'] == trade.id and job['status'] == 'CAPTURED'


def test_expired_observation_never_reaches_writer(store, monkeypatch):
    _, _, oid = setup(store, monkeypatch, expired=True)
    capture = AsyncMock(side_effect=AssertionError('expired must never capture'))
    monkeypatch.setattr(source, 'capture_one', capture)
    assert run(store, oid) == 'SKIPPED'
    capture.assert_not_called()


def test_request_is_atomic_with_observation_and_keeps_original_deadline(store):
    from uuid import uuid4
    from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
    cfg = MTFChartConfig.model_validate(experimental_preset())
    now = datetime.now(timezone.utc)
    oid, uid = uuid4(), uuid4()
    payload = {'quality':'current','observed_at':now.isoformat(),'analysis':{
        'status':'ARMED','candle_close_at_utc':now.isoformat(),
        'score':{'available':True,'valid_until':(now+timedelta(seconds=10)).isoformat()}}}
    with store() as db:
        db.execute(sa.text('INSERT INTO mtf_history_observations VALUES(:id)'),{'id':oid})
        assert asyncio.run(jobs.record(Adapter(db),observation_id=oid,user_id=uid,
            watchlist_id='l3-consolidated',symbol='BTC_USDT',payload=payload,cfg=cfg))
        assert db.scalar(sa.text('SELECT expires_at FROM shadow_observation_jobs')) == now+timedelta(seconds=10)
        db.rollback()
    with store() as db:
        assert db.scalar(sa.text('SELECT count(*) FROM shadow_observation_jobs')) == 0
        assert db.scalar(sa.text('SELECT count(*) FROM mtf_history_observations')) == 0


def test_new_approval_during_quote_must_still_have_valid_contract(store, market, monkeypatch):
    uid,item,oid = setup(store, monkeypatch)
    with store() as db:
        original=db.get(DecisionLog,123)
        metrics=deepcopy(original.metrics)
        metrics['l3_gate_v2']['execution_contract']['status']='MISMATCH'
        db.add(DecisionLog(id=124,user_id=uid,symbol=original.symbol,profile_id=original.profile_id,
            profile_version=original.profile_version,created_at=original.created_at,metrics=metrics))
        db.commit()
    analysis={'score':{'decision_id':'123'}}
    monkeypatch.setattr(source,'current_observation',AsyncMock(side_effect=[
        (item,analysis),({**item,'decision_id':124},analysis)]))
    assert run(store,oid) == 'PENDING'
    with store() as db:
        assert db.scalar(sa.text('SELECT reason FROM shadow_observation_jobs')) == 'PROFILE_CONTRACT_UNAVAILABLE'
        assert db.scalar(sa.select(sa.func.count()).select_from(ShadowTrade)) == 0


@pytest.mark.parametrize('error,reason,terminal', [
    (EntryQuoteUnavailable('ENTRY_QUOTE_BOOK_UNAVAILABLE'),'ENTRY_QUOTE_BOOK_UNAVAILABLE',False),
    (EntryCapturePending('INDICATOR_EXPIRED:atr_pct'),'INDICATOR_EXPIRED:atr_pct',False),
    (EntryCapturePending('SHADOW_SIGNAL_OBSERVATION_NO_LONGER_CURRENT','CONFIG_CHANGED'),
     'SHADOW_SIGNAL_OBSERVATION_NO_LONGER_CURRENT,CONFIG_CHANGED',True),
])
def test_pending_evidence_records_real_reason_without_consuming_observation(store, market, monkeypatch, error, reason, terminal):
    _, _, oid = setup(store, monkeypatch)
    original = source.capture_one
    monkeypatch.setattr(source, 'capture_one', AsyncMock(side_effect=error))
    assert run(store, oid) == ('SKIPPED' if terminal else 'PENDING')
    with store() as db:
        job = db.execute(sa.text('SELECT * FROM shadow_observation_jobs')).mappings().one()
        assert job['reason'] == reason and job['shadow_id'] is None
        assert db.scalar(sa.select(sa.func.count()).select_from(ShadowTrade)) == 0
        db.execute(sa.text("UPDATE shadow_observation_jobs SET available_at=now()-interval '1 second'"))
        db.commit()
    monkeypatch.setattr(source, 'capture_one', original)
    assert run(store, oid) == ('ALREADY_CLAIMED_OR_PROCESSED' if terminal else 'CAPTURED')


def test_existing_trade_is_preserved_and_recorded_as_duplicate(store, market, monkeypatch):
    uid,item,oid = setup(store, monkeypatch)
    with store() as db:
        trade = ShadowTrade(user_id=uid,symbol=item['symbol'],direction='SPOT',source='L3',status='RUNNING',amount_usdt=100)
        db.add(trade); db.commit(); original_id=trade.id
    assert run(store, oid) == 'SKIPPED'
    with store() as db:
        assert db.scalars(sa.select(ShadowTrade.id)).all() == [original_id]
        assert db.scalar(sa.text('SELECT reason FROM shadow_observation_jobs')) == 'ACTIVE_APPROVED_SHADOW'


def test_trade_and_job_rollback_together_and_retry_safely(store, market, monkeypatch):
    _,_,oid = setup(store, monkeypatch)
    with store() as db:
        assert asyncio.run(jobs.process(Adapter(db),oid)) == 'CAPTURED'
        db.rollback()  # Simulate lost worker before outer commit.
    assert run(store,oid) == 'CAPTURED'
    with store() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(ShadowTrade)) == 1


def test_failed_broker_publish_recovers_committed_lease(store, monkeypatch):
    from app.tasks import task_dispatch
    _,_,oid = setup(store, monkeypatch)
    enqueue = Mock(side_effect=RuntimeError('broker unavailable'))
    monkeypatch.setattr(task_dispatch,'enqueue',enqueue)
    with store() as db:
        with pytest.raises(RuntimeError): asyncio.run(jobs.dispatch_pending(Adapter(db)))
    enqueue.side_effect=None
    with store() as db:
        assert db.scalar(sa.text('SELECT dispatched_at FROM shadow_observation_jobs')) is None
        assert asyncio.run(jobs.dispatch_pending(Adapter(db))) == 1
    # Simulate a successful publish whose consumer disappeared. The durable
    # lease recovers it; ordinary concurrent dispatchers do not republish.
    with store() as db:
        assert db.scalar(sa.text('SELECT dispatched_at FROM shadow_observation_jobs')) is not None
        assert asyncio.run(jobs.dispatch_pending(Adapter(db))) == 0
        db.execute(sa.text("UPDATE shadow_observation_jobs SET dispatched_at=now()-interval '1 hour'"));db.commit()
        assert asyncio.run(jobs.dispatch_pending(Adapter(db))) == 1
    assert enqueue.call_args.args == (jobs.TASK,)
    assert enqueue.call_args.kwargs['args'] == (str(oid),)


def test_capture_routing_is_independent_of_heavy_compute_and_order_execution(monkeypatch):
    from app.tasks.celery_app import celery_app, _configured_task_modules
    from scripts.run_observation_beat import observation_schedule
    for task in (jobs.TASK,'app.tasks.shadow_observation.dispatch'):
        assert celery_app.conf.task_routes[task]['queue'] == 'structural'
    schedule = observation_schedule(celery_app.conf.beat_schedule, {
        'RECOVERY_OBSERVATION_ONLY':'1','RECOVERY_M5_SHADOW_ENABLED':'1'})
    assert schedule['shadow_observation_delivery']['task'] == 'app.tasks.shadow_observation.dispatch'
    assert 'shadow_observation_delivery' not in observation_schedule(celery_app.conf.beat_schedule,{})
    monkeypatch.setenv('WORKER_QUEUES','mtf_history')
    assert _configured_task_modules() == ('app.tasks.mtf_history',)
