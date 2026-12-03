from copy import deepcopy

import pytest

from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
from app.services.mtf_config_contract import complete_config
from app.services.mtf_chart_engine import evaluate
from app.services.profile_runtime_config import canonical_hash
from test_mtf_chart_engine import setup_frames


def config(**overrides):
    return MTFChartConfig.model_validate({**experimental_preset(), **overrides})


def test_asset_veto_timeframes_are_independent_from_structure_and_each_other():
    frames = setup_frames()
    frames['1h']['pivots'] = [dict(p, price=price, label=label) for p, price, label in zip(
        frames['4h']['pivots'], [90, 110, 85, 100], ['L', 'H', 'LL', 'LH'])]
    frames['5m']['pivots'] = []  # Existing classifier's RANGE semantics.
    cfg = config(asset_downtrend_timeframe='1h', asset_range_timeframe='5m')
    result = evaluate('ALT_USDT', frames, cfg, 28800, .01, 'UP')
    assert {'SPOT_NOT_BUYING', 'TREND_RANGE'} <= set(result['vetoes'])
    assert result['context_4h']['trend'] == 'UP'
    checks = {r['id']: r for r in result['trigger_diagnostics']['checks']}
    for key, tf, actual in [('asset_downtrend', '1h', 'DOWN'), ('asset_range', '5m', 'RANGE')]:
        assert checks[key]['timeframe'] == tf
        assert checks[key]['actual'] == actual
        assert checks[key]['explanation']['timeframes'] == [tf]
        assert checks[key]['explanation']['parameters']['effective_timeframe'] == tf
    cfg.asset_downtrend_timeframe = '4h'
    cfg.asset_range_timeframe = '4h'
    changed = evaluate('ALT_USDT', frames, cfg, 28800, .01, 'UP')
    assert not {'SPOT_NOT_BUYING', 'TREND_RANGE'} & set(changed['vetoes'])
    assert changed['score']['raw'] == result['score']['raw']
    assert changed['score']['components'] == result['score']['components']
    assert changed['context_4h'] == result['context_4h']
    assert changed['operational_effect'] is False


@pytest.mark.parametrize('version', ['legacy', 'v3'])
def test_default_identity_and_frozen_config_remain_compatible(version):
    raw = experimental_preset()
    if version == 'v3':
        raw = complete_config(raw, {'atr': {'enabled': True, 'period': 14}})
    cfg = MTFChartConfig.model_validate(raw)
    original = cfg.engine_dump()
    assert 'asset_downtrend_timeframe' not in original
    assert 'asset_range_timeframe' not in original
    frozen = cfg.model_dump()
    cfg.asset_downtrend_timeframe = '1h'
    assert canonical_hash(cfg.engine_dump()) != canonical_hash(original)
    assert MTFChartConfig.model_validate(frozen).engine_dump() == original
    assert cfg.asset_veto_timeframe('asset_range') == cfg.stage('structure')


def test_selected_veto_requires_valid_data_only_when_enabled():
    raw = complete_config(experimental_preset(), {'atr': {'enabled': True, 'period': 14}})
    raw['asset_downtrend_timeframe'] = '15m'
    with pytest.raises(ValueError, match='ASSET_VETO_TIMEFRAME_NOT_CONFIGURED'):
        MTFChartConfig.model_validate(raw)
    raw['candle_limits']['15m'] = raw['candle_limits']['4h']
    source = raw['frame_atr']['4h']
    raw['indicators']['atr_15m'] = {**deepcopy(raw['indicators'][source]), 'timeframe': '15m'}
    raw['frame_atr']['15m'] = 'atr_15m'
    if raw.get('presentation'):
        raw['presentation']['visible_candles']['15m'] = raw['presentation']['visible_candles']['4h']
    cfg = MTFChartConfig.model_validate(raw)
    frames = setup_frames()
    result = evaluate('ALT_USDT', frames, cfg, 28800, .01, 'UP')
    assert 'DATA_MISSING:15m' in result['vetoes']
    check = next(r for r in result['trigger_diagnostics']['checks'] if r['id'] == 'asset_downtrend')
    assert check['actual'] is None and check['timeframe'] == '15m'
    frames['15m'] = deepcopy(frames['4h'])
    frames['15m']['candles'][-1]['time'] = 27900
    for p, price, label in zip(frames['15m']['pivots'], [90,110,85,100], ['L','H','LL','LH']):
        p.update(price=price,label=label)
    available = evaluate('ALT_USDT', frames, cfg, 28800, .01, 'UP')
    assert 'SPOT_NOT_BUYING' in available['vetoes']
    frames.pop('15m')
    cfg.veto_filters.asset_downtrend = False
    assert 'DATA_MISSING:15m' not in evaluate('ALT_USDT', frames, cfg, 28800, .01, 'UP')['vetoes']
