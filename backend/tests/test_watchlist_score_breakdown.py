from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.services.robust_indicators.envelope import wrap_indicator
from app.services.robust_indicators.score import calculate_score_with_confidence
from app.services.watchlist_score_breakdown import project_score_breakdown

NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def envelopes(values):
    return {k: wrap_indicator(k, v, 'gate_candles', timestamp=NOW, now=NOW) for k, v in values.items()}


def test_frozen_breakdown_reconciles_exact_total_with_missing_and_unmatched_rules():
    rules = [dict(id='rsi', indicator='rsi', operator='between', min=40, max=60, points=69),
             dict(id='adx', indicator='adx', operator='>', value=20, points=36),
             dict(id='price', indicator='price', operator='>', value=10, points=20),
             dict(id='zero', indicator='volume', operator='>', value=0, points=0)]
    values = envelopes({'rsi': 55.2, 'adx': 19, 'volume': 0})
    result = calculate_score_with_confidence(values, rules)
    calc = result.calculation
    assert result.score == 55.2
    assert calc['earned_points'] == 69 and calc['possible_points'] == 125
    assert sum(r['awarded_points'] for r in calc['rules']) == calc['earned_points']
    assert sum(r['possible_points'] for r in calc['rules']) == calc['possible_points']
    assert [r['status'] for r in calc['rules']] == ['MATCHED', 'NOT_MATCHED', 'DATA_UNAVAILABLE', 'IGNORED_NON_POSITIVE_POINTS']
    rules[0]['points'] = 999
    values['rsi'].value = 1
    assert calc['rules'][0]['rule']['points'] == 69 and calc['rules'][0]['actual'] == 55.2


def test_comparison_operands_and_zero_values_are_frozen_and_json_safe():
    rules = [dict(id='ema', indicator='ema50', operator='>', value='ema200', points=10),
             dict(id='di', indicator='di_trend', operator='di+>di-', points=10),
             dict(id='zero', indicator='price', operator='==', value=0, points=10),
             dict(id='missing', indicator='rsi', operator='>', value=30, points=10)]
    result = calculate_score_with_confidence(envelopes({'ema50': 2, 'ema200': 1, 'di_plus': 30, 'di_minus': 20, 'price': 0, 'rsi': float('nan')}), rules)
    rows = result.calculation['rules']
    assert rows[0]['operands']['ema200']['value'] == 1
    assert rows[1]['operands']['di_plus']['value'] == 30 and rows[1]['operands']['di_minus']['value'] == 20
    assert rows[2]['actual'] == 0 and rows[2]['matched']
    assert rows[3]['actual'] is None and rows[3]['status'] == 'DATA_UNAVAILABLE'
    json.dumps(result.to_dict(), allow_nan=False)
    assert result.score == 75


def test_score_projection_never_rebuilds_history_and_detects_different_total():
    calc = calculate_score_with_confidence(envelopes({'price': 1}), [dict(id='p', indicator='price', operator='>', value=0, points=1)]).calculation
    row = {'id': 123, 'score': 100, 'evaluated_at': NOW.isoformat(), 'score_provenance': {'matrix_hash': 'old-matrix', 'calculation': calc}}
    result = project_score_breakdown(row)
    assert result['status'] == 'COMPLETE' and result['matrix_hash'] == 'old-matrix'
    result['calculation']['rules'][0]['rule']['value'] = 99
    assert calc['rules'][0]['rule']['value'] == 0
    row['score'] = 55.2
    assert project_score_breakdown(row)['status'] == 'TOTAL_DIFFERS'
    del row['score_provenance']['calculation']
    assert project_score_breakdown(row)['status'] == 'NOT_RECORDED'
    assert project_score_breakdown(None)['calculation'] is None


@pytest.mark.asyncio
async def test_all_watchlist_statuses_keep_the_same_frozen_score_evidence(monkeypatch):
    from app.api.watchlists import _profile_display_payload
    from app.services import profile_display_status
    evidence = {'status': 'COMPLETE', 'calculation': {'total': 55.2, 'rules': []}}
    rows = [{'symbol': status, 'status': status, 'trace': [], 'evaluated_at': NOW.isoformat(), 'alpha_score': 55.2,
             'current_price': 1, 'decision_id': i, 'data_reasons': [], 'score_breakdown': evidence}
            for i, status in enumerate(['approved', 'rejected', 'awaiting_data'])]
    monkeypatch.setattr(profile_display_status, 'load_profile_display_rows', AsyncMock(return_value=rows))
    result = await _profile_display_payload(SimpleNamespace(id='w', profile_id='p'), 'u', None, {})
    for group in ['approved_items', 'items', 'awaiting_data_items']:
        assert result[group][0]['score_breakdown'] == evidence
        assert result[group][0]['alpha_score'] == 55.2
        assert result[group][0]['executable'] is False

@pytest.mark.asyncio
async def test_pipeline_freezes_calculation_in_the_persisted_decision_metrics():
    from app.tasks.pipeline_scan import _apply_robust_authoritative_scoring, _decision_metrics
    config = {'scoring_rules': [dict(id='price', indicator='price', operator='>', value=0, points=69), dict(id='missing', indicator='rsi', operator='>', value=70, points=56)]}
    asset = {'symbol':'TEST_USDT', 'price':1, 'indicators':{'price':1}}
    await _apply_robust_authoritative_scoring([asset],score_config=config,is_futures=False,emit_metrics=False)
    metrics = _decision_metrics(asset,{})
    assert metrics['score']==55.2
    assert metrics['score_provenance']['calculation']['total']==55.2
    assert metrics['score_provenance']['calculation']['rules'][0]['operands']['price']['value']==1
    config['scoring_rules'][0]['points']=900
    assert metrics['score_provenance']['calculation']['earned_points']==69
