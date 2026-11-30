"""Pipeline Watchlists API — 4-level institutional funnel (NEW endpoints).

Prefix: /api/watchlists  (plural — separate from existing /api/watchlist)

Routes:
  GET    /api/watchlists                → list user's pipeline watchlists
  POST   /api/watchlists                → create watchlist
  PUT    /api/watchlists/{id}           → update watchlist
  DELETE /api/watchlists/{id}           → delete watchlist
  GET    /api/watchlists/{id}/assets    → resolved assets with livhe data + scores
  POST   /api/watchlists/{id}/refresh   → force re-resolve pipeline
  POST   /api/watchlists/{id}/default-setup → create L1/L2/L3 defaults for a pool
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query, Response
from sqlalchemy import select, text, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db, AsyncSessionLocal
from ..api.config import get_current_user_id
from ..models.pipeline_watchlist import (
    PipelineWatchlist,
    PipelineWatchlistAsset,
    PipelineWatchlistRejection,
)
from ..models.profile import Profile
from ..services.market_data_service import _is_etf_pair
from ..services.pipeline_live_candidates import ConsolidatedL3Candidate, load_live_l3_candidates
from ..services.watchlist_performance_ranking_service import (
    RankingConfigError,
    get_performance_rankings,
)
from ..services.pipeline_rejections import (
    build_analysis_snapshot,
    build_asset_evaluation_trace,
    build_trace_asset,
    evaluate_rejections,
    recompute_rejection_trace,
    rejection_metrics,
)
from ..services.block_condition_timeframe import prepare_block_candle_inputs
from ..utils.pipeline_profile_filters import (
    STRICT_META_FIELDS,
    effective_pipeline_level,
    expected_upstream_watchlist_level,
    resolve_pipeline_dependency,
    select_profile_filter_conditions,
    normalize_watchlist_level,
    uses_pipeline_filters,
    WATCHLIST_STAGE_ORDER,
)
from ..utils.indicator_merge import fetch_merged_indicators

logger = logging.getLogger(__name__)

GATE_TICKERS_URL = "https://api.gateio.ws/api/v4/spot/tickers"
MAX_WATCHLIST_AUTO_REFRESH_DEPTH = 5
_PROFILE_STRING_INDICATORS = {"macd_signal", "psar_trend", "ema_align_label"}

# Default upper bound on how stale `pipeline_watchlist.last_scanned_at` is
# allowed to be before an on-read request triggers a refresh. Tunable via the
# PIPELINE_SCAN_STALE_SECONDS env var. Default 900 s (15 min) so the on-read
# fallback only fires when the in-process pipeline scheduler missed several
# cycles (it normally runs every PIPELINE_SCHEDULER_INTERVAL_SECONDS = 600 s).
_PIPELINE_SCAN_STALE_SECONDS_DEFAULT = 900

# Per-watchlist asyncio locks prevent two concurrent on-read auto-refreshes
# (e.g. /assets and /pipeline/rejected arriving simultaneously after the
# frontend expansion) from both calling _resolve_and_persist and doubling
# the full pipeline computation cost.
_watchlist_refresh_locks: Dict[str, asyncio.Lock] = {}

_L3_DECISION_CONTEXT_FIELDS = (
    "liquidity_score",
    "market_structure_score",
    "momentum_score",
    "signal_score",
    "di_trend",
)
_L3_COMPONENT_FIELDS = (
    "liquidity_score",
    "market_structure_score",
    "momentum_score",
    "signal_score",
)


def _get_watchlist_refresh_lock(watchlist_id: str) -> asyncio.Lock:
    if watchlist_id not in _watchlist_refresh_locks:
        _watchlist_refresh_locks[watchlist_id] = asyncio.Lock()
    return _watchlist_refresh_locks[watchlist_id]


def _numeric_or_none(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _alpha_component_fields(score_row: Any) -> Dict[str, Optional[float]]:
    return {
        field: _numeric_or_none(getattr(score_row, field, None))
        for field in _L3_COMPONENT_FIELDS
    }


def _derive_di_trend(flat_indicators: Dict[str, Any], asset_data: Dict[str, Any]) -> Optional[bool]:
    if "di_trend" in flat_indicators:
        value = flat_indicators.get("di_trend")
        if isinstance(value, bool):
            return value
    if "di_trend" in asset_data:
        value = asset_data.get("di_trend")
        if isinstance(value, bool):
            return value
    di_plus = flat_indicators.get("di_plus", asset_data.get("di_plus"))
    di_minus = flat_indicators.get("di_minus", asset_data.get("di_minus"))
    if di_plus is None or di_minus is None:
        return None
    try:
        return float(di_plus) > float(di_minus)
    except (TypeError, ValueError):
        return None


def _build_on_demand_l3_decision_metrics(
    *,
    watchlist_id: UUID,
    watchlist_name: str,
    score: float,
    flat_indicators: Dict[str, Any],
    component_fields: Dict[str, Any],
    asset_data: Dict[str, Any],
) -> Dict[str, Any]:
    metrics: Dict[str, Any] = {
        "watchlist_id": str(watchlist_id),
        "watchlist_name": watchlist_name,
        "score": score,
    }

    for key, value in (flat_indicators or {}).items():
        if isinstance(value, (int, float, bool, str, type(None))):
            metrics[key] = value

    score_components = {
        field: _numeric_or_none(component_fields.get(field))
        for field in _L3_COMPONENT_FIELDS
    }
    score_components = {
        field: value for field, value in score_components.items()
        if value is not None
    }
    metrics.update(score_components)
    metrics["score_components"] = score_components

    di_trend = _derive_di_trend(flat_indicators or {}, asset_data or {})
    if di_trend is not None:
        metrics["di_trend"] = di_trend

    snapshot = {
        key: {"value": value, "source_group": "api_resolve"}
        for key, value in (flat_indicators or {}).items()
        if isinstance(value, (int, float, bool, type(None)))
    }
    for key in _L3_COMPONENT_FIELDS:
        value = score_components.get(key)
        if value is not None:
            snapshot[key] = {"value": value, "source_group": "decision_context"}
    if di_trend is not None:
        snapshot["di_trend"] = {"value": di_trend, "source_group": "decision_context"}

    metrics["indicators_snapshot"] = snapshot
    return metrics


def _l3_decision_snapshot_complete(metrics: Dict[str, Any]) -> bool:
    snapshot = metrics.get("indicators_snapshot")
    if not isinstance(snapshot, dict):
        return False
    return all(field in snapshot for field in _L3_DECISION_CONTEXT_FIELDS)


def _pipeline_scan_stale_threshold_seconds() -> int:
    raw = os.environ.get("PIPELINE_SCAN_STALE_SECONDS")
    if raw is None or raw == "":
        return _PIPELINE_SCAN_STALE_SECONDS_DEFAULT
    try:
        return max(int(raw), 1)
    except (TypeError, ValueError):
        logger.warning(
            "[Pipeline] Invalid PIPELINE_SCAN_STALE_SECONDS=%r — using default %ds",
            raw, _PIPELINE_SCAN_STALE_SECONDS_DEFAULT,
        )
        return _PIPELINE_SCAN_STALE_SECONDS_DEFAULT


def _normalize_and_validate_watchlist_sources(
    *,
    level: str,
    source_pool_id: Optional[UUID],
    source_watchlist_id: Optional[UUID],
) -> tuple[Optional[UUID], Optional[UUID]]:
    normalized = normalize_watchlist_level(level)

    if normalized == "POOL":
        if source_watchlist_id is not None:
            raise HTTPException(status_code=400, detail="POOL watchlist cannot define source_watchlist_id")
        if source_pool_id is None:
            raise HTTPException(status_code=400, detail="POOL watchlist requires source_pool_id")
        return source_pool_id, None

    if normalized in {"L1", "L2", "L3"}:
        if source_pool_id is not None:
            raise HTTPException(status_code=400, detail=f"{normalized} watchlist cannot define source_pool_id")
        if source_watchlist_id is None:
            raise HTTPException(status_code=400, detail=f"{normalized} watchlist requires source_watchlist_id")
        return None, source_watchlist_id

    return source_pool_id, source_watchlist_id


_WATCHLIST_LEVEL_ROLE = {
    "POOL": "universe_filter",
    "L1": "primary_filter",
    "L2": "score_engine",
    "L3": "acquisition_queue",
}


async def _validate_assignable_profile(
    db: AsyncSession,
    *,
    user_id: UUID,
    profile_id: Optional[UUID],
    level: str,
) -> Optional[Profile]:
    """Reject inactive, foreign, missing, or layer-incompatible assignments."""
    if profile_id is None:
        return None
    profile = (
        await db.execute(
            select(Profile).where(Profile.id == profile_id, Profile.user_id == user_id)
        )
    ).scalars().first()
    if profile is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "PROFILE_NOT_FOUND", "profile_id": str(profile_id)},
        )
    if not profile.is_active:
        raise HTTPException(
            status_code=409,
            detail={"code": "PROFILE_INACTIVE_NOT_ASSOCIABLE", "profile_id": str(profile_id)},
        )
    normalized_level = normalize_watchlist_level(level)
    expected_role = _WATCHLIST_LEVEL_ROLE.get(normalized_level)
    actual_role = str(profile.profile_role or "").strip().lower() or None
    if expected_role and actual_role != expected_role:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PROFILE_WATCHLIST_LAYER_MISMATCH",
                "profile_id": str(profile_id),
                "expected_role": expected_role,
                "actual_role": actual_role,
            },
        )
    return profile


def _passes_profile_filters(
    asset: Dict[str, Any],
    conditions: list,
    logic: str = "AND",
    strict_indicators: bool = False,
) -> bool:
    """Evaluate profile filter conditions against a pipeline asset.

    Meta fields (market_cap, volume_24h, price, change %, spread, depth) are
    STRICT: if the value is None the condition FAILS.  This prevents assets with
    unknown market-cap from slipping through a 'market_cap >= 500M' gate.

    Indicator fields (rsi, adx, atr_pct, …) are LENIENT by default: if the
    indicator is not present in the asset dict the condition is SKIPPED (not
    counted as a fail).  This mirrors ProfileEngine._apply_filters behaviour so
    manual-refresh and Celery pipeline produce consistent results.

    When ``strict_indicators=True`` (pipeline stage mode) indicator conditions
    with missing data are also treated as FAIL.  This prevents assets that have
    never had indicators computed from bypassing EMA/RSI/ADX conditions and
    incorrectly appearing in L1/L2/L3 pipeline stages.
    """
    if not conditions:
        return True
    results = []
    for cond in conditions:
        field = cond.get("field") or cond.get("indicator", "")
        operator = cond.get("operator", ">")
        threshold = cond.get("value")
        if not field:
            continue

        actual = asset.get(field)

        # Alias: profile may store 'change_24h' but asset uses 'price_change_24h'
        if actual is None and field == "change_24h":
            actual = asset.get("price_change_24h")
        if actual is None and field == "price_change_24h":
            actual = asset.get("change_24h")

        if actual is None:
            # Strict meta fields (market_cap, volume_24h, etc.) FAIL when None to prevent
            # assets with unknown values from bypassing filters (e.g., "market_cap >= 5M").
            # Indicator fields (RSI, ADX, etc.) are SKIPPED when None by default, but
            # FAIL when strict_indicators=True (pipeline stage mode) to prevent assets
            # with no computed indicators from bypassing EMA/RSI/ADX conditions.
            if field in STRICT_META_FIELDS or strict_indicators:
                results.append(False)
            continue

        # Between operator
        if operator == "between":
            try:
                min_v = float(cond.get("min", float("-inf")))
                max_v = float(cond.get("max", float("inf")))
                results.append(min_v <= float(actual) <= max_v)
            except (TypeError, ValueError):
                results.append(False)
            continue

        if threshold is None:
            continue
        try:
            actual_f = float(actual)
            threshold_f = float(threshold)
        except (TypeError, ValueError):
            results.append(False)
            continue
        if operator in (">", "gt"):
            results.append(actual_f > threshold_f)
        elif operator in (">=", "gte"):
            results.append(actual_f >= threshold_f)
        elif operator in ("<", "lt"):
            results.append(actual_f < threshold_f)
        elif operator in ("<=", "lte"):
            results.append(actual_f <= threshold_f)
        elif operator in ("==", "=", "eq"):
            results.append(actual_f == threshold_f)
        elif operator in ("!=", "ne"):
            results.append(actual_f != threshold_f)
        else:
            results.append(True)

    if not results:
        return True
    return all(results) if logic.upper() == "AND" else any(results)

router = APIRouter(prefix="/api/watchlists", tags=["Pipeline Watchlists"])
pipeline_router = APIRouter(prefix="/api/pipeline", tags=["Pipeline Watchlists"])


async def _seed_market_metadata_bg(symbols: List[str]) -> None:
    """Background task: fetch Gate.io tickers and upsert into market_metadata.

    Runs after the HTTP response is sent — does not block the request.
    Opens its own DB session so it is independent of the request session.
    Symbols are normalized to BTC_USDT format before comparison with tickers.
    """
    # Normalize symbols to BTC_USDT format (Gate.io uses underscores)
    def _norm(s: str) -> str:
        s = s.upper().strip()
        if "_" not in s and s.endswith("USDT"):
            return s[:-4] + "_USDT"
        return s
    symbol_set = {_norm(s) for s in symbols}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(GATE_TICKERS_URL)
            resp.raise_for_status()
            tickers = resp.json()

        now = datetime.now(timezone.utc)
        rows = []
        for ticker in tickers:
            pair = ticker.get("currency_pair", "")
            if _is_etf_pair(pair) or ticker.get("etf_net_value") is not None:
                continue
            if pair not in symbol_set:
                continue
            price = float(ticker.get("last", 0) or 0)
            change = float(ticker.get("change_percentage", 0) or 0)
            volume = float(ticker.get("quote_volume", 0) or 0)
            if price <= 0:
                continue
            rows.append({"symbol": pair, "price": price, "change": change, "volume": volume, "updated": now})

        if not rows:
            return

        async with AsyncSessionLocal() as db:
            for row in rows:
                try:
                    await db.execute(
                        text("""
                            INSERT INTO market_metadata (symbol, price, price_change_24h, volume_24h, last_updated)
                            VALUES (:symbol, :price, :change, :volume, :updated)
                            ON CONFLICT (symbol) DO UPDATE SET
                                price = :price, price_change_24h = :change,
                                volume_24h = :volume, last_updated = :updated
                        """),
                        row,
                    )
                except Exception:
                    pass
            await db.commit()
        logger.info("[Pipeline] Background seed: upserted market data for %d symbols", len(rows))
    except Exception as e:
        logger.warning("[Pipeline] Background market seed failed: %s", e)


# ── Profile indicator helpers ──────────────────────────────────────────────────

# Map: profile config field name → key in indicators_json (or special source)
FIELD_MAP: Dict[str, str] = {
    # Market metadata (sourced from market_metadata table, not indicators_json)
    "price":               "_meta:price",
    "volume_24h":          "_meta:volume_24h",
    "market_cap":          "_meta:market_cap",
    "change_24h":          "_meta:price_change_24h",
    "price_change_24h":    "_meta:price_change_24h",
    # Indicator fields
    "atr_pct":             "atr_pct",
    "atr_percent":         "atr_percent",
    "rsi":                 "rsi",
    "adx":                 "adx",
    "di_plus":             "di_plus",
    "di_minus":            "di_minus",
    "macd_histogram":      "macd_histogram",
    "bb_width":            "bb_width",
    "zscore":              "zscore",
    "ema_full_alignment":  "ema_full_alignment",
    "ema_trend":           "ema_trend",
    "ema9_gt_ema50":       "ema9_gt_ema50",
    "ema50_gt_ema200":     "ema50_gt_ema200",
    "ema9":                "ema9",
    "ema50":               "ema50",
    "ema200":              "ema200",
    "ema_align_label":     "ema_align_label",
    "volume_spike":        "volume_spike",
    "volume_delta":        "volume_delta",
    "macd":                "macd",
    "macd_signal":         "macd_signal",
    "stoch_k":             "stoch_k",
    "vwap":                "vwap",
    "taker_ratio":         "taker_ratio",
    "ema9_distance_pct":   "ema9_distance_pct",
    "spread_pct":          "spread_pct",
    "orderbook_depth_usdt": "orderbook_depth_usdt",
}

# Human-readable labels
FIELD_LABELS: Dict[str, str] = {
    "_meta:price":         "Price",
    "_meta:volume_24h":    "Vol 24h (Gate Spot)",
    "_meta:market_cap":    "Market Cap",
    "_meta:price_change_24h": "24h%",
    "atr_pct":             "ATR%",
    "atr_percent":         "ATR%",
    "ema_trend":           "EMA Trend",
    "volume_delta":        "Vol Δ",
    "rsi":                 "RSI",
    "adx":                 "ADX",
    "di_plus":             "DI+",
    "di_minus":            "DI-",
    "macd_histogram":      "MACD Hist",
    "bb_width":            "BB Width",
    "zscore":              "Z-Score",
    "ema_full_alignment":  "EMA Full",
    "ema9_gt_ema50":       "EMA 9>50",
    "ema50_gt_ema200":     "EMA 50>200",
    "ema9":                "EMA 9",
    "ema50":               "EMA 50",
    "ema200":              "EMA 200",
    "ema_align_label":     "EMA Align",
    "volume_spike":        "Vol Spike",
    "macd":                "MACD",
    "macd_signal":         "MACD Sig",
    "stoch_k":             "Stoch K",
    "vwap":                "VWAP",
    "taker_ratio":         "Taker Ratio",
    "ema9_distance_pct":   "EMA 9%",
    "spread_pct":          "Spread%",
    "orderbook_depth_usdt": "Depth",
}


def _uses_pipeline_filters(level: Optional[str]) -> bool:
    """Only POOL/L1/L2/L3 enforce profile filters; custom boards are monitoring boards."""
    return uses_pipeline_filters(level)


def _extract_profile_indicator_fields(
    profile_config: Optional[Dict[str, Any]],
    *,
    global_rules: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, str]]:
    """
    Extract the ordered list of unique indicator fields to expose as columns
    in the watchlist table.

    Source priority:
      1. ``price`` — always prepended as the first (mandatory) column.
      2. ``scoring.selected_rule_ids`` — indicators picked in the profile's
         Score tab (mapped via ``global_rules`` → ``rule.indicator``).
         This is the authoritative source per product spec — what users
         enable in the Score Engine drives what they see in the table.
      3. ``filters.conditions[].field`` — legacy fallback when a profile has
         no scoring rules selected (e.g. pre-scoring profiles), or to
         complement scoring with strict filter fields.

    Returns [{"key": "_meta:volume_24h", "label": "Vol 24h (Gate Spot)", "field": "volume_24h"}, ...]
    """
    seen: Dict[str, bool] = {}   # key → already_added (ordered dedup)
    result: List[Dict[str, str]] = []

    def _add(field: str):
        if not field:
            return
        mapped = FIELD_MAP.get(field, field)
        if mapped in seen:
            return
        seen[mapped] = True
        # Prefer label by mapped key; fall back to label by raw field; finally upper-case raw field.
        label = (
            FIELD_LABELS.get(mapped)
            or FIELD_LABELS.get(field)
            or field.replace("_", " ").upper()
        )
        result.append({"key": mapped, "label": label, "field": field})

    # 1) Price is always the first column (product requirement).
    _add("price")

    if not profile_config:
        # Default columns when no profile is assigned (price + market metadata)
        _add("price_change_24h")
        _add("volume_24h")
        _add("market_cap")
        return result

    # 2) Score Engine selected indicators (preferred source).
    scoring_section = profile_config.get("scoring") or {}
    selected_ids_raw = scoring_section.get("selected_rule_ids") or []
    if selected_ids_raw and global_rules:
        sel_set = {str(rid) for rid in selected_ids_raw}
        # Preserve global rule order so columns appear in a stable sequence.
        for rule in global_rules:
            if str(rule.get("id")) in sel_set:
                _add(str(rule.get("indicator") or ""))

    # 3) Filter Conditions (legacy / complement).
    for cond in profile_config.get("filters", {}).get("conditions", []):
        _add(cond.get("field", ""))

    # 4) Auto-expand EMA columns: if any EMA field is referenced, inject
    #    ema9 / ema50 / ema200 + alignment badge in logical order.
    EMA_KEYS = {"ema_full_alignment", "ema9_gt_ema50", "ema50_gt_ema200", "ema9", "ema50", "ema200"}
    if any(k in seen for k in EMA_KEYS):
        result = [r for r in result if r["key"] not in {
            "ema9", "ema50", "ema200", "ema_align_label",
            "ema_full_alignment", "ema9_gt_ema50", "ema50_gt_ema200",
        }]
        seen = {r["key"]: True for r in result}
        for field in ["ema9", "ema50", "ema200", "ema_align_label"]:
            _add(field)

    return result


async def _load_user_score_rules(db: AsyncSession, user_id: UUID) -> List[Dict[str, Any]]:
    """Load the global score rule set for a user.

    Prefers the user's own ``ConfigProfile(config_type='score', pool_id=NULL)``
    (same source ``pipeline_scan`` reads) and falls back to ``DEFAULT_SCORE``
    if the user never customised the score engine. Returns the ``scoring_rules``
    list (each item carries ``id`` + ``indicator`` + thresholds).
    """
    from ..services.seed_service import DEFAULT_SCORE
    try:
        from ..models.config_profile import ConfigProfile as _CP
        row = (await db.execute(
            select(_CP).where(
                _CP.user_id == user_id,
                _CP.pool_id.is_(None),
                _CP.config_type == "score",
            ).order_by(_CP.updated_at.desc()).limit(1)
        )).scalars().first()
        cfg = row.config_json if row and row.config_json else DEFAULT_SCORE
        return list(cfg.get("scoring_rules") or cfg.get("rules") or [])
    except Exception as exc:
        logger.warning("[Pipeline] failed loading user score rules: %s", exc)
        return list(DEFAULT_SCORE.get("scoring_rules") or DEFAULT_SCORE.get("rules") or [])


def _build_live_current_values(
    profile_indicators: List[Dict[str, str]],
    *,
    indicators: Optional[Dict[str, Any]] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve the live value for every column declared in ``profile_indicators``.

    Output is keyed by the column's ``key`` (e.g. ``_meta:price`` or ``adx``)
    so the frontend can render dynamic columns with one lookup per cell.
    Indicator values come from ``indicators`` (flat ``{key: scalar}`` from
    ``fetch_merged_indicators``); market/meta values from ``meta`` (the
    ``PipelineWatchlistAsset`` row dumped to dict, or ``market_metadata``).
    """
    indicators = indicators or {}
    meta = meta or {}
    out: Dict[str, Any] = {}
    _META_SOURCE = {
        "_meta:price":            ("current_price", "price"),
        "_meta:volume_24h":       ("volume_24h",),
        "_meta:market_cap":       ("market_cap",),
        "_meta:price_change_24h": ("price_change_24h", "change_24h"),
    }
    for col in profile_indicators:
        key = col.get("key", "")
        field = col.get("field", "")
        if key in _META_SOURCE:
            for src in _META_SOURCE[key]:
                if meta.get(src) is not None:
                    out[key] = meta.get(src)
                    break
            out.setdefault(key, None)
        else:
            # Indicator: try by raw field then by mapped key.
            v = indicators.get(field)
            if v is None:
                v = indicators.get(key)
            out[key] = v
    return out


