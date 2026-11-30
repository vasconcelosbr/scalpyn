from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.services.configurable_exhaustion import default_exhaustion
from app.services.config_service import ConfigService


@pytest.mark.asyncio
async def test_legacy_import_preserves_exhaustion_and_invalidates_user_cache():
    uid=uuid4();cfg=default_exhaustion()
    profile=SimpleNamespace(id=uuid4(),config_json={'entry_exhaustion':cfg,'scoring_rules':[]})
    db=SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda:SimpleNamespace(first=lambda:profile))),flush=AsyncMock(),commit=AsyncMock(),add=Mock())
    service=ConfigService();service.redis=SimpleNamespace(delete=AsyncMock())
    result=await service.update_config(db,'score',uid,{'scoring_rules':[]},uid)
    assert result['entry_exhaustion']==cfg
    service.redis.delete.assert_awaited_once_with(service._get_cache_key('score',uid))
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_preview_uses_read_only_transaction_same_cutoff_and_user_scope(monkeypatch):
    from app.api import score_capabilities as api
    from app.services import canonical_indicator_config,exhaustion_runtime,indicators_provider
    uid=uuid4();cfg=default_exhaustion();calls=[]
    decision=SimpleNamespace(symbol='TEST_USDT',metrics={},strategy='spot')
    db=SimpleNamespace(execute=AsyncMock(side_effect=[None,SimpleNamespace(scalar_one_or_none=lambda:decision)]))
    monkeypatch.setattr(api.config_service,'get_config',AsyncMock(return_value={'entry_exhaustion':cfg}))
    monkeypatch.setattr(canonical_indicator_config,'load_canonical_indicator_config',AsyncMock(return_value=({'atr':{'period':14}},{})))
    monkeypatch.setattr(indicators_provider,'get_merged_indicators',AsyncMock(return_value={}))
    async def prepared(db,assets,config,user_id,**kwargs):
        calls.append((deepcopy(config),user_id,kwargs['evaluated_at']))
        return [{'_entry_exhaustion':{'score':50,'config_snapshot':config}}]
    monkeypatch.setattr(exhaustion_runtime,'prepare_user_exhaustion',prepared)
    result=await api.exhaustion_preview({'config':cfg,'symbol':'TEST_USDT'},db=db,user_id=uid)
    assert 'READ ONLY' in str(db.execute.await_args_list[0].args[0])
    query=db.execute.await_args_list[1].args[0]
    assert uid in query.compile().params.values()
    assert calls[0][1:]==calls[1][1:]
    assert result['read_only'] and result['saved']==result['draft']
