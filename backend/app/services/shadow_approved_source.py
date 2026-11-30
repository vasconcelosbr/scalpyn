"""SHADOW_CONSOLIDATED_SIGNALS: ARMED/TRIGGERED simulation admission, never order authority."""
from copy import deepcopy
from datetime import datetime, timezone
import logging
from uuid import UUID

from sqlalchemy import select, text

from ..models.backoffice import DecisionLog
from .shadow_entry_capture import EntryCapturePending, validate_reference
from ..models.config_profile import ConfigProfile
from ..models.profile import Profile
from ..models.pipeline_watchlist import PipelineWatchlist, PipelineWatchlistAsset
from ..models.shadow_trade import ShadowTrade
from ..schemas.watchlist_lineage_context import WatchlistLineageContext
from .l3_armed_observation import load_l3_armed_display

LEGACY = "L3"
CONSOLIDATED = "L3_CONSOLIDATED"
APPROVED_SOURCES = (LEGACY, CONSOLIDATED)
SOURCE_REPLACED = "SHADOW_SOURCE_REPLACED"
logger = logging.getLogger(__name__)


def eligible_signal_items(display):
    # SHADOW_STAGE_ADMISSION: current approved ARMED/TRIGGERED observations enter
    # the normal Shadow writer. MTF plan/publication metadata is not admission
    # authority: Shadow validates its own quote, indicators and exit plan.
    return [item for item in display['items']
            if item['mtf']['status'] in ('ARMED', 'TRIGGERED')]


async def progressive_config_snapshot(db, user_id, observation_id, analysis):
    if not analysis.get('progressive_filters', {}).get('enabled'):
        return {}
    from ..schemas.mtf_chart import MTFChartConfig
    from .profile_runtime_config import canonical_hash
    raw = await db.scalar(text("SELECT payload->'engine_config' FROM mtf_history_observations WHERE id=:id AND user_id=:uid"),
                          {'id': UUID(str(observation_id)), 'uid': user_id})
    try:
        cfg = MTFChartConfig.model_validate(raw)
    except (ValueError, TypeError):
        raise EntryCapturePending('MTF_CONFIG_SNAPSHOT_UNAVAILABLE')
    if canonical_hash(cfg.engine_dump()) != analysis.get('config_hash'):
        raise EntryCapturePending('MTF_CONFIG_SNAPSHOT_CHANGED')
    return {'mtf_config_snapshot': deepcopy(raw)}


async def configured_source(db, user_id, *, lock=False):
    query = select(ConfigProfile.config_json).where(
        ConfigProfile.user_id == user_id, ConfigProfile.config_type == "spot_engine",
        ConfigProfile.is_active.is_(True), ConfigProfile.pool_id.is_(None),
    )
    if lock:
        # Serialize source switching with captures, but allow unrelated symbols.
        query = query.with_for_update(read=True)
    rows = (await db.execute(query)).scalars().all()
    if len(rows) != 1:
        raise ValueError("shadow_source_config_missing_or_ambiguous")
    value = (rows[0].get("shadow") or {}).get("approved_source", LEGACY)
    if value not in APPROVED_SOURCES:
        raise ValueError("shadow_source_invalid")
    return value


async def admission(db, *, user_id, symbol, direction, source):
    """Shared final boundary for *every* approved writer, including legacy ones."""
    if source not in APPROVED_SOURCES:
        return True
    selected = await configured_source(db, user_id, lock=True)
    if source != selected:
        logger.info("%s user=%s symbol=%s source=%s selected=%s",
                    SOURCE_REPLACED, user_id, symbol, source, selected)
        return False
    from .l3_trade_consolidation import acquire_consolidation_lock
    await acquire_consolidation_lock(db, user_id=user_id, symbol=symbol, direction=direction)
    active = await db.scalar(select(ShadowTrade.id).where(
        ShadowTrade.user_id == user_id, ShadowTrade.symbol == symbol,
        ShadowTrade.direction == direction,
        ShadowTrade.source.in_(APPROVED_SOURCES if source == CONSOLIDATED else (CONSOLIDATED,)),
        ShadowTrade.status.in_(("PENDING", "RUNNING")),
    ).limit(1))
    if active is not None:
        logger.info('SHADOW_CONSOLIDATED_SKIPPED user=%s symbol=%s reason=ACTIVE_APPROVED_SHADOW trade=%s',
                    user_id, symbol, active)
    return active is None


