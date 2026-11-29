from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
from app.services.mtf_chart_engine import evaluate
from app.services.mtf_profile_score import project_score, current_score, unavailable
from app.services.profile_runtime_config import canonical_hash, canonical_profile_config_hash
from app.services.mtf_replay import freeze_inputs, replay
from test_mtf_chart_engine import setup_frames
from test_profile_display_status import fixture, NOW


def source(value=62):
    config, row, _ = fixture()
    matrix = {'scoring_rules': [{'id': 'test', 'weight': 1}]}
    row.update(id='decision', score=value, score_components={'momentum': value},
               score_provenance={'matrix_hash': canonical_hash(matrix), 'available': True})
    profile = SimpleNamespace(id='profile', name='M5', config=config, profile_version=NOW)
    watchlist = SimpleNamespace(id='watchlist', filters_json={})
    cfg = MTFChartConfig.model_validate(experimental_preset())
    return row, dict(profile=profile, watchlist=watchlist, score_config=matrix, cfg=cfg, now=NOW)


@pytest.mark.parametrize('value', [0, 62])
def test_canonical_value_is_exact_and_zero_is_not_missing(value):
    row, kw = source(value)
    result = project_score(row, **kw)
    assert result['total'] == value
    assert result['available'] and result['gate_passed']
    assert result['gates'] == []  # no invented MTF minimum
    assert result['decision_id'] == 'decision'


@pytest.mark.parametrize('mutation', ['missing', 'matrix', 'profile', 'version', 'expiry', 'unavailable'])
def test_missing_stale_or_changed_source_cannot_confirm(mutation):
    row, kw = source()
    if mutation == 'missing': row = None
    elif mutation == 'matrix': kw['score_config'] = {'scoring_rules': []}
    elif mutation == 'profile': kw['profile'].config['description'] = 'changed'
    elif mutation == 'version': kw['profile'].profile_version += timedelta(seconds=1)
    elif mutation == 'expiry': kw['now'] += timedelta(hours=1)
    else: row['score_provenance']['available'] = False
    result = project_score(row, **kw)
    assert result['total'] is None and not result['available'] and not result['gate_passed']


@pytest.mark.parametrize('value,passes', [(59.99, False), (60, True), (60.01, True)])
def test_actual_watchlist_score_boundary_is_reused(value, passes):
    row, kw = source(value)
    kw['score_config']['minimum_score'] = 60
    row['score_provenance']['matrix_hash'] = canonical_hash(kw['score_config'])
    result = project_score(row, **kw)
    assert result['gate_passed'] is passes
    assert result['gates'][0]['configuration'] == {'minimum_score': 60}
    assert result['total'] == value


def test_score_or_group_uses_authoritative_group_outcome_not_failed_leaf():
    row, kw = source()
    profile = kw['profile'].config
    profile['signals'] = {'logic': 'OR', 'conditions': [{'indicator': 'alpha_score', 'value': 90}, {'indicator': 'rsi', 'value': 50}]}
    evidence = deepcopy(row['sections']['block_rules']['blocks'][0]['conditions'][0])
    row['sections']['signals'] = {'passed': True, 'conditions': [dict(evidence, status='FAIL'), dict(evidence, status='PASS')]}
    row['profile_hash'] = canonical_profile_config_hash(profile)
    result = project_score(row, **kw)
    assert result['gate_passed'] is True
    assert result['gates'][0]['configuration']['logic'] == 'OR'


def test_mtf_veto_does_not_zero_profile_score_and_legacy_minimum_is_ignored():
    row, kw = source(0)
    score = project_score(row, **kw)
    cfg, frames = kw['cfg'], setup_frames()
    result = evaluate('BTC_USDT', frames, cfg, 28800, .01, 'UP', profile_score=score)
    assert result['status'] == 'TRIGGERED' and result['score']['total'] == 0
    row['score'] = 62
    score = project_score(row, **kw)
    blocked = evaluate('ALT_USDT', frames, cfg, 28800, .01, 'DOWN', profile_score=score)
    assert blocked['status'] == 'NO_TRADE' and blocked['score']['total'] == 62
    assert 'BTC_DOWNTREND' in blocked['vetoes']
    assert all(c['role'] != 'score' for c in blocked['trigger_diagnostics']['checks'])
    cfg.context_audit.enabled = True
    audited = evaluate('BTC_USDT', frames, cfg, 28800, .01, 'UP', profile_score=score)
    assert audited['status'] == 'NO_TRADE' and audited['score']['total'] == 62


