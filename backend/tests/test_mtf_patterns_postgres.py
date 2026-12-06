"""Real PostgreSQL migration, owner checks, async publication and lease fencing."""

import importlib.util
import os
import math
from pathlib import Path
from uuid import UUID, uuid4
from unittest.mock import AsyncMock
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from fastapi import FastAPI, Header
from httpx import AsyncClient, ASGITransport
from app.mtf_patterns.config import StudyConfig
from app.mtf_patterns.repository import encoded
from test_mtf_patterns import source, candle


@pytest.fixture
def research_db(tmp_path, monkeypatch):
    url = os.environ.get("MTF_TEST_DATABASE_URL")
    if not url:
        pytest.skip("MTF_TEST_DATABASE_URL required")
    assert "mtf_chart_test" in url
    engine = sa.create_engine(url)
    schema = "patterns_test_" + uuid4().hex
    uid = uuid4()
    other = uuid4()
    with engine.begin() as db:
        db.execute(sa.text(f"CREATE SCHEMA {schema}"))
        db.execute(sa.text(f"SET LOCAL search_path TO {schema},public"))
        db.execute(sa.text("CREATE TABLE users(id uuid PRIMARY KEY)"))
        db.execute(sa.text("INSERT INTO users VALUES(:a),(:b)"), dict(a=uid, b=other))
        db.execute(
            sa.text(
                """CREATE TABLE ohlcv(time timestamptz,symbol text,exchange text,market_type text,timeframe text,
            open float8,high float8,low float8,close float8,volume float8,is_closed boolean,ingested_at timestamptz,capture_contract_version text)"""
            )
        )
        path = (
            Path(__file__).parents[1] / "alembic/versions/258_mtf_pattern_analysis.py"
        )
        spec = importlib.util.spec_from_file_location("patterns_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with Operations.context(MigrationContext.configure(db)):
            migration.upgrade()
    async_url = url.replace("postgresql+psycopg://", "postgresql+asyncpg://")
    from app.mtf_patterns import service, repository

    def sessions():
        e = create_async_engine(
            async_url,
            poolclass=sa.pool.NullPool,
            connect_args={"server_settings": {"search_path": schema + ",public"}},
        )
        return e, async_sessionmaker(e, expire_on_commit=False)

    monkeypatch.setattr(service, "sessions", sessions)
    monkeypatch.setenv("MTF_PATTERNS_ENABLED", "1")
    monkeypatch.setenv("MTF_PATTERNS_BROKER_URL", "redis://localhost:6388/15")
    monkeypatch.setenv("MTF_PATTERNS_LOCAL_ARTIFACT_DIR", str(tmp_path))
    monkeypatch.delenv("MTF_PATTERNS_BUCKET", raising=False)
    yield engine, schema, sessions, uid, other
    with engine.begin() as db:
        db.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


@pytest.mark.asyncio
async def test_requests_are_async_idempotent_and_owned(research_db, monkeypatch):
    engine, schema, sessions, uid, other = research_db
    from app.api import mtf_patterns as api
    from app.mtf_patterns import service
    from app.schemas.mtf_rules import DURATIONS

    cfg = StudyConfig(enabled=True)
    mtf = source()
    cutoff = 600 * 14400
    with engine.begin() as db:
        db.execute(sa.text(f"SET LOCAL search_path TO {schema},public"))
        for tf in mtf.candle_limits:
            d = DURATIONS[tf]
            rows = [
                {
                    **candle(
                        cutoff - (600 - i) * d, 100 + 4 * math.sin(i / 4) + i * 0.01
                    ),
                    "tf": tf,
                    "ingested": cutoff - (599 - i) * d,
                }
                for i in range(600)
            ]
            db.execute(
                sa.text(
                    """INSERT INTO ohlcv VALUES(to_timestamp(:time),'TEST_USDT','gate.io','spot',:tf,:open,:high,:low,:close,:volume,:is_closed,to_timestamp(:ingested),'fixture')"""
                ),
                rows,
            )
    monkeypatch.setattr(
        api.config_service, "get_config", AsyncMock(return_value=cfg.model_dump())
    )
    monkeypatch.setattr(
        api.mtf_chart_service,
        "watchlist_options",
        AsyncMock(return_value=[{"id": "owned"}]),
    )
    monkeypatch.setattr(
        api.mtf_chart_service,
        "display_members",
        AsyncMock(return_value=[{"symbol": "TEST_USDT"}]),
    )
    monkeypatch.setattr(
        api.mtf_chart_service, "load_config", AsyncMock(return_value=mtf)
    )
    e, Session = sessions()
    app = FastAPI()
    app.include_router(api.router)

    async def db_dependency():
        async with Session() as db:
            yield db

    async def user(x_user: str = Header()):
        return UUID(x_user)

    app.dependency_overrides[api.get_db] = db_dependency
    app.dependency_overrides[api.get_current_user_id] = user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"x-user": str(uid)},
        ) as client:
            payload = dict(
                symbol="TEST_USDT", timeframe="5m", watchlist_id="owned", as_of=cutoff
            )
            response = await client.post(
                "/api/mtf/pattern-analysis/requests", json=payload
            )
            assert response.status_code == 202, response.text
            job = response.json()
            assert job["status"] == "PENDING"
            repeated = await client.post(
                "/api/mtf/pattern-analysis/requests", json=payload
            )
            assert repeated.json()["id"] == job["id"]
            status = await client.get("/api/mtf/pattern-analysis/requests/" + job["id"])
            assert status.json()["status"] == "PENDING"
            denied = await client.get(
                "/api/mtf/pattern-analysis/requests/" + job["id"],
                headers={"x-user": str(other)},
            )
            assert denied.status_code == 404
            await service.process(UUID(job["id"]))
            complete = await client.get(
                "/api/mtf/pattern-analysis/requests/" + job["id"]
            )
            assert complete.json()["status"] == "COMPLETE", complete.text
            summary = complete.json()["result"]
            assert summary["operational_effect"] is False
            assert (
                summary["estimate"]["probability"] is None
                and summary["coverage"]["usable_windows"] > 0
            )
            assert "matches" not in summary["similarity"]
            matches = await client.get(
                "/api/mtf/pattern-analysis/snapshots/" + job["id"] + "/matches"
            )
            assert matches.status_code == 200, matches.text
            assert matches.json()["current_window"]
            denied = await client.get(
                "/api/mtf/pattern-analysis/snapshots/" + job["id"] + "/matches",
                headers={"x-user": str(other)},
            )
            assert denied.status_code == 404
            with engine.begin() as db:
                db.execute(sa.text(f"SET LOCAL search_path TO {schema},public"))
                assert (
                    db.scalar(sa.text("SELECT count(*) FROM mtf_pattern_requests")) == 1
                )
                assert (
                    db.scalar(sa.text("SELECT count(*) FROM mtf_pattern_snapshots"))
                    == 1
                )
                assert (
                    db.scalar(sa.text("SELECT count(*) FROM mtf_pattern_datasets")) == 1
                )
            # Completed requests are cache reads, not new work.
            cached = await client.post(
                "/api/mtf/pattern-analysis/requests", json=payload
            )
            assert cached.status_code == 200 and cached.json()["id"] == job["id"]
    finally:
        await e.dispose()


