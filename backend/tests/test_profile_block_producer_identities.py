from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest
from app.services.block_condition_timeframe import block_condition_data
from app.services.block_engine import BlockEngine
from app.services.score_catalog import catalog
from app.services.profile_indicator_contract import validate_profile_execution_structure


@pytest.mark.parametrize('timeframe', ['15m', '1h'])
@pytest.mark.parametrize('indicator,settings,expected', [
    ('rsi', {'rsi': {'enabled': True, 'period': 14, 'periods': [6]}},
     {'period': 14, 'parameters': {}}),
    ('di_trend', {'adx': {'enabled': True, 'period': 10}},
     {'period': 10, 'parameters': {}}),
    ('rvol_strict', {'rvol_strict': {'enabled': True, 'lookback': 27}},
     {'period': 27, 'parameters': {'baseline': 'previous_candles_excluding_current'}}),
])
def test_mtf_producer_identity_matches_profile_contract(timeframe, indicator, settings, expected):
    from app.tasks.compute_mtf_indicators import _governed_envelopes
    from app.services.l3_authorization_contract_v3 import (
        _identity_mismatch_reasons, _expected_identity, _matches_identity,
    )
    now = datetime.now(timezone.utc)
    payload = _governed_envelopes(
        {indicator: False if indicator == 'di_trend' else 42.0},
        timeframe=timeframe, source_timestamp=now, source_provider='gate.io',
        config=settings, config_identity={}, computed_at=now,
        capture_contract_version='fixture', source_ingested_at=now,
    )[indicator]
    assert {key: payload[key] for key in expected} == expected
    reference = dict(indicator=indicator, source='ohlcv', timeframe=timeframe,
                     source_provider='gate.io', provider_policy_id='spot_gate_closed_ohlcv_v1',
                     candle_policy='CLOSED_ONLY', **expected)
    scope = {'exchange': 'gate_io', 'market_type': 'spot', 'normalized_symbol': 'TEST_USDT'}
    candidate = dict(payload, indicator=indicator, source='ohlcv', market_scope=scope)
    assert _matches_identity(candidate, _expected_identity(reference, scope), reference['provider_policy_id'])
    # A genuinely different calculation must still be rejected.
    reference['period'] += 1
    assert _identity_mismatch_reasons(_expected_identity(reference, scope), reference['provider_policy_id'], [candidate]) == ['PERIOD_MISMATCH']


def rule(indicator, value, **identity):
    return dict(id=indicator, indicator=indicator, type='threshold', operator='<', value=value, max_age_seconds=120, **identity)


def test_catalog_uses_actual_producer_identity_and_configured_rvol_period():
    rows={r['id']:r for r in catalog({'rvol_strict':{'lookback':27}})['indicators']}
    assert rows['rvol_strict']['calculation']=={'period':27,'parameters':{'baseline':'previous_candles_excluding_current'}}
    assert rows['orderbook_depth_usdt']['profile_identity']=={'source':'live_order_book','source_provider':'gate','provider_policy_id':'observed_order_book_v1','snapshot':True}
    assert rows['liquidity_score']['profile_identity']['source_provider']=='robust_score'


@pytest.mark.parametrize('value,blocked', [(0,True),(49.9,True),(50,False),(100,False)])
def test_liquidity_component_zero_and_boundaries(value,blocked):
    cond=rule('liquidity_score',50,source='decision_context',source_provider='robust_score',provider_policy_id='spot_decision_context_v1')
    asset={'symbol':'TEST_USDT','liquidity_score':999,'_score_components':{'component_fields':{'liquidity_score':value}}}
    assert block_condition_data(cond,asset)['liquidity_score']==value
    assert BlockEngine({'blocks':[{'id':'q','enabled':True,'conditions':[cond]}]}).evaluate(asset)['blocked'] is blocked


@pytest.mark.parametrize('value,age,provider,expected',[(19999,1,'gate',19999),(20000,1,'gate',20000),(0,1,'gate',0),(20001,121,'gate',None),(20001,1,'binance',None)])
def test_book_exact_snapshot_freshness_and_no_flat_fallback(value,age,provider,expected):
    cond=rule('orderbook_depth_usdt',20000,source='live_order_book',source_provider='gate',provider_policy_id='observed_order_book_v1',snapshot=True)
    at=datetime.now(timezone.utc)-timedelta(seconds=age)
    asset={'symbol':'TEST_USDT','orderbook_depth_usdt':999999,'_merged_indicators':SimpleNamespace(candidates=[{
        'indicator':'orderbook_depth_usdt','actual':value,'source':'live_order_book','source_provider':provider,
        'provider_policy_id':'observed_order_book_v1','snapshot':True,'source_timestamp':at,'computed_at':at,'available_at':at,
    }])}
    assert block_condition_data(cond,asset)['orderbook_depth_usdt']==expected
    asset['_merged_indicators']=SimpleNamespace(candidates=[])
    assert block_condition_data(cond,asset)['orderbook_depth_usdt'] is None


