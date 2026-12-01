"""Authenticated chart reads. GET routes never schedule or persist evaluations."""
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import ValidationError, BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from ..database import get_db
from .config import get_current_user_id
from ..models.profile import Profile
from ..schemas.mtf_chart import MTFChartConfig, MTFPreferences, experimental_preset, presentation_preset, pump_flow_preset
from ..services.config_service import config_service
from ..services import mtf_chart_service as service

router = APIRouter(prefix="/api/mtf", tags=["MTF observational chart"])


async def config_or_error(db, uid):
    try:
        return await service.load_config(db, uid)
    except (ValidationError, ValueError) as exc:
        raise HTTPException(422, detail="MTF_CONFIG_REQUIRED: configure o preset experimental") from exc


@router.get("/btc-market")
async def btc_market(response: Response, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    from ..services.mtf_btc_market import get_snapshot
    cfg = await config_or_error(db, uid)
    await db.rollback()  # Release the read transaction before public market I/O.
    response.headers["Cache-Control"] = "no-store"
    return await get_snapshot(cfg)


@router.get("/bootstrap")
async def bootstrap(response: Response, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    response.headers["Cache-Control"] = "private, no-store"
    config = await config_service.get_config(db, "mtf_analysis", uid)
    # Read-only compatibility normalization. Saving persists these new fields.
    if config:
        try:
            config = MTFChartConfig.model_validate(config).model_dump()
        except ValidationError:
            pass  # Keep incomplete configurations editable, never invent missing rules.
    indicators = await config_service.get_config(db, 'indicators', uid)
    from ..services.mtf_config_contract import complete_config, catalog
    effective_config, effective_preset, conversion_error = None, None, None
    try:
        effective_config = complete_config(config or experimental_preset(), indicators)
        effective_preset = complete_config(experimental_preset(), indicators)
    except (ValueError, ValidationError) as exc:
        conversion_error = str(exc)
    profiles = (await db.execute(select(Profile).where(Profile.user_id == uid, Profile.is_active.is_(True)))).scalars().all()
    return {"config": config or None, "effective_config": effective_config, "effective_preset": effective_preset, "conversion_error": conversion_error, "catalog": catalog(), "preset": experimental_preset(), "watchlists": await service.watchlist_options(db, uid),
            "profiles": [{"id": str(p.id), "name": p.name, "default_timeframe": (p.config or {}).get("default_timeframe")} for p in profiles],
            "preferences": await config_service.get_config(db, "mtf_preferences", uid), 'presentation_preset': presentation_preset(),
            'pump_flow_preset': pump_flow_preset(), 'inherited_atr': indicators.get('atr'), 'config_schema': MTFChartConfig.model_json_schema(),
            "mode": "SHADOW", "operational_effect": False}


@router.get('/fear-greed')
async def fear_greed(response: Response, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    from ..services.mtf_fear_greed import get_snapshot
    from ..services.ai_keys_service import get_decrypted_api_key
    cfg = await config_or_error(db, uid)
    settings = cfg.presentation.fear_greed if cfg.presentation else None
    key = await get_decrypted_api_key(db, uid, 'coinmarketcap') if settings and settings.enabled else None
    await db.rollback()
    response.headers['Cache-Control'] = 'private, no-store'
    return await get_snapshot(uid, key, settings)


@router.post("/config/validate")
async def validate_config(payload: MTFChartConfig, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    allowed = {w['id'] for w in await service.watchlist_options(db, uid)}
    if payload.default_watchlist not in allowed or not set(payload.monitored_watchlists) <= allowed:
        raise HTTPException(422, 'WATCHLIST_NOT_OWNED_OR_NOT_SPOT')
    from ..services.profile_runtime_config import canonical_hash
    return {'valid': True, 'config': payload.model_dump(), 'config_hash': canonical_hash(payload.engine_dump()),
            'mode': 'SHADOW', 'operational_effect': False}


@router.put("/config")
async def update_config(payload: MTFChartConfig, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    allowed = {w["id"] for w in await service.watchlist_options(db, uid)}
    if payload.default_watchlist not in allowed or not set(payload.monitored_watchlists) <= allowed:
        raise HTTPException(422, "WATCHLIST_NOT_OWNED_OR_NOT_SPOT")
    from ..services.mtf_progressive_filters import active
    from ..services.profile_runtime_config import canonical_hash
    from ..tasks.mtf_history import schedule_config_refresh, dispatch_pending
    previous = await config_service.get_config(db, "mtf_analysis", uid)
    current = MTFChartConfig.model_validate(previous) if previous else None
    changed = current is None or canonical_hash(current.engine_dump()) != canonical_hash(payload.engine_dump())
    keys = await schedule_config_refresh(db, uid, payload) if changed and ((current is not None and active(current)) or active(payload)) else []
    saved = await config_service.update_config(db, "mtf_analysis", uid, payload.model_dump(), uid,
        change_description="Gráfico MTF: configuração experimental exclusivamente observacional")
    if keys:
        try:
            await dispatch_pending(db, keys)
        except Exception:
            # The configuration and durable jobs already committed together.
            # Maintenance retries publication; never report a failed save after success.
            import logging
            logging.getLogger(__name__).exception('MTF refresh queued; dispatch deferred to maintenance')
            await db.rollback()
    return saved


class MTFDraftRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    config: MTFChartConfig
    symbol: str = Field(min_length=1, max_length=64)
    watchlist_id: str = Field(min_length=1, max_length=64)


@router.post('/config/evaluate')
async def evaluate_config(payload: MTFDraftRequest, response: Response,
                          db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    from ..services.mtf_editor import evaluate_draft
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await evaluate_draft(db, uid, payload.config, payload.symbol, payload.watchlist_id)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.put("/preferences")
async def preferences(payload: MTFPreferences, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    return await config_service.update_config(db, "mtf_preferences", uid, payload.model_dump(), uid,
        change_description="Preferências visuais do Gráfico MTF")


@router.get("/watchlist")
async def watchlist(response: Response, watchlist_id: str, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    response.headers["Cache-Control"] = "private, no-store"
    cfg = await config_or_error(db, uid)
    if watchlist_id == 'l3-consolidated':
        # L3_CHART_PROFILE_DISPLAY_PARITY: neither Shadow admission nor its
        # simulation capacity can hide a profile-approved asset from the chart.
        from ..services.l3_armed_observation import load_l3_armed_display
        from ..services.profile_runtime_config import canonical_hash
        display = await load_l3_armed_display(db, user_id=uid, include_analysis=True)
        items = [{**item, 'price_snapshot_at': item.get('refreshed_at'),
                  'mtf_observation': item['mtf'], 'mtf': display['analyses'].get(item['symbol'])}
                 for item in display['items']]
        from ..services.mtf_structure import enrich_watchlist
        items = await enrich_watchlist(db, uid, watchlist_id, items, cfg)
        return {'items': items, 'total': len(items), 'limited': False,
                'awaiting_data_items': display['awaiting_data_items'],
                'awaiting_data_count': display['awaiting_data_count'],
                'monitored': watchlist_id in cfg.monitored_watchlists,
                'as_of': display['as_of'], 'snapshot_id': canonical_hash(items),
                'executable': False, 'execution_authority': False}
    try:
        items = await service.display_members(db, uid, watchlist_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    latest = await service.latest_evaluations(db, uid, watchlist_id)
    from datetime import datetime, timezone
    from ..services.profile_runtime_config import canonical_hash
    expected_hash = canonical_hash(cfg.engine_dump())
    now = datetime.now(timezone.utc).timestamp()
    from ..services.mtf_profile_score import enrich_member_scores
    items = await enrich_member_scores(db, user_id=uid, items=items, cfg=cfg,
                                      now=datetime.fromtimestamp(now, timezone.utc))
    scores = {item['symbol']: item['profile_score'] for item in items}
    for analysis in latest.values():
        closed_at = analysis.get('candle_close_at_utc')
        stale = not closed_at or now-datetime.fromisoformat(closed_at).timestamp() > cfg.stale_tf_multiplier*service.TF_SECONDS[cfg.stage("trigger")]
        current = scores.get(analysis['symbol']) or {}
        frozen = analysis.get('score') or {}
        score_changed = (not current.get('available') or frozen.get('source') != 'profile_score_v1'
                         or any(frozen.get(k) != current.get(k) for k in
                                ('decision_id', 'matrix_hash', 'profile_hash', 'watchlist_id')))
        if stale or analysis.get('config_hash') != expected_hash or score_changed:
            analysis['status'] = 'NO_TRADE'
            analysis['vetoes'] = list(analysis['vetoes']) + ['PROFILE_SCORE_EVALUATION_CHANGED' if score_changed else 'EVALUATION_STALE' if stale else 'CONFIG_CHANGED']
    from ..services.mtf_risk_audit import publication
    for analysis in latest.values():
        publication(analysis, cfg, now)
    return {"items": [{**item, "mtf": latest.get(item["symbol"])} for item in items[:cfg.max_assets_per_watchlist]],
            "total": len(items), "limited": len(items) > cfg.max_assets_per_watchlist,
            "monitored": watchlist_id in cfg.monitored_watchlists,
            'as_of': datetime.now(timezone.utc).isoformat(),
            'snapshot_id': canonical_hash({'members': items, 'config': expected_hash})}


@router.get('/evaluation')
async def evaluation(response: Response, symbol: str, watchlist_id: str = 'l3-consolidated',
                     profile_id: UUID | None = None,
                     db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    response.headers['Cache-Control'] = 'private, no-store'
    if watchlist_id != 'l3-consolidated':
        raise HTTPException(422, 'OFFICIAL_EVALUATION_REQUIRES_CONSOLIDATED')
    await config_or_error(db,uid)
    from ..services.mtf_progressive_read import evaluation as read
    return await read(db,uid,symbol,profile_id)


@router.get('/chart/candles')
async def candles(response: Response, symbol: str, watchlist_id: str, profile_id: UUID | None = None,
                  db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    response.headers['Cache-Control'] = 'private, no-store'
    cfg = await config_or_error(db,uid)
    from ..services.mtf_progressive_read import candles as read
    try:
        return await read(db,uid,symbol,watchlist_id,profile_id,cfg)
    except ValueError as exc:
        raise HTTPException(409 if str(exc) == 'REFERENCE_PROFILE_CHANGED' else 404,str(exc)) from exc


@router.get("/chart")
async def chart(response: Response, symbol: str, watchlist_id: str, profile_id: UUID | None = None,
                since: str | None = Query(default=None, max_length=64),
                include_preview: bool = True,
                db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    response.headers["Cache-Control"] = "private, no-store"
    cfg = await config_or_error(db, uid)
    try:
        items = await service.display_members(db, uid, watchlist_id)
        member = next((m for m in items if m["symbol"] == symbol), None)
        if member is None:
            raise HTTPException(404, "ASSET_NO_LONGER_IN_WATCHLIST")
        if profile_id and str(profile_id) != str(member.get('profile_id')):
            raise HTTPException(409, 'REFERENCE_PROFILE_CHANGED')
        data = await service.chart_data(db, uid, symbol, member.get("profile_id"), cfg,
                                       watchlist_id=member.get('watchlist_id') or watchlist_id, include_preview=include_preview)
        from ..services.mtf_structure import structure_context
        data = {**data, 'structure_context': structure_context(data, cfg)}
        # A cold chart can outlive an L3 authorization while computing history.
        refreshed = next((m for m in await service.display_members(db, uid, watchlist_id) if m['symbol'] == symbol), None)
        if refreshed is None:
            raise HTTPException(404, 'ASSET_NO_LONGER_IN_WATCHLIST')
        if str(refreshed.get('profile_id')) != str(member.get('profile_id')):
            raise HTTPException(409, 'REFERENCE_PROFILE_CHANGED')
        return service.chart_transport(data, context={'user_id': str(uid), 'watchlist_id': watchlist_id,
            'symbol': symbol, 'profile_id': str(profile_id or member.get('profile_id'))},
            since=since, max_entries=cfg.max_assets_per_watchlist * len(service.TF_SECONDS))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/history")
async def history(symbol: str, watchlist_id: str, before: str | None = None,
                  db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    cfg = await config_or_error(db, uid)
    # Cursor is parsed, never interpolated into SQL. Historical membership may
    # expire; ownership is enforced by the persisted evaluation's user_id.
    from datetime import datetime
    try:
        cursor = datetime.fromisoformat(before) if before else None
    except ValueError as exc:
        raise HTTPException(422, "INVALID_CURSOR") from exc
    rows = (await db.execute(text("""SELECT e.payload,e.observed_at,s.state FROM mtf_chart_evaluations e
        LEFT JOIN LATERAL (SELECT state FROM mtf_chart_shadow_events WHERE evaluation_id=e.id ORDER BY id DESC LIMIT 1) s ON true
        WHERE e.user_id=:uid AND e.symbol=:symbol AND e.watchlist_id=:wid
        AND (CAST(:before AS timestamptz) IS NULL OR e.observed_at < CAST(:before AS timestamptz))
        ORDER BY e.observed_at DESC LIMIT :limit"""), {"uid": uid, "symbol": symbol, "wid": watchlist_id,
        "before": cursor, "limit": cfg.history_page_size})).mappings().all()
    return {"items": [{"evaluation": r["payload"], "shadow": r["state"], "observed_at": r["observed_at"].isoformat()} for r in rows],
            "next_cursor": rows[-1]["observed_at"].isoformat() if len(rows) == cfg.history_page_size else None}


@router.get("/report")
async def report(watchlist_id: str, db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    """Descriptive net expectancy, never a calibration/promotion gate."""
    from statistics import NormalDist
    from math import sqrt
    cfg = await config_or_error(db, uid)
    rows = (await db.execute(text("""WITH final AS (
        SELECT e.payload,e.config_snapshot,s.state FROM mtf_chart_evaluations e
        JOIN LATERAL (SELECT state FROM mtf_chart_shadow_events WHERE evaluation_id=e.id ORDER BY id DESC LIMIT 1) s ON true
        WHERE e.user_id=:uid AND e.watchlist_id=:wid
    ) SELECT payload->'trigger_5m'->>'pattern' AS pattern, payload->>'config_hash' AS config_hash,
        coalesce(config_snapshot->'timeframes'->>'trigger','5m') AS timeframe,
        count(*) AS n, avg((state->>'pnl_pct')::double precision) AS mean_pct,
        stddev_samp((state->>'pnl_pct')::double precision) AS stddev_pct,
        count(*) FILTER (WHERE (state->>'pnl_usdt')::double precision > 0) AS profitable,
        count(*) FILTER (WHERE (state->>'ambiguous')::boolean) AS ambiguous,
        min((config_snapshot->>'fee_per_side_pct')::double precision) AS fee_per_side_pct,
        min((config_snapshot->>'slippage_pct')::double precision) AS slippage_pct
        FROM final WHERE state->>'status' IN ('TP','SL','EXPIRED') AND state->>'pnl_pct' IS NOT NULL
        GROUP BY payload->'trigger_5m'->>'pattern', payload->>'config_hash', coalesce(config_snapshot->'timeframes'->>'trigger','5m')
        ORDER BY pattern,config_hash"""), {"uid": uid, "wid": watchlist_id})).mappings().all()
    groups = []
    for row in rows:
        item = dict(row)
        n = item['n']
        enough = n >= cfg.min_report_sample and item['stddev_pct'] is not None
        half = NormalDist().inv_cdf((1+cfg.confidence_level)/2)*item['stddev_pct']/sqrt(n) if enough else None
        groups.append({**item, 'sample_sufficient': enough,
            'confidence_interval': [item['mean_pct']-half, item['mean_pct']+half] if half is not None else None,
            'positive_fraction': item['profitable']/n if n else None})
    return {'groups': groups, 'confidence_level': cfg.confidence_level, 'calibrated': False,
            'method': 'Normal approximation; descriptive only; overlapping observations are not independent.',
            'origin': 'mtf_chart_shadow_events; latest event per evaluation; pnl net of frozen configured costs',
            'formula': 'mean(pnl_pct) ± NormalQuantile((1+confidence)/2) × stddev_samp(pnl_pct)/sqrt(N)',
            'operational_effect': False}


@router.get("/pump-flow/report")
async def pump_flow_report(response: Response, watchlist_id: str,
                           db: AsyncSession = Depends(get_db), uid: UUID = Depends(get_current_user_id)):
    """Descriptive cohorts of the unchanged MTF Shadow fills, with frozen flow."""
    from ..services.mtf_pump_flow import comparison_report
    response.headers['Cache-Control'] = 'private, no-store'
    cfg = await config_or_error(db, uid)
    return await comparison_report(db, uid, watchlist_id, cfg)
