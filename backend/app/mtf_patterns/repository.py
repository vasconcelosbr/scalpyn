"""Bounded persistence for observational research, with lease fencing."""

import json
import os
from uuid import uuid4
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import NullPool
from app.schemas.mtf_rules import DURATIONS


def sessions():
    # NullPool prevents the research service from borrowing API pool capacity.
    engine = create_async_engine(
        os.environ["DATABASE_URL"],
        poolclass=NullPool,
        connect_args={
            "timeout": 10,
            "command_timeout": 20,
            "server_settings": {"application_name": "scalpyn-mtf-patterns"},
        },
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def encoded(value):
    return json.dumps(value, allow_nan=False, default=str)


async def load_candles(db, symbol, timeframes, study, cutoff, uid=None):
    import asyncio
    from .history import history_manifests, merge_history
    from .storage import ArtifactStore
    manifests = {r["manifest"]["timeframe"]: r for r in await history_manifests(db,uid,symbol,cutoff)} if uid else {}
    raw = {}
    for tf in timeframes:
        days = (
            study.timeframes[tf].lookback_days
            if tf in study.timeframes
            else max(w.lookback_days for w in study.timeframes.values())
        )
        rows = (
            (
                await db.execute(
                    text(
                        """SELECT EXTRACT(EPOCH FROM time)::bigint AS time,open,high,low,close,volume,is_closed,
            EXTRACT(EPOCH FROM ingested_at)::double precision AS ingested_at,capture_contract_version
            FROM ohlcv WHERE symbol=:symbol AND exchange=:exchange AND market_type='spot'
              AND timeframe=:tf AND is_closed IS TRUE AND time>=to_timestamp(:start)
              AND time<=to_timestamp(:last_start) AND ingested_at<=to_timestamp(:cutoff)
            ORDER BY time DESC LIMIT :limit"""
                    ),
                    dict(
                        symbol=symbol,
                        exchange=study.exchange,
                        tf=tf,
                        start=cutoff - days * 86400,
                        cutoff=cutoff,
                        last_start=cutoff - DURATIONS[tf],
                        limit=study.processing.max_candles,
                    ),
                )
            )
            .mappings()
            .all()
        )
        raw[tf] = [
            {
                **dict(r),
                **{k: float(r[k]) for k in ("open", "high", "low", "close", "volume")},
            }
            for r in reversed(rows)
        ]
        if tf in manifests:
            frozen = await asyncio.to_thread(ArtifactStore().get, manifests[tf]["artifact_key"])
            raw[tf] = merge_history(raw[tf], frozen["candles"], DURATIONS[tf], cutoff, cutoff-days*86400, study.processing.max_candles)
    return raw


async def claim(db, request_id):
    lease = uuid4()
    duration = int(os.environ.get("MTF_PATTERNS_JOB_SECONDS", "600"))
    row = (
        (
            await db.execute(
                text(
                    """UPDATE mtf_pattern_requests SET status='RUNNING',lease_id=:lease,
        lease_until=now()+make_interval(secs=>:seconds),started_at=now(),attempts=attempts+1
        WHERE id=:id AND status IN ('PENDING','QUEUED') RETURNING *"""
                ),
                dict(id=request_id, lease=lease, seconds=duration),
            )
        )
        .mappings()
        .first()
    )
    await db.commit()
    return dict(row) if row else None


async def finish(db, job, status, result=None, error=None):
    await db.execute(
        text(
            """UPDATE mtf_pattern_requests SET status=:status,result=CAST(:result AS jsonb),error=:error,
        finished_at=now(),lease_until=NULL WHERE id=:id AND lease_id=:lease AND status='RUNNING' """
        ),
        dict(
            status=status,
            result=encoded(result),
            error=error,
            id=job["id"],
            lease=job["lease_id"],
        ),
    )


async def fence(db, job):
    return await db.scalar(
        text(
            "SELECT id FROM mtf_pattern_requests WHERE id=:id AND lease_id=:lease AND status='RUNNING' AND lease_until>now() FOR UPDATE"
        ),
        dict(id=job["id"], lease=job["lease_id"]),
    )