def test_strict_rvol_is_importable_and_blocked_on_exact_closed_series():
    cond=rule('rvol_strict',0.5,source='ohlcv',source_provider='gate.io',provider_policy_id='spot_gate_closed_ohlcv_v1',timeframe='5m',period=20,candle_policy='CLOSED_ONLY',parameters={'baseline':'previous_candles_excluding_current'})
    config={'block_rules':{'blocks':[{'id':'rvol','conditions':[cond]}]}}
    assert validate_profile_execution_structure(config)==[]
    now=datetime.now(timezone.utc)
    asset={'symbol':'TEST_USDT','rvol_strict':999,'_merged_indicators':SimpleNamespace(candidates=[{
        **cond,'actual':0.49,'computed_at':now,'source_timestamp':now,'age_seconds':0,'candle_closed':True}])}
    assert BlockEngine(config['block_rules']).evaluate(asset)['blocked'] is True

@pytest.mark.asyncio
async def test_declared_book_fetches_real_gate_snapshot_once_and_preserves_other_sources(monkeypatch):
    from app.services import profile_book_inputs as inputs
    from app.services.block_condition_timeframe import prepare_block_candle_inputs
    from unittest.mock import AsyncMock
    now=datetime.now(timezone.utc).isoformat()
    config=AsyncMock(return_value=({'market_data_fallback':{'orderbook_depth_levels':5}},{}))
    fetch=AsyncMock(return_value={'bids':[['10','2']],'asks':[['11','3']], '_observed_at':now})
    monkeypatch.setattr(inputs,'load_canonical_indicator_config',config)
    monkeypatch.setattr(inputs.market_data_service,'fetch_raw_orderbook',fetch)
    cond=rule('orderbook_depth_usdt',20000,source='live_order_book',source_provider='gate',provider_policy_id='observed_order_book_v1',snapshot=True)
    profile={'block_rules':{'blocks':[{'conditions':[cond]}]}}
    asset={'symbol':'TEST_USDT','orderbook_depth_usdt':999999,'_l3_live_order_book_snapshot':{'values':{'spread_pct':0.1}}}
    prepared=await prepare_block_candle_inputs(object(),[asset],profile)
    assert asset.get('_profile_book_candidates') is None
    assert prepared[0]['_l3_live_order_book_snapshot']==asset['_l3_live_order_book_snapshot']
    assert block_condition_data(cond,prepared[0])['orderbook_depth_usdt']==53
    assert prepared[0]['_profile_book_candidates'][0]['source_timestamp']==now
    fetch.assert_awaited_once_with('TEST_USDT',limit=5)
    assert await prepare_block_candle_inputs(object(),prepared,profile)==prepared
    assert fetch.await_count==1
    assert await inputs.prepare_profile_book_inputs(object(),[asset],{'block_rules':{'blocks':[]}})==[asset]
    assert fetch.await_count==1


@pytest.mark.asyncio
async def test_declared_book_failure_never_relabels_candle_metadata(monkeypatch):
    from app.services import profile_book_inputs as inputs
    from unittest.mock import AsyncMock
    monkeypatch.setattr(inputs,'load_canonical_indicator_config',AsyncMock(return_value=({'market_data_fallback':{'orderbook_depth_levels':5}},{})))
    monkeypatch.setattr(inputs.market_data_service,'fetch_raw_orderbook',AsyncMock(return_value=None))
    cond=rule('orderbook_depth_usdt',20000,source='live_order_book',source_provider='gate',provider_policy_id='observed_order_book_v1',snapshot=True)
    asset={'symbol':'TEST_USDT','orderbook_depth_usdt':999999}
    prepared=await inputs.prepare_profile_book_inputs(object(),[asset],{'block_rules':{'blocks':[{'conditions':[cond]}]}})
    assert block_condition_data(cond,prepared[0])['orderbook_depth_usdt'] is None
