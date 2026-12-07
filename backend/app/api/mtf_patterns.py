"""Independent, authenticated observational research. GET never schedules jobs."""

import asyncio
import os
import time
from uuid import UUID, uuid4
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import text
from app.database import get_db
from app.api.config import get_current_user_id
from app.services.config_service import config_service
from app.services.profile_runtime_config import canonical_hash
from app.services import mtf_chart_service
from app.schemas.mtf_rules import DURATIONS
from app.mtf_patterns.config import StudyConfig, StudyRequest, FAMILIES
from app.mtf_patterns.repository import encoded
from app.mtf_patterns.storage import ArtifactStore
from app.mtf_patterns.runtime import broker_isolated
from app.mtf_patterns.history import history_manifests

router = APIRouter(
    prefix="/api/mtf/pattern-analysis", tags=["Observational MTF research"]
)


def capabilities():
    enabled = (
        os.environ.get("MTF_PATTERNS_ENABLED", "0") == "1"
        and os.environ.get("MTF_PATTERNS_PAUSE_ALL", "0") != "1"
    )
    ready = broker_isolated() and bool(
        os.environ.get("MTF_PATTERNS_BUCKET")
        or os.environ.get("MTF_PATTERNS_LOCAL_ARTIFACT_DIR")
    )
    return dict(
        enabled=enabled,
        ready=enabled and ready,
        reason=(
            None
            if enabled and ready
            else (
                "RESEARCH_SERVICE_DISABLED"
                if not enabled
                else "RESEARCH_INFRASTRUCTURE_REQUIRED"
            )
        ),
    )


def require_ready():
    cap = capabilities()
    if not cap["ready"]:
        raise HTTPException(503, cap["reason"])


def enforce_limits(cfg):
    for field, env, default in [
        ("max_candles", "MTF_PATTERNS_MAX_CANDLES", "20000"),
        ("max_windows", "MTF_PATTERNS_MAX_WINDOWS", "1000"),
    ]:
        if getattr(cfg.processing, field) > int(os.environ.get(env, default)):
            raise HTTPException(422, "SERVER_RESOURCE_LIMIT:" + field)


@router.get("/bootstrap")
async def bootstrap(
    response: Response, db=Depends(get_db), uid: UUID = Depends(get_current_user_id)
):
    response.headers["Cache-Control"] = "private, no-store"
    raw = await config_service.get_config(db, "mtf_pattern_analysis", uid)
    return dict(
        config=raw or None,
        preset=StudyConfig().model_dump(),
        schema=StudyConfig.model_json_schema(),
        families=FAMILIES,
        capabilities=capabilities(),
        operational_effect=False,
    )


@router.post("/config/validate")
async def validate(cfg: StudyConfig, uid: UUID = Depends(get_current_user_id)):
    enforce_limits(cfg)
    return dict(
        valid=True,
        config=cfg.model_dump(),
        study_hash=canonical_hash(cfg.model_dump()),
        operational_effect=False,
    )


@router.put("/config")
async def save(
    cfg: StudyConfig, db=Depends(get_db), uid: UUID = Depends(get_current_user_id)
):
    enforce_limits(cfg)
    if cfg.enabled:
        require_ready()
    result = await config_service.update_config(
        db,
        "mtf_pattern_analysis",
        uid,
        cfg.model_dump(),
        uid,
        change_description="Independent observational MTF pattern study",
    )
    # Disable/reconfigure cancels pending study work only; immutable snapshots remain.
    await db.execute(
        text(
            "UPDATE mtf_pattern_requests SET status='CANCELLED',lease_id=NULL,lease_until=NULL WHERE user_id=:uid AND study<>CAST(:study AS jsonb) AND status IN ('PENDING','QUEUED','RUNNING')"
        ),
        {"uid": uid, "study": encoded(cfg.model_dump())},
    )
    await db.commit()
    return result


