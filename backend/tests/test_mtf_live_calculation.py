from copy import deepcopy
import asyncio
import time
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest

from app.schemas.mtf_rules import Condition, RuleGroup
from app.services.mtf_chart_engine import evaluate
from app.services.mtf_chart_v3 import calculate_frames
from app.services.mtf_calculation_cache import cache_identity
from app.services.profile_runtime_config import canonical_hash
from test_mtf_forming_preview import fixture


@pytest.mark.parametrize('mutation',['normal','gap','insufficient','corrected','close'])
def test_decision_only_matches_full_visual_engine(mutation):
    cfg,_,now,cutoff,raw,_,_=fixture('v3')
    # Cross-timeframe operands must keep earlier right-hand samples for crossover.
    keys=[k for k,i in cfg.indicators.items() if i.enabled and i.timeframe in ('1h','5m')]
    cfg.rules.armed=RuleGroup(logic='AND',conditions=[Condition(id='cross',label='cross',
        left={'ref':'indicators.'+keys[0]},operator='crosses_above',right={'ref':'indicators.'+keys[-1]})])
    if mutation=='gap': raw['5m'].pop(-3)
    elif mutation=='insufficient': raw['1h']=raw['1h'][-5:]
    elif mutation=='corrected': raw['5m'][-2]['close']+=.05
    elif mutation=='close':
        raw['5m'][-1]['is_closed']=True;cutoff+=300
    full,full_series,full_errors=calculate_frames(raw,cfg,cutoff)
    decision,series,errors=calculate_frames(raw,cfg,cutoff,include_display=False)
    assert errors==full_errors
    assert evaluate('ENA_USDT',decision,cfg,cutoff,.01,'UP',rule_series=series)==evaluate(
        'ENA_USDT',full,cfg,cutoff,.01,'UP',rule_series=full_series)
    for tf in full:
        for field in ('candles','atr','pivots','patterns'):
            assert decision[tf][field]==full[tf][field]


def test_incremental_intrabar_matches_full_recalculation_and_corrected_candle():
    cfg,_,now,cutoff,raw,frames,_=fixture('v3')
    baseline=deepcopy(raw)
    previous=frames
    for target in [('5m',-1),('1h',-1),('4h',-2)]:
        raw[target[0]][target[1]]['close']+=.1
        actual=calculate_frames(raw,cfg,now,forming_at=now,include_display=False,reuse_frames=previous)
        expected=calculate_frames(raw,cfg,now,forming_at=now,include_display=False)
        assert actual==expected
        previous=actual[0]
    assert frames!=previous
    assert baseline['5m'][-1]['close']!=raw['5m'][-1]['close']


def test_shared_cache_closed_content_and_tenant_identity():
    cfg,_,now,cutoff,raw,_,_=fixture('v3');uid=uuid4()
    first=cache_identity(uid,'ENA_USDT',raw,cfg,cutoff,False)
    changed=deepcopy(raw);changed['5m'][-1]['close']+=.1
    assert cache_identity(uid,'ENA_USDT',changed,cfg,cutoff,False)==first
    changed['5m'][-2]['close']+=.1
    assert cache_identity(uid,'ENA_USDT',changed,cfg,cutoff,False)!=first
    assert cache_identity(uuid4(),'ENA_USDT',raw,cfg,cutoff,False)!=first
    assert cache_identity(uid,'OTHER_USDT',raw,cfg,cutoff,False)!=first
    assert cache_identity(uid,'ENA_USDT',raw,cfg,cutoff,True)!=first
    engine=canonical_hash(cfg.engine_dump())
    cfg.live_processing.enabled=True;cfg.live_processing.cache_seconds+=1
    assert canonical_hash(cfg.engine_dump())==engine
    assert cache_identity(uid,'ENA_USDT',raw,cfg,cutoff,False)==first


@pytest.mark.asyncio
async def test_shared_calculation_single_flight_and_failure_recovery(monkeypatch):
    from app.services import mtf_calculation_cache as cache, mtf_chart_v3 as engine
    class Redis:
        def __init__(self): self.values={}
        async def get(self,key): return self.values.get(key)
        async def set(self,key,value,*,nx=False,ex=None):
            if nx and key in self.values: return False
            self.values[key]=value;return True
        async def eval(self,script,n,key,token,*args):
            if self.values.get(key)!=token: return 0
            if "'del'" in script: self.values.pop(key)
            return 1
    redis=Redis()
    monkeypatch.setattr('app.services.redis_client.get_async_redis',AsyncMock(return_value=redis))
    cfg,_,now,cutoff,raw,_,_=fixture('v3');cfg.live_processing.enabled=True
    uid=uuid4();calls=[]
    def calculate(*args,**kwargs):
        calls.append(1);time.sleep(.03);return ({},{},{})
    monkeypatch.setattr(engine,'calculate_frames',calculate)
    results=await asyncio.gather(*(cache.calculate(uid,'ENA_USDT',raw,cfg,cutoff,include_display=False) for _ in range(3)))
    assert len(calls)==1 and all(list(r)==[{},{},{}] for r in results)
    assert not any(k.endswith(':lock') for k in redis.values)
    monkeypatch.setattr(engine,'calculate_frames',lambda *a,**kw: (_ for _ in ()).throw(ValueError('source failure')))
    with pytest.raises(ValueError): await cache.calculate(uid,'OTHER_USDT',raw,cfg,cutoff,include_display=False)
    assert not any(k.endswith(':lock') for k in redis.values)
    monkeypatch.setattr(engine,'calculate_frames',calculate)
    await cache.calculate(uid,'OTHER_USDT',raw,cfg,cutoff,include_display=False)


def test_incremental_closed_window_slide_preserves_full_result():
    cfg,_,now,cutoff,raw,frames,_=fixture('v3')
    raw['5m'][-1]['is_closed']=True
    raw['5m']=raw['5m'][1:]
    assert calculate_frames(raw,cfg,cutoff+300,include_display=False,reuse_frames=frames)==calculate_frames(
        raw,cfg,cutoff+300,include_display=False)