def test_missing_score_and_failed_profile_gate_block_trigger_without_legacy_fallback():
    cfg = MTFChartConfig.model_validate(experimental_preset())
    missing = evaluate('BTC_USDT', setup_frames(), cfg, 28800, .01, 'UP', profile_score=unavailable('pending'))
    assert missing['status'] == 'NO_TRADE' and missing['score']['total'] is None
    row, kw = source()
    score = project_score(row, **kw)
    score['gate_passed'] = False
    failed = evaluate('BTC_USDT', setup_frames(), cfg, 28800, .01, 'UP', profile_score=score)
    assert failed['status'] == 'ARMED' and failed['score']['total'] == row['score']


def test_frozen_score_replay_preserves_source_without_current_lookup():
    row, kw = source()
    score = project_score(row, **kw)
    cfg, frames = kw['cfg'], setup_frames()
    analysis = evaluate('BTC_USDT', frames, cfg, 28800, .01, 'UP', profile_score=score)
    analysis.update(spread_pct=.01, btc_trend='UP')
    inputs = freeze_inputs({'analysis': analysis, 'frames': frames}, cfg)
    payload = {'analysis': analysis, 'replay_inputs': inputs}
    assert replay(payload)['status'] == 'MATCH'
    inputs['profile_score']['total'] = 999
    assert replay(payload)['status'] == 'INVALID'


def test_preview_expiry_does_not_mutate_official_score():
    row, kw = source()
    score = project_score(row, **kw)
    expired = current_score(score, NOW + timedelta(hours=1))
    assert not expired['available'] and expired['total'] is None
    assert score['total'] == 62 and score['available']


@pytest.mark.asyncio
async def test_pipeline_freezes_actual_matrix_and_successful_zero(monkeypatch):
    from app.tasks.pipeline_scan import _apply_robust_authoritative_scoring, _decision_metrics
    from app.services import robust_indicators as robust
    result = SimpleNamespace(rejected=False, score=0, components={}, matched_rules=[],
                             evaluated_rule_ids=[], global_confidence=1, score_confidence=1)
    monkeypatch.setattr(robust, 'envelope_indicators', lambda *a, **kw: {})
    monkeypatch.setattr(robust, 'validate_indicator_integrity', lambda *a, **kw: None)
    monkeypatch.setattr(robust, 'calculate_score_with_confidence', lambda *a, **kw: result)
    matrix = {'scoring_rules': [{'id': 'configured', 'weight': 5}]}
    asset = {'symbol': 'TEST_USDT', 'indicators': {}}
    await _apply_robust_authoritative_scoring([asset], score_config=matrix, is_futures=False, emit_metrics=False)
    metrics = _decision_metrics(asset, {})
    assert metrics['score_provenance']['matrix_hash'] == canonical_hash(matrix)
    assert metrics['score_provenance']['available'] is True
    assert metrics['score'] == 0


def test_legacy_extra_scoring_rules_cannot_block_or_change_canonical_score():
    from app.services.mtf_config_contract import complete_config
    from test_mtf_complete_json import condition
    row, kw = source()
    raw = complete_config(experimental_preset(), {'atr': {'enabled': True, 'period': 14}})
    raw['rules']['scoring'] = [{'id': 'legacy-score', 'points': 99,
                              'when': {'logic': 'AND', 'conditions': [condition('old-data', 'btc.trend', 'UP', '=')]}}]
    cfg = MTFChartConfig.model_validate(raw)
    result = evaluate('BTC_USDT', setup_frames(), cfg, 28800, .01, None,
                      profile_score=project_score(row, **kw))
    assert result['score']['total'] == row['score']
    assert result['status'] == 'TRIGGERED'
    assert not any('old-data' in v for v in result['vetoes'])

@pytest.mark.asyncio
async def test_profile_score_validates_after_read_not_at_request_start(monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import mtf_profile_score as module
    from app.services.config_service import config_service
    row, kw = source()
    # Decision completed during market fetching, after request start.
    started = NOW - timedelta(seconds=30)
    clock = SimpleNamespace(now=lambda tz: NOW)
    monkeypatch.setattr(module, 'datetime', clock)
    monkeypatch.setattr(config_service, 'get_config', AsyncMock(return_value=kw['score_config']))
    db = SimpleNamespace(execute=AsyncMock(side_effect=[
        SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row)),
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [kw['watchlist']]))]))
    result = await module.load_profile_score(db, user_id='owner', symbol='BTC_USDT',
        profile=kw['profile'], cfg=kw['cfg'], now=started.timestamp())
    assert result['available'] and result['total'] == row['score']