async def current_observation(db, *, user_id, symbol, observation_id):
    display = await load_l3_armed_display(db, user_id=user_id, include_analysis=True)
    for item in eligible_signal_items(display):
        if item["symbol"] == symbol and item["mtf"]["observation_id"] == str(observation_id):
            if datetime.fromisoformat(item["mtf"]["valid_until"]) <= datetime.now(timezone.utc):
                break
            return item, display["analyses"][symbol]
    for item in display['items']:
        if item['symbol'] == symbol and item['mtf'].get('observation_id') == str(observation_id):
            raise EntryCapturePending('SHADOW_SIGNAL_OBSERVATION_NO_LONGER_CURRENT', *item['mtf'].get('reason_codes', []))
    raise EntryCapturePending("SHADOW_SIGNAL_OBSERVATION_NO_LONGER_CURRENT")


async def capture_one(db, *, user_id, symbol, observation_id, user_config, diagnostic=None):
    from .shadow_trade_service import _SyntheticDecision, _create_from_decision
    def skipped(reason):
        if diagnostic is not None:
            diagnostic['reason'] = reason
    if not await admission(db, user_id=user_id, symbol=symbol, direction="SPOT", source=CONSOLIDATED):
        skipped('ACTIVE_APPROVED_SHADOW' if await configured_source(db, user_id) == CONSOLIDATED else SOURCE_REPLACED)
        return None
    # A completed trade also consumes its immutable observation permanently.
    used = await db.scalar(select(ShadowTrade.id).where(
        ShadowTrade.user_id == user_id, ShadowTrade.mtf_observation_id == UUID(str(observation_id)),
    ).limit(1))
    if used:
        skipped('OBSERVATION_ALREADY_CAPTURED')
        logger.info('SHADOW_CONSOLIDATED_SKIPPED user=%s symbol=%s reason=OBSERVATION_ALREADY_CAPTURED trade=%s',
                    user_id, symbol, used)
        return None
    item, analysis = await current_observation(
        db, user_id=user_id, symbol=symbol, observation_id=observation_id)
    profile = await db.scalar(select(Profile).where(
        Profile.id == UUID(item["profile_id"]), Profile.user_id == user_id,
        Profile.is_active.is_(True),
    ).with_for_update())
    if profile is None:
        skipped('REFERENCE_PROFILE_UNAVAILABLE')
        logger.info('SHADOW_CONSOLIDATED_SKIPPED user=%s symbol=%s reason=REFERENCE_PROFILE_UNAVAILABLE', user_id, symbol)
        return None
    wl = await db.scalar(select(PipelineWatchlist).where(
        PipelineWatchlist.id == UUID(item["watchlist_id"]), PipelineWatchlist.user_id == user_id,
        PipelineWatchlist.profile_id == profile.id,
        PipelineWatchlist.level == 'L3', PipelineWatchlist.market_mode == 'spot',
    ))
    # SHADOW_L2_PARENT_ASSET: the display universe exposes the live L2 asset,
    # not an L3 asset row (normal L3 scans write decisions, not membership rows).
    asset = await db.scalar(select(PipelineWatchlistAsset).where(
        PipelineWatchlistAsset.id == UUID(item["asset_id"]),
        PipelineWatchlistAsset.symbol == symbol,
        PipelineWatchlistAsset.watchlist_id == wl.source_watchlist_id,
    ).join(PipelineWatchlist, PipelineWatchlist.id == PipelineWatchlistAsset.watchlist_id).where(
        PipelineWatchlist.user_id == user_id, PipelineWatchlist.level == 'L2',
        PipelineWatchlist.market_mode == 'spot',
    )) if wl is not None else None
    if asset is None:
        skipped('PARENT_ASSET_UNAVAILABLE')
        logger.info('SHADOW_CONSOLIDATED_SKIPPED user=%s symbol=%s reason=PARENT_ASSET_UNAVAILABLE', user_id, symbol)
        return None
    signal_status = item['mtf']['status']
    now = datetime.now(timezone.utc)
    latest = await db.scalar(select(DecisionLog).where(
        DecisionLog.id == item.get("decision_id"), DecisionLog.user_id == user_id,
        DecisionLog.symbol == symbol, DecisionLog.profile_id == profile.id))
    validate_reference(latest, user_id=user_id, symbol=symbol, item=item, profile=profile, now=now)
    # Preserve the evaluation actually consumed by MTF. A later equivalent
    # approval confirms admission but must not overwrite entry provenance.
    reference_id = (analysis.get('score') or {}).get('decision_id') or item.get('decision_id')
    reference = latest if str(reference_id) == str(item.get('decision_id')) else await db.scalar(select(DecisionLog).where(
        DecisionLog.id == int(reference_id), DecisionLog.user_id == user_id,
        DecisionLog.symbol == symbol, DecisionLog.profile_id == profile.id))
    metrics = validate_reference(reference, user_id=user_id, symbol=symbol,
        item={**item, 'decision_id': reference_id}, profile=profile, now=now)
    execution = metrics["l3_gate_v2"]["execution_contract"]
    version = (await db.execute(text("""
        SELECT pv.id, pv.score_engine_version_id, sev.config_hash AS score_hash
        FROM profile_versions pv JOIN score_engine_versions sev ON sev.id=pv.score_engine_version_id
        WHERE pv.id=CAST(:vid AS uuid) AND pv.profile_id=CAST(:pid AS uuid)
          AND pv.config_hash=:config_hash
    """), {"vid": execution["profile_version_id"], "pid": str(profile.id),
           "config_hash": execution.get("version_config_hash")})).mappings().first()
    if not version:
        raise EntryCapturePending("REFERENCE_VERSION_UNAVAILABLE")
    lineage = WatchlistLineageContext(
        watchlist_id=str(wl.id), watchlist_name=wl.name, watchlist_level=wl.level,
        source_watchlist_id=str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
        profile_id=str(profile.id), profile_name=profile.name,
        profile_version=reference.profile_version,
        profile_version_id=str(version["id"]),
        score_engine_version_id=str(version["score_engine_version_id"]),
        score_engine_config_hash=version["score_hash"],
        rules_snapshot=deepcopy(profile.config), lineage_confidence="EXACT",
        lineage_source=f"l3_consolidated_{signal_status.lower()}", lineage_resolved_at=now,
    )
    # Capture is a new simulation now, not a retroactive fill at the MTF candle.
    # Keep the original profile decision only as provenance, never as authority.
    metrics["shadow_reference_decision_id"] = reference.id
    decision = _SyntheticDecision(user_id=user_id, symbol=symbol,
        created_at=reference.created_at, metrics=metrics)
    frozen_mtf = await progressive_config_snapshot(db, user_id, observation_id, analysis)
    trade_id = await _create_from_decision(db, decision, f"L3_CONSOLIDATED_{signal_status}", user_config,
        source=CONSOLIDATED, lineage=lineage, mtf_observation_id=UUID(str(observation_id)),
        extra_config={"approved_source": CONSOLIDATED, **frozen_mtf, "l3_consolidated": {
            "entry_signal": signal_status, "source_asset_id": str(asset.id),
            "source_asset_watchlist_id": str(asset.watchlist_id),
            "observation_id": str(observation_id), "reference_decision_id": reference.id,
            "latest_approval_decision_id": item.get("decision_id"),
            "mtf": deepcopy(item["mtf"]), "analysis": deepcopy(analysis),
            "candidate_profile_ids": item["candidate_profile_ids"],
            "candidate_profile_names": item["candidate_profile_names"],
            "executable": False, "execution_authority": False,
        }})
    if trade_id is None:
        skipped('SHADOW_WRITER_DECLINED')
    return trade_id


