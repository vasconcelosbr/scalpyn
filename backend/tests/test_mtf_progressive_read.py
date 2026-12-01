from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
import pytest

from app.services import mtf_progressive_read as read, l3_armed_observation as authority
from app.schemas.mtf_chart import MTFChartConfig,experimental_preset
from test_mtf_chart_api import client


@pytest.mark.asyncio
async def test_present_candidate_without_observation_is_pending_and_never_calculates(monkeypatch):
    uid=uuid4()
    db=SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(mappings=lambda:SimpleNamespace(first=lambda:None))))
    cfg=MTFChartConfig.model_validate(experimental_preset())
    monkeypatch.setattr(read.chart,'load_config',AsyncMock(return_value=cfg))
    monkeypatch.setattr(read.chart,'chart_data',AsyncMock(side_effect=AssertionError('read must not calculate')))
    monkeypatch.setattr(authority,'load_l3_armed_display',AsyncMock(return_value={
        'items':[{'symbol':'ENA_USDT','profile_id':'profile'}],'awaiting_data_items':[],'analyses':{},'as_of':'now'}))
    value=await read.evaluation(db,uid,'ENA_USDT')
    assert value['state']=='pending' and value['analysis'] is None
    assert db.execute.call_args.args[1]['uid']==uid
    read.chart.chart_data.assert_not_awaited()


def test_pending_http_read_is_success(client,monkeypatch):
    http,uid,write=client
    monkeypatch.setattr(read,'evaluation',AsyncMock(return_value={'state':'pending','analysis':None}))
    response=http.get('/api/mtf/evaluation',params={'symbol':'ENA_USDT'})
    assert response.status_code==200 and response.json()['state']=='pending'
    assert response.headers['cache-control']=='private, no-store'
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_candles_do_not_compute_visuals_or_preview(monkeypatch):
    cfg=MTFChartConfig.model_validate(experimental_preset())
    db=SimpleNamespace(rollback=AsyncMock())
    monkeypatch.setattr(read.chart,'display_members',AsyncMock(return_value=[{'symbol':'ENA_USDT','profile_id':None}]))
    monkeypatch.setattr(read.chart,'market_candles',AsyncMock(return_value=[]))
    monkeypatch.setattr(read.chart,'pair_price_format',AsyncMock(return_value=None))
    monkeypatch.setattr(read.chart,'chart_data',AsyncMock(side_effect=AssertionError('no evaluation')))
    value=await read.candles(db,uuid4(),'ENA_USDT','l3-consolidated',None,cfg)
    assert 'analysis' not in value and 'forming_preview' not in value
    assert all(not frame['indicators'] for frame in value['frames'].values())
    read.chart.chart_data.assert_not_awaited()