async def _fetch_indicators_map(
    db: AsyncSession,
    symbols: List[str],
    *,
    include_stale: bool = False,
    profile_config: Optional[dict] = None,
    market_type: str = "spot",
    user_id=None,
) -> Dict[str, Dict[str, Any]]:
    """Fetch merged indicator values per symbol, returning flat scalar dicts.

    Uses ``fetch_merged_indicators`` which correctly:
      1. Merges across scheduler groups (structural + microstructure).
      2. Unwraps envelope format (``{"value": v, "source": …}`` → ``v``).
      3. Filters stale rows per group staleness limits (unless
         ``include_stale`` is True).
      4. Falls back to legacy rows when the scheduler_group column is absent.

    Returns ``{symbol: {key: scalar, …}}`` — the same contract as the
    previous simple-query implementation so all downstream consumers
    (``build_trace_asset``, on-demand fallback check, score engine) keep
    working without changes.
    """
    if not symbols:
        return {}
    try:
        from ..utils.indicator_merge import fetch_merged_indicators
        merged = await fetch_merged_indicators(db, list(symbols), include_stale=include_stale)
        values = {sym: mi.as_flat_dict() for sym, mi in merged.items()}
        timeframe = (profile_config or {}).get("default_timeframe")
        if timeframe and timeframe != "5m":
            from ..services.indicators_provider import get_timeframe_indicators
            from ..services.indicator_classifier import timeframe_semantics
            exact = await get_timeframe_indicators(db, list(symbols), timeframe=timeframe,
                                                  market_type=market_type, include_stale=include_stale)
            exact_values = {sym: mi.as_flat_dict() for sym, mi in exact.items()}
            if timeframe == "4h" and market_type == "spot":
                from ..services.profile_candles_4h import get_closed_profile_4h
                h4 = await get_closed_profile_4h(db, list(symbols), user_id=user_id)
                exact_values = {sym: {c["indicator"]: c["actual"] for c in cs} for sym, cs in h4.items()}
            for symbol in symbols:
                flat = values.setdefault(symbol, {})
                candle = exact_values.get(symbol, {})
                for key in set(flat) | set(candle):
                    if (key != "price" and not key.startswith(("recent_high_", "recent_low_", "price_change_"))
                            and key != "breakout_distance_pct" and timeframe_semantics(key) == "CANDLE_TIMEFRAME"):
                        flat[key] = candle.get(key)
        return values
    except Exception as exc:
        logger.warning("[Pipeline] indicators fetch failed: %s", exc)
        return {}


async def _compute_indicators_on_demand(
    db: AsyncSession,
    symbols: List[str],
) -> Dict[str, Dict[str, Any]]:
    """
    Fetch OHLCV from Gate.io and compute technical indicators on-demand
    for symbols that have no stored indicators in the DB.
    Results are cached in the indicators table for subsequent requests.
    """
    from ..services.market_data_service import market_data_service
    from ..services.feature_engine import FeatureEngine
    from ..services.seed_service import DEFAULT_INDICATORS
    import asyncio
    import json

    if not symbols:
        return {}

    engine = FeatureEngine(DEFAULT_INDICATORS)
    result: Dict[str, Dict[str, Any]] = {}

    # Semaphore to avoid overwhelming Gate.io public API
    sem = asyncio.Semaphore(8)

    async def _fetch_and_compute(symbol: str):
        async with sem:
            try:
                df = await market_data_service.fetch_ohlcv(symbol, "1h", limit=200)
                if df is None or len(df) < 14:
                    return symbol, {}
                indicators = engine.calculate(df)
                return symbol, indicators
            except Exception as exc:
                logger.debug("[Pipeline] On-demand compute failed for %s: %s", symbol, exc)
                return symbol, {}

    # Cap at 40 to keep response time reasonable (~2-3s max with parallel fetches)
    compute_syms = symbols[:40]
    tasks = [_fetch_and_compute(s) for s in compute_syms]
    computed = await asyncio.gather(*tasks)

    now = datetime.now(timezone.utc)
    cached_count = 0
    for symbol, indicators in computed:
        if not indicators:
            continue
        result[symbol] = indicators
        try:
            await db.execute(
                text("""
                    INSERT INTO indicators (time, symbol, timeframe, indicators_json)
                    VALUES (:time, :symbol, :timeframe, :indicators)
                """),
                {
                    "time":       now,
                    "symbol":     symbol,
                    "timeframe":  "1h",
                    "indicators": json.dumps(indicators),
                },
            )
            cached_count += 1
        except Exception:
            pass

    if cached_count:
        try:
            await db.commit()
            logger.info(
                "[Pipeline] On-demand indicators computed and cached for %d/%d symbols",
                cached_count, len(compute_syms),
            )
        except Exception as exc:
            logger.warning("[Pipeline] Failed to cache on-demand indicators: %s", exc)
            await db.rollback()

    return result


# ── Serializers ────────────────────────────────────────────────────────────────

def _wl_to_dict(
    wl: PipelineWatchlist,
    profile_name: Optional[str] = None,
    source_watchlist_level: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "id":                     str(wl.id),
        "name":                   wl.name,
        "level":                  wl.level,
        "market_mode":            getattr(wl, "market_mode", "spot") or "spot",
        "source_pool_id":         str(wl.source_pool_id) if wl.source_pool_id else None,
        "source_watchlist_id":    str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
        "source_watchlist_level": source_watchlist_level,
        "profile_id":             str(wl.profile_id) if wl.profile_id else None,
        "profile_name":           profile_name,
        "auto_refresh":           wl.auto_refresh,
        "filters_json":           wl.filters_json or {},
        "last_scanned_at":        wl.last_scanned_at.isoformat() if getattr(wl, "last_scanned_at", None) else None,
        "created_at":             wl.created_at.isoformat() if wl.created_at else None,
        "updated_at":             wl.updated_at.isoformat() if wl.updated_at else None,
    }


_CONTRACT_SECTION_TRACE_TYPE = {
    "filters": "filter",
    "signals": "signal",
    "entry_triggers": "entry_trigger",
    "global_entry_triggers": "entry_trigger",
    "block_rules": "block_rule",
}


def _contract_expected_text(expected: Any) -> Optional[str]:
    if isinstance(expected, dict):
        if expected.get("min") is not None or expected.get("max") is not None:
            return f"{expected.get('min')} – {expected.get('max')}"
        if "value" in expected:
            return str(expected["value"])
        return None
    return None if expected is None else str(expected)


def _contract_trace_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Shape one L3 contract feature evaluation like the approved/rejected UI trace.

    The contract names sections in the plural and, for block rules, reports
    whether the *condition* held (PASS = condition true = block tripped). The
    UI expects singular trace types and PASS/OK for a block that did not trip.
    """
    trace_type = _CONTRACT_SECTION_TRACE_TYPE.get(str(item.get("section")), "signal")
    status = str(item.get("status") or "")
    expected = _contract_expected_text(item.get("expected", item.get("target")))
    reason_codes = item.get("reason_codes") or []
    shaped: Dict[str, Any] = {
        "type": trace_type,
        "indicator": item.get("indicator"),
        "name": item.get("indicator"),
        "current_value": item.get("actual"),
        "expected": expected,
        "condition": " ".join(
            str(part) for part in (item.get("indicator"), item.get("operator"), expected)
            if part not in (None, "")
        ),
    }
    if status not in ("PASS", "FAIL"):
        shaped.update(status="SKIPPED", reason=",".join(reason_codes) or status or None)
        if trace_type == "block_rule":
            shaped.update(outcome="SKIPPED", condition_matched=None)
    elif trace_type == "block_rule":
        tripped = status == "PASS"
        shaped.update(status="FAIL" if tripped else "PASS",
                      outcome="TRIPPED" if tripped else "OK", condition_matched=tripped)
    else:
        shaped["status"] = status
    return shaped


def _asset_to_dict(a: PipelineWatchlistAsset, indicators: Optional[Dict[str, Any]] = None, meta: Optional[Dict[str, Any]] = None, override_score: Optional[float] = None) -> Dict[str, Any]:
    ind = indicators or {}
    mt  = meta or {}
    ind_out = {
        "_meta:volume_24h":        float(a.volume_24h)       if a.volume_24h       else mt.get("volume_24h"),
        "_meta:market_cap":        float(a.market_cap)       if a.market_cap       else mt.get("market_cap"),
        "_meta:price_change_24h":  float(a.price_change_24h) if a.price_change_24h else mt.get("price_change_24h"),
        **{k: v for k, v in ind.items() if k in FIELD_MAP.values()},
    }
    # Inject spread_pct and orderbook_depth_usdt from market_metadata if not already
    # present from indicators (these come from the market_metadata table, not feature engine)
    if "spread_pct" not in ind_out or ind_out.get("spread_pct") is None:
        ind_out["spread_pct"] = mt.get("spread_pct")
    if "orderbook_depth_usdt" not in ind_out or ind_out.get("orderbook_depth_usdt") is None:
        ind_out["orderbook_depth_usdt"] = mt.get("orderbook_depth_usdt")

    # Derive di_trend (DI+ > DI-) for the frontend, matching pipeline_scan logic
    if "di_trend" not in ind_out or ind_out.get("di_trend") is None:
        di_p = ind_out.get("di_plus")
        di_m = ind_out.get("di_minus")
        if di_p is not None and di_m is not None:
            try:
                ind_out["di_trend"] = float(di_p) > float(di_m)
            except (TypeError, ValueError):
                pass

    try:
        e9   = float(ind_out.get("ema9")   or 0)
        e50  = float(ind_out.get("ema50")  or 0)
        e200 = float(ind_out.get("ema200") or 0)
        if e9 > 0 and e50 > 0 and e200 > 0:
            if e9 > e50 > e200:
                ind_out["ema_align_label"] = "9>50>200"
            elif e9 > e50 and e50 <= e200:
                ind_out["ema_align_label"] = "9>50"
            elif e9 < e50 < e200:
                ind_out["ema_align_label"] = "9<50<200"
            else:
                ind_out["ema_align_label"] = "mix"
    except (TypeError, ValueError):
        pass

    # ── Anti-bad-entry blocking rules (shared utility) ───────────────────────────
    from ..utils.blocking_rules import check_anti_bad_entry
    _blocked, block_reasons = check_anti_bad_entry({"indicators": ind_out})

    _analysis = a.analysis_snapshot or {}
    return {
        "id":               str(a.id),
        "watchlist_id":     str(a.watchlist_id),
        "symbol":           a.symbol,
        "current_price":    float(a.current_price) if a.current_price else None,
        "price_change_24h": float(a.price_change_24h) if a.price_change_24h else None,
        "volume_24h":       float(a.volume_24h) if a.volume_24h else None,
        "market_cap":       float(a.market_cap) if a.market_cap else None,
        "alpha_score":      override_score if override_score is not None else (float(a.alpha_score) if a.alpha_score is not None else None),
        "entered_at":       a.entered_at.isoformat() if a.entered_at else None,
        "refreshed_at":     a.refreshed_at.isoformat() if getattr(a, "refreshed_at", None) else None,
        "previous_level":   a.previous_level,
        "level_change_at":  a.level_change_at.isoformat() if a.level_change_at else None,
        "level_direction":  a.level_direction,
        "blocked":          _blocked,
        "block_reasons":    block_reasons,
        "analysis_snapshot": _analysis,
        "technical_score": _analysis.get("technical_score"),
        "final_score": _analysis.get("final_score"),
        "social_score": _analysis.get("social_score"),
        "indicators": ind_out,
    }


def _empty_decision_details() -> Dict[str, Any]:
    return {
        "filters": [],
        "indicators": [],
        "conditions": [],
        "current_values": {},
        "expected_values": {},
        "evaluation_trace": [],
    }


def _normalize_decision_snapshot(
    *,
    symbol: str,
    status: str,
    stage: Optional[str],
    profile_id: Optional[str],
    timestamp: Optional[str],
    snapshot: Optional[Dict[str, Any]],
    alpha_score: Optional[float] = None,
    score_rules: Optional[list] = None,
) -> Dict[str, Any]:
    raw_snapshot = snapshot or {}
    raw_details = raw_snapshot.get("details") if isinstance(raw_snapshot.get("details"), dict) else {}
    details = {
        **_empty_decision_details(),
        **raw_details,
    }
    details["filters"] = list(details.get("filters") or [])
    details["indicators"] = list(details.get("indicators") or [])
    details["conditions"] = list(details.get("conditions") or [])
    details["current_values"] = dict(details.get("current_values") or {})
    details["expected_values"] = dict(details.get("expected_values") or {})
    details["evaluation_trace"] = list(details.get("evaluation_trace") or [])

    # alpha_score fallback: explicit arg wins; otherwise read from snapshot
    # (written there by the pipeline since task #84).
    resolved_alpha = alpha_score
    if resolved_alpha is None:
        _snap_score = raw_snapshot.get("alpha_score")
        if _snap_score is not None:
            try:
                resolved_alpha = float(_snap_score)
            except (TypeError, ValueError):
                resolved_alpha = None

    return {
        "symbol": symbol,
        "entry_exhaustion": raw_snapshot.get("entry_exhaustion"),
        "status": raw_snapshot.get("status") or status,
        "stage": raw_snapshot.get("stage") or stage,
        "profile_id": raw_snapshot.get("profile_id") or profile_id,
        "alpha_score": resolved_alpha,
        "score_rules": list(score_rules if score_rules is not None else (raw_snapshot.get("score_rules") or [])),
        "failed_indicators": list(raw_snapshot.get("failed_indicators") or []),
        "conditions": list(raw_snapshot.get("conditions") or details["conditions"]),
        "current_values": dict(raw_snapshot.get("current_values") or details["current_values"]),
        "expected_values": dict(raw_snapshot.get("expected_values") or details["expected_values"]),
        "details": details,
        "timestamp": raw_snapshot.get("timestamp") or timestamp,
        "technical_score": raw_snapshot.get("technical_score"),
        "final_score": raw_snapshot.get("final_score", resolved_alpha),
        "social_score": raw_snapshot.get("social_score"),
    }


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ── CRUD ───────────────────────────────────────────────────────────────────────

@router.get("/")
async def list_watchlists(
    order_by: str = Query("performance_priority", pattern="^(performance_priority|created_at)$"),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """List watchlists, with L3 rows ordered by the canonical performance ranking."""
    result = await db.execute(
        select(PipelineWatchlist)
        .where(PipelineWatchlist.user_id == user_id)
        .order_by(PipelineWatchlist.created_at)
    )
    wls = result.scalars().all()

    rankings: List[Dict[str, Any]] = []
    if order_by == "performance_priority":
        try:
            rankings = await get_performance_rankings(db, user_id, level="L3")
        except RankingConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    ranking_by_watchlist = {
        str(row["watchlist_id"]): row for row in rankings if row.get("watchlist_id")
    }
    ranking_by_profile: Dict[str, Dict[str, Any]] = {}
    for row in rankings:
        ranking_by_profile.setdefault(str(row["profile_id"]), row)

    counts: Dict[UUID, int] = {}
    profile_names: Dict[str, str] = {}
    source_wl_levels: Dict[str, str] = {}

    if wls:
        wl_ids = [w.id for w in wls]
        count_result = await db.execute(
            select(
                PipelineWatchlistAsset.watchlist_id,
                func.count(PipelineWatchlistAsset.id).label("cnt"),
            )
            .where(
                PipelineWatchlistAsset.watchlist_id.in_(wl_ids),
                (PipelineWatchlistAsset.level_direction.is_(None)) |
                (PipelineWatchlistAsset.level_direction == "up"),
            )
            .group_by(PipelineWatchlistAsset.watchlist_id)
        )
        counts = {row.watchlist_id: row.cnt for row in count_result.fetchall()}

        from ..services.pool_service import load_radar_watchlist_eligibility
        radar_memberships = await load_radar_watchlist_eligibility(
            db, user_id=user_id,
            watchlist_ids=[w.id for w in wls if w.market_mode == "spot"],
        )
        if radar_memberships:
            active_rows = (await db.execute(
                select(PipelineWatchlistAsset.watchlist_id, PipelineWatchlistAsset.symbol)
                .where(
                    PipelineWatchlistAsset.watchlist_id.in_(radar_memberships),
                    or_(PipelineWatchlistAsset.level_direction.is_(None),
                        PipelineWatchlistAsset.level_direction == "up"),
                )
            )).fetchall()
            active_by_watchlist = {wid: set() for wid in radar_memberships}
            for row in active_rows:
                if row.symbol in radar_memberships[row.watchlist_id]:
                    active_by_watchlist[row.watchlist_id].add(row.symbol)
            counts.update({wid: len(symbols) for wid, symbols in active_by_watchlist.items()})

        profile_ids = [str(w.profile_id) for w in wls if w.profile_id]
        if profile_ids:
            pname_rows = (await db.execute(
                text("SELECT id::text, name FROM profiles WHERE id::text = ANY(:ids)"),
                {"ids": profile_ids},
            )).fetchall()
            profile_names = {row.id: row.name for row in pname_rows}

        source_ids = [str(w.source_watchlist_id) for w in wls if w.source_watchlist_id]
        if source_ids:
            source_rows = (await db.execute(
                text("SELECT id::text, level FROM pipeline_watchlists WHERE id::text = ANY(:ids)"),
                {"ids": source_ids},
            )).fetchall()
            source_wl_levels = {row.id: row.level for row in source_rows}

    # L3_PROFILE_SUMMARY_COUNTS: collapsed rows and level totals describe
    # profile approvals, just like the expanded tabs and Consolidado display.
    from ..services.l3_profile_consolidation import load_l3_profile_summary_counts
    counts.update(await load_l3_profile_summary_counts(db, user_id=user_id, watchlists=wls))

    def _with_ranking(watchlist: PipelineWatchlist) -> Dict[str, Any]:
        profile_name = profile_names.get(str(watchlist.profile_id)) if watchlist.profile_id else None
        source_level = source_wl_levels.get(str(watchlist.source_watchlist_id)) if watchlist.source_watchlist_id else None
        item = _wl_to_dict(watchlist, profile_name=profile_name, source_watchlist_level=source_level)
        item["asset_count"] = counts.get(watchlist.id, 0)
        ranking = ranking_by_watchlist.get(str(watchlist.id))
        if ranking is None and watchlist.profile_id:
            ranking = ranking_by_profile.get(str(watchlist.profile_id))
        for key in (
            "ev_score", "stat_confidence", "delta_win_rate_vs_baseline",
            "delta_pnl_vs_baseline", "priority", "priority_reason",
            "rank_position", "completed_trades", "win_rate", "tp_4h_rate",
            "avg_pnl_pct", "pnl_total_usdt", "computed_at",
        ):
            item[key] = ranking.get(key) if ranking else None
        item["performance_priority_order"] = ranking.get("rank_position") if ranking else None
        return item

    items = [_with_ranking(watchlist) for watchlist in wls]
    if order_by == "performance_priority":
        level_order = {"POOL": 0, "L1": 1, "L2": 2, "L3": 3}
        items.sort(key=lambda item: (
            level_order.get(str(item.get("level") or "").upper(), 4),
            item.get("performance_priority_order") is None,
            item.get("performance_priority_order") or 0,
            item.get("created_at") or "",
        ))
    return {"watchlists": items, "total": len(items), "order_by": order_by}


async def _l3_public_visibility_floor_seconds(db: AsyncSession, user_id: UUID) -> int:
    """2026-09-18 (part 3): minimum time an authorized L3 candidate stays in
    the public feed, independent of the entry-authorization TTL. See
    ``pipeline_live_candidates.load_recently_authorized_l3_shadows``.

    Best-effort: this is a display-only enrichment, never allowed to break
    the main Approved/Consolidado read on a config-lookup hiccup -- falls
    back to the schema default.
    """
    from ..schemas.spot_engine_config import SpotEngineConfig
    try:
        from ..services.config_service import config_service
        spot = SpotEngineConfig.from_config_json(
            await config_service.get_config(db, "spot_engine", user_id) or {})
        return int(spot.scanner.l3_public_visibility_floor_seconds)
    except Exception as exc:
        logger.warning("[Pipeline] l3_public_visibility_floor_seconds lookup failed for %s: %s", user_id, exc)
        return int(SpotEngineConfig().scanner.l3_public_visibility_floor_seconds)


async def _merge_recent_l3_shadows(
    db: AsyncSession,
    user_id: UUID,
    candidates: List[ConsolidatedL3Candidate],
    *,
    l3_watchlist_id: Optional[UUID] = None,
) -> tuple[List[ConsolidatedL3Candidate], int]:
    """Extend ``candidates`` with any recently-authorized shadow whose symbol
    isn't already present, and return the configured visibility floor so
    callers can stamp ``visible_until`` on every item (old and new alike).

    Best-effort: a failure here must never break the main Approved/
    Consolidado read -- falls back to the untouched ``candidates`` and a
    zero floor (no ``visible_until`` stamped) on any error.
    """
    floor_seconds = await _l3_public_visibility_floor_seconds(db, user_id)
    if floor_seconds <= 0:
        return candidates, floor_seconds
    try:
        from ..services.pipeline_live_candidates import load_recently_authorized_l3_shadows
        present = {(item.watchlist_id, candidate.symbol)
                   for candidate in candidates for item in candidate.contributors}
        recent = await load_recently_authorized_l3_shadows(
            db, user_id=user_id, floor_seconds=floor_seconds, l3_watchlist_id=l3_watchlist_id)
        extra_by_symbol: Dict[str, list] = {}
        for contribution in recent:
            if (contribution.watchlist_id, contribution.symbol) in present:
                continue
            extra_by_symbol.setdefault(contribution.symbol, []).append(contribution)
        merged = list(candidates)
        for symbol, contributions in extra_by_symbol.items():
            merged.append(ConsolidatedL3Candidate(
                symbol=symbol, winner=contributions[0], contributors=tuple(contributions),
            ))
        return merged, floor_seconds
    except Exception as exc:
        logger.warning("[Pipeline] recent-L3-shadow visibility merge failed for %s: %s", user_id, exc)
        return candidates, 0


def _l3_visible_until(authorization: Dict[str, Any], floor_seconds: int) -> Optional[str]:
    raw = authorization.get("evaluated_at")
    if not raw or floor_seconds <= 0:
        return None
    evaluated = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if evaluated.tzinfo is None:
        evaluated = evaluated.replace(tzinfo=timezone.utc)
    return _iso_utc(evaluated + timedelta(seconds=floor_seconds))


@router.get('/l3-consolidated/profile-status')
async def get_l3_consolidated_profile_status(response: Response,
    user_id: UUID = Depends(get_current_user_id), db: AsyncSession = Depends(get_db)):
    from ..services.l3_armed_observation import load_l3_armed_display
    response.headers['Cache-Control'] = 'private, no-store'
    return await load_l3_armed_display(db, user_id=user_id)


@router.get("/l3-consolidated/assets")
async def list_l3_consolidated_assets(
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    response: Response = None,
):
    """L3_ARMED_OBSERVATION_V2: existing external URL, observational ARMED only."""
    from ..services.l3_armed_observation import load_l3_armed_assets
    if response is not None:
        response.headers['Cache-Control'] = 'private, no-store'
    return await load_l3_armed_assets(db, user_id=user_id)


async def load_l3_internal_candidates(*, user_id: UUID, db: AsyncSession):
    """Preserve the internal observer universe independently of the public ARMED feed."""
    candidates = await load_live_l3_candidates(db, user_id=user_id)
    candidates, floor_seconds = await _merge_recent_l3_shadows(db, user_id, candidates)
    items: List[Dict[str, Any]] = []
    for candidate in candidates:
        winner = candidate.winner
        profile_ids = list(dict.fromkeys(str(item.profile_id) for item in candidate.contributors))
        profile_names = list(dict.fromkeys(item.profile_name for item in candidate.contributors))
        freshest = max(
            (item.refreshed_at for item in candidate.contributors if item.refreshed_at is not None),
            default=None,
        )
        items.append({
            **{key: value for key, value in (winner.authorization or {}).items() if not key.startswith("_")},
            "asset_id": str(winner.asset_id),
            "watchlist_id": str(winner.watchlist_id),
            "symbol": candidate.symbol,
            "direction": "SPOT",
            "profile_id": str(winner.profile_id),
            "profile_name": winner.profile_name,
            "alpha_score": winner.alpha_score,
            "current_price": winner.current_price,
            "refreshed_at": _iso_utc(freshest),
            "candidate_count": len(candidate.contributors),
            "candidate_profile_ids": profile_ids,
            "candidate_profile_names": profile_names,
            # 2026-09-18 (part 3): guaranteed minimum visibility floor for
            # external systems polling this feed, independent of the entry
            # authorization TTL. Frontend renders a countdown from this.
            "visible_until": _l3_visible_until(winner.authorization or {}, floor_seconds),
        })

    return {
        "id": "l3-consolidated",
        "name": "L3 Consolidado",
        "level": "L3",
        "virtual": True,
        "read_only": True,
        "semantic": "LIVE_L3_CANDIDATES",
        "authorization_contract": "L3_PUBLIC_AUTHORIZATION_V1",
        "consumer_policy": (
            "Every item here already has executable=true (ALLOW, now < "
            "expires_at, AND a confirmed shadow_id) — PENDING/RETRY "
            "opportunities are excluded from this list, not just flagged. "
            "Deduplicate by authorization_id before placing an order."
        ),
        "items": items,
        "total": len(items),
        "as_of": _iso_utc(datetime.now(timezone.utc)),
    }


@router.post("/")
async def create_watchlist(
    payload: Dict[str, Any] = Body(...),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Create a new pipeline watchlist."""
    name = payload.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")

    def _to_uuid(val: Any) -> Optional[UUID]:
        if not val:
            return None
        try:
            return UUID(str(val))
        except ValueError:
            return None

    try:
        level = normalize_watchlist_level(payload.get("level", "custom"))
    except ValueError:
        raise HTTPException(status_code=400, detail="level must be POOL, L1, L2, L3 or custom")
    # filters_json is kept for backward compatibility but IGNORED at runtime.
    # All filtering is driven exclusively by the associated profile.
    filters = payload.get("filters_json") or {}
    source_pool_id = _to_uuid(payload.get("source_pool_id"))
    source_watchlist_id = _to_uuid(payload.get("source_watchlist_id"))
    source_pool_id, source_watchlist_id = _normalize_and_validate_watchlist_sources(
        level=level,
        source_pool_id=source_pool_id,
        source_watchlist_id=source_watchlist_id,
    )

    raw_mode = payload.get("market_mode", "spot")
    market_mode = "futures" if str(raw_mode).lower() == "futures" else "spot"

    profile_id = _to_uuid(payload.get("profile_id"))
    await _validate_assignable_profile(
        db, user_id=user_id, profile_id=profile_id, level=level
    )
    wl = PipelineWatchlist(
        user_id=user_id,
        name=name,
        level=level,
        market_mode=market_mode,
        source_pool_id=source_pool_id,
        source_watchlist_id=source_watchlist_id,
        profile_id=profile_id,
        auto_refresh=payload.get("auto_refresh", True),
        filters_json=filters,
    )
    db.add(wl)
    await db.commit()
    await db.refresh(wl)
    d = _wl_to_dict(wl)
    d["asset_count"] = 0
    return d


