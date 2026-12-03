"""L3_CONFIGURED_REFRESH_REGRESSION: live snapshots must outlive scanner gaps."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.tasks import pipeline_scan
from app.tasks.celery_app import celery_app, QUEUE_STRUCTURAL_SCAN

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


def row(age, interval=30):
    return SimpleNamespace(last_scanned_at=None if age is None else NOW-timedelta(seconds=age),
        config_json={"scanner": {"scan_interval_seconds": interval}})


@pytest.mark.parametrize("age,interval,due", [
    (None, 30, True), (29, 30, False), (30, 30, True), (31, 30, True),
    (90, 120, False), (120, 120, True), (-1, 30, False),
    (900, None, False), (900, 0, False), (900, -1, False),
    (900, True, False), (900, "30", False), (900, float('nan'), False),
])
def test_saved_cadence_and_exact_due_boundary(age, interval, due):
    assert pipeline_scan._profile_refresh_due([row(age, interval)], now=NOW) is due


def test_empty_and_multiple_accounts():
    assert not pipeline_scan._profile_refresh_due([], now=NOW)
    assert pipeline_scan._profile_refresh_due([row(10), row(60)], now=NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("due", [False, True])
async def test_due_refresh_reuses_complete_scan_after_closing_read_session(monkeypatch, due):
    from app import database
    open_session = False
    query_text = []
    async def execute(statement):
        query_text.append(str(statement))
        return SimpleNamespace(all=lambda: [row(0)])
    @asynccontextmanager
    async def session():
        nonlocal open_session
        open_session = True
        yield SimpleNamespace(execute=execute)
        open_session = False
    monkeypatch.setattr(database, 'CeleryAsyncSessionLocal', session)
    monkeypatch.setattr(pipeline_scan, '_profile_refresh_due', lambda rows, now: due)
    async def scan():
        assert not open_session
        return {'errors': 0}
    scan_mock = AsyncMock(side_effect=scan)
    monkeypatch.setattr(pipeline_scan, '_run_pipeline_scan', scan_mock)
    result = await pipeline_scan._refresh_due_profiles()
    assert result['refresh_due'] is due
    assert scan_mock.await_count == int(due)
    query = query_text[0]
    for required in ['profiles.is_active IS true', 'pipeline_watchlists.auto_refresh IS true',
                     'config_profiles.is_active IS true', 'config_profiles.pool_id IS NULL',
                     'profiles.user_id = pipeline_watchlists.user_id']:
        assert required in query


def test_heartbeat_is_serial_bounded_and_keeps_safety_net():
    task = 'app.tasks.pipeline_scan.refresh_due'
    assert celery_app.conf.task_routes[task]['queue'] == QUEUE_STRUCTURAL_SCAN
    assert celery_app.conf.task_routes['app.tasks.pipeline_scan.scan']['queue'] == QUEUE_STRUCTURAL_SCAN
    heartbeat = celery_app.conf.beat_schedule['pipeline_profile_refresh']
    assert heartbeat['task'] == task
    assert heartbeat['options']['expires'] <= heartbeat['schedule']
    assert celery_app.conf.task_annotations[task]['time_limit'] > 0
    assert celery_app.conf.beat_schedule['pipeline_scan']['task'] == 'app.tasks.pipeline_scan.scan'


def test_recovery_heartbeat_requires_existing_shadow_opt_in():
    from scripts.run_observation_beat import observation_schedule
    assert 'pipeline_profile_refresh' not in observation_schedule(celery_app.conf.beat_schedule, {})
    with pytest.raises(RuntimeError, match='RECOVERY_OBSERVATION_ONLY'):
        observation_schedule(celery_app.conf.beat_schedule, {'RECOVERY_M5_SHADOW_ENABLED': '1'})
    selected = observation_schedule(celery_app.conf.beat_schedule,
        {'RECOVERY_M5_SHADOW_ENABLED': '1', 'RECOVERY_OBSERVATION_ONLY': '1'})
    assert selected['pipeline_profile_refresh']['task'] == 'app.tasks.pipeline_scan.refresh_due'
    assert not {'execute_buy_cycle', 'evaluate_signals', 'retrain'} & selected.keys()
