from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.l3_authorization_contract_v3 import build_authorization_contract
from app.services.profile_display_status import classify_profile_snapshot
from app.services.profile_runtime_config import canonical_profile_config_hash

NOW = datetime(2026, 11, 16, 22, 21, tzinfo=timezone.utc)


def fixture(value=65, age=20, section='block_rules', logic='AND', second=False, extra_blocks=None, missing=False):
    condition = {'id': 'rsi', 'indicator': 'rsi', 'operator': '>=', 'value': 90,
        'source': 'ohlcv', 'source_provider': 'gate_io_candles',
        'provider_policy_id': 'closed-v1', 'timeframe': '5m', 'period': 14,
        'candle_policy': 'CLOSED_ONLY', 'max_age_seconds': 360, 'required': True}
    profile = {name: {'logic': 'AND', 'conditions': []}
               for name in ['filters', 'signals', 'entry_triggers']}
    profile['block_rules'] = {'blocks': []}
    if section == 'block_rules':
        profile[section]['blocks'] = [{'id': 'block-rsi', 'logic': logic, 'conditions': [condition]}]
    else:
        profile[section] = {'logic': logic, 'conditions': [condition]}
    if second:
        profile['block_rules']['blocks'][0]['conditions'].append({**condition, 'id':'rsi-upper', 'operator':'<', 'value':95})
    profile['block_rules']['blocks'].extend(extra_blocks or [])
    asset = {'symbol': 'BTC_USDT', '_merged_indicators': SimpleNamespace(candidates=[{
        'indicator': 'rsi', 'actual': value, 'source': 'gate_candles',
        'source_provider': 'gate_io_candles', 'provider_policy_id': 'closed-v1',
        'timeframe': '5m', 'period': 14, 'candle_policy': 'CLOSED_ONLY',
        'candle_closed': True, 'source_timestamp': NOW-timedelta(seconds=age),
        'computed_at': NOW-timedelta(seconds=age), 'available_at': NOW-timedelta(seconds=age),
        'age_seconds': age, 'stale': False}])}
    if missing:
        asset['_merged_indicators'].candidates = []
    contract = build_authorization_contract(asset=asset, profile_config=profile,
        legacy_decision='ALLOW', evaluated_at=NOW, profile_id='profile',
        profile_name='M5', profile_version=NOW, watchlist_id='watchlist')
    row = {'sections': contract['sections'], 'lineage': contract['lineage'],
           'evaluated_at': contract['evaluated_at'],
           'profile_hash': canonical_profile_config_hash(profile)}
    return profile, row, contract


def classify(profile, row, **kw):
    return classify_profile_snapshot(row, profile, watchlist_id='watchlist',
        profile_id='profile', profile_version=NOW, now=kw.get('now', NOW))


@pytest.mark.parametrize('value,status', [(89.99, 'approved'), (90, 'rejected'), (90.01, 'rejected')])
def test_only_configured_rsi_boundary_rejects(value, status):
    profile, row, _ = fixture(value)
    before = deepcopy(row)
    result = classify(profile, row)
    assert result['status'] == status
    assert result['executable'] is result['execution_authority'] is False
    assert row == before


