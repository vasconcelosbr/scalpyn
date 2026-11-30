from copy import deepcopy
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import numpy as np
import pandas as pd
import pytest
from app.services.configurable_exhaustion import default_exhaustion, evaluate_exhaustion, validate_exhaustion
from app.services.entry_risk_features import calculate_legacy_entry_exhaustion
from app.services.exhaustion_runtime import install_exhaustion
from app.services.l3_authorization_contract_v3 import build_feature_registry
from app.services.score_catalog import catalog, validate_rules

NOW=datetime(2026,11,30,15,tzinfo=timezone.utc)


def candles(seed=1, n=90):
    rng=np.random.default_rng(seed);close=100+np.cumsum(rng.normal(0,.8,n))
    return pd.DataFrame({'time':[NOW-timedelta(minutes=5*(n-i)) for i in range(n)],'open':close,'close':close,'high':close+rng.uniform(.1,2,n),'low':close-rng.uniform(.1,2,n),'volume':rng.uniform(1,100,n)})


@pytest.mark.parametrize('seed',range(20))
@pytest.mark.parametrize('period',[7,14,21])
def test_migrated_formula_exact_legacy_parity(seed,period):
    frame=candles(seed);cfg=default_exhaustion(period)
    result=evaluate_exhaustion(cfg,candles={'5m':frame},resolve=lambda _:None,evaluated_at=NOW)
    assert result['score']==calculate_legacy_entry_exhaustion(frame,atr_period=period)['score']
    assert result['config_snapshot']==cfg
    assert result['status']=='VALID'
    operand=result['components'][0]['operand']
    assert pd.Timestamp(operand['source_timestamp'])==pd.Timestamp(frame.iloc[-1]['time'])+pd.Timedelta(minutes=5)
    assert operand['source_timestamp_semantics']=='CANDLE_CLOSE_TIME'


def test_legacy_zero_ranges_and_insufficient_candles():
    df=candles();df['high']=df.close;df['low']=df.close
    cfg=default_exhaustion()
    result=evaluate_exhaustion(cfg,candles={'5m':df},resolve=lambda _:None,evaluated_at=NOW)
    assert result['score']==calculate_legacy_entry_exhaustion(df)['score']
    assert next(c for c in result['components'] if c['id']=='candle_expansion_ratio')['fallback_used']
    assert evaluate_exhaustion(cfg,candles={'5m':df.tail(10)},resolve=lambda _:None,evaluated_at=NOW)['score'] is None
    df.loc[df.index[-1],'close']=float('nan')
    assert evaluate_exhaustion(cfg,candles={'5m':df},resolve=lambda _:None,evaluated_at=NOW)['score'] is None


def custom():
    cfg=default_exhaustion();c=cfg['components'][0];cfg['components']=[c]
    c.update(mode='rules',missing_policy='unavailable',rules=[dict(id='r',indicator='rsi',operator='between',min=40,max=60,points=80)])
    c['source'].update(kind='indicator',indicator='rsi',period=14)
    return cfg


def test_custom_boundaries_missing_disabled_and_frozen_config():
    cfg=custom();saved=deepcopy(cfg)
    for raw,expected in [(39,0),(40,80),(60,80),(61,0),(None,None)]:
        out=evaluate_exhaustion(cfg,candles={},resolve=lambda _:{'value':raw},evaluated_at=NOW)
        assert out['score']==expected
    assert cfg==saved
    frozen=evaluate_exhaustion(cfg,candles={},resolve=lambda _:{'value':50},evaluated_at=NOW)
    cfg['components'][0]['rules'][0]['points']=10
    assert frozen['config_snapshot']['components'][0]['rules'][0]['points']==80
    cfg['components'][0]['enabled']=False
    with pytest.raises(ValueError,match='ENABLED_COMPONENT'):validate_exhaustion(cfg)


def test_comparison_and_circular_dependencies():
    cfg=custom();c=cfg['components'][0];c['source']['indicator']='price';c['rules']=[dict(indicator='price',operator='>',value='ema50',points=75)]
    result=evaluate_exhaustion(cfg,candles={},resolve=lambda s:{'value': {'price':100,'ema50':90}[s['indicator']]},evaluated_at=NOW)
    assert result['score']==75
    c['rules'][0]['value']='score'
    with pytest.raises(ValueError):validate_exhaustion(cfg)
    c['source']['indicator']='entry_exhaustion_score'
    with pytest.raises(ValueError):validate_exhaustion(cfg)


def test_user_isolation_and_authoritative_candidate():
    result=evaluate_exhaustion(default_exhaustion(),candles={'5m':candles()},resolve=lambda _:None,evaluated_at=NOW)
    old=dict(indicator='entry_exhaustion_score',actual=99,source='ohlcv',timeframe='5m',source_provider='gate.io',source_timestamp=NOW.isoformat())
    asset={'symbol':'TEST_USDT','indicators':{'entry_exhaustion_score':99},'_merged_indicators':SimpleNamespace(candidates=[old])}
    a=install_exhaustion(asset,result,'user-a')
    b=install_exhaustion(asset,{**result,'score':10},'user-b')
    assert asset['indicators']['entry_exhaustion_score']==99
    assert a['entry_exhaustion_score']==result['score'] and b['entry_exhaustion_score']==10
    registry=build_feature_registry(a,evaluated_at=NOW)
    values=[r for r in registry if r['indicator']=='entry_exhaustion_score']
    assert len(values)==1 and values[0]['actual']==result['score']


def test_catalog_and_invalid_rules():
    data=catalog({'adx':{'period':17}})
    assert {'price','market_cap','ema50','rsi','psar_trend'}<={r['id'] for r in data['indicators']}
    assert next(r for r in data['indicators'] if r['id']=='di_trend')['calculation']['period']==17
    for rule in data['examples']:validate_rules([rule])
    for rule in [dict(indicator='rsi',operator='is_true',points=2),dict(indicator='rsi',operator='between',min=60,max=20,points=2),dict(indicator='psar_trend',operator='==',value='unknown',points=2)]:
        with pytest.raises(ValueError):validate_rules([rule])
    cfg=default_exhaustion();cfg['classifications'][1]['min']=49
    with pytest.raises(ValueError,match='CLASSIFICATION'):validate_exhaustion(cfg)