@pytest.mark.asyncio
async def test_cancelled_and_expired_leases_cannot_publish(research_db):
    _, _, sessions, uid, _ = research_db
    from app.mtf_patterns.repository import claim, fence, finish

    e, Session = sessions()
    job_id = uuid4()
    try:
        async with Session() as db:
            await db.execute(
                sa.text(
                    "INSERT INTO mtf_pattern_requests(id,user_id,identity,symbol,timeframe,kind,cutoff,study,source_config,status) VALUES(:id,:uid,'fixture','TEST_USDT','5m','ANALYZE',100,'{}','{}','PENDING')"
                ),
                dict(id=job_id, uid=uid),
            )
            await db.commit()
            job = await claim(db, job_id)
            assert job and await fence(db, job)
            await db.execute(
                sa.text(
                    "UPDATE mtf_pattern_requests SET status='CANCELLED',lease_id=NULL WHERE id=:id"
                ),
                dict(id=job_id),
            )
            await db.commit()
            assert not await fence(db, job)
            await finish(db, job, "COMPLETE", {"wrong": True})
            await db.commit()
            assert (
                await db.scalar(
                    sa.text("SELECT status FROM mtf_pattern_requests WHERE id=:id"),
                    dict(id=job_id),
                )
                == "CANCELLED"
            )
    finally:
        await e.dispose()


@pytest.mark.asyncio
async def test_dispatch_separate_queues_pause_and_broker_failure(
    research_db, monkeypatch
):
    from unittest.mock import Mock
    from app.mtf_patterns import worker

    _, _, sessions, uid, _ = research_db
    monkeypatch.setattr(worker, "sessions", sessions)
    send = Mock()
    monkeypatch.setattr(worker.app, "send_task", send)
    e, Session = sessions()
    ids = [uuid4(), uuid4()]
    try:
        async with Session() as db:
            for ident, kind in zip(ids, ("ANALYZE", "CALIBRATE")):
                await db.execute(
                    sa.text(
                        "INSERT INTO mtf_pattern_requests(id,user_id,identity,symbol,timeframe,kind,cutoff,study,source_config,status) VALUES(:id,:uid,:identity,'TEST_USDT','5m',:kind,100,'{}','{}','PENDING')"
                    ),
                    dict(id=ident, uid=uid, identity=str(ident), kind=kind),
                )
            await db.commit()
        monkeypatch.setenv("MTF_PATTERNS_PAUSE_RESEARCH", "1")
        await worker.dispatch_pending()
        assert send.call_count == 1 and send.call_args.args[0] == "mtf_patterns.analyze"
        async with Session() as db:
            assert (
                await db.scalar(
                    sa.text("SELECT status FROM mtf_pattern_requests WHERE id=:id"),
                    dict(id=ids[1]),
                )
                == "PENDING"
            )
        monkeypatch.setenv("MTF_PATTERNS_PAUSE_RESEARCH", "0")
        send.side_effect = ConnectionError("synthetic broker outage")
        with pytest.raises(ConnectionError):
            await worker.dispatch_pending()
        async with Session() as db:
            assert (
                await db.scalar(
                    sa.text("SELECT status FROM mtf_pattern_requests WHERE id=:id"),
                    dict(id=ids[1]),
                )
                == "PENDING"
            )
        assert (
            worker.app.conf.task_routes["mtf_patterns.calibrate"]["queue"]
            == "mtf_patterns_research"
        )
        assert (
            worker.app.conf.task_routes["mtf_patterns.dispatch"]["queue"]
            == "mtf_patterns_control"
        )
        assert all(
            "mtf_patterns_" in v["queue"] for v in worker.app.conf.task_routes.values()
        )
    finally:
        await e.dispose()