@pytest.mark.parametrize('logic,value', [('AND', 65), ('AND', 95), ('OR', 95), ('OR', 65)])
def test_complete_rule_diagnostics_preserve_decision_and_authorization_ttl(monkeypatch, logic, value):
    from app.services import l3_authorization_contract_v3 as engine
    from app.services.l3_public_authorization import authorization_expiry
    from app.api.watchlists import _contract_trace_item

    base, _, _ = fixture()
    rsi = base['block_rules']['blocks'][0]['conditions'][0]
    extras = [
        {'id': 'next', 'logic': 'OR', 'conditions': [dict(rsi, id='later-rsi', value=50)]},
        {'id': 'missing', 'conditions': [dict(rsi, id='missing', indicator='adx', period=14)]},
        {'id': 'disabled', 'enabled': False, 'conditions': [dict(rsi, id='disabled')]},
    ]
    profile, row, contract = fixture(value, logic=logic, second=True, extra_blocks=extras)
    row['diagnostic_evaluations'] = contract['diagnostic_evaluations']
    frozen = deepcopy(row)
    result = classify(profile, row)
    legacy_row = {k: v for k, v in row.items() if k != 'diagnostic_evaluations'}
    legacy = classify(profile, legacy_row)
    assert {k: v for k, v in result.items() if k != 'trace'} == {k: v for k, v in legacy.items() if k != 'trace'}
    visible = [_contract_trace_item(c) for c in result['trace']]
    assert len(visible) == 4
    assert all(v.get('reason') not in {'NOT_NEEDED_FOR_BOOLEAN_RESULT', 'BLOCK_RULE_SHORT_CIRCUIT'} for v in visible)
    assert [v['current_value'] for v in visible[:3]] == [value] * 3
    assert visible[-1]['status'] == 'SKIPPED' and visible[-1]['reason']
    assert row == frozen
    assert classify(profile, row, now=NOW+timedelta(seconds=341))['trace'][0]['reason_codes'] == ['FEATURE_TTL_EXPIRED']

    # Removing diagnostic work leaves all authority inputs and outputs intact.
    monkeypatch.setattr(engine, '_complete_rule_diagnostics', lambda *args: [])
    _, _, without = fixture(value, logic=logic, second=True, extra_blocks=extras)
    for key in ('valid', 'authorization_status', 'contract_technical_decision', 'final_decision',
                'reason_codes', 'feature_evaluations', 'deterministic_gate'):
        assert contract[key] == without[key]
    assert authorization_expiry(contract) == authorization_expiry(without)
    for key in contract['sections']:
        strip_hash = lambda section: {k: v for k, v in section.items() if k != 'evaluation_envelope_hash'}
        assert strip_hash(contract['sections'][key]) == strip_hash(without['sections'][key])


def test_diagnostic_failure_cannot_change_block_decision(monkeypatch):
    from app.services import l3_authorization_contract_v3 as engine
    original = engine._evaluate_condition

    def fail_only_diagnostic(condition, *args, **kwargs):
        if condition.get('id') == 'unreachable':
            raise RuntimeError('source unavailable')
        return original(condition, *args, **kwargs)

    monkeypatch.setattr(engine, '_evaluate_condition', fail_only_diagnostic)
    profile, row, contract = fixture(95, extra_blocks=[{
        'id': 'later', 'conditions': [{'id': 'unreachable', 'indicator': 'rvol_strict', 'operator': '<', 'value': 0.5}]}])
    assert contract['contract_technical_decision'] == 'BLOCK'
    assert contract['diagnostic_evaluations'][-1]['reason_codes'] == ['DIAGNOSTIC_EVALUATION_ERROR:RuntimeError']
    row['diagnostic_evaluations'] = contract['diagnostic_evaluations']
    assert classify(profile, row)['status'] == 'rejected'


@pytest.mark.parametrize('value', [65, 95])
def test_expired_data_is_separate_even_when_last_value_tripped_rule(value):
    profile, row, contract = fixture(value, age=382)
    assert 'FEATURE_TTL_EXPIRED' in contract['reason_codes']
    result = classify(profile, row)
    assert result['status'] == 'awaiting_data'
    assert 'FEATURE_TTL_EXPIRED' in result['data_reasons']


def test_expiry_after_evaluation_has_no_display_grace_that_looks_current():
    profile, row, _ = fixture()
    assert classify(profile, row, now=NOW+timedelta(seconds=341))['status'] == 'awaiting_data'


def test_global_rules_score_and_shadow_contract_are_not_profile_vetoes():
    profile, row, _ = fixture()
    row.update(decision='BLOCK', score=0, valid=False, mode='SHADOW')
    row['sections']['global_entry_triggers'] = {'passed': False, 'contract_reject': True}
    assert classify(profile, row)['status'] == 'approved'