@router.put("/{watchlist_id}")
async def update_watchlist(
    watchlist_id: UUID,
    payload: Dict[str, Any] = Body(...),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing pipeline watchlist."""
    result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")

    def _to_uuid(val: Any) -> Optional[UUID]:
        if not val:
            return None
        try:
            return UUID(str(val))
        except ValueError:
            return None

    if "name" in payload:
        wl.name = payload["name"].strip() or wl.name
    if "level" in payload:
        try:
            next_level = normalize_watchlist_level(payload["level"])
        except ValueError:
            raise HTTPException(status_code=400, detail="level must be POOL, L1, L2, L3 or custom")
    else:
        next_level = wl.level
    next_source_pool_id = _to_uuid(payload["source_pool_id"]) if "source_pool_id" in payload else wl.source_pool_id
    next_source_watchlist_id = (
        _to_uuid(payload["source_watchlist_id"]) if "source_watchlist_id" in payload else wl.source_watchlist_id
    )
    next_source_pool_id, next_source_watchlist_id = _normalize_and_validate_watchlist_sources(
        level=next_level,
        source_pool_id=next_source_pool_id,
        source_watchlist_id=next_source_watchlist_id,
    )
    wl.level = next_level
    wl.source_pool_id = next_source_pool_id
    wl.source_watchlist_id = next_source_watchlist_id
    next_profile_id = _to_uuid(payload["profile_id"]) if "profile_id" in payload else wl.profile_id
    if (
        "profile_id" in payload
        or "level" in payload
        or ("auto_refresh" in payload and bool(payload["auto_refresh"]))
    ):
        await _validate_assignable_profile(
            db, user_id=user_id, profile_id=next_profile_id, level=next_level
        )
    wl.profile_id = next_profile_id
    if "auto_refresh" in payload:
        wl.auto_refresh = bool(payload["auto_refresh"])
    if "filters_json" in payload:
        wl.filters_json = payload["filters_json"]
    if "market_mode" in payload:
        raw_mode = payload["market_mode"]
        wl.market_mode = "futures" if str(raw_mode).lower() == "futures" else "spot"
    wl.updated_at = datetime.now(timezone.utc)

    logger.info(
        "[Watchlist] update %s: source_pool_id=%s, source_watchlist_id=%s, profile_id=%s",
        watchlist_id,
        wl.source_pool_id,
        wl.source_watchlist_id,
        wl.profile_id,
    )

    await db.commit()
    await db.refresh(wl)

    # Include asset_count in response so the frontend list stays consistent
    cnt_result = await db.execute(
        select(func.count(PipelineWatchlistAsset.id)).where(
            PipelineWatchlistAsset.watchlist_id == wl.id,
            (PipelineWatchlistAsset.level_direction.is_(None))
            | (PipelineWatchlistAsset.level_direction == "up"),
        )
    )
    asset_count = cnt_result.scalar() or 0

    d = _wl_to_dict(wl)
    d["asset_count"] = asset_count
    return d


@router.delete("/{watchlist_id}")
async def delete_watchlist(
    watchlist_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Delete a pipeline watchlist and all its assets."""
    result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    await db.delete(wl)
    await db.commit()
    return {"deleted": str(watchlist_id)}


# ── Pipeline resolution ────────────────────────────────────────────────────────

async def _get_base_symbols(
    wl: PipelineWatchlist,
    user_id: UUID,
    db: AsyncSession,
    depth: int = 0,
) -> List[str]:
    """Recursively resolve base symbols for a watchlist from its source.

    Cascade logic:
    - Pool (source_pool_id): always returns raw pool_coins — filters are applied later
    - Levels (source_watchlist_id): reads ACTIVE assets from the immediate parent.
      If the parent has ACTIVE assets → use them (pipeline is up to date).
      If the parent has NO active assets but WAS populated before → return [] (don't
        bypass the pipeline; the parent is temporarily empty after a filter tightening).
      If the parent was NEVER populated → cascade up (initial bootstrap scenario).
    """
    if depth > MAX_WATCHLIST_AUTO_REFRESH_DEPTH:
        logger.warning("Pipeline resolution depth exceeded for wl %s", wl.id)
        return []

    def _normalize_sym(s: str) -> str:
        """Normalize symbol to BTC_USDT format (Gate.io format with underscore).
        Ensures market_metadata lookups succeed since market_metadata uses underscores.
        e.g.: BTCUSDT → BTC_USDT, BTC_USDT → BTC_USDT (unchanged)
        """
        s = s.upper().strip()
        if "_" not in s and s.endswith("USDT"):
            return s[:-4] + "_USDT"
        return s

    normalized_level = normalize_watchlist_level(wl.level)
    parent = await _resolve_upstream_watchlist(wl, user_id, db)
    if parent:
        active_assets = (await db.execute(
            select(PipelineWatchlistAsset).where(
                PipelineWatchlistAsset.watchlist_id == parent.id,
                (PipelineWatchlistAsset.level_direction.is_(None)) |
                (PipelineWatchlistAsset.level_direction == "up"),
            )
        )).scalars().all()

        if active_assets:
            return [_normalize_sym(a.symbol) for a in active_assets]

        asset_history = (await db.execute(
            text("SELECT 1 FROM pipeline_watchlist_assets WHERE watchlist_id = :wid LIMIT 1"),
            {"wid": str(parent.id)},
        )).fetchone()
        rejection_history = (await db.execute(
            text("SELECT 1 FROM pipeline_watchlist_rejections WHERE watchlist_id = :wid LIMIT 1"),
            {"wid": str(parent.id)},
        )).fetchone()

        if _has_persisted_watchlist_decisions(
            has_asset_history=bool(asset_history),
            has_rejection_history=bool(rejection_history),
        ):
            logger.info(
                "[GetBaseSymbols] Parent %s already has a persisted decision snapshot but 0 active assets. "
                "Returning [] to preserve cascade integrity.",
                parent.name,
            )
            return []

        return await _get_base_symbols(parent, user_id, db, depth + 1)

    if expected_upstream_watchlist_level(normalized_level):
        return []

    if wl.source_pool_id:
        # Terminal source: return ALL pool coins. Filtering happens in _resolve_and_persist.
        result = await db.execute(
            text("""
                SELECT symbol FROM pool_coins
                WHERE pool_id = :pool_id AND is_active = TRUE
            """),
            {"pool_id": str(wl.source_pool_id)},
        )
        raw_symbols = [row.symbol for row in result.fetchall()]
        # Normalize symbols to BTC_USDT format so market_metadata lookups work
        normalized = list(dict.fromkeys(_normalize_sym(s) for s in raw_symbols))
        logger.debug(
            "[GetBaseSymbols] Pool %s: %d raw coins → %d normalized symbols",
            wl.source_pool_id, len(raw_symbols), len(normalized),
        )
        return normalized

    return []


def _has_persisted_watchlist_decisions(
    *,
    has_asset_history: bool,
    has_rejection_history: bool,
) -> bool:
    """True when a watchlist was already evaluated, even if nothing was approved."""
    return has_asset_history or has_rejection_history


async def _load_watchlist_profile_config(
    wl: PipelineWatchlist,
    db: AsyncSession,
) -> Optional[Dict[str, Any]]:
    """Load the attached profile config for a watchlist.

    Returns ``None`` when the watchlist has no profile or when the referenced
    profile no longer exists; otherwise returns the profile ``config`` dict.
    """
    if not wl.profile_id:
        return None

    prof_result = await db.execute(
        select(Profile).where(
            Profile.id == wl.profile_id,
            Profile.user_id == wl.user_id,
            Profile.is_active.is_(True),
        )
    )
    prof = prof_result.scalars().first()
    return prof.config if prof else None


async def _resolve_upstream_watchlist(
    wl: PipelineWatchlist,
    user_id: UUID,
    db: AsyncSession,
) -> Optional[PipelineWatchlist]:
    profile_config = await _load_watchlist_profile_config(wl, db)
    effective_level = effective_pipeline_level(
        wl.level,
        source_pool_id=wl.source_pool_id,
        profile_config=profile_config,
    )
    expected_level = expected_upstream_watchlist_level(effective_level)
    if not expected_level:
        return None

    parent = None
    parent_effective_level = None
    if wl.source_watchlist_id:
        parent_result = await db.execute(
            select(PipelineWatchlist).where(
                PipelineWatchlist.id == wl.source_watchlist_id,
                PipelineWatchlist.user_id == user_id,
            )
        )
        parent = parent_result.scalars().first()
        if parent:
            parent_profile_config = await _load_watchlist_profile_config(parent, db)
            parent_effective_level = effective_pipeline_level(
                parent.level,
                source_pool_id=parent.source_pool_id,
                profile_config=parent_profile_config,
            )

    pool_gatekeeper = None
    if effective_level == "L1" and wl.source_pool_id:
        candidates = (await db.execute(
            select(PipelineWatchlist)
            .where(
                PipelineWatchlist.user_id == user_id,
                PipelineWatchlist.source_pool_id == wl.source_pool_id,
                PipelineWatchlist.id != wl.id,
            )
            .order_by(PipelineWatchlist.created_at.asc())
        )).scalars().all()
        for candidate in candidates:
            candidate_profile_config = await _load_watchlist_profile_config(candidate, db)
            candidate_level = effective_pipeline_level(
                candidate.level,
                source_pool_id=candidate.source_pool_id,
                profile_config=candidate_profile_config,
            )
            if candidate_level == "POOL":
                pool_gatekeeper = candidate
                break

    dependency = resolve_pipeline_dependency(
        level=effective_level,
        source_pool_id=wl.source_pool_id,
        source_watchlist_id=wl.source_watchlist_id,
        source_watchlist_level=parent_effective_level,
        pool_gate_watchlist_id=pool_gatekeeper.id if pool_gatekeeper else None,
    )
    if dependency["error"]:
        logger.error(
            {
                "type": "INVALID_SOURCE_CONFIG",
                "watchlist_id": str(wl.id),
                "level": effective_level,
                "message": "Missing explicit upstream dependency for pipeline stage.",
                "expected_upstream_level": dependency["expected_upstream_level"],
                "source_pool_id": str(wl.source_pool_id) if wl.source_pool_id else None,
                "source_watchlist_id": str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
                "source_watchlist_level": parent_effective_level,
                "error": dependency["error"],
            }
        )
        return None

    if dependency["resolution"] == "implicit_pool_gate" and pool_gatekeeper:
        logger.info(
            "[Pipeline] %s (%s): resolved legacy POOL dependency via watchlist %s",
            wl.name,
            effective_level,
            pool_gatekeeper.id,
        )
        return pool_gatekeeper

    return parent


async def _load_active_watchlist_assets(
    watchlist_id: UUID,
    db: AsyncSession,
) -> List[PipelineWatchlistAsset]:
    """Load active assets for a watchlist snapshot.

    Active assets are rows whose ``level_direction`` is ``NULL`` or ``"up"``.
    Results are ordered by descending alpha score so the API and UI keep the
    highest-ranked assets first while still returning unrated rows last.
    """
    assets_result = await db.execute(
        select(PipelineWatchlistAsset)
        .where(
            PipelineWatchlistAsset.watchlist_id == watchlist_id,
            (PipelineWatchlistAsset.level_direction.is_(None)) |
            (PipelineWatchlistAsset.level_direction == "up"),
        )
        .order_by(PipelineWatchlistAsset.alpha_score.desc().nullslast())
    )
    return assets_result.scalars().all()


async def _intersect_assets_with_active_parent(
    wl: PipelineWatchlist,
    assets: List[PipelineWatchlistAsset],
    db: AsyncSession,
    _visited: Optional[set[UUID]] = None,
) -> List[PipelineWatchlistAsset]:
    """Fail closed against the complete persisted parent chain."""
    if not assets:
        return assets
    if getattr(wl, "source_pool_id", None):
        from ..services.pool_service import load_radar_watchlist_eligibility
        memberships = await load_radar_watchlist_eligibility(
            db, user_id=wl.user_id, watchlist_ids=[wl.id],
            market_type=getattr(wl, "market_mode", None) or "spot",
        )
        if wl.id in memberships:
            assets = [asset for asset in assets if asset.symbol in memberships[wl.id]]
    if not wl.source_watchlist_id or not assets:
        return assets
    visited = set(_visited or set())
    if wl.id in visited:
        return []
    visited.add(wl.id)
    parent = (await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == wl.source_watchlist_id,
            PipelineWatchlist.user_id == wl.user_id,
            PipelineWatchlist.market_mode == (getattr(wl, "market_mode", None) or "spot"),
        )
    )).scalars().first()
    if parent is None:
        return []
    expected_parent = {"L1": "POOL", "L2": "L1", "L3": "L2"}.get(
        str(wl.level or "").upper()
    )
    if expected_parent and str(parent.level or "").upper() != expected_parent:
        return []
    parent_assets = await _load_active_watchlist_assets(parent.id, db)
    parent_assets = await _intersect_assets_with_active_parent(
        parent,
        parent_assets,
        db,
        _visited=visited,
    )
    parent_symbols = {asset.symbol for asset in parent_assets}
    return [asset for asset in assets if asset.symbol in parent_symbols]


