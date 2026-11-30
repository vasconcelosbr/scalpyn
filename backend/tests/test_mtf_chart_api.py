from unittest.mock import AsyncMock
from uuid import uuid4
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from app.api import mtf_chart
from app.schemas.mtf_chart import MTFChartConfig, experimental_preset


@pytest.mark.asyncio
@pytest.mark.parametrize('stored_time', ['2026-11-16T20:25:00Z', None])
async def test_l3_members_accept_authorization_json_timestamp(monkeypatch, stored_time):
    from types import SimpleNamespace
    from app.api import watchlists
    from app.services import mtf_chart_service
    from app.services.pipeline_live_candidates import LiveL3Contribution, ConsolidatedL3Candidate
    wid, uid, profile_id = uuid4(), uuid4(), uuid4()
    contribution = LiveL3Contribution(uuid4(), wid, profile_id, 'M5', 'AAVE_USDT', 70, 108, stored_time)
    candidate = ConsolidatedL3Candidate('AAVE_USDT', contribution, (contribution,))
    monkeypatch.setattr(watchlists, 'load_live_l3_candidates', AsyncMock(return_value=[candidate]))
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(level='L3')))
    rows = await mtf_chart_service.members(db, uid, str(wid))
    assert rows[0]['symbol'] == 'AAVE_USDT'
    assert rows[0]['price_snapshot_at'] == stored_time
    assert rows[0]['profile_id'] == str(profile_id)


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(mtf_chart.router)
    uid = uuid4()
    app.dependency_overrides[mtf_chart.get_current_user_id] = lambda: uid
    app.dependency_overrides[mtf_chart.get_db] = lambda: object()
    monkeypatch.setattr(mtf_chart.service, 'load_config', AsyncMock(return_value=MTFChartConfig.model_validate(experimental_preset())))
    monkeypatch.setattr(mtf_chart.service, 'members', AsyncMock(return_value=[{'symbol':'BTC_USDT','profile_id':None}]))
    monkeypatch.setattr(mtf_chart.service, 'display_members', AsyncMock(return_value=[{'symbol':'BTC_USDT','profile_id':None}]))
    monkeypatch.setattr(mtf_chart.service, 'latest_evaluations', AsyncMock(return_value={}))
    monkeypatch.setattr(mtf_chart.service, 'chart_data', AsyncMock(return_value={'mode':'SHADOW','operational_effect':False,
        'analysis':{'config_hash':'cfg','engine_version':'mtf_chart_v1'},'frames':{},'as_of':'now'}))
    write = AsyncMock(side_effect=AssertionError('GET attempted a config mutation'))
    monkeypatch.setattr(mtf_chart.config_service, 'update_config', write)
    return TestClient(app), uid, write


def test_get_snapshot_and_chart_read_only(client):
    http, uid, write = client
    assert http.get('/api/mtf/watchlist', params={'watchlist_id':str(uuid4())}).status_code == 200
    response = http.get('/api/mtf/chart', params={'watchlist_id':'l3-consolidated','symbol':'BTC_USDT'})
    assert response.json()['operational_effect'] is False
    assert mtf_chart.service.display_members.await_args.args[1] == uid
    write.assert_not_awaited()


def test_removed_or_foreign_asset_is_not_fetched(client):
    http, _, _ = client
    result = http.get('/api/mtf/chart', params={'watchlist_id':'l3-consolidated','symbol':'OTHER_USDT'})
    assert result.status_code == 404
    mtf_chart.service.chart_data.assert_not_awaited()


def test_cursor_never_bypasses_removed_membership(client):
    http, _, _ = client
    params = {'watchlist_id':'l3-consolidated','symbol':'BTC_USDT'}
    first = http.get('/api/mtf/chart', params=params).json()
    mtf_chart.service.display_members.return_value = []
    mtf_chart.service.chart_data.reset_mock()
    response = http.get('/api/mtf/chart', params={**params,'since':first['cursor']})
    assert response.status_code == 404
    mtf_chart.service.chart_data.assert_not_awaited()


def test_membership_expiring_during_cold_calculation_is_rejected(client):
    http, _, _ = client
    mtf_chart.service.display_members.side_effect = [[{'symbol':'BTC_USDT','profile_id':None}], []]
    assert http.get('/api/mtf/chart', params={'watchlist_id':'l3-consolidated','symbol':'BTC_USDT'}).status_code == 404


def test_missing_config_is_fail_closed(client, monkeypatch):
    http, _, _ = client
    monkeypatch.setattr(mtf_chart.service, 'load_config', AsyncMock(side_effect=ValueError('missing')))
    assert http.get('/api/mtf/watchlist', params={'watchlist_id':'l3-consolidated'}).status_code == 422
    mtf_chart.service.members.assert_not_awaited()


