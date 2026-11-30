from copy import deepcopy
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.configurable_exhaustion import default_exhaustion, evaluate_exhaustion
from app.services.exhaustion_runtime import prepare_user_exhaustion, install_exhaustion
from app.services.score_catalog import validate_rules
from app.services.pipeline_rejections import evaluate_rejections
from app.services.block_engine import BlockEngine

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def custom():
    cfg=default_exhaustion()
    cfg['components']=cfg['components'][:1]
    cfg['components'][0].update(mode='rules',missing_policy='unavailable',rules=[dict(id='r',indicator='rsi',operator='>=',value=60,points=80)])
    cfg['components'][0]['source'].update(kind='indicator',indicator='rsi',period=14)
    return cfg


@pytest.mark.asyncio
@pytest.mark.parametrize('age,period,value,expected',[(30,14,65,80),(30,14,59,0),(900,14,65,None),(30,7,65,None),(30,14,None,None)])
async def test_runtime_exact_identity_and_freshness(monkeypatch,age,period,value,expected):
    from app.services import indicators_provider
    candidate=dict(indicator='rsi',timeframe='5m',period=period,actual=value,source='ohlcv',source_provider='gate.io',
                   source_timestamp=NOW-timedelta(seconds=age),computed_at=NOW,available_at=NOW,candle_closed=True,parameters={})
    loader=AsyncMock(return_value={'TEST_USDT':SimpleNamespace(candidates=[candidate])})
    monkeypatch.setattr(indicators_provider,'get_timeframe_indicators',loader)
    db=SimpleNamespace(execute=AsyncMock())
    assets=await prepare_user_exhaustion(db,[{'symbol':'TEST_USDT'}],custom(),'alice',evaluated_at=NOW)
    assert assets[0]['entry_exhaustion_score']==expected
    assert assets[0]['_entry_exhaustion']['user_id']=='alice'
    assert loader.await_count==1
    db.execute.assert_not_awaited() # Indicator-only composition does not reload candles.


def test_preserve_unchanged_legacy_rule_but_reject_new_invalid_references():
    old=dict(id='existing',indicator='macd',operator='>',value='macd_signal',points=5,category='momentum')
    validate_rules([old],existing_rules=[deepcopy(old)])
    with pytest.raises(ValueError):validate_rules([old])
    with pytest.raises(ValueError):validate_rules([{**old,'points':10}],existing_rules=[old])
    validate_rules([{**old,'value':'macd_signal_line'}])


def test_configured_index_reaches_existing_block_and_frozen_watchlist_snapshot():
    cfg=custom()
    contract=evaluate_exhaustion(cfg,candles={},resolve=lambda _:{'value':65,'source_timestamp':NOW.isoformat()},evaluated_at=NOW)
    asset=install_exhaustion({'symbol':'TEST_USDT','indicators':{}},contract,'alice')
    condition=dict(indicator='entry_exhaustion_score',type='threshold',operator='>=',value=60,source='ohlcv',timeframe='5m',period=None,max_age_seconds=360,source_provider='gate.io',provider_policy_id='spot_gate_closed_ohlcv_v1',candle_policy='CLOSED_ONLY')
    profile={'block_rules':{'blocks':[{'id':'exhaustion','name':'Exhaustion','logic':'AND','conditions':[condition]}]}}
    assert BlockEngine(profile['block_rules']).evaluate(asset)['blocked']
    passed,rejected=evaluate_rejections([asset],profile_config=profile,stage='L2',profile_id='profile')
    assert not passed and rejected
    assert rejected[0]['analysis_snapshot']['entry_exhaustion']['score']==80
    assert rejected[0]['analysis_snapshot']['current_values']['entry_exhaustion_score']==80
    from app.services.l3_authorization_contract_v3 import build_authorization_contract
    final=build_authorization_contract(asset=asset,profile_config=profile,legacy_decision='BLOCK',evaluated_at=NOW,
        profile_id='fixture',profile_name='fixture',profile_version=NOW)
    assert final['block_rules_audit']['blocked'] is True


@pytest.mark.asyncio
async def test_snapshot_metadata_resolves_without_inventing_clock(monkeypatch):
    from app.services import indicators_provider
    monkeypatch.setattr(indicators_provider,'get_timeframe_indicators',AsyncMock(return_value={}))
    cfg=custom();c=cfg['components'][0]
    c['source'].update(indicator='price',period=None)
    c['rules']=[dict(id='price',indicator='price',operator='>',value=10,points=90)]
    assets=[{'symbol':'FRESH_USDT','price':11,'_price_source_at':NOW},{'symbol':'NO_CLOCK_USDT','price':11}]
    result=await prepare_user_exhaustion(None,assets,cfg,'alice',evaluated_at=NOW)
    assert [a['entry_exhaustion_score'] for a in result]==[90,None]


@pytest.mark.asyncio
async def test_shadow_capture_retains_frozen_formula_after_decision_retention(monkeypatch):
    from app.services import entry_risk_capture_service as capture
    frozen={'score':83,'config_hash':'frozen-at-entry','config_snapshot':custom()}
    row=dict(user_id='alice',entry_timestamp=NOW,symbol='TEST_USDT',exchange='gate.io',
             config_snapshot={'entry_exhaustion':deepcopy(frozen)},features_snapshot={'entry_exhaustion_score':83},
             entry_risk_features_json={'contract_status':{'status':'ERROR'}},decision_metrics=None)
    results=[SimpleNamespace(scalar_one_or_none=lambda:None),SimpleNamespace(mappings=lambda:SimpleNamespace(all=lambda:[])),SimpleNamespace(mappings=lambda:SimpleNamespace(first=lambda:None))]
    db=SimpleNamespace(execute=AsyncMock(side_effect=results))
    monkeypatch.setattr(capture,'build_entry_risk_contract',lambda **kw:{'legacy':{'entry_exhaustion_score':12},'contract_status':{'status':'PARTIAL'}})
    result=await capture._capture_one(db,row)
    assert result['configured_exhaustion']==frozen
    assert result['legacy']['entry_exhaustion_score']==12
    assert 'snapshot_delta' not in result['legacy']