async def _replace_rejection_snapshot(
    wl: PipelineWatchlist,
    rows: List[Dict[str, Any]],
    db: AsyncSession,
) -> None:
    await db.execute(
        text("DELETE FROM pipeline_watchlist_rejections WHERE watchlist_id = :wid"),
        {"wid": str(wl.id)},
    )
    for row in rows:
        db.add(
            PipelineWatchlistRejection(
                watchlist_id=wl.id,
                user_id=wl.user_id,
                profile_id=wl.profile_id,
                symbol=row["symbol"],
                stage=row["stage"],
                failed_type=row["failed_type"],
                failed_indicator=row["failed_indicator"],
                condition_text=row["condition"],
                current_value=row.get("current_value"),
                expected_value=row.get("expected"),
                evaluation_trace=row.get("evaluation_trace") or [],
                analysis_snapshot=row.get("analysis_snapshot") or {},
                recorded_at=datetime.now(timezone.utc),
            )
        )


def _log_watchlist_processing_summary(
    *,
    level: str,
    input_count: int,
    approved_count: int,
    rejected_count: int,
    watchlist_id: UUID,
) -> None:
    if level == "POOL":
        logger.info("[POOL] scanned: %d assets", input_count)
        logger.info("[POOL] approved: %d", approved_count)
        return

    if level == "L1":
        total_processed = approved_count + rejected_count
        logger.info("[L1] input received: %d assets", input_count)
        logger.info("[L1] approved: %d", approved_count)
        logger.info("[L1] rejected: %d", rejected_count)
        logger.info("[L1] total processed: %d", total_processed)
        if total_processed != input_count:
            message = (
                f"Asset count mismatch: processed {total_processed} "
                f"but received {input_count}"
            )
            logger.error(
                {
                    "type": "PIPELINE_INCONSISTENCY",
                    "watchlist_id": str(watchlist_id),
                    "level": level,
                    "expected": input_count,
                    "actual": total_processed,
                    "message": message,
                }
            )


def _should_refresh_for_upstream_delta(
    *,
    persisted_symbols: set[str],
    upstream_symbols: set[str],
    exact_match: bool,
) -> bool:
    """Decide whether a persisted snapshot drifted from its upstream source.

    Monitoring boards must exactly mirror their source set, so `exact_match=True`
    refreshes on any addition or removal. Filtered pipeline levels are expected to
    be subsets of their upstream universe, so `exact_match=False` only refreshes
    when a persisted symbol no longer exists upstream.

    Args:
        persisted_symbols: Active symbols currently stored for the watchlist.
        upstream_symbols: Symbols currently available from the watchlist source.
        exact_match: True for monitoring boards, False for filtered POOL/L1/L2/L3 stages.
    """
    if exact_match:
        return persisted_symbols != upstream_symbols
    return not persisted_symbols.issubset(upstream_symbols)


def _watchlist_requires_exact_upstream_sync(effective_level: str) -> bool:
    """True when a watchlist snapshot must exactly mirror its upstream symbol set."""
    return effective_level in {"custom", "POOL"}


def _is_upstream_scan_newer(
    parent_last_scanned_at: Optional[datetime],
    child_last_scanned_at: Optional[datetime],
) -> bool:
    """True when the upstream watchlist was scanned after its child snapshot.

    ``None`` for the parent means there is no known upstream scan yet. ``None``
    for the child means the child snapshot has never been refreshed and should
    therefore be considered stale as soon as the parent has a scan timestamp.
    """
    return bool(
        parent_last_scanned_at and (
            child_last_scanned_at is None or parent_last_scanned_at > child_last_scanned_at
        )
    )


async def _auto_refresh_watchlist_assets_if_needed(
    wl: PipelineWatchlist,
    assets: List[PipelineWatchlistAsset],
    *,
    effective_level: str,
    user_id: UUID,
    db: AsyncSession,
    depth: int = 0,
) -> List[PipelineWatchlistAsset]:
    """Repair stale pipeline snapshots before returning assets to the UI.

    Args:
        wl: Watchlist being served.
        assets: Current active snapshot rows for ``wl``.
        effective_level: Resolved stage name ("custom", "POOL", "L1", "L2", or "L3").
        user_id: Owner used to validate upstream watchlist lookups.
        db: Async database session.
        depth: Current recursion depth, capped by ``MAX_WATCHLIST_AUTO_REFRESH_DEPTH``.
    """
    if not wl.auto_refresh or depth > MAX_WATCHLIST_AUTO_REFRESH_DEPTH:
        return assets

    parent = None
    parent_assets: List[PipelineWatchlistAsset] = []
    if expected_upstream_watchlist_level(effective_level):
        parent = await _resolve_upstream_watchlist(wl, user_id, db)
        if parent and parent.auto_refresh:
            parent_assets = await _load_active_watchlist_assets(parent.id, db)
            parent_profile_config = await _load_watchlist_profile_config(parent, db)
            parent_effective_level = effective_pipeline_level(
                parent.level,
                source_pool_id=parent.source_pool_id,
                profile_config=parent_profile_config,
            )
            parent_assets = await _auto_refresh_watchlist_assets_if_needed(
                parent,
                parent_assets,
                effective_level=parent_effective_level,
                user_id=user_id,
                db=db,
                depth=depth + 1,
            )
            await db.refresh(parent)

    refresh_reason: Optional[str] = None

    if not assets:
        refresh_reason = "empty_assets"

    if refresh_reason is None:
        persisted_symbols = {a.symbol for a in assets}
        upstream_symbols = (
            {a.symbol for a in parent_assets}
            if parent is not None
            else set(await _get_base_symbols(wl, user_id, db, depth=depth))
        )
        if _should_refresh_for_upstream_delta(
            persisted_symbols=persisted_symbols,
            upstream_symbols=upstream_symbols,
            exact_match=_watchlist_requires_exact_upstream_sync(effective_level),
        ):
            refresh_reason = "upstream_delta"
        elif (
            parent
            and _is_upstream_scan_newer(parent.last_scanned_at, wl.last_scanned_at)
        ):
            refresh_reason = "upstream_drift"

    # ── Staleness fallback ────────────────────────────────────────────────
    # If the in-process pipeline scheduler has not landed a cycle for this
    # watchlist (last_scanned_at is NULL or older than the threshold), fire a
    # refresh so the Rejected tab and approved-assets snapshot reflect current
    # indicator values instead of returning an empty / stale snapshot.  This
    # is the second arm of Task #92 — without it, fresh databases (or those
    # whose Celery worker never ran) keep serving an empty
    # `pipeline_watchlist_rejections` table forever.
    if refresh_reason is None:
        threshold_seconds = _pipeline_scan_stale_threshold_seconds()
        last_scanned = wl.last_scanned_at
        if last_scanned is None:
            refresh_reason = "never_scanned"
        else:
            if last_scanned.tzinfo is None:
                last_scanned = last_scanned.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - last_scanned).total_seconds()
            if age_seconds > threshold_seconds:
                refresh_reason = "stale_threshold"

    if refresh_reason is None:
        return assets

    logger.info(
        "[Pipeline] Auto-refresh firing for wl=%s level=%s reason=%s "
        "assets=%d last_scanned_at=%s",
        wl.id, effective_level, refresh_reason,
        len(assets),
        wl.last_scanned_at.isoformat() if wl.last_scanned_at else None,
    )

    lock = _get_watchlist_refresh_lock(str(wl.id))
    if lock.locked():
        # Another concurrent request is already running _resolve_and_persist
        # for this watchlist (e.g. /assets and /pipeline/rejected arriving
        # at the same instant). Skip the duplicate — the first one will
        # update the DB and the caller can use the now-fresh snapshot.
        logger.debug(
            "[Pipeline] Auto-refresh skipped for wl=%s (refresh already in progress)",
            wl.id,
        )
        return assets
    async with lock:
        await _resolve_and_persist(wl, user_id, db)
        return await _load_active_watchlist_assets(wl.id, db)


async def _resolve_and_persist_bg(watchlist_id_str: str, user_id_str: str) -> None:
    """Background-safe wrapper for _resolve_and_persist.

    Creates its own DB session so it can safely run after the HTTP response
    has already been sent (BackgroundTasks).  Uses the same per-watchlist
    lock as the inline path to prevent duplicate concurrent refreshes.
    """
    lock = _get_watchlist_refresh_lock(watchlist_id_str)
    if lock.locked():
        return  # another refresh already running
    async with AsyncSessionLocal() as db:
        try:
            from uuid import UUID as _UUID
            wl_id = _UUID(watchlist_id_str)
            uid = _UUID(user_id_str)
            result = await db.execute(
                select(PipelineWatchlist).where(
                    PipelineWatchlist.id == wl_id,
                    PipelineWatchlist.user_id == uid,
                )
            )
            wl = result.scalars().first()
            if wl:
                async with lock:
                    await _resolve_and_persist(wl, uid, db)
        except Exception as exc:
            logger.warning(
                "[Pipeline] Background refresh failed for wl=%s: %s",
                watchlist_id_str, exc,
            )


async def _clear_disabled_watchlist_snapshot(
    db: AsyncSession, watchlist_id: UUID
) -> None:
    """Remove current opportunity state while preserving decisions and trades."""
    await db.execute(
        text("DELETE FROM pipeline_watchlist_assets WHERE watchlist_id = :wid"),
        {"wid": str(watchlist_id)},
    )
    await db.execute(
        text("DELETE FROM pipeline_watchlist_rejections WHERE watchlist_id = :wid"),
        {"wid": str(watchlist_id)},
    )
    await db.commit()