@router.post("/requests", status_code=202)
async def request_study(
    payload: StudyRequest,
    response: Response,
    db=Depends(get_db),
    uid: UUID = Depends(get_current_user_id),
):
    require_ready()
    raw = await config_service.get_config(db, "mtf_pattern_analysis", uid)
    if not raw:
        raise HTTPException(422, "STUDY_CONFIG_REQUIRED")
    cfg = StudyConfig.model_validate(raw)
    enforce_limits(cfg)
    if not cfg.enabled:
        raise HTTPException(409, "STUDY_DISABLED")
    if payload.timeframe not in cfg.timeframes:
        raise HTTPException(422, "STUDY_TIMEFRAME_NOT_CONFIGURED")
    if (
        payload.kind == "CALIBRATE"
        and os.environ.get("MTF_PATTERNS_PAUSE_RESEARCH", "0") == "1"
    ):
        raise HTTPException(429, "RESEARCH_PAUSED")
    if payload.kind == "CALIBRATE" and (not cfg.validation or not cfg.outcome):
        raise HTTPException(422, "OUTCOME_AND_VALIDATION_POLICY_REQUIRED")
    if payload.kind == "CALIBRATE" and cfg.outcome and cfg.outcome.candles_for(DURATIONS[payload.timeframe]) is None:
        raise HTTPException(422, "HORIZON_NOT_DIVISIBLE")
    choices = await mtf_chart_service.watchlist_options(db, uid)
    if not any(w["id"] == payload.watchlist_id for w in choices):
        raise HTTPException(404, "WATCHLIST_NOT_FOUND")
    members = await mtf_chart_service.display_members(db, uid, payload.watchlist_id)
    if not any(m["symbol"] == payload.symbol for m in members):
        raise HTTPException(404, "SYMBOL_NOT_IN_AUTHORIZED_WATCHLIST")
    source = await mtf_chart_service.load_config(db, uid)
    if source.schema_version != "mtf_chart_v3" or payload.timeframe not in (
        source.frame_atr or {}
    ):
        raise HTTPException(422, "CANONICAL_TIMEFRAME_INDICATORS_REQUIRED")
    now = int(time.time())
    cutoff = payload.as_of or now
    if cutoff > now:
        raise HTTPException(422, "FUTURE_CUTOFF")
    availability = []
    for tf in sorted(
        set(
            [payload.timeframe]
            + [source.stage(k) for k in ("structure", "zone", "trigger")]
        )
    ):
        latest = (
            await db.execute(
                text(
                    """SELECT EXTRACT(EPOCH FROM time)::bigint,EXTRACT(EPOCH FROM ingested_at)::double precision
            FROM ohlcv WHERE symbol=:symbol AND exchange=:exchange AND market_type='spot' AND timeframe=:tf
            AND is_closed IS TRUE AND time<=to_timestamp(:last) AND ingested_at<=to_timestamp(:cutoff) ORDER BY time DESC LIMIT 1"""
                ),
                dict(
                    symbol=payload.symbol,
                    exchange=cfg.exchange,
                    tf=tf,
                    last=cutoff - DURATIONS[tf],
                    cutoff=cutoff,
                ),
            )
        ).first()
        availability.append([tf, list(latest) if latest else None])
    supplements = await history_manifests(db, uid, payload.symbol, cutoff)
    identity = canonical_hash(
        [
            [r["artifact_key"] for r in supplements],
            availability,
            str(uid),
            payload.symbol,
            payload.timeframe,
            payload.kind,
            payload.watchlist_id,
            cutoff if payload.as_of else cutoff // DURATIONS[payload.timeframe],
            cfg.model_dump(),
            source.engine_dump(),
        ]
    )
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        dict(key="mtf-pattern-request-admission"),
    )
    existing = (
        (
            await db.execute(
                text(
                    "SELECT id,status,result,error FROM mtf_pattern_requests WHERE user_id=:uid AND identity=:identity"
                ),
                dict(uid=uid, identity=identity),
            )
        )
        .mappings()
        .first()
    )
    if existing:
        response.status_code = 200 if existing["status"] == "COMPLETE" else 202
        return dict(existing)
    count = await db.scalar(
        text(
            "SELECT count(*) FROM mtf_pattern_requests WHERE user_id=:uid AND status IN ('PENDING','QUEUED','RUNNING')"
        ),
        dict(uid=uid),
    )
    if count >= int(os.environ.get("MTF_PATTERNS_MAX_PENDING_PER_USER", "4")):
        raise HTTPException(429, "RESEARCH_CAPACITY_BUSY")
    total = await db.scalar(
        text(
            "SELECT count(*) FROM mtf_pattern_requests WHERE status IN ('PENDING','QUEUED','RUNNING')"
        )
    )
    if total >= int(os.environ.get("MTF_PATTERNS_MAX_PENDING_TOTAL", "32")):
        raise HTTPException(429, "RESEARCH_CAPACITY_BUSY")
    job = uuid4()
    await db.execute(
        text(
            """INSERT INTO mtf_pattern_requests(id,user_id,identity,symbol,timeframe,kind,cutoff,study,source_config,status)
        VALUES(:id,:uid,:identity,:symbol,:tf,:kind,:cutoff,CAST(:study AS jsonb),CAST(:source AS jsonb),'PENDING')"""
        ),
        dict(
            id=job,
            uid=uid,
            identity=identity,
            symbol=payload.symbol,
            tf=payload.timeframe,
            kind=payload.kind,
            cutoff=cutoff,
            study=encoded(cfg.model_dump()),
            source=encoded(source.model_dump()),
        ),
    )
    await db.commit()
    return dict(id=str(job), status="PENDING", operational_effect=False)


