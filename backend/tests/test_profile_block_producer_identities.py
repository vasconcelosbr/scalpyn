from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest
from app.services.block_condition_timeframe import block_condition_data
from app.services.block_engine import BlockEngine
from app.services.score_catalog import catalog
from app.services.profile_indicator_contract import validate_profile_execution_structure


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