def test_required_config_and_foreign_watchlist_rejected(client, monkeypatch):
    http, _, write = client
    assert http.put('/api/mtf/config', json={'enabled':True}).status_code == 422
    monkeypatch.setattr(mtf_chart.service, 'watchlist_options', AsyncMock(return_value=[{'id':'l3-consolidated'}]))
    config = experimental_preset()
    config['monitored_watchlists'] = [str(uuid4())]
    assert http.put('/api/mtf/config', json=config).status_code == 422
    write.assert_not_awaited()


def test_auth_required_without_overrides():
    app = FastAPI()
    app.include_router(mtf_chart.router)
    assert TestClient(app).get('/api/mtf/bootstrap').status_code in (401,403)


def test_veto_settings_save_through_config_service_with_existing_thresholds(client, monkeypatch):
    http, uid, _ = client
    monkeypatch.setattr(mtf_chart.service, 'watchlist_options', AsyncMock(return_value=[{'id':'l3-consolidated'}]))
    cfg=experimental_preset()
    cfg.update(min_score=0, slippage_pct=.1, atr_period=14)
    cfg['btc_trend_timeframe']='1h'
    cfg['veto_filters']['btc_downtrend']=False
    write=AsyncMock(return_value=cfg)
    monkeypatch.setattr(mtf_chart.config_service,'get_config',AsyncMock(return_value=cfg))
    monkeypatch.setattr(mtf_chart.config_service,'update_config',write)
    response=http.put('/api/mtf/config',json=cfg)
    assert response.status_code==200 and response.json()==cfg
    assert write.await_args.args[1:]==('mtf_analysis',uid,cfg,uid)
    write.reset_mock()
    cfg['veto_filters']['btc_downtrend']='false'
    assert http.put('/api/mtf/config',json=cfg).status_code==422
    write.assert_not_awaited()


def test_consolidated_chart_shares_armed_observation_without_shadow_cap(client, monkeypatch):
    from app.services import l3_armed_observation
    http, uid, write = client
    cfg = mtf_chart.service.load_config.return_value
    items = [{'symbol':f'ASSET_{i}', 'profile_id':'reference',
              'refreshed_at':'2026-11-17T17:55:00+00:00',
              'mtf':{'status':None, 'data_state':'pending'}} for i in range(cfg.max_assets_per_watchlist + 1)]
    items[-1].update(symbol='ETH_USDT', mtf={'status':'ARMED','data_state':'current','observation_id':'same-as-api'})
    analysis = {'status':'ARMED','profile_id':'reference','score':{'total':4},'vetoes':[]}
    pending = [{'symbol':'DATA_PENDING','status':'awaiting_data'}]
    loader = AsyncMock(return_value={'items':items, 'analyses':{'ETH_USDT':analysis},
        'awaiting_data_items':pending,'awaiting_data_count':1,'as_of':'now'})
    monkeypatch.setattr(l3_armed_observation, 'load_l3_armed_display', loader)
    result = http.get('/api/mtf/watchlist',params={'watchlist_id':'l3-consolidated'})
    body = result.json()
    assert result.status_code == 200 and result.headers['cache-control'] == 'private, no-store'
    assert body['total'] == len(items) and len(body['items']) == len(items) and body['limited'] is False
    assert body['items'][-1]['mtf'] == analysis
    assert body['items'][-1]['mtf_observation']['observation_id'] == 'same-as-api'
    assert body['items'][0]['mtf'] is None  # Pending cannot borrow an old Shadow evaluation.
    assert body['awaiting_data_items'] == pending
    assert body['executable'] is body['execution_authority'] is False
    assert loader.await_args.kwargs == {'user_id':uid,'include_analysis':True}
    mtf_chart.service.members.assert_not_awaited()
    mtf_chart.service.latest_evaluations.assert_not_awaited()
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_display_members_include_approved_assets_outside_shadow(monkeypatch):
    from app.services import l3_profile_consolidation
    uid = uuid4()
    items = [{'symbol':'ETH_USDT','profile_id':'reference'}]
    loader = AsyncMock(return_value={'items':items, 'awaiting_data_items':[{'symbol':'PENDING'}]})
    monkeypatch.setattr(l3_profile_consolidation,'load_l3_profile_consolidation',loader)
    internal = AsyncMock(side_effect=AssertionError('Shadow membership must not hide chart assets'))
    monkeypatch.setattr(mtf_chart.service,'members',internal)
    assert await mtf_chart.service.display_members(object(),uid,'l3-consolidated') == items
    assert loader.await_args.kwargs['user_id'] == uid
    internal.assert_not_awaited()