@router.get("/requests/{request_id}")
async def request_status(
    request_id: UUID,
    response: Response,
    db=Depends(get_db),
    uid: UUID = Depends(get_current_user_id),
):
    response.headers["Cache-Control"] = "private, no-store"
    row = (
        (
            await db.execute(
                text(
                    "SELECT id,status,result,error,requested_at,finished_at FROM mtf_pattern_requests WHERE id=:id AND user_id=:uid"
                ),
                dict(id=request_id, uid=uid),
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise HTTPException(404, "REQUEST_NOT_FOUND")
    return dict(row)


async def snapshot(db, uid, snapshot_id):
    row = (
        (
            await db.execute(
                text(
                    "SELECT summary,artifact_key FROM mtf_pattern_snapshots WHERE id=:id AND user_id=:uid"
                ),
                dict(id=snapshot_id, uid=uid),
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise HTTPException(404, "SNAPSHOT_NOT_FOUND")
    return row


@router.get("/snapshots/{snapshot_id}")
async def read_snapshot(
    snapshot_id: UUID,
    response: Response,
    db=Depends(get_db),
    uid: UUID = Depends(get_current_user_id),
):
    response.headers["Cache-Control"] = "private, no-store"
    row = await snapshot(db, uid, snapshot_id)
    return row["summary"]


@router.get("/snapshots/{snapshot_id}/matches")
async def matches(
    snapshot_id: UUID,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(5, ge=1, le=20),
    db=Depends(get_db),
    uid: UUID = Depends(get_current_user_id),
):
    response.headers["Cache-Control"] = "private, no-store"
    row = await snapshot(db, uid, snapshot_id)
    await db.rollback()
    try:
        data = await asyncio.to_thread(lambda: ArtifactStore().get(row["artifact_key"]))
    except (OSError, ValueError):
        raise HTTPException(503, "ARTIFACT_UNAVAILABLE")
    entries = data["similarity"]["matches"]
    return dict(
        identity=data["identity"],
        current_window=data.get("current_window", []),
        items=entries[offset : offset + limit],
        total=len(entries),
        next_offset=offset + limit if offset + limit < len(entries) else None,
    )


@router.get("/history")
async def history_status(symbol: str = Query(pattern=r"^[A-Z0-9]+_USDT$",max_length=30), db=Depends(get_db), uid: UUID=Depends(get_current_user_id)):
    rows = await history_manifests(db,uid,symbol,int(time.time()))
    return dict(frames=[r["manifest"] for r in rows],operational_effect=False)