async def _resolve_and_persist(
    wl: PipelineWatchlist,
    user_id: UUID,
    db: AsyncSession,
) -> List[Dict[str, Any]]:
    """
    Resolve pipeline, apply filters, upsert pipeline_watchlist_assets,
    detect level transitions, and return enriched asset list.
    """
    if not wl.auto_refresh or not wl.profile_id:
        await _clear_disabled_watchlist_snapshot(db, wl.id)
        return []
    active_profile = (
        await db.execute(
            select(Profile.id).where(
                Profile.id == wl.profile_id,
                Profile.user_id == user_id,
                Profile.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if active_profile is None:
        await _clear_disabled_watchlist_snapshot(db, wl.id)
        return []

    base_symbols = await _get_base_symbols(wl, user_id, db)
    if wl.level == "L3" and getattr(wl, "market_mode", "spot") == "spot":
        from ..services.l3_watchlist_publication import publish_l3_watchlist
        try:
            return await publish_l3_watchlist(db, user_id=user_id, watchlist=wl, symbols=base_symbols)
        except BaseException:
            await db.rollback()
            raise
    if not base_symbols:
        # No upstream symbols — mark all existing active assets as 'down'
        # so the watchlist properly reflects the empty upstream state.
        now = datetime.now(timezone.utc)
        await db.execute(
            text("""
                UPDATE pipeline_watchlist_assets
                SET level_direction = 'down',
                    level_change_at = :now
                WHERE watchlist_id = :wid
                  AND level_direction IS DISTINCT FROM 'down'
            """),
            {"wid": str(wl.id), "now": now},
        )
        await db.execute(
            text("DELETE FROM pipeline_watchlist_rejections WHERE watchlist_id = :wid"),
            {"wid": str(wl.id)},
        )
        await db.commit()
        return []

    # NOTE: filters_json on the watchlist is partially respected at runtime.
    # Most filtering criteria (require_signal, market_cap, volume, etc.) come
    # exclusively from the associated Profile (profile.config.filters.conditions).
    # Exception: filters_json.min_alpha_score IS enforced for all effective levels —
    # assets that pass all indicator gates but have a score below this threshold
    # are moved to the Rejected tab with reason "Alpha Score < threshold".

    # Fetch market metadata for these symbols (include liquidity columns so profile
    # filter conditions on spread_pct / orderbook_depth_usdt can be evaluated).
    try:
        meta_rows = await db.execute(
            text("""
                SELECT symbol, price, price_change_24h, volume_24h, market_cap,
                       spread_pct, orderbook_depth_usdt
                FROM market_metadata
                WHERE symbol = ANY(:symbols)
            """),
            {"symbols": list(base_symbols)},
        )
        meta_map = {
            r.symbol: {
                "price":                float(r.price) if r.price else 0.0,
                "price_change_24h":     float(r.price_change_24h) if r.price_change_24h else 0.0,
                "volume_24h":           float(r.volume_24h) if r.volume_24h is not None else None,
                "market_cap":           float(r.market_cap) if r.market_cap is not None else None,
                "spread_pct":           float(r.spread_pct) if r.spread_pct is not None else None,
                "orderbook_depth_usdt": float(r.orderbook_depth_usdt) if r.orderbook_depth_usdt is not None else None,
            }
            for r in meta_rows.fetchall()
        }
    except Exception:
        try:
            # Fallback: spread_pct / orderbook_depth_usdt columns may not exist yet
            meta_rows = await db.execute(
                text("""
                    SELECT symbol, price, price_change_24h, volume_24h, market_cap
                    FROM market_metadata
                    WHERE symbol = ANY(:symbols)
                """),
                {"symbols": list(base_symbols)},
            )
            meta_map = {
                r.symbol: {
                    "price":            float(r.price) if r.price else 0.0,
                    "price_change_24h": float(r.price_change_24h) if r.price_change_24h else 0.0,
                    "volume_24h":       float(r.volume_24h) if r.volume_24h is not None else None,
                    "market_cap":       float(r.market_cap) if r.market_cap is not None else None,
                }
                for r in meta_rows.fetchall()
            }
        except Exception:
            meta_map = {}

    # On-demand orderbook metrics: when spread_pct / orderbook_depth_usdt are NULL
    # in market_metadata, fetch from exchange API so profile filter conditions on
    # these strict-meta fields can be evaluated (NULL → FAIL in strict mode).
    if base_symbols and meta_map:
        import asyncio as _aio
        need_orderbook = [
            s for s in base_symbols
            if meta_map.get(s) and meta_map[s].get("spread_pct") is None
        ]
        if need_orderbook:
            try:
                from ..services.market_data_service import market_data_service
                sem = _aio.Semaphore(8)

                async def _fetch_ob(sym: str):
                    async with sem:
                        return sym, await market_data_service.fetch_orderbook_metrics(sym, depth=10)

                ob_results = await _aio.gather(
                    *[_fetch_ob(s) for s in need_orderbook[:40]],
                    return_exceptions=True,
                )
                _ob_now = datetime.now(timezone.utc)
                for item in ob_results:
                    if isinstance(item, Exception):
                        continue
                    sym, ob = item
                    if not ob:
                        continue
                    if sym in meta_map:
                        meta_map[sym]["spread_pct"] = ob.get("spread_pct")
                        meta_map[sym]["orderbook_depth_usdt"] = ob.get("orderbook_depth_usdt")
                    # Persist to DB for subsequent requests
                    try:
                        await db.execute(
                            text("""
                                INSERT INTO market_metadata (symbol, spread_pct, orderbook_depth_usdt, last_updated)
                                VALUES (:sym, :spread, :depth, :ts)
                                ON CONFLICT (symbol) DO UPDATE SET
                                    spread_pct = COALESCE(:spread, market_metadata.spread_pct),
                                    orderbook_depth_usdt = COALESCE(:depth, market_metadata.orderbook_depth_usdt),
                                    last_updated = :ts
                            """),
                            {"sym": sym, "spread": ob.get("spread_pct"), "depth": ob.get("orderbook_depth_usdt"), "ts": _ob_now},
                        )
                    except Exception:
                        pass
                try:
                    await db.commit()
                except Exception:
                    pass
            except Exception as _e:
                logger.debug("[Pipeline] On-demand orderbook fetch in _resolve_and_persist: %s", _e)

    # Load indicators for scoring + signal evaluation
    ind_map: Dict[str, Dict] = {}
    try:
        from ..utils.indicator_merge import fetch_merged_indicators as _fmi
        _merged_by_sym = await _fmi(db, list(base_symbols), include_stale=True)
        ind_map = {sym: mi.as_flat_dict() for sym, mi in _merged_by_sym.items()}
    except Exception:
        pass

    # Load pre-computed alpha scores (used as fallback when no rules configured)
    precomp_component_map: Dict[str, Dict[str, Optional[float]]] = {}
    try:
        score_rows = (await db.execute(
            text("""
                SELECT DISTINCT ON (symbol)
                    symbol, score,
                    liquidity_score, market_structure_score,
                    momentum_score, signal_score
                FROM alpha_scores
                WHERE symbol = ANY(:symbols)
                  AND time > now() - interval '2 hours'
                ORDER BY symbol, time DESC
            """),
            {"symbols": list(base_symbols)},
        )).fetchall()
        precomp_score_map = {r.symbol: float(r.score) if r.score else 0.0 for r in score_rows}
        precomp_component_map = {r.symbol: _alpha_component_fields(r) for r in score_rows}
    except Exception:
        precomp_score_map = {}
        precomp_component_map = {}

    # Compute live alpha scores using the user's global score config
    from ..services.score_engine import ScoreEngine as _SE, merge_score_config
    from ..services.seed_service import DEFAULT_SCORE
    from ..services.config_service import config_service as _cs

    global_score_config = DEFAULT_SCORE
    try:
        cfg = await _cs.get_config(db, "score", user_id)
        if cfg and cfg.get("scoring_rules"):
            global_score_config = cfg
    except Exception:
        pass

    # Load profile config — the SINGLE source of truth for all filtering
    profile_config_full = None
    profile_name = None
    profile_version = None
    if wl.profile_id:
        try:
            prof_res = await db.execute(select(Profile).where(
                Profile.id == wl.profile_id,
                Profile.user_id == user_id,
                Profile.is_active.is_(True),
            ))
            prof = prof_res.scalars().first()
            if not prof:
                await _clear_disabled_watchlist_snapshot(db, wl.id)
                return []
            profile_config_full = prof.config
            profile_name = prof.name
            profile_version = prof.profile_version
        except Exception as e:
            logger.debug("Failed to load profile %s: %s", wl.profile_id, e)

    # Merge global scoring rules with profile weights so both are respected
    merged_score_config = merge_score_config(global_score_config, profile_config_full)
    _score_engine = _SE(merged_score_config)
    live_score_map: Dict[str, float] = {}
    score_rules_map: Dict[str, list] = {}
    for sym in base_symbols:
        ind = ind_map.get(sym, {})
        meta = meta_map.get(sym, {})
        if sym in precomp_score_map:
            live_score_map[sym] = precomp_score_map.get(sym, 0.0)
            if ind:
                eval_data = {
                    **ind,
                    "price":      meta.get("price", 0),
                    "volume_24h": meta.get("volume_24h", 0),
                    "market_cap": meta.get("market_cap", 0),
                    "change_24h": meta.get("price_change_24h", 0),
                }
                _, score_rules_map[sym] = _score_engine.compute_score_with_breakdown(eval_data)
        elif ind:
            eval_data = {
                **ind,
                "price":      meta.get("price", 0),
                "volume_24h": meta.get("volume_24h", 0),
                "market_cap": meta.get("market_cap", 0),
                "change_24h": meta.get("price_change_24h", 0),
            }
            # Task #193: single robust call for both score + per-rule
            # breakdown — avoids the duplicate compute the prior pair of
            # calls incurred for every asset in the watchlist loop.
            r, score_rules_map[sym] = _score_engine.compute_score_with_breakdown(eval_data)
            live_score_map[sym] = round(r.get("total_score", 0), 1)
        else:
            live_score_map[sym] = precomp_score_map.get(sym, 0.0)

    # Only consider scoring data available if we have REAL indicator data,
    # pre-computed scores, or market metadata — not just fallback zeros from
    # the live_score_map dict comprehension.  This prevents the min_score gate
    # from filtering out all assets on the first refresh when no data exists.
    scoring_data_available = bool(ind_map) or bool(precomp_score_map) or bool(meta_map)

    # Extract profile-level filter settings
    pf_cfg = (profile_config_full or {}).get("filters", {})
    p_conditions = pf_cfg.get("conditions", [])
    p_logic = pf_cfg.get("logic", "AND")
    profile_min_score: float = float(pf_cfg.get("min_score", 0))
    profile_require_signal: bool = bool(pf_cfg.get("require_signal", False))
    # Watchlist-level minimum score (filters_json.min_alpha_score).  Applied at ALL
    # effective levels — distinct from profile_min_score which is L2/L3 only.
    wl_min_score: float = float((wl.filters_json or {}).get("min_alpha_score") or 0)

    # Source-pool watchlists with actual profile filter conditions must honor that
    # profile even if legacy data stored them as "custom". Those legacy boards are
    # treated as POOL (Stage 0). Pure custom boards without filter conditions remain
    # in monitoring mode.
    effective_level = effective_pipeline_level(
        wl.level,
        source_pool_id=wl.source_pool_id,
        profile_config=profile_config_full,
    )
    if effective_level == "POOL" and not _uses_pipeline_filters(wl.level):
        logger.info(
            "[Pipeline] %s (%s): source-pool watchlist promoted to POOL so universe filter conditions are enforced.",
            wl.name,
            wl.level,
        )
    should_apply_min_score = effective_level in ("L2", "L3")
    should_require_signal = effective_level == "L3"

    # Evaluate signals when the PROFILE requires them
    sig_conditions = []
    if profile_config_full:
        sig_conditions = (
            profile_config_full.get("entry_triggers", {}).get("conditions") or
            profile_config_full.get("signals", {}).get("conditions") or
            []
        )

    signal_status: Dict[str, bool] = {}
    if profile_require_signal and sig_conditions:
        from ..services.signal_engine import SignalEngine as _SigE
        sig_cfg = (profile_config_full or {}).get("signals", {})
        _sig_engine = _SigE(sig_cfg)
        for sym in base_symbols:
            ind = ind_map.get(sym, {})
            alpha = live_score_map.get(sym, 0.0)
            sig_result = _sig_engine.evaluate(ind, alpha)
            signal_status[sym] = sig_result.get("signal", False)
    elif profile_require_signal and not sig_conditions:
        # No signal conditions configured in profile — treat all as passing
        for sym in base_symbols:
            signal_status[sym] = True

    now = datetime.now(timezone.utc)
    candidate_assets: List[Dict[str, Any]] = []

    for symbol in base_symbols:
        alpha = live_score_map.get(symbol, 0.0)

        meta = meta_map.get(symbol, {})
        ind = ind_map.get(symbol, {})
        # Build asset dict via the shared helper so the merge contract
        # (indicators_json wins; meta None never shadows a real indicator
        # value) is identical between this path and `get_watchlist_assets`.
        # See `pipeline_rejections.build_trace_asset` for the full
        # invariants — task #69.
        asset_entry = build_trace_asset(
            symbol,
            indicators=ind,
            meta=meta,
            alpha_score=alpha if scoring_data_available else None,
        )
        candidate_assets.append(asset_entry)

    # WATCHLIST_BLOCK_EXACT_TIMEFRAME: refresh must use the same candle inputs
    # as the scanner, including futures market scope.
    assets_out = await prepare_block_candle_inputs(
        db, [{**asset, "is_futures": getattr(wl, "market_mode", "spot") == "futures"}
             for asset in candidate_assets], profile_config_full or {}, user_id=user_id,
    )
    rejected_rows: List[Dict[str, Any]] = []

    # Apply profile filter conditions (market_cap, volume_24h, Change 24h%, etc.)
    # IMPORTANT: Only apply meta-based filters when market data is actually available.
    # If meta_map is empty (no market data in DB yet), skipping strict meta conditions
    # prevents the watchlist from being wiped on first run / before data collection.
    if effective_level in ("POOL", "L1", "L2", "L3") and wl.profile_id and assets_out and profile_config_full:
        applicable_conditions = list(p_conditions)
        selected = None
        symbols_with_meta = sum(1 for s in base_symbols if meta_map.get(s))

        if p_conditions:
            selected = select_profile_filter_conditions(
                p_conditions,
                total_symbols=len(base_symbols),
                symbols_with_meta=symbols_with_meta,
            )
            applicable_conditions = selected["conditions"]

        approved_after_rules, rejected_rows = evaluate_rejections(
            assets_out,
            profile_config=profile_config_full,
            stage=effective_level,
            profile_id=str(wl.profile_id) if wl.profile_id else None,
            selected_filter_conditions=applicable_conditions,
        )
        _log_watchlist_processing_summary(
            level=effective_level,
            input_count=len(base_symbols),
            approved_count=len(approved_after_rules),
            rejected_count=len(rejected_rows),
            watchlist_id=wl.id,
        )

        if selected and selected["relaxed_strict_meta"]:
            if applicable_conditions:
                logger.info(
                    "Pipeline profile filter [%s / %s]: sparse market data coverage %.1f%% "
                    "(%d/%d) — applying %d non-meta conditions only: %d → %d assets",
                    wl.name, wl.level, selected["coverage_ratio"] * 100,
                    symbols_with_meta, len(base_symbols),
                    len(applicable_conditions), len(assets_out), len(approved_after_rules),
                )
            else:
                logger.info(
                    "Pipeline profile filter [%s / %s]: sparse market data coverage %.1f%% "
                    "(%d/%d) — skipping strict meta conditions to preserve %d assets.",
                    wl.name, wl.level, selected["coverage_ratio"] * 100,
                    symbols_with_meta, len(base_symbols),
                    len(approved_after_rules),
                )
        else:
            logger.info(
                "Pipeline profile rules [%s / %s]: %d → %d assets (rejected %d) "
                "[%d/%d symbols had market data]",
                wl.name, wl.level, len(assets_out), len(approved_after_rules), len(rejected_rows),
                symbols_with_meta, len(base_symbols),
            )

        assets_out = approved_after_rules

    # Apply score/signal gates after the profile block/filter decision path.
    if scoring_data_available and assets_out:
        gated_assets: List[Dict[str, Any]] = []
        _ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        for asset in assets_out:
            alpha = asset.get("alpha_score") or 0.0
            if should_apply_min_score and profile_min_score and alpha < profile_min_score:
                continue
            if should_require_signal and profile_require_signal and not signal_status.get(asset["symbol"], True):
                continue
            # Watchlist-level min score gate (applies at all effective levels).
            if wl_min_score > 0 and alpha < wl_min_score:
                _sym = str(asset.get("symbol") or "")
                _condition = f"Score >= {wl_min_score:g}"
                _score_trace = [
                    {
                        "type": "filter",
                        "indicator": "Alpha Score",
                        "status": "FAIL",
                        "condition": _condition,
                        "current_value": round(alpha, 1),
                        "expected": wl_min_score,
                    }
                ]
                _snapshot = build_analysis_snapshot(
                    symbol=_sym,
                    stage=effective_level,
                    profile_id=str(wl.profile_id) if wl.profile_id else None,
                    status="rejected",
                    trace=_score_trace,
                    timestamp=_ts,
                )
                rejected_rows.append(
                    {
                        "symbol": _sym,
                        "stage": effective_level,
                        "profile_id": str(wl.profile_id) if wl.profile_id else None,
                        "failed_type": "filter",
                        "failed_indicator": "Alpha Score",
                        "condition": _condition,
                        "current_value": round(alpha, 1),
                        "expected": str(wl_min_score),
                        "timestamp": _ts,
                        "evaluation_trace": _score_trace,
                        "status": _snapshot["status"],
                        "details": _snapshot["details"],
                        "failed_indicators": _snapshot["failed_indicators"],
                        "conditions": _snapshot["conditions"],
                        "current_values": _snapshot["current_values"],
                        "expected_values": _snapshot["expected_values"],
                        "analysis_snapshot": _snapshot,
                    }
                )
                continue
            gated_assets.append(asset)
        assets_out = gated_assets

    if not _uses_pipeline_filters(effective_level) and assets_out:
        logger.info(
            "[Pipeline] %s (%s): monitoring mode enabled — keeping all %d pool assets visible.",
            wl.name, wl.level, len(assets_out),
        )

    # Futures mode: inject dual LONG/SHORT scores on-demand so values are
    # always fresh even between scheduled pipeline_scan runs.
    # Mirrors the same config-guard used in pipeline_scan (no scoring_futures
    # key → degrade silently to spot, not run with unknown defaults).
    if assets_out and getattr(wl, "market_mode", "spot") == "futures":
        try:
            from ..services.robust_indicators import compute_asset_score
            _rules = (
                (merged_score_config or {}).get("scoring_rules")
                or (merged_score_config or {}).get("rules")
                or DEFAULT_SCORE.get("scoring_rules")
                or []
            )
            for _asset in assets_out:
                _ind = ind_map.get(_asset["symbol"], {})
                _fr = compute_asset_score(
                    _asset["symbol"], _ind, _rules, is_futures=True,
                )
                if _fr is None:
                    # Robust engine couldn't score — leave the persisted
                    # values from the last pipeline_scan in place.
                    continue
                _asset["score_long"]          = _fr["score_long"]
                _asset["score_short"]         = _fr["score_short"]
                _asset["confidence_score"]    = _fr["confidence_score"]
                _asset["futures_direction"]   = _fr["futures_direction"]
                # ENTRY-block gates were a property of the legacy futures
                # scorer; under the robust engine the bias model itself
                # produces the LONG/SHORT split, so the boolean gates are
                # always False unless an upstream layer fills them in.
                _asset.setdefault("entry_long_blocked", False)
                _asset.setdefault("entry_short_blocked", False)
        except Exception as _e:
            logger.debug("[Pipeline] on-demand robust futures scoring error: %s", _e)

    for _rrow in rejected_rows:
        _rsym = _rrow.get("symbol")
        if _rsym and _rsym in score_rules_map:
            _rsnap = dict(_rrow.get("analysis_snapshot") or {})
            _rsnap["score_rules"] = score_rules_map[_rsym]
            # Persist alpha_score so the Rejected tab can display the score
            # bar without recomputing it on every read (task #84).
            # Use live_score_map (computed from current indicators, same eval_data
            # as score_rules_map) so the displayed score matches the rule breakdown.
            # _rrow itself has no "alpha_score" key — using it always stored None.
            _rsnap["alpha_score"] = live_score_map.get(_rsym)
            _rrow["analysis_snapshot"] = _rsnap

    # Serialize this write boundary with the dedicated status endpoint.  A
    # completed inactivation can never be followed by a late opportunity or
    # ALLOW decision from an already-running on-demand refresh.
    active_profile_id = await db.scalar(
        select(Profile.id)
        .where(
            Profile.id == wl.profile_id,
            Profile.user_id == user_id,
            Profile.is_active.is_(True),
        )
        .with_for_update()
    )
    if active_profile_id is None:
        await _clear_disabled_watchlist_snapshot(db, wl.id)
        return []

    await _replace_rejection_snapshot(wl, rejected_rows, db)

    # Detect level transitions & upsert
    existing_result = await db.execute(
        select(PipelineWatchlistAsset).where(
            PipelineWatchlistAsset.watchlist_id == wl.id
        )
    )
    existing_map = {a.symbol: a for a in existing_result.scalars().all()}
    new_symbols = {a["symbol"] for a in assets_out}
    prev_symbols = set(existing_map.keys())
    newly_approved_l3: list = []  # (sym, event_type, score) for L3 decisions_log entries

    for asset_data in assets_out:
        sym = asset_data["symbol"]
        if sym in existing_map:
            row = existing_map[sym]
            row.current_price    = asset_data["current_price"]
            row.price_change_24h = asset_data["price_change_24h"]
            row.volume_24h       = asset_data["volume_24h"]
            row.market_cap       = asset_data["market_cap"]
            row.alpha_score      = asset_data["alpha_score"]
            row.refreshed_at     = now
            _snap = dict(asset_data.get("analysis_snapshot") or {})
            if sym in score_rules_map:
                _snap["score_rules"] = score_rules_map[sym]
            row.analysis_snapshot = _snap
            # Futures fields (only written when futures scoring ran; otherwise unchanged)
            if "score_long" in asset_data:
                row.score_long          = asset_data["score_long"]
                row.score_short         = asset_data["score_short"]
                row.confidence_score    = asset_data["confidence_score"]
                row.futures_direction   = asset_data["futures_direction"]
                row.entry_long_blocked  = asset_data.get("entry_long_blocked", False)
                row.entry_short_blocked = asset_data.get("entry_short_blocked", False)
            # Re-activate asset if it was previously marked as "down"
            if row.level_direction == "down":
                row.level_direction = "up"
                row.level_change_at = now
                asset_data["level_direction"] = "up"
                if effective_level == "L3":
                    newly_approved_l3.append((sym, "SIGNAL_REGAINED", asset_data.get("alpha_score") or 0))
        else:
            # New asset entered this watchlist level
            row = PipelineWatchlistAsset(
                watchlist_id=wl.id,
                symbol=sym,
                current_price=asset_data["current_price"],
                price_change_24h=asset_data["price_change_24h"],
                volume_24h=asset_data["volume_24h"],
                market_cap=asset_data["market_cap"],
                alpha_score=asset_data["alpha_score"],
                score_long=asset_data.get("score_long"),
                score_short=asset_data.get("score_short"),
                confidence_score=asset_data.get("confidence_score"),
                futures_direction=asset_data.get("futures_direction"),
                entry_long_blocked=asset_data.get("entry_long_blocked", False),
                entry_short_blocked=asset_data.get("entry_short_blocked", False),
                entered_at=now,
                refreshed_at=now,
                level_direction="up",
                level_change_at=now,
                analysis_snapshot={
                    **dict(asset_data.get("analysis_snapshot") or {}),
                    **({"score_rules": score_rules_map[sym]} if sym in score_rules_map else {}),
                },
            )
            db.add(row)
            asset_data["level_direction"] = "up"
            if effective_level == "L3":
                newly_approved_l3.append((sym, "NEW_SIGNAL", asset_data.get("alpha_score") or 0))

    # Assets that left this level
    for sym in prev_symbols - new_symbols:
        row = existing_map[sym]
        row.level_direction = "down"
        row.level_change_at = now

    # Write decisions_log entries for newly approved L3 symbols via the on-demand API path.
    # The Celery pipeline_scan handles this for auto_refresh watchlists, but there is a
    # timing gap between when _resolve_and_persist marks symbols as 'up' and when the next
    # Celery cycle runs. This block closes that gap immediately.
    if effective_level == "L3" and newly_approved_l3:
        try:
            from ..models.backoffice import DecisionLog as _DecisionLog
            from ..services.l3_on_demand_decisions import evaluate_on_demand_l3
            _evaluated = await evaluate_on_demand_l3(
                db, user_id=user_id, watchlist=wl,
                symbols=[item[0] for item in newly_approved_l3],
                score_config=merged_score_config,
            )
            _events = {item[0]: item[1] for item in newly_approved_l3}
            _dl_rows = []
            for _record in _evaluated:
                _metrics = _record.get("metrics") or {}
                if not _metrics.get("l3_authorization_contract_v3") or not _metrics.get("l3_gate_v2"):
                    raise ValueError("L3_ON_DEMAND_EVALUATION_ENVELOPE_MISSING")
                _dl_rows.append(_DecisionLog(
                    **{key: _record.get(key) for key in (
                        "symbol", "strategy", "timeframe", "score", "decision",
                        "l1_pass", "l2_pass", "l3_pass", "reasons", "metrics",
                        "latency_ms", "direction", "created_at")},
                    event_type=_events[_record["symbol"]], user_id=user_id,
                    profile_id=wl.profile_id, profile_name=profile_name,
                    profile_version=profile_version,
                ))
            db.add_all(_dl_rows)
            logger.info(
                "[Pipeline] _resolve_and_persist: %d decisions_log entr(y/ies) for L3 wl=%s: %s",
                len(_dl_rows), wl.id, [r.symbol for r in _dl_rows],
            )
        except Exception as _dl_exc:
            logger.warning(
                "[Pipeline] _resolve_and_persist: failed to write decisions_log for L3 wl=%s: %s",
                wl.id, _dl_exc,
            )

    # Track when this watchlist was last refreshed
    wl.last_scanned_at = now

    await db.commit()
    return assets_out


# ── Assets endpoint ────────────────────────────────────────────────────────────

@router.get("/{watchlist_id}/assets/{symbol}/diagnostic")
async def get_watchlist_asset_diagnostic(watchlist_id: UUID, symbol: str, response: Response,
    user_id: UUID = Depends(get_current_user_id), db: AsyncSession = Depends(get_db)):
    from ..services.watchlist_asset_diagnostic import diagnostic
    response.headers['Cache-Control'] = 'private, no-store'
    return await diagnostic(db, user_id=user_id, watchlist_id=watchlist_id, symbol=symbol)


@router.get("/{watchlist_id}/assets")
async def get_watchlist_assets(
    watchlist_id: UUID,
    background_tasks: BackgroundTasks,
    hide_neutral: bool = Query(False, description="Futures mode: omit assets with no direction assigned (score gap < 5 pts)"),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    response: Response = None,
):
    """Return resolved and filtered assets for this watchlist level.

    Auto-resolves the pipeline on first access when auto_refresh=True and
    no assets have been persisted yet — this propagates L1→L2→L3 automatically.

    When assets already exist and a refresh is needed (stale / upstream delta),
    the refresh runs as a background task so the response is returned immediately
    with the current snapshot instead of blocking until Gate.io calls complete.
    """
    result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")

    profile_config = await _load_watchlist_profile_config(wl, db)
    if not wl.auto_refresh or not wl.profile_id or profile_config is None:
        return {
            "assets": [],
            "approved_items": [],
            "total": 0,
            "profile_indicators": [],
            "show_score": (wl.level or "").upper() in {"L2", "L3"},
            "market_mode": getattr(wl, "market_mode", "spot") or "spot",
            "is_futures": (getattr(wl, "market_mode", "spot") or "spot") == "futures",
            "unavailable_reason": (
                "WATCHLIST_DISABLED" if not wl.auto_refresh else "PROFILE_INACTIVE_OR_MISSING"
            ),
        }
    effective_level = effective_pipeline_level(
        wl.level,
        source_pool_id=wl.source_pool_id,
        profile_config=profile_config,
    )
    assets = await _load_active_watchlist_assets(watchlist_id, db)

    if wl.auto_refresh and not (effective_level == "L3" and getattr(wl, "market_mode", "spot") == "spot"):
        try:
            if not assets:
                # Empty snapshot — must resolve inline so there is something to show.
                assets = await _auto_refresh_watchlist_assets_if_needed(
                    wl,
                    assets,
                    effective_level=effective_level,
                    user_id=user_id,
                    db=db,
                )
            else:
                # Assets exist — only schedule a background refresh when the
                # snapshot is genuinely stale (last_scanned_at is NULL or older
                # than the threshold).  upstream_delta / upstream_drift are
                # handled by the Celery beat scheduler; triggering them on every
                # read request would create a refresh storm.
                _last_scanned = wl.last_scanned_at
                _stale = _last_scanned is None
                if not _stale:
                    if _last_scanned.tzinfo is None:
                        _last_scanned = _last_scanned.replace(tzinfo=timezone.utc)
                    _age_s = (datetime.now(timezone.utc) - _last_scanned).total_seconds()
                    _stale = _age_s > _pipeline_scan_stale_threshold_seconds()
                if _stale:
                    background_tasks.add_task(
                        _resolve_and_persist_bg,
                        str(watchlist_id),
                        str(user_id),
                    )
        except Exception as e:
            logger.warning("[Pipeline] Auto-refresh snapshot failed for %s: %s", watchlist_id, e)

    # The cascade persists child removals asynchronously.  Intersect on every
    # read so the UI never exposes an asset after it has already left its
    # immediate parent, even during that short convergence window.
    assets = await _intersect_assets_with_active_parent(wl, assets, db)

    if effective_level == "L3" and getattr(wl, "market_mode", "spot") == "spot":
        if response is not None:
            response.headers["Cache-Control"] = "private, no-store"
        # Read the same persisted authority as Consolidado; never re-score or
        # re-evaluate an approval using a different live indicator snapshot.
        # Iterate the live contributions directly -- NOT ``assets`` (this
        # watchlist's own ``pipeline_watchlist_assets`` rows), which spot L3
        # never gets written to in the normal scan cycle and is therefore
        # always empty. Gating this loop on ``assets`` silently hid every
        # authorized symbol regardless of how many valid authorizations
        # existed (2026-09-18 shadow-trade collapse fix, part 3).
        # 2026-10-06: display classification by the LATEST L3 evaluation --
        # a valid ALLOW is Approved whatever the outbox/consolidation state
        # (each item keeps the strict ``executable`` flag). The same split
        # feeds the Rejected tab, so the two tabs are complementary.
        from types import SimpleNamespace
        from ..services.pipeline_live_candidates import classify_live_l3_for_display
        floor_seconds = await _l3_public_visibility_floor_seconds(db, user_id)
        contributions, _ = await classify_live_l3_for_display(
            db, user_id=user_id, l3_watchlist_id=wl.id, display_floor_seconds=floor_seconds)
        enriched, approved_items = [], []
        _asset_column_keys = [column.key for column in PipelineWatchlistAsset.__table__.columns]
        for contribution in contributions:
            auth = contribution.authorization
            trace = [_contract_trace_item(item) for item in auth["_trace"]]
            snapshot = build_analysis_snapshot(
                symbol=contribution.symbol, stage="L3", profile_id=str(wl.profile_id),
                status="approved", trace=trace, timestamp=auth["evaluated_at"])
            public = {key: value for key, value in auth.items() if not key.startswith("_")}
            public["visible_until"] = _l3_visible_until(auth, floor_seconds)
            frozen = SimpleNamespace(**{key: None for key in _asset_column_keys})
            frozen.id = contribution.asset_id
            frozen.watchlist_id = wl.id
            frozen.symbol = contribution.symbol
            frozen.analysis_snapshot = snapshot
            frozen.alpha_score = auth["alpha_score"]
            frozen.current_price = auth["current_price"]
            enriched.append({**_asset_to_dict(frozen, indicators=auth["_indicators"]), **public,
                             "analysis_snapshot": snapshot})
            approved_items.append({**_normalize_decision_snapshot(
                symbol=contribution.symbol, status="approved", stage="L3", profile_id=str(wl.profile_id),
                timestamp=auth["evaluated_at"], snapshot=snapshot, alpha_score=auth["alpha_score"]), **public})
        return {"assets": enriched, "approved_items": approved_items, "total": len(enriched),
                "profile_indicators": _extract_profile_indicator_fields(profile_config),
                "show_score": True, "market_mode": "spot", "is_futures": False,
                "authorization_contract": "L3_PUBLIC_AUTHORIZATION_V1",
                "display_classification": "L3_LATEST_EVALUATION_V1"}

    # Resolve dynamic columns from the profile's Score tab (selected_rule_ids).
    _global_rules_assets = await _load_user_score_rules(db, user_id)
    profile_indicators = _extract_profile_indicator_fields(
        profile_config,
        global_rules=_global_rules_assets,
    )

    # ── Fetch live indicator values for all asset symbols ─────────────────────
    symbols = [a.symbol for a in assets]
    ind_map = await _fetch_indicators_map(db, symbols, include_stale=True, profile_config=profile_config, market_type=getattr(wl, "market_mode", "spot"), user_id=user_id) if symbols else {}

    # On-demand indicator computation is intentionally skipped on the read path.
    # Computing indicators inline requires Gate.io OHLCV calls for up to 40 symbols
    # and can easily cause 504 timeouts when many symbols lack fresh DB data.
    # Celery workers (microstructure + structural schedulers) are responsible for
    # keeping the indicators table fresh.  Symbols without DB indicators will show
    # null scores until the next worker cycle — acceptable UX trade-off vs 504s.

    # ── Compute alpha scores on-demand using global /settings/score config ──────
    # Uses global scoring rules merged with the profile's Alpha Score Weights
    # so watchlist scores respect both configurations.
    score_override: Dict[str, Optional[float]] = {}
    ml_predictions: Dict[str, Dict[str, Any]] = {}  # Store ML predictions per symbol

    if ind_map:
        try:
            from ..services.score_engine import ScoreEngine as _SE, merge_score_config
            from ..services.seed_service import DEFAULT_SCORE
            from ..services.config_service import config_service

            global_score_config = None
            try:
                global_score_config = await config_service.get_config(db, "score", user_id)
            except Exception:
                pass
            merged = merge_score_config(global_score_config or DEFAULT_SCORE, profile_config)
            _score_engine = _SE(merged)

            _to_update: list = []
            for a in assets:
                ind = ind_map.get(a.symbol)
                if not ind:
                    continue
                eval_data = {
                    "symbol":     a.symbol,
                    "price":      float(a.current_price)    if a.current_price    else 0.0,
                    "volume_24h": float(a.volume_24h)       if a.volume_24h       else 0.0,
                    "market_cap": float(a.market_cap)       if a.market_cap       else 0.0,
                    "change_24h": float(a.price_change_24h) if a.price_change_24h else 0.0,
                    **ind,
                }
                result = _score_engine.compute_score(eval_data)
                fresh_score = result.get("total_score")
                if fresh_score is not None:
                    score_override[a.symbol] = round(float(fresh_score), 1)
                    # Only update DB when score changed (avoids noisy writes)
                    stored = float(a.alpha_score) if a.alpha_score is not None else None
                    if stored != score_override[a.symbol]:
                        _to_update.append((score_override[a.symbol], str(a.watchlist_id), a.symbol))

            if _to_update:
                for sc, wid, sym in _to_update:
                    await db.execute(
                        text("UPDATE pipeline_watchlist_assets SET alpha_score = :sc "
                             "WHERE watchlist_id = :wid AND symbol = :sym"),
                        {"sc": sc, "wid": wid, "sym": sym},
                    )
                await db.commit()
        except Exception as _e:
            logger.warning("[Pipeline] On-demand scoring error: %s", _e)
            try:
                await db.rollback()
            except Exception:
                pass

    # ── ML-enhanced ranking for L3 (if enabled) ──────────────────────────────────
    # Apply ML predictions to calculate final_score and optionally block trades
    # based on probability threshold from ai-settings config.
    if wl.level == "L3" and ind_map:
        try:
            from ..services.config_service import config_service
            from ..ml.prediction_service import predictor as _win_fast_predictor

            # Get AI settings
            ai_settings = {}
            try:
                ai_settings = await config_service.get_config(
                    db=db, config_type="ai-settings", user_id=user_id
                )
            except Exception:
                pass

            ml_enabled = ai_settings.get("ml_enabled", True)
            use_ml_ranking = ai_settings.get("use_ml_ranking", True)

            if ml_enabled and use_ml_ranking:
                ai_block_threshold = ai_settings.get("ai_block_threshold", 0.5)

                for a in assets:
                    ind = ind_map.get(a.symbol)
                    if not ind:
                        continue

                    base_score = score_override.get(a.symbol) or (
                        float(a.alpha_score) if a.alpha_score is not None else 0.0
                    )

                    try:
                        result = await _win_fast_predictor.predict(
                            metrics=ind,
                            db=db,
                            symbol=a.symbol,
                            profile_id=str(wl.profile_id) if wl.profile_id else None,
                            # Audit P2-5 fix: this block only runs for
                            # wl.level == "L3" (checked above) — lane is
                            # always L3_PROFILE here.
                            model_lane="L3_PROFILE",
                        )

                        probability = result["win_fast_probability"]
                        if probability is None:
                            continue

                        # direction from existing pipeline (WinFastPredictor is direction-agnostic)
                        direction = getattr(a, "futures_direction", None) or "LONG"

                        # final_score = base_score weighted by win probability
                        final_score = (base_score / 100) * probability

                        blocked_by_ml = probability < ai_block_threshold

                        ml_predictions[a.symbol] = {
                            "probability": probability,
                            "direction": direction,
                            "base_score": base_score,
                            "final_score": final_score * 100,
                            "blocked_by_ml": blocked_by_ml,
                        }

                    except Exception as pred_err:
                        logger.debug(f"[ML] Prediction failed for {a.symbol}: {pred_err}")

                logger.info(f"[ML] Generated {len(ml_predictions)} predictions for L3")
        except Exception as ml_err:
            logger.warning(f"[ML] ML prediction pipeline error: {ml_err}")


    # Fresh meta (some values may be missing from pipeline_watchlist_assets)
    meta_map: Dict[str, Dict[str, Any]] = {}
    if symbols:
        try:
            meta_rows = (await db.execute(
                text("""
                    SELECT symbol, price_change_24h, volume_24h, market_cap,
                           spread_pct, orderbook_depth_usdt
                    FROM market_metadata WHERE symbol = ANY(:symbols)
                """),
                {"symbols": list(symbols)},
            )).fetchall()
            meta_map = {
                r.symbol: {
                    "price_change_24h":     float(r.price_change_24h)     if r.price_change_24h     else None,
                    "volume_24h":           float(r.volume_24h)           if r.volume_24h           else None,
                    "market_cap":           float(r.market_cap)           if r.market_cap           else None,
                    "spread_pct":           float(r.spread_pct)           if r.spread_pct           else None,
                    "orderbook_depth_usdt": float(r.orderbook_depth_usdt) if r.orderbook_depth_usdt else None,
                }
                for r in meta_rows
            }
        except Exception:
            # Fallback: spread_pct / orderbook_depth_usdt columns may not exist yet
            try:
                meta_rows = (await db.execute(
                    text("""
                        SELECT symbol, price_change_24h, volume_24h, market_cap
                        FROM market_metadata WHERE symbol = ANY(:symbols)
                    """),
                    {"symbols": list(symbols)},
                )).fetchall()
                meta_map = {
                    r.symbol: {
                        "price_change_24h": float(r.price_change_24h) if r.price_change_24h else None,
                        "volume_24h":       float(r.volume_24h)       if r.volume_24h       else None,
                        "market_cap":       float(r.market_cap)       if r.market_cap       else None,
                    }
                    for r in meta_rows
                }
            except Exception:
                pass

    # ── On-demand orderbook metrics for symbols missing depth data ──────────────
    # When spread_pct / orderbook_depth_usdt are NULL in market_metadata, fetch
    # orderbook data from Gate.io and update both meta_map and the DB.
    if symbols:
        need_orderbook = [
            s for s in symbols
            if not meta_map.get(s, {}).get("orderbook_depth_usdt")
        ]
        if need_orderbook:
            try:
                from ..services.market_data_service import market_data_service
                import asyncio

                sem = asyncio.Semaphore(8)

                async def _fetch_ob(sym: str):
                    async with sem:
                        return sym, await market_data_service.fetch_orderbook_metrics(sym, depth=10)

                ob_results = await asyncio.gather(
                    *[_fetch_ob(s) for s in need_orderbook[:40]],
                    return_exceptions=True,
                )
                _now = datetime.now(timezone.utc)
                for item in ob_results:
                    if isinstance(item, Exception):
                        continue
                    sym, ob = item
                    if not ob:
                        continue
                    # Update meta_map so _asset_to_dict will use these values
                    if sym not in meta_map:
                        meta_map[sym] = {}
                    meta_map[sym]["spread_pct"] = ob.get("spread_pct")
                    meta_map[sym]["orderbook_depth_usdt"] = ob.get("orderbook_depth_usdt")
                    # Persist to DB for subsequent requests
                    try:
                        await db.execute(
                            text("""
                                INSERT INTO market_metadata (symbol, spread_pct, orderbook_depth_usdt, last_updated)
                                VALUES (:sym, :spread, :depth, :ts)
                                ON CONFLICT (symbol) DO UPDATE SET
                                    spread_pct = COALESCE(:spread, market_metadata.spread_pct),
                                    orderbook_depth_usdt = COALESCE(:depth, market_metadata.orderbook_depth_usdt),
                                    last_updated = :ts
                            """),
                            {
                                "sym":    sym,
                                "spread": ob.get("spread_pct"),
                                "depth":  ob.get("orderbook_depth_usdt"),
                                "ts":     _now,
                            },
                        )
                    except Exception:
                        pass
                try:
                    await db.commit()
                except Exception:
                    pass
            except Exception as _e:
                logger.debug("[Pipeline] On-demand orderbook fetch error: %s", _e)

    trace_filter_conditions = list(((profile_config or {}).get("filters") or {}).get("conditions") or [])
    selected_trace_conditions = trace_filter_conditions
    if effective_level in ("L1", "L2", "L3") and wl.profile_id and trace_filter_conditions:
        selected_trace_conditions = select_profile_filter_conditions(
            trace_filter_conditions,
            total_symbols=len(symbols),
            symbols_with_meta=sum(1 for symbol in symbols if meta_map.get(symbol)),
        )["conditions"]

    is_futures = getattr(wl, "market_mode", "spot") == "futures"
    crypto_ev_map: Dict[str, Dict[str, Any]] = {}
    if symbols:
        try:
            from ..services.config_service import config_service as _config_service

            crypto_cfg = await _config_service.get_config(db, "crypto_ev", user_id)
            crypto_view = ((crypto_cfg.get("views") or {}).get("operational_view") if crypto_cfg else None) or "spectrum"
            if crypto_view not in {"executable", "spectrum"}:
                crypto_view = "spectrum"
            ev_rows = (await db.execute(
                text("""
                    SELECT symbol, score, state, n_trades, n_excluded_unreplayable, w, computed_at
                      FROM crypto_ev_current
                     WHERE view = :view
                       AND symbol = ANY(:symbols)
                """),
                {"view": crypto_view, "symbols": list(symbols)},
            )).mappings().all()
            crypto_ev_map = {
                row["symbol"]: {
                    "score": float(row["score"]) if row["score"] is not None else None,
                    "state": row["state"],
                    "n_trades": int(row["n_trades"]),
                    "n_excluded_unreplayable": int(row["n_excluded_unreplayable"]),
                    "w": float(row["w"]) if row["w"] is not None else None,
                    "computed_at": row["computed_at"].isoformat() if row["computed_at"] else None,
                }
                for row in ev_rows
            }
        except Exception as _exc:
            logger.debug("[Pipeline] crypto_ev enrichment skipped: %s", _exc)

    block_inputs = {asset["symbol"]: asset for asset in await prepare_block_candle_inputs(
        db, [{"symbol": symbol, "is_futures": is_futures} for symbol in symbols],
        profile_config or {}, user_id=user_id,
    )}
    enriched = []
    for a in assets:
        indicators = ind_map.get(a.symbol)
        meta = meta_map.get(a.symbol)
        enriched_asset = _asset_to_dict(
            a,
            indicators=indicators,
            meta=meta,
            override_score=score_override.get(a.symbol),
        )
        normalized_snapshot = _normalize_decision_snapshot(
            symbol=a.symbol,
            status="approved",
            stage=wl.level,
            profile_id=str(wl.profile_id) if wl.profile_id else None,
            timestamp=_iso_utc(getattr(a, "refreshed_at", None)),
            snapshot=a.analysis_snapshot,
        )
        stored_evaluation_trace = normalized_snapshot["details"]["evaluation_trace"]
        # Always recompute on read when we have profile_config + indicators
        # so backend semantic changes (e.g. "no more PULADO") show up
        # immediately on the Approved/Pending tabs without waiting for the
        # next scheduled scan to repopulate `analysis_snapshot`. Mirrors
        # the on-read recompute the Rejected tab already does. Falls back
        # to the stored trace when indicators are missing (collector gap)
        # or no profile_config is available — same defensive contract as
        # `recompute_rejection_trace`.
        evaluation_trace = stored_evaluation_trace
        if profile_config and (indicators or block_inputs.get(a.symbol, {}).get("_block_ohlcv_candidates")):
            try:
                trace_asset = build_trace_asset(
                    a.symbol,
                    indicators=indicators,
                    meta={
                        "current_price":        enriched_asset.get("current_price"),
                        "price_change_24h":     enriched_asset.get("price_change_24h"),
                        "volume_24h":           enriched_asset.get("volume_24h"),
                        "market_cap":           enriched_asset.get("market_cap"),
                        "spread_pct":           (meta or {}).get("spread_pct"),
                        "orderbook_depth_usdt": (meta or {}).get("orderbook_depth_usdt"),
                    },
                    alpha_score=enriched_asset.get("alpha_score"),
                )
                evaluation_trace = build_asset_evaluation_trace(
                    {**trace_asset, **block_inputs.get(a.symbol, {})},
                    profile_config=profile_config,
                    selected_filter_conditions=selected_trace_conditions,
                )
            except Exception as _exc:
                logger.debug(
                    "[Pipeline] Approved trace recompute fell back to stored snapshot for %s: %s",
                    a.symbol,
                    _exc,
                )
                evaluation_trace = stored_evaluation_trace
        elif not evaluation_trace and profile_config:
            # No indicators row but a profile_config exists — keep the
            # legacy single-shot rebuild so an empty trace still gets
            # populated (will be SEM-DADOS-heavy but better than blank).
            trace_asset = build_trace_asset(
                a.symbol,
                indicators=None,
                meta={
                    "current_price":        enriched_asset.get("current_price"),
                    "price_change_24h":     enriched_asset.get("price_change_24h"),
                    "volume_24h":           enriched_asset.get("volume_24h"),
                    "market_cap":           enriched_asset.get("market_cap"),
                    "spread_pct":           (meta or {}).get("spread_pct"),
                    "orderbook_depth_usdt": (meta or {}).get("orderbook_depth_usdt"),
                },
                alpha_score=enriched_asset.get("alpha_score"),
            )
            evaluation_trace = build_asset_evaluation_trace(
                {**trace_asset, **block_inputs.get(a.symbol, {})},
                profile_config=profile_config,
                selected_filter_conditions=selected_trace_conditions,
            )
        enriched_asset["evaluation_trace"] = evaluation_trace

        # ML prediction fields (L3 only, if ML enabled)
        ml_pred = ml_predictions.get(a.symbol)
        if ml_pred:
            enriched_asset["ml_probability"]  = ml_pred["probability"]
            enriched_asset["ml_direction"]    = ml_pred["direction"]
            enriched_asset["ml_base_score"]   = ml_pred["base_score"]
            enriched_asset["ml_final_score"]  = ml_pred["final_score"]
            enriched_asset["blocked_by_ml"]   = ml_pred["blocked_by_ml"]
        enriched_asset["crypto_ev"] = crypto_ev_map.get(a.symbol)

        # Futures-mode fields — always present for futures watchlists, null for spot
        if is_futures:
            enriched_asset["score_long"]          = float(a.score_long)          if a.score_long          is not None else None
            enriched_asset["score_short"]         = float(a.score_short)         if a.score_short         is not None else None
            enriched_asset["confidence_score"]    = float(a.confidence_score)    if a.confidence_score    is not None else None
            enriched_asset["futures_direction"]   = getattr(a, "futures_direction",   None)
            enriched_asset["entry_long_blocked"]  = bool(getattr(a, "entry_long_blocked",  False))
            enriched_asset["entry_short_blocked"] = bool(getattr(a, "entry_short_blocked", False))

        enriched.append(enriched_asset)

    # Futures: server-side neutral filter + sort by confidence DESC
    # hide_neutral removes NEUTRAL (gap < direction_gap_min at L3) assets.
    # Assets without direction (non-L3 levels) have futures_direction = None
    # and are NOT hidden by hide_neutral — they are pre-L3 and not yet rated.
    if is_futures:
        if hide_neutral:
            enriched = [
                e for e in enriched
                if e.get("futures_direction") != "NEUTRAL"
            ]
        # Sort by ML final_score (if available), otherwise confidence_score
        enriched.sort(
            key=lambda e: (
                e.get("ml_final_score") is None,                           # ML predictions first
                -(e.get("ml_final_score") or 0),                          # ML final_score DESC
                e.get("confidence_score") is None,                         # Then confidence
                -(e.get("confidence_score") or 0),                        # confidence DESC
                -max(e.get("score_long") or 0, e.get("score_short") or 0), # tiebreak
            )
        )
    else:
        # SPOT: sort by ML final_score (if available), otherwise alpha_score
        enriched.sort(
            key=lambda e: (
                e.get("ml_final_score") is None,                           # ML predictions first
                -(e.get("ml_final_score") or 0),                          # ML final_score DESC
                -(e.get("alpha_score") or 0),                             # alpha_score DESC
            )
        )


    approved_items: List[Dict[str, Any]] = []
    for asset in assets:
        normalized = _normalize_decision_snapshot(
            symbol=asset.symbol,
            status="approved",
            stage=wl.level,
            profile_id=str(wl.profile_id) if wl.profile_id else None,
            timestamp=_iso_utc(getattr(asset, "refreshed_at", None)),
            snapshot=asset.analysis_snapshot,
            alpha_score=float(asset.alpha_score) if asset.alpha_score is not None else None,
            score_rules=list((asset.analysis_snapshot or {}).get("score_rules") or []),
        )
        # Inject live values for the dynamic indicator columns so the table
        # renders the latest reading per row (price + each Score-engine indicator).
        _asset_meta = {
            "current_price":    float(asset.current_price)    if getattr(asset, "current_price",    None) is not None else None,
            "volume_24h":       float(asset.volume_24h)       if getattr(asset, "volume_24h",       None) is not None else None,
            "market_cap":       float(asset.market_cap)       if getattr(asset, "market_cap",       None) is not None else None,
            "price_change_24h": float(asset.price_change_24h) if getattr(asset, "price_change_24h", None) is not None else None,
        }
        live_vals = _build_live_current_values(
            profile_indicators,
            indicators=ind_map.get(asset.symbol) or {},
            meta=_asset_meta,
        )
        normalized["current_values"] = {**normalized["current_values"], **{k: v for k, v in live_vals.items() if v is not None}}
        normalized["details"]["current_values"] = dict(normalized["current_values"])
        # Inject observational Shadow Mode indicators (not profile-gated — always included).
        _obs = ind_map.get(asset.symbol) or {}
        _contract = normalized.get('entry_exhaustion')
        _exh = _contract['score'] if _contract else _obs.get("entry_exhaustion_score")
        if _contract:
            normalized['current_values']['entry_exhaustion_score'] = _exh
            normalized['details']['current_values']['entry_exhaustion_score'] = _exh
        if _exh is not None:
            normalized["current_values"]["entry_exhaustion_score"] = float(_exh)
            normalized["details"]["current_values"]["entry_exhaustion_score"] = float(_exh)
        # Inject ML prediction fields so the approved table can show the ML column
        _ml = ml_predictions.get(asset.symbol)
        if _ml:
            normalized["ml_probability"]  = _ml.get("probability")
            normalized["ml_final_score"]  = _ml.get("final_score")
            normalized["blocked_by_ml"]   = _ml.get("blocked_by_ml")
        normalized["crypto_ev"] = crypto_ev_map.get(asset.symbol)
        approved_items.append(normalized)

    return {
        "assets":             enriched,
        "approved_items":     approved_items,
        "total":              len(enriched),
        "profile_indicators": profile_indicators,  # [{key, label, field}, ...]
        # Alpha Score visible only at L2 (Stage 2) and L3 (Stage 3).
        "show_score":         (wl.level or "").upper() in {"L2", "L3"},
        "market_mode":        getattr(wl, "market_mode", "spot") or "spot",
        "is_futures":         is_futures,
    }


async def _profile_display_payload(wl, user_id, db, profile_config):
    """Profile-only UI projection; strict assets/public execution feeds stay intact."""
    from ..services.profile_display_status import load_profile_display_rows
    rows = await load_profile_display_rows(db, user_id=user_id, watchlist_id=wl.id)
    groups = {"approved": [], "rejected": [], "awaiting_data": []}
    for row in rows:
        trace = [_contract_trace_item(c) for c in row['trace']]
        # A stale predicate is not a current pass/fail, even if it had a value.
        if row['status'] == 'awaiting_data':
            for item in trace:
                item.update(status='SKIPPED', reason=','.join(row['data_reasons']))
                if item.get('type') == 'block_rule':
                    item.update(outcome='SKIPPED', condition_matched=None)
        snapshot = build_analysis_snapshot(symbol=row['symbol'], stage='L3',
            profile_id=str(wl.profile_id), status=row['status'], trace=trace,
            timestamp=row['evaluated_at'])
        item = {**_normalize_decision_snapshot(symbol=row['symbol'], status=row['status'],
            stage='L3', profile_id=str(wl.profile_id), timestamp=row['evaluated_at'],
            snapshot=snapshot, alpha_score=row['alpha_score']),
            'data_reasons': row['data_reasons'], 'decision_id': row['decision_id'],
            'score_breakdown': row.get('score_breakdown'),
            'executable': False, 'execution_authority': False}
        if row.get('entry_exhaustion'):
            item['entry_exhaustion'] = row['entry_exhaustion']
            item['current_values']['entry_exhaustion_score'] = row['entry_exhaustion']['score']
        item['current_values']['_meta:price'] = row['current_price']
        item['details']['current_values'] = dict(item['current_values'])
        groups[row['status']].append(item)
    return {'watchlist_id': str(wl.id), 'profile_id': str(wl.profile_id),
        'approved_items': groups['approved'], 'items': groups['rejected'],
        'awaiting_data_items': groups['awaiting_data'],
        'metrics': {'total': len(rows), 'approved_count': len(groups['approved']),
                    'rejected_count': len(groups['rejected']),
                    'awaiting_data_count': len(groups['awaiting_data'])},
        'profile_indicators': _extract_profile_indicator_fields(profile_config),
        'display_classification': 'PROFILE_DISPLAY_DATA_SEPARATION',
        'execution_authority': False}


@router.get('/{watchlist_id}/profile-status')
async def get_profile_display_status(watchlist_id: UUID, response: Response,
    user_id: UUID = Depends(get_current_user_id), db: AsyncSession = Depends(get_db)):
    wl = (await db.execute(select(PipelineWatchlist).where(
        PipelineWatchlist.id == watchlist_id, PipelineWatchlist.user_id == user_id))).scalars().first()
    if wl is None:
        raise HTTPException(status_code=404, detail='Watchlist not found')
    config = await _load_watchlist_profile_config(wl, db)
    if wl.level != 'L3' or getattr(wl, 'market_mode', 'spot') != 'spot':
        raise HTTPException(status_code=400, detail='Profile status is available for spot L3')
    response.headers['Cache-Control'] = 'private, no-store'
    return await _profile_display_payload(wl, user_id, db, config or {})


async def _get_watchlist_rejections_payload(
    wl: PipelineWatchlist,
    user_id: UUID,
    db: AsyncSession,
) -> Dict[str, Any]:
    profile_config = await _load_watchlist_profile_config(wl, db)
    effective_level = effective_pipeline_level(
        wl.level,
        source_pool_id=wl.source_pool_id,
        profile_config=profile_config,
    )
    if effective_level == 'L3' and getattr(wl, 'market_mode', 'spot') == 'spot':
        return await _profile_display_payload(wl, user_id, db, profile_config or {})
    assets = await _load_active_watchlist_assets(wl.id, db)

    if wl.auto_refresh and not (effective_level == "L3" and getattr(wl, "market_mode", "spot") == "spot"):
        try:
            async with db.begin_nested():
                await _auto_refresh_watchlist_assets_if_needed(
                    wl,
                    assets,
                    effective_level=effective_level,
                    user_id=user_id,
                    db=db,
                )
        except Exception as exc:
            logger.warning("[Pipeline] Auto-refresh rejection snapshot failed for %s: %s", wl.id, exc)

    rows = (await db.execute(
        select(PipelineWatchlistRejection)
        .where(PipelineWatchlistRejection.watchlist_id == wl.id)
        .order_by(PipelineWatchlistRejection.recorded_at.desc(), PipelineWatchlistRejection.symbol.asc())
    )).scalars().all()

    from ..services.pool_service import load_radar_watchlist_eligibility
    radar_memberships = await load_radar_watchlist_eligibility(
        db, user_id=user_id, watchlist_ids=[wl.id],
        market_type=getattr(wl, "market_mode", None) or "spot",
    )
    if wl.id in radar_memberships:
        rows = [row for row in rows if row.symbol in radar_memberships[wl.id]]

    _l3_live_approved_count: Optional[int] = None
    if effective_level == "L3" and getattr(wl, "market_mode", "spot") == "spot":
        # Spot L3 is exempted (above) from the batch refresh that populates
        # ``pipeline_watchlist_rejections`` on every read -- for the same
        # cost reason POOL/L1/L2 are not exempted, this snapshot is only ever
        # refreshed periodically. That leaves a gap: a symbol can be live in
        # its L2 parent yet have no persisted row here (not authorized, but
        # not batch-refreshed either) -- appearing in neither Approved nor
        # Rejected. Fill the gap with the live complement of Approved
        # (2026-09-18 shadow-trade collapse fix, part 3), without touching
        # or duplicating already-persisted symbols.
        from types import SimpleNamespace
        from ..services.pipeline_live_candidates import classify_live_l3_for_display
        _persisted_symbols = {row.symbol for row in rows}
        # Approved and Rejected are mutually exclusive and together cover the
        # L2 parent: one display classification (latest L3 evaluation) feeds
        # both tabs (2026-10-06, same call as get_watchlist_assets).
        _floor_seconds = await _l3_public_visibility_floor_seconds(db, user_id)
        _approved, _live_rejected = await classify_live_l3_for_display(
            db, user_id=user_id, l3_watchlist_id=wl.id, display_floor_seconds=_floor_seconds)
        _approved_symbols = {item.symbol for item in _approved}
        _l3_live_approved_count = len(_approved_symbols)
        rows = [row for row in rows if str(row.symbol).upper() not in _approved_symbols]
        _now = datetime.now(timezone.utc)
        rows = list(rows) + [
            SimpleNamespace(
                symbol=item["symbol"], profile_id=item["profile_id"], recorded_at=_now,
                analysis_snapshot=None, evaluation_trace=None, stage="L3",
                failed_type=None, failed_indicator=None, condition_text=None,
                current_value=None, expected_value=None,
            )
            for item in _live_rejected
            if item["symbol"] not in _persisted_symbols and item["symbol"] not in _approved_symbols
        ]

    # REJECTED_PARENT_MEMBERSHIP: saved rejections are historical evidence,
    # not membership in the current funnel. Apply the same complete parent
    # chain used by Approved after merging saved and live rejection rows.
    rows = await _intersect_assets_with_active_parent(wl, list(rows), db)

    # Recompute evaluation_trace on read so the Rejected tab always reflects
    # the current backend rule semantics (cascade SKIPPED reasons, taker_ratio
    # plausibility, etc.) without waiting for the 30 min scheduler to refresh
    # `pipeline_watchlist_rejections.evaluation_trace`. The stored column is
    # left untouched (out of scope) and is used as a defensive fallback when
    # the indicators table has no entry for a symbol.
    rejection_symbols = sorted({row.symbol for row in rows})
    flow_checks = {}
    if effective_level == "L3" and getattr(wl, "market_mode", "spot") == "spot":
        from ..services.l3_flow_diagnostics import load_flow_checks
        flow_checks = await load_flow_checks(
            user_id=user_id, watchlist_id=wl.id, symbols=rejection_symbols,
        )
    ind_map = await _fetch_indicators_map(db, rejection_symbols, include_stale=True, profile_config=profile_config, market_type=getattr(wl, "market_mode", "spot"), user_id=user_id) if rejection_symbols else {}
    meta_map: Dict[str, Dict[str, Any]] = {}
    if rejection_symbols:
        try:
            # Optional microstructure columns are absent on older schemas.  A
            # failed SELECT aborts PostgreSQL's transaction, so isolate it in
            # a savepoint before attempting the legacy-column fallback below.
            async with db.begin_nested():
                meta_rows = await db.execute(
                    text("""
                        SELECT symbol, price, price_change_24h, volume_24h, market_cap,
                               spread_pct, orderbook_depth_usdt
                        FROM market_metadata
                        WHERE symbol = ANY(:symbols)
                    """),
                    {"symbols": list(rejection_symbols)},
                )
            meta_map = {
                r.symbol: {
                    "current_price":        float(r.price) if r.price is not None else None,
                    "price_change_24h":     float(r.price_change_24h) if r.price_change_24h is not None else None,
                    "volume_24h":           float(r.volume_24h) if r.volume_24h is not None else None,
                    "market_cap":           float(r.market_cap) if r.market_cap is not None else None,
                    "spread_pct":           float(r.spread_pct) if r.spread_pct is not None else None,
                    "orderbook_depth_usdt": float(r.orderbook_depth_usdt) if r.orderbook_depth_usdt is not None else None,
                }
                for r in meta_rows.fetchall()
            }
        except Exception:
            try:
                meta_rows = await db.execute(
                    text("""
                        SELECT symbol, price, price_change_24h, volume_24h, market_cap
                        FROM market_metadata
                        WHERE symbol = ANY(:symbols)
                    """),
                    {"symbols": list(rejection_symbols)},
                )
                meta_map = {
                    r.symbol: {
                        "current_price":    float(r.price) if r.price is not None else None,
                        "price_change_24h": float(r.price_change_24h) if r.price_change_24h is not None else None,
                        "volume_24h":       float(r.volume_24h) if r.volume_24h is not None else None,
                        "market_cap":       float(r.market_cap) if r.market_cap is not None else None,
                    }
                    for r in meta_rows.fetchall()
                }
            except Exception:
                meta_map = {}

    # Resolve dynamic columns (price + Score-engine selected indicators) so
    # the Rejected tab renders the same column set as the Approved tab.
    _global_rules_rej = await _load_user_score_rules(db, user_id)
    profile_indicators = _extract_profile_indicator_fields(
        profile_config,
        global_rules=_global_rules_rej,
    )

    trace_filter_conditions = list(((profile_config or {}).get("filters") or {}).get("conditions") or [])
    selected_trace_conditions = trace_filter_conditions
    if effective_level in ("L1", "L2", "L3") and wl.profile_id and trace_filter_conditions and rejection_symbols:
        try:
            selected_trace_conditions = select_profile_filter_conditions(
                trace_filter_conditions,
                total_symbols=len(rejection_symbols),
                symbols_with_meta=sum(1 for s in rejection_symbols if meta_map.get(s)),
            )["conditions"]
        except Exception:
            selected_trace_conditions = trace_filter_conditions

    # Build a ScoreEngine for live alpha_score computation on rows that pre-date
    # task #84 and therefore have no alpha_score stored in analysis_snapshot
    # (this always includes L3 spot's live-rejected rows, which hardcode
    # analysis_snapshot=None above).
    #
    # 2026-09-24: must seed from the user's actual global score matrix
    # (`_global_rules_rej`, already loaded above for the indicator columns) —
    # not the 3-rule seed_service.DEFAULT_SCORE fallback. A profile's
    # `scoring.selected_rule_ids` is matched against whatever rule set is
    # passed in (resolve_profile_scoring_rules), and if even one selected id
    # is absent it fail-closes to an empty rule list (by design, to avoid
    # silently scoring against the wrong rules). Every real profile selects
    # ids from the user's customised matrix, so scoring against the 3-rule
    # default always fail-closed here, making every live-recomputed
    # rejection score 0 regardless of how the asset actually performed.
    _rejection_se = None
    if profile_config and ind_map:
        try:
            from ..services.score_engine import ScoreEngine as _SE, merge_score_config
            _rejection_se = _SE(merge_score_config({"scoring_rules": _global_rules_rej}, profile_config))
        except Exception as _e:
            logger.debug("[Pipeline] ScoreEngine init for rejections failed: %s", _e)

    def _resolve_alpha_score(row: PipelineWatchlistRejection) -> Optional[float]:
        """Return alpha_score for a rejected row.

        Priority:
        1. Already in analysis_snapshot (set by the pipeline since task #84).
        2. Computed live from current indicators (for legacy rows).
        3. None — no indicator data available.
        """
        snap_score = (row.analysis_snapshot or {}).get("alpha_score")
        if snap_score is not None:
            try:
                return float(snap_score)
            except (TypeError, ValueError):
                pass
        if _rejection_se is None:
            return None
        ind = ind_map.get(row.symbol)
        if not ind:
            return None
        meta = meta_map.get(row.symbol) or {}
        eval_data = {
            **ind,
            "price":      meta.get("current_price", 0),
            "volume_24h": meta.get("volume_24h", 0),
            "market_cap": meta.get("market_cap", 0),
            "change_24h": meta.get("price_change_24h", 0),
        }
        try:
            result = _rejection_se.compute_score(eval_data)
            return round(float(result.get("total_score", 0)), 1)
        except Exception:
            return None

    block_inputs = {asset["symbol"]: asset for asset in await prepare_block_candle_inputs(
        db, [{"symbol": symbol, "is_futures": getattr(wl, "market_mode", "spot") == "futures"}
             for symbol in rejection_symbols], profile_config or {}, user_id=user_id,
    )}

    def _recompute_trace(row: PipelineWatchlistRejection) -> List[Dict[str, Any]]:
        stored = row.evaluation_trace or []
        indicators = ind_map.get(row.symbol)
        meta = meta_map.get(row.symbol)
        if profile_config and not indicators:
            # Discreet warning so we can spot persistent collector gaps
            # in production logs without spamming on every poll.
            logger.warning(
                "[Pipeline] Rejected trace recompute falling back to stored snapshot "
                "for %s (no indicators row; has_meta=%s)",
                row.symbol,
                bool(meta),
            )
        return recompute_rejection_trace(
            row.symbol,
            profile_config=profile_config,
            indicators=indicators,
            meta=meta,
            stored_trace=stored,
            block_inputs=block_inputs.get(row.symbol),
            selected_filter_conditions=selected_trace_conditions,
        )

    items = []
    for row in rows:
        normalized = _normalize_decision_snapshot(
            symbol=row.symbol,
            status="rejected",
            stage=row.stage,
            profile_id=str(row.profile_id) if row.profile_id else None,
            timestamp=_iso_utc(row.recorded_at),
            snapshot=row.analysis_snapshot,
            alpha_score=_resolve_alpha_score(row),
        )
        recomputed_trace = _recompute_trace(row)
        # The Rejected tab UI (RejectedAssetTable.tsx) reads
        # `item.details.evaluation_trace`, NOT the top-level field, so we
        # must overwrite it here too — otherwise the recompute is invisible
        # to traders and the original bug ("Current: aguardando coleta")
        # would still show on rows snapshotted before #71.
        # Inject live current_values for the dynamic indicator columns so the
        # Rejected tab shows the same per-row indicator readings as Approved.
        live_vals = _build_live_current_values(
            profile_indicators,
            indicators=ind_map.get(row.symbol) or {},
            meta=meta_map.get(row.symbol) or {},
        )
        normalized["current_values"] = {
            **normalized["current_values"],
            **{k: v for k, v in live_vals.items() if v is not None},
        }
        normalized["details"] = {
            **normalized["details"],
            "evaluation_trace": recomputed_trace,
            "current_values": dict(normalized["current_values"]),
        }
        if normalized.get('entry_exhaustion'):
            value = normalized['entry_exhaustion']['score']
            normalized['current_values']['entry_exhaustion_score'] = value
            normalized['details']['current_values']['entry_exhaustion_score'] = value
        items.append({
            **normalized,
            "flow_check": flow_checks.get(row.symbol),
            "indicator_timeframe": (profile_config or {}).get("default_timeframe"),
            "recorded_decision": {"condition": row.condition_text, "current_value": row.current_value,
                                  "expected": row.expected_value, "recorded_at": _iso_utc(row.recorded_at)},
            "failed_type": row.failed_type,
            "failed_indicator": row.failed_indicator,
            "condition": row.condition_text,
            "current_value": row.current_value,
            "expected": row.expected_value,
            "evaluation_trace": recomputed_trace,
        })
    metrics = rejection_metrics(items)
    metrics["approved_count"] = (
        _l3_live_approved_count if _l3_live_approved_count is not None
        else len(await _load_active_watchlist_assets(wl.id, db))
    )
    metrics["available_indicators"] = sorted({item["failed_indicator"] for item in items if item.get("failed_indicator")})
    metrics["stages"] = sorted(
        {item["stage"] for item in items if item.get("stage")},
        key=lambda stage: WATCHLIST_STAGE_ORDER.get(stage, len(WATCHLIST_STAGE_ORDER)),
    )

    return {
        "watchlist_id": str(wl.id),
        "profile_id": str(wl.profile_id) if wl.profile_id else None,
        "items": items,
        "metrics": metrics,
        "profile_indicators": profile_indicators,  # [{key, label, field}, ...]
    }


@router.get("/{watchlist_id}/rejected")
async def get_watchlist_rejected(
    watchlist_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    return await _get_watchlist_rejections_payload(wl, user_id, db)


@pipeline_router.get("/rejected")
async def get_pipeline_rejected(
    watchlist_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Compatibility alias for the product contract; canonical route is /api/watchlists/{id}/rejected."""
    result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    return await _get_watchlist_rejections_payload(wl, user_id, db)


async def _cascade_refresh(wl_id: UUID, user_id: UUID, db: AsyncSession, depth: int = 0) -> None:
    """Cascade refresh to all watchlists that use this one as their source."""
    if depth > 3:
        return
    parent = await db.get(PipelineWatchlist, wl_id)
    children_result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.source_watchlist_id == wl_id,
            PipelineWatchlist.user_id == user_id,
            PipelineWatchlist.auto_refresh == True,
        )
    )
    children = {child.id: child for child in children_result.scalars().all()}
    if parent:
        parent_profile_config = await _load_watchlist_profile_config(parent, db)
        parent_effective_level = effective_pipeline_level(
            parent.level,
            source_pool_id=parent.source_pool_id,
            profile_config=parent_profile_config,
        )
        if parent_effective_level == "POOL" and parent.source_pool_id:
            legacy_children_result = await db.execute(
                select(PipelineWatchlist).where(
                    PipelineWatchlist.user_id == user_id,
                    PipelineWatchlist.auto_refresh == True,
                    PipelineWatchlist.source_watchlist_id.is_(None),
                    PipelineWatchlist.source_pool_id == parent.source_pool_id,
                    func.upper(PipelineWatchlist.level) == "L1",
                )
            )
            for child in legacy_children_result.scalars().all():
                if child.id != parent.id:
                    children[child.id] = child
    for child in children.values():
        try:
            await _resolve_and_persist(child, user_id, db)
            await _cascade_refresh(child.id, user_id, db, depth + 1)
        except Exception as e:
            logger.warning("[Pipeline] Cascade refresh failed for child %s: %s", child.id, e)


@router.get("/{watchlist_id}/signals")
async def get_watchlist_signals(
    watchlist_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """
    L3 SIGNALS — Return pipeline watchlist assets that have active entry signals.

    Pipeline:
    1. Load assets from pipeline_watchlist_assets (already pre-filtered through L1/L2/L3)
    2. Load the watchlist's Profile (via profile_id)
    3. Fetch latest indicators from the indicators table for each symbol
    4. Apply the Profile's entry_triggers via SignalEngine
    5. Return all assets with their signal status; triggered=True assets appear first
    """
    from ..services.signal_engine import SignalEngine

    wl_result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = wl_result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")

    active_profile = None
    if wl.profile_id:
        active_profile = (
            await db.execute(
                select(Profile).where(
                    Profile.id == wl.profile_id,
                    Profile.user_id == user_id,
                    Profile.is_active.is_(True),
                )
            )
        ).scalars().first()
    if not wl.auto_refresh or active_profile is None:
        return {
            "watchlist": wl.name,
            "watchlist_id": str(watchlist_id),
            "level": wl.level,
            "profile": None,
            "profile_id": None,
            "total_assets": 0,
            "signals_count": 0,
            "signals": [],
            "unavailable_reason": (
                "WATCHLIST_DISABLED" if not wl.auto_refresh else "PROFILE_INACTIVE_OR_MISSING"
            ),
        }

    # Load pipeline assets
    assets_result = await db.execute(
        select(PipelineWatchlistAsset).where(PipelineWatchlistAsset.watchlist_id == watchlist_id)
    )
    pipeline_assets = assets_result.scalars().all()

    if not pipeline_assets:
        return {
            "watchlist": wl.name,
            "watchlist_id": str(watchlist_id),
            "level": wl.level,
            "profile": None,
            "profile_id": None,
            "total_assets": 0,
            "signals_count": 0,
            "signals": [],
        }

    symbols = [a.symbol for a in pipeline_assets]

    # Fetch the latest row per scheduler group for these symbols only.  This
    # preserves the complete envelope and avoids a sort over all identities.
    try:
        merged = await fetch_merged_indicators(
            db,
            symbols,
            include_stale=True,
        )
        indicators_map = {
            symbol: snapshot.as_flat_dict()
            for symbol, snapshot in merged.items()
        }
    except Exception:
        indicators_map = {}

    # Load profile for signal evaluation
    profile_name = None
    profile_id_str = None
    signal_engine: Optional[SignalEngine] = None

    profile_name = active_profile.name
    profile_id_str = str(active_profile.id)
    cfg = active_profile.config or {}
    sig_cfg = cfg.get("entry_triggers") or cfg.get("signals")
    if sig_cfg and sig_cfg.get("conditions"):
        signal_engine = SignalEngine(sig_cfg)

    # Evaluate each asset
    triggered_signals = []
    all_signals = []

    for pa in pipeline_assets:
        indicators = indicators_map.get(pa.symbol, {})
        alpha = float(pa.alpha_score) if pa.alpha_score else 0.0

        signal_result = {"signal": False, "direction": None, "matched": [], "failed_required": []}
        if signal_engine:
            signal_result = signal_engine.evaluate(indicators, alpha)

        asset_out = {
            "symbol":         pa.symbol,
            "price":          float(pa.current_price) if pa.current_price else None,
            "change_24h":     float(pa.price_change_24h) if pa.price_change_24h else None,
            "volume_24h":     float(pa.volume_24h) if pa.volume_24h else None,
            "market_cap":     float(pa.market_cap) if pa.market_cap else None,
            "alpha_score":    alpha,
            "signal":         signal_result.get("signal", False),
            "direction":      signal_result.get("direction"),
            "matched":        signal_result.get("matched", []),
            "failed_required": signal_result.get("failed_required", []),
        }
        all_signals.append(asset_out)
        if asset_out["signal"]:
            triggered_signals.append(asset_out)

    # Sort: triggered first, then by alpha_score descending
    all_signals.sort(key=lambda x: (not x["signal"], -(x["alpha_score"] or 0)))

    return {
        "watchlist":     wl.name,
        "watchlist_id":  str(watchlist_id),
        "level":         wl.level,
        "profile":       profile_name,
        "profile_id":    profile_id_str,
        "total_assets":  len(all_signals),
        "signals_count": len(triggered_signals),
        "signals":       all_signals,
    }


@router.post("/{watchlist_id}/refresh")
async def refresh_watchlist(
    watchlist_id: UUID,
    background_tasks: BackgroundTasks,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Force re-resolve the pipeline and cascade to all downstream watchlists."""
    result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")

    # Get base symbols first so we can seed market data if needed
    base_symbols = await _get_base_symbols(wl, user_id, db)

    # Schedule background market-data seed when the source is a pool.
    # This runs after the response is sent, so it never blocks the request.
    # On the next refresh the fresh scores will be used for filtering.
    if wl.source_pool_id and base_symbols:
        background_tasks.add_task(_seed_market_metadata_bg, base_symbols)

    assets = await _resolve_and_persist(wl, user_id, db)

    # Cascade refresh to downstream watchlists (POOL → L1 → L2 → L3)
    await _cascade_refresh(watchlist_id, user_id, db)

    return {"refreshed": True, "asset_count": len(assets)}


# ── Default setup helper ───────────────────────────────────────────────────────

@router.post("/default-setup")
async def create_default_pipeline(
    payload: Dict[str, Any] = Body(...),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """
    Auto-create POOL / L1 / L2 / L3 watchlists linked to a given pool_id.
    Called when user creates their first pool and clicks 'Discover Assets'.
    Idempotent: skips creation if same-named watchlist already exists for this pool.
    """
    pool_id_str = payload.get("pool_id")
    if not pool_id_str:
        raise HTTPException(status_code=400, detail="pool_id is required")
    try:
        pool_uuid = UUID(pool_id_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid pool_id")

    created: List[Dict[str, Any]] = []

    async def _get_or_create(name: str, level: str, **kwargs) -> PipelineWatchlist:
        existing = await db.execute(
            select(PipelineWatchlist).where(
                PipelineWatchlist.user_id == user_id,
                PipelineWatchlist.name == name,
                PipelineWatchlist.level == level,
            )
        )
        wl = existing.scalars().first()
        if wl:
            return wl
        wl = PipelineWatchlist(user_id=user_id, name=name, level=level, **kwargs)
        db.add(wl)
        await db.flush()  # get id before commit
        created.append(_wl_to_dict(wl))
        return wl

    pool_watchlist = await _get_or_create(
        "POOL Universe", "POOL",
        source_pool_id=pool_uuid,
        filters_json={},
    )
    l1 = await _get_or_create(
        "L1 Assets", "L1",
        source_watchlist_id=pool_watchlist.id,
        filters_json={},
    )
    l2 = await _get_or_create(
        "L2 Ranking", "L2",
        source_watchlist_id=l1.id,
        filters_json={},
    )
    await _get_or_create(
        "L3 Signals", "L3",
        source_watchlist_id=l2.id,
        filters_json={},
    )

    await db.commit()
    return {"created": created, "total_created": len(created)}


# ── Debug endpoint ────────────────────────────────────────────────────────────

@router.get("/{watchlist_id}/debug")
async def debug_watchlist_pipeline(
    watchlist_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """
    Pipeline observability report — shows exactly how many assets are dropped at each stage.

    Returns:
      - stages.1_pool_coins_total: raw coins in the source pool
      - stages.2_after_format_normalize: after symbol normalization (BTC_USDT format)
      - stages.3_symbols_with_market_data: how many have entries in market_metadata
      - stages.4_symbols_passing_profile_filters: how many pass the profile conditions
      - stages.5_active_in_watchlist: how many are active in pipeline_watchlist_assets
      - symbols_missing_market_data: list of symbols not found in market_metadata (first 50)
      - filter_drop_reasons: breakdown per condition of how many assets were dropped
    """
    result = await db.execute(
        select(PipelineWatchlist).where(
            PipelineWatchlist.id == watchlist_id,
            PipelineWatchlist.user_id == user_id,
        )
    )
    wl = result.scalars().first()
    if not wl:
        raise HTTPException(status_code=404, detail="Watchlist not found")

    report: dict = {
        "watchlist_id":   str(watchlist_id),
        "watchlist_name": wl.name,
        "level":          wl.level,
        "source_pool_id": str(wl.source_pool_id) if wl.source_pool_id else None,
        "profile_id":     str(wl.profile_id) if wl.profile_id else None,
        "stages": {},
        "filter_drop_reasons": [],
        "symbols_missing_market_data": [],
        "error": None,
    }

    def _norm(s: str) -> str:
        s = s.upper().strip()
        if "_" not in s and s.endswith("USDT"):
            return s[:-4] + "_USDT"
        return s

    try:
        # ── Stage 1: Raw pool coins ────────────────────────────────────────────
        raw_symbols: List[str] = []
        if wl.source_pool_id:
            coin_rows = (await db.execute(text("""
                SELECT symbol FROM pool_coins
                WHERE pool_id = :pool_id AND is_active = TRUE
            """), {"pool_id": str(wl.source_pool_id)})).fetchall()
            raw_symbols = [r.symbol for r in coin_rows]
        elif wl.source_watchlist_id:
            asset_rows = (await db.execute(text("""
                SELECT symbol FROM pipeline_watchlist_assets
                WHERE watchlist_id = :wid
                  AND (level_direction IS NULL OR level_direction = 'up')
            """), {"wid": str(wl.source_watchlist_id)})).fetchall()
            raw_symbols = [r.symbol for r in asset_rows]

        report["stages"]["1_pool_coins_total"] = len(raw_symbols)

        # ── Stage 2: After format normalization ──────────────────────────────
        normalized = list(dict.fromkeys(_norm(s) for s in raw_symbols))
        removed_by_norm = [s for s in raw_symbols if s != _norm(s)]
        report["stages"]["2_after_format_normalize"] = len(normalized)
        report["stages"]["2_symbols_auto_normalized"] = removed_by_norm[:20]

        # ── Stage 3: Market metadata coverage ────────────────────────────────
        found_in_meta: set = set()
        if normalized:
            meta_rows = (await db.execute(text("""
                SELECT symbol FROM market_metadata WHERE symbol = ANY(:syms)
            """), {"syms": normalized})).fetchall()
            found_in_meta = {r.symbol for r in meta_rows}
        missing_from_meta = [s for s in normalized if s not in found_in_meta]
        report["stages"]["3_symbols_with_market_data"] = len(found_in_meta)
        report["stages"]["3_symbols_missing_market_data"] = len(missing_from_meta)
        report["symbols_missing_market_data"] = missing_from_meta[:50]

        # ── Stage 4: Profile filter pass rate ─────────────────────────────────
        profile_config = None
        if wl.profile_id:
            from ..models.profile import Profile as _Prof
            prof = (await db.execute(
                select(_Prof).where(_Prof.id == wl.profile_id)
            )).scalars().first()
            if prof:
                profile_config = prof.config

        filter_pass_count = len(normalized)  # default: all pass when no profile
        condition_drop_map: dict = {}

        if profile_config:
            pf = profile_config.get("filters", {}) or {}
            p_conditions = pf.get("conditions", [])
            if p_conditions and found_in_meta:
                # Fetch meta for found symbols (include liquidity columns for accurate filter evaluation)
                try:
                    meta_rows2 = (await db.execute(text("""
                        SELECT symbol, price, price_change_24h, volume_24h, market_cap,
                               spread_pct, orderbook_depth_usdt
                        FROM market_metadata WHERE symbol = ANY(:syms)
                    """), {"syms": list(found_in_meta)})).fetchall()
                except Exception:
                    # Fallback if liquidity columns don't exist yet
                    meta_rows2 = (await db.execute(text("""
                        SELECT symbol, price, price_change_24h, volume_24h, market_cap,
                               NULL AS spread_pct, NULL AS orderbook_depth_usdt
                        FROM market_metadata WHERE symbol = ANY(:syms)
                    """), {"syms": list(found_in_meta)})).fetchall()
                meta_map = {r.symbol: {
                    "price": float(r.price) if r.price else None,
                    "price_change_24h": float(r.price_change_24h) if r.price_change_24h else None,
                    "change_24h": float(r.price_change_24h) if r.price_change_24h else None,
                    "volume_24h": float(r.volume_24h) if r.volume_24h else None,
                    "market_cap": float(r.market_cap) if r.market_cap else None,
                    "spread_pct": float(r.spread_pct) if r.spread_pct is not None else None,
                    "orderbook_depth_usdt": float(r.orderbook_depth_usdt) if r.orderbook_depth_usdt is not None else None,
                } for r in meta_rows2}

                filter_pass_count = 0
                for sym in found_in_meta:
                    asset = {"symbol": sym, **meta_map.get(sym, {})}
                    passed = _passes_profile_filters(asset, p_conditions)
                    if passed:
                        filter_pass_count += 1
                    else:
                        # Find which condition failed
                        for cond in p_conditions:
                            field = cond.get("field", "unknown")
                            single_result = _passes_profile_filters(asset, [cond])
                            if not single_result:
                                condition_drop_map[field] = condition_drop_map.get(field, 0) + 1

        report["stages"]["4_symbols_passing_profile_filters"] = filter_pass_count
        if condition_drop_map:
            report["filter_drop_reasons"] = [
                {"field": k, "assets_dropped": v}
                for k, v in sorted(condition_drop_map.items(), key=lambda x: -x[1])
            ]

        # ── Stage 5: Current watchlist state ─────────────────────────────────
        count_row = (await db.execute(text("""
            SELECT
                COUNT(*) FILTER (WHERE level_direction IS NULL OR level_direction = 'up') AS active_count,
                COUNT(*) FILTER (WHERE level_direction = 'down') AS down_count
            FROM pipeline_watchlist_assets WHERE watchlist_id = :wid
        """), {"wid": str(watchlist_id)})).fetchone()

        report["stages"]["5_active_in_watchlist"] = count_row.active_count if count_row else 0
        report["stages"]["5_down_in_watchlist"]   = count_row.down_count   if count_row else 0

        # ── Summary ───────────────────────────────────────────────────────────
        report["summary"] = (
            f"Pool: {report['stages'].get('1_pool_coins_total', 0)} coins → "
            f"normalize: {report['stages'].get('2_after_format_normalize', 0)} → "
            f"market_data: {report['stages'].get('3_symbols_with_market_data', 0)} → "
            f"profile_filter: {report['stages'].get('4_symbols_passing_profile_filters', 0)} → "
            f"watchlist: {report['stages'].get('5_active_in_watchlist', 0)} active"
        )

    except Exception as exc:
        logger.exception("debug_watchlist_pipeline failed for %s: %s", watchlist_id, exc)
        report["error"] = str(exc)

    return report


# ── Lineage coverage & backfill ────────────────────────────────────────────────

@router.get("/lineage-coverage")
async def get_lineage_coverage_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Estatísticas de cobertura de watchlist lineage em shadow_trades."""
    from ..services.shadow_lineage_backfill import get_lineage_coverage
    return await get_lineage_coverage(db, user_id=str(user_id))


@router.post("/lineage-backfill")
async def run_lineage_backfill(
    payload: Dict[str, Any] = Body(default={}),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Executa ou simula backfill de lineage em shadow_trades históricos.

    Body (JSON):
      dry_run: bool  — true para preview sem escrever (default true)
      limit:   int   — máx linhas por fonte a atualizar (default 5000)
    """
    from ..services.shadow_lineage_backfill import (
        preview_lineage_backfill,
        apply_lineage_backfill,
    )
    dry_run: bool = payload.get("dry_run", True)
    limit: int = int(payload.get("limit", 5000))

    if dry_run:
        result = await preview_lineage_backfill(db, user_id=str(user_id))
    else:
        async with db.begin():
            result = await apply_lineage_backfill(db, limit=limit, user_id=str(user_id))

    return result
