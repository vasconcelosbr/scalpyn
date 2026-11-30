from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import mtf_chart
from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
from app.schemas.mtf_rules import CATALOG, CONTEXT_FIELDS, Operand, operand_kind
from app.services.mtf_config_contract import catalog, complete_config
from app.services.mtf_rules_engine import evaluate_group


def test_catalog_covers_every_supported_parameter_and_context():
    meta = catalog()['editor']
    assert set(meta['parameters']) == set(CATALOG)
    for family, spec in CATALOG.items():
        assert set(meta['parameters'][family]) == set(spec['parameters'])
    assert set(meta['contexts']) == CONTEXT_FIELDS
    for ref, data in meta['contexts'].items():
        assert data['kind'] == operand_kind(Operand(ref=ref))


def test_roundtrip_preserves_engine_and_unavailable_or_semantics():
    raw = complete_config(experimental_preset(), {'atr': {'enabled': True, 'period': 14}})
    raw['rules']['armed'] = {'logic': 'OR', 'conditions': [
        dict(id='near', label='Proximidade', enabled=True, left={'ref': 'zone.near'}, operator='=', right={'value': True}),
        {'logic': 'AND', 'conditions': [dict(id='force', label='Força', enabled=True,
            left={'ref': 'structure.force'}, operator='=', right={'value': True})]}]}
    cfg = MTFChartConfig.model_validate(raw)
    reopened = MTFChartConfig.model_validate_json(cfg.model_dump_json())
    assert cfg.engine_dump() == reopened.engine_dump()
    assert evaluate_group(cfg.rules.armed, {'zone': {'near': True}, 'structure': {'force': False}}, {}, 100)[0] == 'PASS'
    assert evaluate_group(cfg.rules.armed, {'zone': {'near': True}}, {}, 100)[0] == 'UNAVAILABLE'
    assert evaluate_group(reopened.rules.armed, {'zone': {'near': True}}, {}, 100) == evaluate_group(cfg.rules.armed, {'zone': {'near': True}}, {}, 100)


@pytest.fixture
def client(monkeypatch):
    app = FastAPI(); app.include_router(mtf_chart.router)
    uid = uuid4()
    app.dependency_overrides[mtf_chart.get_current_user_id] = lambda: uid
    app.dependency_overrides[mtf_chart.get_db] = lambda: object()
    cfg = complete_config(experimental_preset(), {'atr': {'enabled': True, 'period': 14}})
    monkeypatch.setattr(mtf_chart.service, 'watchlist_options', AsyncMock(return_value=[{'id': w} for w in set(cfg['monitored_watchlists']+[cfg['default_watchlist']])]))
    monkeypatch.setattr(mtf_chart.service, 'display_members', AsyncMock(return_value=[{'symbol': 'ASTER_USDT', 'profile_id': 'owned-profile'}]))
    read = AsyncMock(return_value={'analysis': {'status': 'NO_TRADE'}, 'as_of': 'now'})
    monkeypatch.setattr(mtf_chart.service, 'chart_data', read)
    write = AsyncMock(side_effect=AssertionError('Draft must not write'))
    monkeypatch.setattr(mtf_chart.config_service, 'update_config', write)
    monkeypatch.setattr(mtf_chart.service, 'persist_evaluation', write)
    return TestClient(app), cfg, uid, read, write


def test_draft_uses_same_engine_without_config_or_signal_writes(client):
    http, cfg, uid, read, write = client
    before = deepcopy(cfg)
    response = http.post('/api/mtf/config/evaluate', json={'config': cfg, 'symbol': 'ASTER_USDT', 'watchlist_id': cfg['default_watchlist']})
    assert response.status_code == 200, response.text
    assert response.json()['persisted'] is False
    assert response.json()['execution_authority'] is False
    assert read.await_args.args[1] == uid
    assert read.await_args.args[4].engine_dump() == MTFChartConfig.model_validate(cfg).engine_dump()
    assert read.await_args.kwargs['include_display'] is False
    write.assert_not_awaited(); assert cfg == before


@pytest.mark.parametrize('symbol,watchlist,status', [('FOREIGN_USDT', None, 404), ('ASTER_USDT', 'foreign-watchlist', 422)])
def test_draft_checks_user_membership_before_computing(client, symbol, watchlist, status):
    http, cfg, _, read, write = client
    response = http.post('/api/mtf/config/evaluate', json={'config': cfg, 'symbol': symbol, 'watchlist_id': watchlist or cfg['default_watchlist']})
    assert response.status_code == status
    read.assert_not_awaited(); write.assert_not_awaited()


def test_draft_rejects_broken_reference_before_computing(client):
    http, cfg, _, read, _ = client
    cfg['rules']['armed']['conditions'][0]['left'] = {'ref': 'indicators.missing'}
    response = http.post('/api/mtf/config/evaluate', json={'config': cfg, 'symbol': 'ASTER_USDT', 'watchlist_id': cfg['default_watchlist']})
    assert response.status_code == 422
    read.assert_not_awaited()
