"""MTF_PUBLICATION_SCAN_REGRESSION: publication must wake the existing scanner."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.tasks import compute_mtf_indicators as producer, task_dispatch


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe", ["15m", "1h"])
@pytest.mark.parametrize("created,dispatch_id,commit_error", [(True, "scan-id", False), (True, None, False), (False, None, False), (True, None, True)])
async def test_scan_follows_commit_and_only_successful_publication(monkeypatch, timeframe, created, dispatch_id, commit_error):
    from app import database
    from app.services import feature_engine

    events = []
    async def commit():
        events.append("commit")
        if commit_error:
            raise RuntimeError("commit failed")
    @asynccontextmanager
    async def transaction():
        yield
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(fetchall=lambda: [SimpleNamespace(symbol="ATOM_USDT")])),
        commit=commit, begin_nested=transaction,
    )
    @asynccontextmanager
    async def session():
        yield db
    monkeypatch.setattr(database, "CeleryAsyncSessionLocal", session)
    monkeypatch.setattr(feature_engine, "FeatureEngine", Mock())
    monkeypatch.setattr(producer, "_load_governed_indicator_config", AsyncMock(return_value=({}, {"config_hash": "fixture"})))
    monkeypatch.setattr(producer, "required_warmup_candles", lambda *_: 1)
    async def publish(*args, **kwargs):
        events.append("publish")
        return created
    monkeypatch.setattr(producer, "_compute_symbol", publish)
    def dispatch(*args, **kwargs):
        assert events == ["publish", "commit"]
        events.append("dispatch")
        return dispatch_id
    enqueue = Mock(side_effect=dispatch)
    monkeypatch.setattr(task_dispatch, "enqueue", enqueue)

    if commit_error:
        with pytest.raises(RuntimeError, match="commit failed"):
            await producer.compute_timeframe(timeframe)
        enqueue.assert_not_called()
        return
    result = await producer.compute_timeframe(timeframe)

    assert result["scan_task_id"] == dispatch_id
    if created:
        task_name = "app.tasks.pipeline_scan.scan"
        enqueue.assert_called_once_with(task_name, dedup_key=f"pipeline_scan:mtf:{timeframe}",
            ttl_seconds=producer.celery_app.conf.task_annotations[task_name]["time_limit"])
    else:
        enqueue.assert_not_called()
