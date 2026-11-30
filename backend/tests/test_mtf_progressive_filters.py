from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
from app.services.mtf_config_contract import complete_config
from app.services.mtf_chart_engine import evaluate
from app.services.mtf_progressive_filters import STAGE_FIELDS, active, valid_plan
from app.services.shadow_approved_source import eligible_signal_items
from test_mtf_chart_engine import setup_frames


def base():
    raw = complete_config(experimental_preset(), {'atr': {'enabled': True, 'period': 14}})
    raw['context_audit']['enabled'] = True
    return raw


def disable(raw, stage):
    def visit(node):
        if 'logic' in node:
            for child in node['conditions']: visit(child)
        else: node['enabled'] = False
    visit(raw['rules'][stage])
    if stage == 'armed':
        for veto in raw['rules']['vetoes']: visit(veto)
    for path in STAGE_FIELDS[stage]:
        section, key = path.split('.')
        raw[section][key] = False
    flags = raw['progressive_filters'] = raw.get('progressive_filters') or dict(enabled=True, armed_allow_empty=False, trigger_allow_empty=False)
    flags[stage+'_allow_empty'] = True
    return raw


def run(raw, frames=None, **score):
    return evaluate('ALT_USDT', frames or setup_frames(), MTFChartConfig.model_validate(raw), 28800, .01, 'DOWN',
        profile_score=dict(source='profile_score_v1', total=62, components={'profile':62}, available=True, gate_passed=True, **score))


def test_legacy_default_preserves_hash_and_results():
    raw = base()
    cfg = MTFChartConfig.model_validate(raw)
    explicit = deepcopy(raw)
    explicit['progressive_filters'] = dict(enabled=False, armed_allow_empty=False, trigger_allow_empty=False)
    assert cfg.engine_dump() == MTFChartConfig.model_validate(explicit).engine_dump()
    assert 'progressive_filters' not in cfg.engine_dump()
    assert 'require_min_stop_atr' not in cfg.engine_dump()['context_audit']
    assert run(raw) == run(explicit)


def test_bulk_armed_does_not_require_trigger_data_and_preserves_score():
    raw = disable(base(), 'armed')
    frames = setup_frames(); frames['5m']['patterns'] = []
    result = run(raw, frames)
    assert result['status'] == 'ARMED'
    assert result['stage_label'] == 'Armado sem filtros estratégicos'
    assert result['stage_pending'] == 'Plano MTF pendente'
    assert result['score']['total'] == 62
    assert result['simulation_ready'] is False
    assert result['operational_effect'] is False
    assert not result['vetoes']


def test_both_stages_no_pattern_and_individual_reactivation():
    raw = disable(disable(base(), 'armed'), 'trigger')
    frames = setup_frames(); frames['5m']['patterns'] = []
    result = run(raw, frames)
    assert result['status'] == 'TRIGGERED', result
    assert result['trigger_5m'] is None
    assert result['stage_label'] == 'Gatilho sem filtros estratégicos'
    assert result['simulation_ready'] is True and valid_plan(result['plan'])
    # A live custom requirement immediately restricts its stage again.
    raw['rules']['trigger']['conditions'] = [dict(id='must_pattern', enabled=True, label='Padrão',
        left={'ref':'trigger.present'}, operator='=', right={'value':True})]
    restricted = run(raw, frames)
    assert restricted['status'] == 'ARMED'
    assert restricted['simulation_ready'] is False
    raw['veto_filters']['btc_downtrend'] = True
    assert run(raw, frames)['status'] == 'NO_TRADE'


def test_trigger_bulk_does_not_release_armed_requirements():
    raw = disable(base(), 'trigger')
    assert run(raw)['status'] == 'NO_TRADE'  # Bitcoin veto still active.


@pytest.mark.parametrize('problem', ['candles','stale','targets','invalid_stop','score'])
def test_technical_requirements_cannot_be_disabled(problem):
    raw = disable(disable(base(), 'armed'), 'trigger')
    frames = setup_frames()
    score = dict(source='profile_score_v1', total=62, components={}, available=True, gate_passed=True)
    if problem == 'candles': frames['5m']['candles'] = []
    if problem == 'stale': frames['5m']['candles'][-1]['time'] = 0
    if problem == 'targets': frames['1h']['pivots'] = []
    if problem == 'invalid_stop': raw['stop_buffer_atr'] = 1000
    if problem == 'score': score['gate_passed'] = False
    result = evaluate('ALT_USDT', frames, MTFChartConfig.model_validate(raw), 28800, .01, 'DOWN', profile_score=score)
    assert result['status'] in ('WAIT','ARMED')
    assert not result['simulation_ready']
    if problem in ('targets','invalid_stop'): assert result['stage_pending'] == 'Plano MTF pendente'


def test_missing_active_trigger_operand_keeps_armed():
    raw = disable(disable(base(), 'armed'), 'trigger')
    raw['rules']['trigger']['conditions'] = [dict(id='flow', label='Fluxo', enabled=True, left={'ref':'indicators.'+raw['frame_atr']['5m']},
        operator='>=', right={'value':1})]
    result = run(raw)
    assert result['status'] == 'ARMED'
    assert any(s.startswith('RULE_DATA_UNAVAILABLE:') for s in result['trigger_blockers'])
    assert not result['vetoes'] and not result['simulation_ready']