@pytest.mark.parametrize('section', ['filters', 'signals', 'entry_triggers'])
def test_configured_required_predicate_replay_blocks_below_and_passes_at_boundary(section):
    profile, row, _ = fixture(89.99, section=section)
    assert classify(profile, row)['status'] == 'rejected'
    assert classify(profile, row)['trace'][0]['condition_id'] == 'rsi'
    profile, row, _ = fixture(90, section=section)
    assert classify(profile, row)['status'] == 'approved'


def test_missing_or_changed_profile_evidence_waits_instead_of_rejecting():
    profile, row, _ = fixture()
    assert classify(profile, None)['status'] == 'awaiting_data'
    profile['block_rules']['blocks'][0]['conditions'][0]['value'] = 80
    assert classify(profile, row)['data_reasons'] == ['PROFILE_EVALUATION_OUTDATED']


def test_disabled_block_does_not_reject():
    profile, row, _ = fixture(95)
    profile['block_rules']['blocks'][0]['enabled'] = False
    row['profile_hash'] = canonical_profile_config_hash(profile)
    assert classify(profile, row)['status'] == 'approved'


@pytest.mark.asyncio
async def test_api_returns_three_disjoint_states_without_executable_authority(monkeypatch):
    from app.api.watchlists import _profile_display_payload
    from app.services import profile_display_status
    rows = [{'symbol': symbol, 'status': status, 'trace': [], 'evaluated_at': NOW.isoformat(),
        'alpha_score': 0, 'current_price': 1, 'decision_id': i,
        'data_reasons': ['FEATURE_TTL_EXPIRED'] if status == 'awaiting_data' else []}
        for i, (symbol, status) in enumerate([('BTC_USDT','approved'),('ETH_USDT','rejected'),('AAVE_USDT','awaiting_data')])]
    monkeypatch.setattr(profile_display_status, 'load_profile_display_rows', AsyncMock(return_value=rows))
    payload = await _profile_display_payload(SimpleNamespace(id='watchlist',profile_id='profile'), 'user', None, {})
    assert payload['metrics'] == {'total':3,'approved_count':1,'rejected_count':1,'awaiting_data_count':1}
    assert payload['items'][0]['symbol'] == 'ETH_USDT'
    assert payload['approved_items'][0]['current_values']['_meta:price'] == 1
    assert payload['approved_items'][0]['details']['current_values']['_meta:price'] == 1
    assert payload['awaiting_data_items'][0]['status'] == 'awaiting_data'
    assert all(not item['executable'] for key in ['items','approved_items','awaiting_data_items'] for item in payload[key])


@pytest.mark.parametrize('logic,value,status', [('AND',92,'rejected'),('AND',97,'approved'),('OR',97,'rejected'),('AND',89,'approved')])
def test_configured_boolean_logic_and_short_circuit_remain_intact(logic,value,status):
    profile,row,_ = fixture(value,logic=logic,second=True)
    assert classify(profile,row)['status'] == status


def test_global_short_circuit_does_not_claim_profile_approval():
    profile,row,_ = fixture()
    row['sections']['block_rules']['blocks'][0].update(status='NOT_NEEDED_FOR_BOOLEAN_RESULT',conditions=[])
    assert classify(profile,row)['status'] == 'awaiting_data'


def test_missing_condition_evidence_waits():
    profile,row,_ = fixture()
    row['sections']['block_rules']['blocks'][0]['conditions'] = []
    assert classify(profile,row)['status'] == 'awaiting_data'