async def capture_approved_shadows(user_id, user_config):
    from ..database import CeleryAsyncSessionLocal
    async with CeleryAsyncSessionLocal() as db:
        if await configured_source(db, user_id) != CONSOLIDATED:
            return 0
        display = await load_l3_armed_display(db, user_id=user_id)
    created = 0
    pending = 0
    candidates = eligible_signal_items(display)
    for item in display['items']:
        mtf = item['mtf']
        if mtf.get('observed_status') in ('ARMED', 'TRIGGERED') and mtf.get('status') is None:
            logger.info('SHADOW_CONSOLIDATED_DATA_PENDING user=%s symbol=%s observation=%s reasons=%s',
                        user_id, item['symbol'], mtf.get('observation_id'), mtf.get('reason_codes', []))
    for item in candidates:
        try:
            async with CeleryAsyncSessionLocal() as db:
                async with db.begin():
                    trade_id = await capture_one(db, user_id=user_id, symbol=item["symbol"],
                        observation_id=item["mtf"]["observation_id"], user_config=user_config)
                    created += int(trade_id is not None)
        except EntryCapturePending as exc:
            pending += 1
            logger.info("SHADOW_CONSOLIDATED_DATA_PENDING user=%s symbol=%s observation=%s reasons=%s",
                user_id, item["symbol"], item["mtf"]["observation_id"], list(exc.reasons))
        except Exception:
            logger.exception("SHADOW_CONSOLIDATED_CAPTURE_FAILED user=%s symbol=%s", user_id, item["symbol"])
    logger.info("SHADOW_CONSOLIDATED_CAPTURE user=%s eligible=%s created=%s pending=%s", user_id, len(candidates), created, pending)
    return created