def test_all_disabled_requires_explicit_stage_permission():
    raw = disable(base(), 'armed')
    raw['progressive_filters']['armed_allow_empty'] = False
    with pytest.raises(ValueError, match='RULE_GROUP_REQUIRES_ENABLED_CONDITION'):
        MTFChartConfig.model_validate(raw)


def test_shadow_admits_both_stages_without_mtf_plan_or_publication():
    items = [dict(symbol=str(i), mtf=dict(status=status, progressive_filters={'enabled':new}, simulation_ready=ready, plan=None, signal_contract={'eligible': False}))
        for i,(status,new,ready) in enumerate([('ARMED',False,False),('TRIGGERED',True,True),
            ('ARMED',True,False),('TRIGGERED',True,False),('WAIT',True,True)])]
    assert [i['symbol'] for i in eligible_signal_items({'items':items})] == ['0','1','2','3']


@pytest.mark.asyncio
async def test_save_refresh_is_scoped_deduplicated_and_noop_does_not_enqueue(monkeypatch):
    from app.api import mtf_chart
    from app.tasks import mtf_history
    before = MTFChartConfig.model_validate(base())
    after = MTFChartConfig.model_validate(disable(base(), 'armed'))
    uid = uuid4(); db = AsyncMock()
    monkeypatch.setattr(mtf_chart.service,'watchlist_options',AsyncMock(return_value=[{'id':w} for w in set(after.monitored_watchlists+[after.default_watchlist])]))
    monkeypatch.setattr(mtf_chart.config_service,'get_config',AsyncMock(return_value=before.model_dump()))
    monkeypatch.setattr(mtf_chart.config_service,'update_config',AsyncMock(return_value=after.model_dump()))
    schedule = AsyncMock(return_value=['job']); dispatch = AsyncMock()
    monkeypatch.setattr(mtf_history,'schedule_config_refresh',schedule)
    monkeypatch.setattr(mtf_history,'dispatch_pending',dispatch)
    await mtf_chart.update_config(after,db,uid)
    schedule.assert_awaited_once_with(db,uid,after)
    dispatch.assert_awaited_once_with(db,['job'])
    schedule.reset_mock(); dispatch.reset_mock()
    await mtf_chart.update_config(before,db,uid)
    schedule.assert_not_awaited(); dispatch.assert_not_awaited()


def test_refresh_durable_job_dedup_and_user_scope(database, monkeypatch):
    import asyncio
    from sqlalchemy import text
    from app.tasks import mtf_history as tasks
    from app.services import mtf_history as history
    from test_mtf_history import migrate, Adapter
    db, uid = database; migrate(db)
    cfg = MTFChartConfig.model_validate(disable(base(), 'armed'))
    members = AsyncMock(return_value=[dict(symbol='ALT_USDT', profile_id=str(uuid4()))])
    monkeypatch.setattr(history, 'history_members', members)
    async def check():
        adapter = Adapter(db)
        first = await tasks.schedule_config_refresh(adapter, uid, cfg)
        again = await tasks.schedule_config_refresh(adapter, uid, cfg)
        assert first == again and len(first) == 1
        rows = db.execute(text('SELECT user_id,watchlist_id,member FROM mtf_history_capture_jobs')).mappings().all()
        assert len(rows) == 1 and rows[0]['user_id'] == uid and rows[0]['watchlist_id'] == 'l3-consolidated'
        assert rows[0]['member']['_mtf_refresh_config_hash'] == history.canonical_hash(cfg.engine_dump())
        cfg.veto_filters.btc_downtrend = True
        assert await tasks.schedule_config_refresh(adapter, uid, cfg) != first
        assert db.scalar(text('SELECT count(*) FROM mtf_history_capture_jobs')) == 2
        from unittest.mock import Mock
        publish=Mock(); monkeypatch.setattr('app.tasks.task_dispatch.enqueue',publish)
        await tasks.dispatch_pending(adapter, first)
        assert publish.call_count == 1
        await tasks.dispatch_pending(adapter, first)
        assert publish.call_count == 1
    asyncio.run(check())


# Isolated PostgreSQL fixture: never points to production.
from test_mtf_chart_postgres import database


@pytest.mark.asyncio
async def test_shadow_freezes_exact_observation_config_and_refuses_mismatch():
    from app.services.shadow_approved_source import progressive_config_snapshot
    from app.services.shadow_entry_capture import EntryCapturePending
    from app.services.profile_runtime_config import canonical_hash
    raw = disable(disable(base(), 'armed'), 'trigger')
    analysis = {'progressive_filters': {'enabled': True}, 'config_hash': canonical_hash(MTFChartConfig.model_validate(raw).engine_dump())}
    db = AsyncMock(); db.scalar.return_value = raw
    frozen = await progressive_config_snapshot(db, uuid4(), uuid4(), analysis)
    assert frozen['mtf_config_snapshot'] == raw
    raw['rules']['armed']['conditions'][0]['enabled'] = True
    assert frozen['mtf_config_snapshot'] != raw
    with pytest.raises(EntryCapturePending, match='MTF_CONFIG_SNAPSHOT_CHANGED'):
        await progressive_config_snapshot(db, uuid4(), uuid4(), analysis)
    db.scalar.return_value = None
    with pytest.raises(EntryCapturePending, match='MTF_CONFIG_SNAPSHOT_UNAVAILABLE'):
        await progressive_config_snapshot(db, uuid4(), uuid4(), analysis)