def test_skipped_blocks_remain_visible_without_fabricated_readings_or_decision_changes():
    from app.api.watchlists import _contract_trace_item
    extra = [
        {'id':'rvol','logic':'AND','conditions':[{'id':'volume','indicator':'rvol_strict','operator':'<','value':0.5}]},
        {'id':'exhaustion','logic':'OR','conditions':[
            {'id':'high','indicator':'recent_high_15m_distance_pct','operator':'>','value':-1},
            {'id':'bb','indicator':'bb_upper_distance_pct','operator':'>','value':-1}]},
        {'id':'disabled','enabled':False,'conditions':[{'indicator':'never_show','operator':'>','value':0}]},
    ]
    profile,row,contract = fixture(95,logic='OR',second=True,extra_blocks=extra)
    original = deepcopy(row)
    result = classify(profile,row)
    assert result['status']=='rejected' and result['data_reasons']==[]
    assert result['execution_authority'] is False
    assert row==original  # persisted execution evidence stays immutable
    visible = [_contract_trace_item(c) for c in result['trace']]
    assert [v['indicator'] for v in visible]==['rsi','rsi','rvol_strict','recent_high_15m_distance_pct','bb_upper_distance_pct']
    assert visible[0]['outcome']=='TRIPPED'
    assert visible[1]['reason']=='NOT_NEEDED_FOR_BOOLEAN_RESULT'
    assert [v['expected'] for v in visible[2:]]==['0.5','-1','-1']
    assert all(v['current_value'] is None and v['outcome']=='SKIPPED' and v['reason']=='BLOCK_RULE_SHORT_CIRCUIT' for v in visible[2:])
    assert classify(profile,row,now=NOW+timedelta(seconds=341))['status']=='awaiting_data'
    profile['block_rules']['blocks'][-2]['conditions'][0]['value']=-2
    assert classify(profile,row)['data_reasons']==['PROFILE_EVALUATION_OUTDATED']
    assert classify(profile,row)['trace']==[]


@pytest.mark.asyncio
@pytest.mark.parametrize('unknown_age', [False, True])
async def test_individual_freshness_and_reasons_survive_awaiting_data_api(monkeypatch, unknown_age):
    from app.api.watchlists import _profile_display_payload
    from app.services import profile_display_status

    # Real contract evaluations: fresh tripped block, boolean skips, a filter
    # which expires after evaluation, and a required signal with no source.
    profile, row, _ = fixture(95, logic='OR', second=True, extra_blocks=[
        {'id': 'later', 'conditions': [{'id': 'volume', 'indicator': 'rvol_strict', 'operator': '<', 'value': 0.5}]}])
    stale_profile, stale_row, _ = fixture(65, age=350, section='filters')
    missing_profile, missing_row, _ = fixture(section='signals', missing=True)
    for name, source_profile, source_row in [('filters', stale_profile, stale_row), ('signals', missing_profile, missing_row)]:
        profile[name] = source_profile[name]
        row['sections'][name] = source_row['sections'][name]
    if unknown_age:
        row['sections']['filters']['conditions'][0]['resolved_feature']['age_seconds'] = None
    row['profile_hash'] = canonical_profile_config_hash(profile)
    before = deepcopy(row)
    result = classify(profile, row, now=NOW + timedelta(seconds=11))
    assert result['status'] == 'awaiting_data'
    assert result['execution_authority'] is result['executable'] is False
    assert row == before
    result.update(symbol='BTC_USDT', evaluated_at=NOW.isoformat(), alpha_score=0,
                  current_price=1, decision_id=1)
    monkeypatch.setattr(profile_display_status, 'load_profile_display_rows', AsyncMock(return_value=[result]))
    payload = await _profile_display_payload(SimpleNamespace(id='watchlist', profile_id='profile'), 'user', None, profile)
    assert payload['approved_items'] == payload['items'] == []
    item = payload['awaiting_data_items'][0]
    assert item['executable'] is item['execution_authority'] is False
    trace = item['details']['evaluation_trace']
    expired, missing, fresh, skipped, later = trace
    assert expired['status'] == 'SKIPPED'
    assert expired['reason'] == ('FEATURE_AGE_UNKNOWN' if unknown_age else 'FEATURE_TTL_EXPIRED')
    assert missing['status'] == 'SKIPPED'
    assert missing['reason'] == ','.join(missing_row['sections']['signals']['conditions'][0]['reason_codes'])
    assert missing['reason'] != expired['reason']
    assert fresh['outcome'] == 'TRIPPED' and fresh['current_value'] == 95
    assert skipped['reason'] == 'NOT_NEEDED_FOR_BOOLEAN_RESULT'
    assert later['reason'] == 'BLOCK_RULE_SHORT_CIRCUIT'
    assert row == before
