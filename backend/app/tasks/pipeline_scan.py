"""Celery Task — Pipeline Scan (L1 → L2 → L3).

Runs every 5 minutes (triggered by compute_5m chain or beat schedule).
For each active user:
  1. Fetch all PipelineWatchlists (POOL / L1 / L2 / L3)
  2. Resolve the symbol universe per watchlist (from Pool or parent watchlist)
  3. Fetch market data (indicators + alpha_scores + market_metadata)
  4. Apply ProfileEngine filters/scoring per level
  5. Persist results in pipeline_watchlist_assets (upsert)
  6. Compare with prior snapshot in Redis → detect new L3 signals
  7. Broadcast new signals via WebSocket (channel "signals" + "pipeline")
"""

import asyncio
import json
import logging
import os
from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from uuid import UUID, uuid4

from ..tasks.celery_app import celery_app
from ..services.pipeline_rejections import evaluate_rejections
from ..services.profile_runtime_config import (
    BlockRuleConfigConflict,
    ProfileBlockRulesDropped,
    merge_profile_runtime_block_config,
)
from ..services.profile_execution_contract import load_profile_execution_snapshots
from ..utils.pipeline_profile_filters import (
    STRICT_META_FIELDS,
    effective_pipeline_level,
    resolve_pipeline_dependency,
    select_profile_filter_conditions,
    uses_pipeline_filters,
    WATCHLIST_STAGE_ORDER,
)

logger = logging.getLogger(__name__)

_REDIS_PREFIX = "spe:pipeline:"   # Redis key prefix per watchlist

# Default staleness threshold (minutes).  Assets not re-confirmed within this
# window are automatically marked 'down'.  Override per-watchlist via
# filters_json.staleness_minutes (GUI-editable).
# Override globally via env var PIPELINE_SCAN_STALENESS_MINUTES (default 60).
# 60 min gives the sequential compute_30m loop (up to ~25 min) + scan delay
# enough headroom before valid symbols are evicted from L3.
_DEFAULT_STALENESS_MINUTES: int = int(
    os.environ.get("PIPELINE_SCAN_STALENESS_MINUTES", "60")
)

_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _l3_gate_v2_operational_enabled() -> bool:
    """Return whether the explicitly promoted L3 gate v2 is authoritative."""

    configured = os.environ.get("L3_GATE_V2_OPERATIONAL", "false")
    return configured.strip().lower() in _TRUE_ENV_VALUES


def _l3_profile_contract_operational_enabled() -> bool:
    configured = os.environ.get("L3_PROFILE_CONTRACT_OPERATIONAL", "false")
    return configured.strip().lower() in _TRUE_ENV_VALUES


def _l3_exact_timeframe_resolution_enabled() -> bool:
    """AUD-002 (auditoria shadow SL_HIT 2026-09-11) Etapa B: whether
    _evaluate_l3_decisions pre-fetches each CANDLE_TIMEFRAME timeframe a
    profile's conditions need by exact identity (fetch_timeframe_indicators)
    so ProfileEngine._apply_exact_timeframe_override (Etapa A,
    profile_engine.py) has real per-timeframe data instead of the flat,
    potentially cross-timeframe merged value.

    Default "false": this issues one additional batched DB query per
    distinct candle-timeframe a profile's own conditions require, per L3
    scan cycle -- not load-tested against production traffic yet. Same
    opt-in pattern as L3_GATE_V2_OPERATIONAL/L3_PROFILE_CONTRACT_OPERATIONAL
    above: ships disabled, promoted only after reviewing the
    decision_audit.metrics.timeframe_integrity[].mismatch rate these already
    expose in production (PRs #136/#137).
    """
    configured = os.environ.get("L3_EXACT_TIMEFRAME_RESOLUTION", "false")
    return configured.strip().lower() in _TRUE_ENV_VALUES


def _apply_l3_gate_v2_operational_promotion(
    *, legacy_decision: str, legacy_l3_pass: bool, gate_v2: dict
) -> tuple[str, bool]:
    """Apply the reversible operational promotion without mutating profile rules."""

    execution_contract = gate_v2.get("execution_contract") or {}
    if (
        _l3_profile_contract_operational_enabled()
        and execution_contract.get("contract_valid") is not True
    ):
        gate_v2.update(
            {
                "promotion_status": "PROFILE_CONTRACT_DENY",
                "operational_effect": True,
                "operational_decision": "BLOCK",
                "human_approval_required": False,
            }
        )
        return "BLOCK", False

    if not _l3_gate_v2_operational_enabled():
        return legacy_decision, legacy_l3_pass

    gate_decision = gate_v2.get("shadow_decision")
    operational_decision = (
        gate_decision if gate_decision in {"ALLOW", "BLOCK"} else "BLOCK"
    )
    gate_v2.update(
        {
            "promotion_status": "OPERATIONAL",
            "operational_effect": True,
            "operational_decision": operational_decision,
            "human_approval_required": False,
        }
    )
    return operational_decision, operational_decision == "ALLOW"


def _ml_gate_should_block(ml_result: dict | None) -> bool:
    """Compatibility shim: L3 ML is advisory and has no operational effect."""
    return False


def _ml_gate_audit_payload(
    ml_result: dict | None,
    *,
    decision_before_ml: str = "ALLOW",
    decision_after_ml: str,
    model_lane: str = "L3_PROFILE",
) -> dict:
    ml_result = ml_result or {}
    reason_code = ml_result.get("reason_code")
    model_approved = bool(ml_result.get("model_approved", False))
    score_status = ml_result.get("score_status") or ("OK" if model_approved else "SKIPPED")
    probability = ml_result.get("win_fast_probability")
    model_id = ml_result.get("model_id")
    resolved_lane = ml_result.get("model_lane") or model_lane
    applied = (
        resolved_lane == model_lane
        and model_id is not None
        and probability is not None
    )
    if not applied and not reason_code:
        reason_code = "NO_ELIGIBLE_MODEL_FOR_LANE"
    reason_codes = [reason_code] if reason_code else []
    if (
        not applied
        and resolved_lane == "L3_PROFILE"
        and reason_code == "NO_ELIGIBLE_MODEL_FOR_LANE"
    ):
        reason_codes.append("NO_ACTIVE_MODEL_FOR_L3_PROFILE")
    return {
        "ml_status": "APPLIED" if applied else "NOT_APPLIED",
        "ml_reason_code": reason_code,
        "ml_operational_effect": False,
        "ml_advisory_decision": (
            "FAVORABLE" if model_approved else "UNFAVORABLE"
        ) if applied else None,
        "gate_action": None,
        "model_approved": model_approved,
        "reason_code": reason_code,
        "reason_codes": reason_codes,
        "score_status": score_status,
        "model_lane": resolved_lane,
        "model_id": model_id,
        "model_version": ml_result.get("model_version"),
        "probability": probability,
        "threshold_used": ml_result.get("threshold_used"),
        "p_l1_win": ml_result.get("p_l1_win"),
        "l1_model_id": ml_result.get("l1_model_id"),
        "l1_model_version": ml_result.get("l1_model_version"),
        "l1_rank_position": ml_result.get("l1_rank_position"),
        "l1_rank_percentile": ml_result.get("l1_rank_percentile"),
        "l1_ranker_mode": ml_result.get("l1_ranker_mode"),
        "selected_by_l1_ranker": ml_result.get("selected_by_l1_ranker"),
        "decision_before_ml": decision_before_ml,
        "decision_after_ml": decision_before_ml,
        "fallback_used": False,
        "fallback_policy": "NOT_USED",
    }


def _l1_ranker_config() -> dict:
    mode = os.environ.get("L1_RANKER_MODE", "top_k").strip().lower()
    if mode not in {"top_k", "percentile"}:
        mode = "top_k"
    try:
        top_k = int(os.environ.get("L1_TOP_K_DEFAULT", "10"))
    except ValueError:
        top_k = 10
    try:
        percentile_min = float(os.environ.get("L1_PERCENTILE_MIN", "90"))
    except ValueError:
        percentile_min = 90.0
    allow_threshold_gate = os.environ.get("L1_ALLOW_THRESHOLD_GATE", "false").strip().lower() == "true"
    return {
        "mode": mode,
        "top_k": max(1, top_k),
        "percentile_min": max(0.0, min(100.0, percentile_min)),
        "allow_threshold_gate": allow_threshold_gate,
    }


def _rank_l1_candidates(items: list[tuple[dict, dict]]) -> dict:
    cfg = _l1_ranker_config()
    ranked: dict = {}
    valid: list[tuple[dict, dict, float]] = []
    for decision, pred in items:
        symbol = decision.get("symbol")
        probability = pred.get("win_fast_probability")
        if pred.get("score_status") != "OK" or probability is None:
            ranked[symbol] = {
                "selected": False,
                "reason_code": pred.get("reason_code") or "L1_MODEL_UNAVAILABLE",
                "reason_codes": [pred.get("reason_code") or "L1_MODEL_UNAVAILABLE"],
                "p_l1_win": probability,
                "l1_model_id": pred.get("model_id"),
                "l1_model_version": pred.get("model_version"),
                "threshold_l1": pred.get("threshold_used"),
                "l1_ranker_mode": cfg["mode"],
                "l1_rank_position": None,
                "l1_rank_percentile": None,
                "selected_by_l1_ranker": False,
            }
            continue
        valid.append((decision, pred, float(probability)))

    valid.sort(key=lambda row: row[2], reverse=True)
    total = len(valid)
    for index, (decision, pred, probability) in enumerate(valid, start=1):
        symbol = decision.get("symbol")
        percentile = round(100.0 * (total - index + 1) / max(total, 1), 4)
        if cfg["mode"] == "percentile":
            selected = percentile >= cfg["percentile_min"]
            reason_code = "L1_PERCENTILE_SELECTED" if selected else "L1_PERCENTILE_REJECTED"
        else:
            selected = index <= cfg["top_k"]
            reason_code = "L1_TOP_K_SELECTED" if selected else "L1_TOP_K_REJECTED"
        ranked[symbol] = {
            "selected": selected,
            "reason_code": reason_code,
            "reason_codes": [reason_code],
            "p_l1_win": probability,
            "l1_model_id": pred.get("model_id"),
            "l1_model_version": pred.get("model_version"),
            "threshold_l1": pred.get("threshold_used"),
            "l1_ranker_mode": cfg["mode"],
            "l1_rank_position": index,
            "l1_rank_percentile": percentile,
            "selected_by_l1_ranker": selected,
        }
    return ranked


def _uuid_or_none(value):
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None

# ── L3 Live Order Flow injection ─────────────────────────────────────────────
# Antes da regra de entrada L3 ser avaliada, sobrescrevemos os indicadores de
# fluxo (``taker_*``, ``buy_pressure``, ``volume_delta``) com o snapshot ao
# vivo do buffer Redis ``trades_buffer:{market_type}:{symbol}`` populado pelo
# WS handler. Os valores em ``indicators`` (DB) podem estar até 5 min velhos
# (frequência do ``compute_5m``) — para uma decisão de execução o frescor
# importa.
#
# Mapeamento { chave em ``asset["indicators"]`` : chave no retorno do
# ``order_flow_service.get_order_flow_data`` }. Use o mesmo nome em ambos os
# lados quando o contrato bate (caso atual).
_LIVE_ORDER_FLOW_FIELDS = {
    "taker_ratio":       "taker_ratio",
    "buy_pressure":      "buy_pressure",
    "taker_buy_volume":  "taker_buy_volume",
    "taker_sell_volume": "taker_sell_volume",
    "volume_delta":      "volume_delta",
}

# Fields computed during pipeline scoring/profile evaluation that must be
# persisted with the decision-time snapshot. They are not raw indicators from
# indicators_history, but they are rules/features that L3 profiles actually
# evaluate and the ML dataset needs to learn from.
_DECISION_CONTEXT_SNAPSHOT_FIELDS = (
    "score",
    "liquidity_score",
    "market_structure_score",
    "momentum_score",
    "signal_score",
    "di_trend",
)
# Janela do agregado live em segundos. Tempo curto → mais sensível ao
# regime corrente; tempo longo → mais robusto a ruído. Configurável via
# ``ConfigProfile(config_type="pipeline")["l3_order_flow_window_seconds"]``.
_ORDER_FLOW_WINDOW_CONFIG_KEY = "l3_order_flow_window_seconds"
_ORDER_FLOW_WINDOW_DEFAULT = 60
# Idade máxima permitida (segundos) para o trade mais recente do snapshot
# live. Acima disso, a decisão é BLOQUEADA (skipped no ciclo, re-tentada
# no próximo). Defesa explícita contra "decidir com dado morto" quando
# o WS leader está com lag ou caiu. Configurável via
# ``ConfigProfile(config_type="pipeline")["l3_order_flow_max_age_seconds"]``.
_ORDER_FLOW_MAX_AGE_CONFIG_KEY = "l3_order_flow_max_age_seconds"
_ORDER_FLOW_MAX_AGE_DEFAULT = 15
_ORDER_FLOW_PROVIDER_POLICY_CONFIG_KEY = "l3_order_flow_provider_policy_id"

# Strict metadata fields — NULL means FAIL (not skip) in profile filters.
# Used by diagnostic logging in _apply_level_filter.
_DIAG_STRICT_META = STRICT_META_FIELDS


def _run_async(coro):
    """Run async coroutine in a sync Celery task.

    Creates a dedicated event loop per task invocation. Drains all pending
    asyncpg tasks and disposes the NullPool engine before closing the loop.

    Without dispose + drain, asyncpg schedules _terminate_graceful_close
    via loop.create_task() during GC of NullPool connections after loop.close(),
    causing RuntimeError: Event loop is closed on the next invocation.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        # Step 1 — cancel and drain pending asyncio tasks.
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
        except BaseException as exc:
            logger.debug("[_run_async] pending-task drain failed: %s", exc)

        # Close Redis transports while their owning task loop is still alive.
        try:
            from ..services.redis_client import reset_async_redis
            loop.run_until_complete(reset_async_redis())
        except BaseException as exc:
            logger.debug("[_run_async] Redis cleanup failed: %s", exc)

        # Step 2 — graceful engine dispose (closes asyncpg sockets in-loop).
        try:
            from ..database import _celery_engine
            loop.run_until_complete(_celery_engine.dispose())
            # Step 2b (Task #300 review) — drain microtasks scheduled
            # during dispose() (asyncpg finalizers) before hard-terminate
            # so half-released sockets don't re-arm GC callbacks on a
            # loop we're about to close.
            loop.run_until_complete(asyncio.sleep(0))
        except BaseException as exc:
            logger.debug("[_run_async] _celery_engine.dispose failed: %s", exc)

        # Step 3 — hard-terminate any asyncpg connection still cached on the pool.
        try:
            from ..database import _celery_engine as _ce
            sync_pool = _ce.sync_engine.pool
            records = list(getattr(sync_pool, "_all_conns", None) or [])
            for record in records:
                raw = (
                    getattr(record, "dbapi_connection", None)
                    or getattr(record, "connection", None)
                )
                asyncpg_conn = (
                    getattr(raw, "_connection", None)
                    or getattr(raw, "connection", None)
                    or raw
                )
                terminate = getattr(asyncpg_conn, "terminate", None)
                if callable(terminate):
                    try:
                        terminate()
                    except BaseException:
                        pass
        except BaseException as exc:
            logger.debug("[_run_async] hard-terminate sweep failed: %s", exc)

        # Step 4 — drain async generators registered on the loop.
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except BaseException as exc:
            logger.debug("[_run_async] shutdown_asyncgens failed: %s", exc)

        # Step 5 — close the loop. Always last; never propagate.
        try:
            loop.close()
        except BaseException as exc:
            logger.debug("[_run_async] loop.close failed: %s", exc)
        try:
            asyncio.set_event_loop(None)
        except BaseException:
            pass


# ─── helpers ─────────────────────────────────────────────────────────────────

_PIPELINE_EXECUTION_ORDER = ("POOL", "L1", "L2", "L3")

def _uses_pipeline_filters(level: Optional[str]) -> bool:
    """Only POOL/L1/L2/L3 are filter-enforced pipeline stages."""
    return uses_pipeline_filters(level)


def _log_pipeline_event(
    *,
    level: str,
    execution_id: str,
    event_type: str,
    watchlist_id: Optional[str] = None,
    symbol: Optional[str] = None,
    **extra: Any,
) -> None:
    payload: dict[str, Any] = {
        "type": event_type,
        "level": level,
        "execution_id": execution_id,
    }
    if watchlist_id:
        payload["watchlist_id"] = watchlist_id
    if symbol:
        payload["symbol"] = symbol
    payload.update(extra)
    logger.error(payload)


def _log_stage_processing_summary(
    *,
    level: str,
    input_count: int,
    approved_count: int,
    rejected_count: int,
    watchlist_id: str,
    execution_id: str,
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
            _log_pipeline_event(
                level=level,
                execution_id=execution_id,
                event_type="PIPELINE_INCONSISTENCY",
                watchlist_id=watchlist_id,
                expected=input_count,
                actual=total_processed,
                reason="processed_count_mismatch",
                message=message,
            )


def _normalize_sources_for_scan(
    *,
    level: str,
    watchlist_id: str,
    source_pool_id: Optional[str],
    source_watchlist_id: Optional[str],
    execution_id: str,
) -> tuple[Optional[str], Optional[str]]:
    normalized_level = (level or "").upper()
    pool_id = str(source_pool_id) if source_pool_id else None
    watchlist_source_id = str(source_watchlist_id) if source_watchlist_id else None

    if normalized_level in {"L1", "L2", "L3"} and pool_id and watchlist_source_id:
        logger.warning(
            {
                "type": "INVALID_SOURCE_CONFIG",
                "watchlist_id": watchlist_id,
                "level": normalized_level,
                "execution_id": execution_id,
                "message": "Both source_pool_id and source_watchlist_id set; prioritizing source_watchlist_id.",
            }
        )
        pool_id = None
    elif normalized_level in {"L1", "L2", "L3"} and pool_id and not watchlist_source_id:
        logger.warning(
            {
                "type": "INVALID_SOURCE_CONFIG",
                "watchlist_id": watchlist_id,
                "level": normalized_level,
                "execution_id": execution_id,
                "message": "source_pool_id is not allowed for L1/L2/L3; ignoring source_pool_id.",
            }
        )
        pool_id = None
    elif normalized_level == "POOL" and watchlist_source_id:
        logger.warning(
            {
                "type": "INVALID_SOURCE_CONFIG",
                "watchlist_id": watchlist_id,
                "level": normalized_level,
                "execution_id": execution_id,
                "message": "source_watchlist_id is not allowed for POOL; ignoring source_watchlist_id.",
            }
        )
        watchlist_source_id = None

    return pool_id, watchlist_source_id


def _intersect_with_upstream(
    *,
    symbols: list[str],
    upstream_symbols: set[str],
    level: str,
    watchlist_id: str,
    execution_id: str,
) -> list[str]:
    if not upstream_symbols:
        return []

    pruned: list[str] = []
    for symbol in symbols:
        if symbol in upstream_symbols:
            pruned.append(symbol)
            continue
        _log_pipeline_event(
            level=level,
            execution_id=execution_id,
            event_type="PIPELINE_VIOLATION",
            watchlist_id=watchlist_id,
            symbol=symbol,
            reason="symbol_not_in_upstream",
        )
    return pruned


def _placeholder_asset_without_market_data(symbol: str) -> dict:
    """Build a minimal asset shell so monitoring boards can list symbols without metadata yet."""
    return {
        "symbol": symbol,
        "name": symbol,
        "price": None,
        "change_24h": None,
        "volume_24h": None,
        "market_cap": None,
        "spread_pct": None,
        "orderbook_depth_usdt": None,
        "indicators": {},
    }


def _build_pipeline_asset(
    symbol: str,
    *,
    name: Optional[str],
    indicators: dict,
    score_row,
    has_market_metadata: bool,
    price=None,
    change_24h=None,
    market_cap=None,
    volume_24h=None,
    spread_pct=None,
    orderbook_depth_usdt=None,
    merged_indicators=None,
    mtf_merged_indicators=None,
    price_source_at=None,
    score_source_at=None,
) -> dict:
    """Build a normalized pipeline asset dict from metadata, indicators, and scores.

    ``merged_indicators`` (Task #215) is the originating
    :class:`MergedIndicators` object and is stashed under the private
    key ``_merged_indicators`` so :func:`_decision_metrics` can build
    the persisted ``indicators_snapshot``. The leading underscore
    keeps it out of any client-facing serialisation.
    """
    asset = {
        "symbol": symbol,
        "name": name or symbol,
        "price": price,
        "change_24h": change_24h,
        "market_cap": market_cap,
        "volume_24h": volume_24h,
        "spread_pct": spread_pct,
        "orderbook_depth_usdt": orderbook_depth_usdt,
        "indicators": indicators,
        "_has_market_metadata": has_market_metadata,
        "_merged_indicators": merged_indicators,
        # Exact-timeframe candidates used only by the observational MTF path.
        # Keep this separate from the legacy flat merge: the legacy provider
        # intentionally returns the newest row per scheduler group across all
        # timeframes, while MTF must resolve (indicator, timeframe, group).
        "_mtf_merged_indicators": mtf_merged_indicators,
        "_price_source_at": price_source_at,
        "_score_source_at": score_source_at,
        # MARKET_PRICE_IDENTITY: a candle's `price` must never replace the
        # metadata quote while retaining the metadata clock (UNI incident).
        **{k: v for k, v in indicators.items()
           if k != "price" and isinstance(v, (int, float, bool, str))},
    }

    if "atr_pct" in asset and "atr_percent" not in asset:
        asset["atr_percent"] = asset["atr_pct"]

    di_plus = asset.get("di_plus")
    di_minus = asset.get("di_minus")
    if di_plus is not None and di_minus is not None:
        try:
            asset["di_trend"] = float(di_plus) > float(di_minus)
            indicators["di_trend"] = asset["di_trend"]
        except (TypeError, ValueError):
            pass

    if score_row:
        def _score_component(value):
            return float(value) if value is not None else None

        score_fields = {
            "score": float(score_row.score) if score_row.score is not None else 0.0,
            "liquidity_score": _score_component(score_row.liquidity_score),
            "market_structure_score": _score_component(score_row.market_structure_score),
            "momentum_score": _score_component(score_row.momentum_score),
            "signal_score": _score_component(score_row.signal_score),
        }
        asset.update(score_fields)
        indicators.update(score_fields)

    return asset


def _get_redis():
    """Return a Redis client (soft dependency — returns None if unavailable)."""
    try:
        import redis as redis_lib
        from ..config import settings
        return redis_lib.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=2,
        )
    except Exception as exc:
        logger.warning("Pipeline scan: Redis unavailable: %s", exc)
        return None


def _prior_signals(redis, watchlist_id: str) -> set:
    """Load the set of symbols that triggered L3 in the last scan."""
    if not redis:
        return set()
    try:
        raw = redis.get(f"{_REDIS_PREFIX}{watchlist_id}:signals")
        return set(json.loads(raw)) if raw else set()
    except Exception:
        return set()


def _save_signals(redis, watchlist_id: str, symbols: set, ttl: int = 300):
    """Persist the current signal set for the next comparison (TTL 5 min)."""
    if not redis:
        return
    try:
        redis.setex(f"{_REDIS_PREFIX}{watchlist_id}:signals", ttl, json.dumps(list(symbols)))
    except Exception:
        pass


def _prior_decision_states(redis, watchlist_id: str) -> dict:
    """Load the map of {symbol: {state, score, direction, saved_at}} from the last scan."""
    if not redis:
        return {}
    try:
        raw = redis.get(f"{_REDIS_PREFIX}{watchlist_id}:decision_states")
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def _save_decision_states(redis, watchlist_id: str, states: dict, ttl: int = 600):
    """Persist current decision state map for next-cycle comparison (TTL 10 min)."""
    if not redis:
        return
    try:
        redis.setex(f"{_REDIS_PREFIX}{watchlist_id}:decision_states", ttl, json.dumps(states))
    except Exception:
        pass


# ─── L3 visibility (edge-triggered guarantee) ─────────────────────────────────
# Independent of ``decision_states`` (short TTL, transition-based).  Tracks
# which symbols already got at least one decisions_log row in the current
# *presence cycle* at L3 ALLOW.  Pure edge trigger:
#
#     not in L3 → in L3   ⇒ force-log once (event_type = 'L3_VISIBLE')
#     in L3 → in L3       ⇒ skip
#     in L3 → not in L3   ⇒ remove from set (reset)
#     not in L3 → not L3  ⇒ noop
#
# So every symbol *visually shown* in L3 Approved gets at least one row,
# without turning the Audit Trail into a heartbeat.
_L3_VISIBILITY_TTL = 86400  # 24h, refreshed every scan — survives Redis restarts


def _prior_l3_visibility(redis, watchlist_id: str) -> set:
    """Return the set of symbols already logged in the current L3 presence cycle."""
    if not redis:
        return set()
    try:
        raw = redis.smembers(f"{_REDIS_PREFIX}{watchlist_id}:l3_visibility")
        return {s.decode() if isinstance(s, bytes) else s for s in (raw or [])}
    except Exception:
        return set()


def _save_l3_visibility(redis, watchlist_id: str, symbols: set, ttl: int = _L3_VISIBILITY_TTL):
    """Replace the L3 visibility set with the symbols currently in ALLOW state."""
    if not redis:
        return
    key = f"{_REDIS_PREFIX}{watchlist_id}:l3_visibility"
    try:
        pipe = redis.pipeline()
        pipe.delete(key)
        if symbols:
            # Task #310: deterministic ordering before SADD (defensive — SADD itself
            # is set-semantics, but matches the project-wide convention).
            pipe.sadd(key, *sorted(symbols))
            pipe.expire(key, ttl)
        pipe.execute()
    except Exception:
        pass




def _should_log_decision(
    decision: dict,
    prior: Optional[dict],
    score_delta_threshold: float = 5.0,
    direction_change_logs: bool = True,
) -> tuple[bool, Optional[str]]:
    """
    Decide whether a decision dict should be written to the Decision Log and
    return the event_type string.

    Rules:
    - None/absent → ALLOW   → log, NEW_SIGNAL
    - ALLOW       → BLOCK   → log, SIGNAL_LOST
    - BLOCK       → ALLOW   → log, SIGNAL_REGAINED
    - ALLOW → ALLOW stable  → skip
    - ALLOW → ALLOW score delta > threshold → log, SIGNAL_EVOLVED_SCORE
    - ALLOW → ALLOW direction flip         → log, SIGNAL_EVOLVED_DIRECTION (if enabled)
    - BLOCK → BLOCK         → skip
    - None/absent → BLOCK   → skip

    Recovery rule: if prior state is ALLOW but was never confirmed by a successful DB
    write (db_confirmed_at is absent), treat prior as None so the symbol is re-logged.
    This auto-recovers symbols stuck by the ordering bug where Redis advanced ahead of DB.
    """
    current_state = decision.get("decision")
    current_score = float(decision.get("score") or 0)
    current_direction = decision.get("direction")

    # Recovery: unconfirmed ALLOW state means the DB write never happened — reset
    if prior is not None and prior.get("state") == "ALLOW" and not prior.get("db_confirmed_at"):
        prior = None

    if prior is None:
        if current_state == "ALLOW":
            return True, "NEW_SIGNAL"
        return False, None

    prior_state = prior.get("state")
    prior_score = float(prior.get("score") or 0)
    prior_direction = prior.get("direction")

    if prior_state != "ALLOW" and current_state == "ALLOW":
        return True, "SIGNAL_REGAINED"

    if prior_state == "ALLOW" and current_state == "BLOCK":
        return True, "SIGNAL_LOST"

    if prior_state == "ALLOW" and current_state == "ALLOW":
        if abs(current_score - prior_score) > score_delta_threshold:
            return True, "SIGNAL_EVOLVED_SCORE"
        if direction_change_logs and current_direction and prior_direction and current_direction != prior_direction:
            return True, "SIGNAL_EVOLVED_DIRECTION"
        return False, None

    return False, None


def _ensure_l3_consolidation_candidate_logged(
    decision: dict,
    *,
    enabled: bool,
    should_log: bool,
    event_type: Optional[str],
) -> tuple[bool, Optional[str]]:
    """Keep every approved profile eligible for same-candle consolidation."""
    if enabled and decision.get("decision") == "ALLOW":
        return True, "L3_CONSOLIDATION_CANDIDATE"
    return should_log, event_type


async def _update_last_scanned(db, watchlist_id: str):
    """Update last_scanned_at on a PipelineWatchlist after each scan attempt."""
    from sqlalchemy import text
    now = datetime.now(timezone.utc)
    try:
        await db.execute(
            text("UPDATE pipeline_watchlists SET last_scanned_at = :now WHERE id = :wid"),
            {"now": now, "wid": watchlist_id},
        )
        await db.commit()
    except Exception as exc:
        logger.debug("[PipelineScan] Failed to update last_scanned_at for %s: %s", watchlist_id, exc)
        # Reset the session so the next watchlist in the scan loop does not
        # inherit an aborted asyncpg transaction (InFailedSQLTransactionError).
        try:
            await db.rollback()
        except Exception as rb_exc:
            logger.debug("[PipelineScan] Rollback after last_scanned_at failure failed: %s", rb_exc)


# ─── market data loader ───────────────────────────────────────────────────────

async def _fetch_market_data(
    db,
    symbols: list,
    *,
    mtf_timeframe: str | None = None,
    mtf_layer_config: dict | None = None,
) -> list:
    """
    Return a list of asset dicts for the given symbols,
    joining market_metadata + indicators + alpha_scores.
    Mirrors _get_assets_with_indicators from custom_watchlists.py.
    """
    from sqlalchemy import text

    if not symbols:
        return []

    syms_list = list(symbols)

    # Step 1: Fetch market metadata — try with new liquidity columns, fall back if absent
    try:
        meta_rows = (await db.execute(
            text("""
                SELECT
                    m.symbol, m.name,
                    COALESCE(m.market_cap,  pwa.market_cap)  AS market_cap,
                    COALESCE(m.volume_24h,  pwa.volume_24h)  AS volume_24h,
                    m.price,
                    m.last_updated AS price_source_at,
                    m.price_change_24h,
                    m.spread_pct,
                    m.orderbook_depth_usdt
                FROM market_metadata m
                LEFT JOIN (
                    SELECT DISTINCT ON (symbol)
                           symbol, market_cap, volume_24h
                    FROM   pipeline_watchlist_assets
                    WHERE  symbol = ANY(:symbols)
                    ORDER  BY symbol, entered_at DESC
                ) pwa ON pwa.symbol = m.symbol
                WHERE  m.symbol = ANY(:symbols)
            """),
            {"symbols": syms_list},
        )).fetchall()
    except Exception:
        # Fallback: columns spread_pct / orderbook_depth_usdt may not exist yet
        # asyncpg leaves the transaction aborted after any SQL error. Roll back
        # before the fallback query so the session can still be used.
        try:
            await db.rollback()
        except Exception as rb_exc:
            logger.warning("[PipelineScan] market metadata rollback failed: %s", rb_exc)
            return None
        meta_rows = (await db.execute(
            text("""
                SELECT
                    m.symbol, m.name,
                    COALESCE(m.market_cap, pwa.market_cap) AS market_cap,
                    COALESCE(m.volume_24h, pwa.volume_24h) AS volume_24h,
                    m.price,
                    m.last_updated AS price_source_at,
                    m.price_change_24h,
                    NULL AS spread_pct,
                    NULL AS orderbook_depth_usdt
                FROM market_metadata m
                LEFT JOIN (
                    SELECT DISTINCT ON (symbol)
                           symbol, market_cap, volume_24h
                    FROM   pipeline_watchlist_assets
                    WHERE  symbol = ANY(:symbols)
                    ORDER  BY symbol, entered_at DESC
                ) pwa ON pwa.symbol = m.symbol
                WHERE  m.symbol = ANY(:symbols)
            """),
            {"symbols": syms_list},
        )).fetchall()

    # Step 2: Fetch indicators via dual-scheduler merge utility
    # Merges structural (15m cadence) + microstructure (5m cadence) rows with
    # per-key latest-timestamp-wins semantics. Falls back to legacy single-row
    # query when scheduler_group column is absent.
    try:
        # Task #215: route through the unified provider so the same merge
        # path + telemetry + quarantine semantics apply across pipeline_scan,
        # evaluate_signals, and execute_buy.
        from ..services.indicators_provider import (
            get_merged_indicators,
            get_timeframe_indicators,
        )
        _merged_by_sym = await get_merged_indicators(db, syms_list)
        _mtf_merged_by_sym: dict = {}
        _mtf_values_by_sym: dict[str, dict] = {}
        _mtf_unavailable_by_sym: dict[str, str] = {}
        if mtf_timeframe and mtf_layer_config:
            from ..services.mtf_observation_service import (
                _validate_indicator_identity,
            )

            exact = await get_timeframe_indicators(
                db,
                syms_list,
                timeframe=mtf_timeframe,
                market_type="spot",
                groups=["structural"],
            )
            configured_groups = list(
                (mtf_layer_config.get("required_indicators_by_group") or {}).keys()
            ) or ["structural"]
            _mtf_merged_by_sym = (
                exact
                if configured_groups == ["structural"]
                else await get_timeframe_indicators(
                    db,
                    syms_list,
                    timeframe=mtf_timeframe,
                    market_type="spot",
                    groups=configured_groups,
                )
            )
            required = {
                str(value)
                for value in (
                    (mtf_layer_config.get("required_indicators_by_group") or {})
                    .get("structural")
                    or []
                )
            }
            identity_now = datetime.now(timezone.utc)
            for sym in syms_list:
                merged = exact.get(sym)
                if merged is None:
                    _mtf_unavailable_by_sym[sym] = "INDICATOR_INPUTS_UNAVAILABLE"
                    continue
                try:
                    values, _candle, _expires_at = _validate_indicator_identity(
                        merged,
                        required=required,
                        timeframe=mtf_timeframe,
                        layer_config=mtf_layer_config,
                        now=identity_now,
                    )
                    _mtf_values_by_sym[sym] = values
                except (TypeError, ValueError) as exc:
                    _mtf_unavailable_by_sym[sym] = str(exc)

        score_rows = (await db.execute(
            text("""
                SELECT DISTINCT ON (symbol)
                    symbol, time AS score_source_at, score,
                    liquidity_score, market_structure_score,
                    momentum_score, signal_score
                FROM alpha_scores
                WHERE symbol = ANY(:symbols)
                  AND time > now() - interval '2 hours'
                ORDER BY symbol, time DESC
            """),
            {"symbols": syms_list},
        )).fetchall()

    except Exception as exc:
        logger.warning("Pipeline scan: market data fetch failed: %s", exc)
        try:
            await db.rollback()
        except Exception as rb_exc:
            logger.warning("[PipelineScan] market data rollback failed: %s", rb_exc)
        return None

    # Build flat ind_map from merged dual-scheduler results
    ind_map = {sym: mi.as_flat_dict() for sym, mi in _merged_by_sym.items()}
    score_map = {r.symbol: r for r in score_rows}

    # ── Funnel stats: symbols requested vs. found in market_metadata ─────────
    requested_set = set(symbols)
    found_meta_set = {r.symbol for r in meta_rows}
    missing_meta = requested_set - found_meta_set
    if missing_meta:
        logger.info(
            "[PipelineScan] market_metadata gap: %d/%d symbols have NO metadata "
            "(sample: %s)",
            len(missing_meta), len(requested_set),
            sorted(missing_meta)[:10],
        )

    # Indicator coverage
    has_indicators = set(ind_map.keys())
    missing_ind = found_meta_set - has_indicators
    if missing_ind:
        logger.info(
            "[PipelineScan] indicator gap: %d/%d symbols with metadata have NO indicators "
            "(sample: %s)",
            len(missing_ind), len(found_meta_set),
            sorted(missing_ind)[:10],
        )

    # Score coverage
    has_scores = set(score_map.keys())
    missing_scores = found_meta_set - has_scores
    if missing_scores:
        logger.debug(
            "[PipelineScan] score gap: %d/%d symbols with metadata have NO alpha_score",
            len(missing_scores), len(found_meta_set),
        )

    assets = []
    for row in meta_rows:
        sym = row.symbol
        indicators = ind_map.get(sym, {})
        score_row  = score_map.get(sym)

        asset = _build_pipeline_asset(
            sym,
            name=row.name,
            indicators=indicators,
            score_row=score_row,
            has_market_metadata=True,
            price=float(row.price) if row.price else 0.0,
            change_24h=float(row.price_change_24h) if row.price_change_24h else 0.0,
            market_cap=float(row.market_cap) if row.market_cap is not None else None,
            volume_24h=float(row.volume_24h) if row.volume_24h is not None else None,
            spread_pct=float(row.spread_pct) if row.spread_pct is not None else None,
            orderbook_depth_usdt=float(row.orderbook_depth_usdt) if row.orderbook_depth_usdt is not None else None,
            merged_indicators=_merged_by_sym.get(sym),
            mtf_merged_indicators=_mtf_merged_by_sym.get(sym),
            price_source_at=row.price_source_at,
            score_source_at=score_row.score_source_at if score_row else None,
        )
        if mtf_timeframe:
            asset["_indicators_by_tf"] = (
                {mtf_timeframe: _mtf_values_by_sym[sym]}
                if sym in _mtf_values_by_sym else {}
            )
            if sym in _mtf_unavailable_by_sym:
                asset["_mtf_unavailable_reason"] = _mtf_unavailable_by_sym[sym]
        assets.append(asset)

    for sym in sorted(missing_meta):
        indicators = ind_map.get(sym, {})
        score_row = score_map.get(sym)
        asset = _build_pipeline_asset(
            sym,
            name=sym,
            indicators=indicators,
            score_row=score_row,
            has_market_metadata=False,
            merged_indicators=_merged_by_sym.get(sym),
            mtf_merged_indicators=_mtf_merged_by_sym.get(sym),
            score_source_at=score_row.score_source_at if score_row else None,
        )
        if mtf_timeframe:
            asset["_indicators_by_tf"] = (
                {mtf_timeframe: _mtf_values_by_sym[sym]}
                if sym in _mtf_values_by_sym else {}
            )
            if sym in _mtf_unavailable_by_sym:
                asset["_mtf_unavailable_reason"] = _mtf_unavailable_by_sym[sym]
        assets.append(asset)

    return assets


def _resolve_mtf_market_data_layer(
    *,
    effective_level: str,
    profile_config: dict | None,
    mtf_contract,
) -> tuple[str | None, dict | None]:
    """Resolve the exact timeframe payload required by one pipeline stage.

    L1/L2 are bound to their governed MTF profiles.  L3 profiles remain the
    existing strategy profiles, so their 5m observational inputs are selected
    by the active L3 layer contract rather than by a profile ``mtf_layer`` tag.
    """
    if (
        not mtf_contract.enabled
        or mtf_contract.activation_mode != "SHADOW"
    ):
        return None, None
    profile_layer = str(
        ((profile_config or {}).get("mtf_layer") or {}).get("layer") or ""
    ).upper()
    target_layer = (
        "L3"
        if effective_level == "L3"
        else profile_layer
        if profile_layer in {"L1", "L2"} and profile_layer == effective_level
        else None
    )
    if target_layer is None:
        return None, None
    layer_contract = mtf_contract.layers.get(target_layer)
    if not layer_contract or not layer_contract.observational_enabled:
        return None, None
    return (
        layer_contract.default_timeframe,
        layer_contract.model_dump(mode="json"),
    )


# ─── core indicator completeness guard ───────────────────────────────────────

def _filter_incomplete_indicators(assets: list) -> tuple[list, list]:
    """Backward-compatible delegate to the unified provider (Task #215).

    The shared completeness rule + helper now live in
    :mod:`app.services.indicators_provider` so all three Celery tasks
    (pipeline_scan / evaluate_signals / execute_buy) apply identical
    quarantine semantics. The required-core key list is
    ``("adx", "rsi", "macd_histogram")`` — see
    ``indicators_provider.REQUIRED_CORE_INDICATORS`` for the canonical
    rationale and rename procedure.
    """
    from ..services.indicators_provider import filter_incomplete_assets
    return filter_incomplete_assets(assets)


# ─── level evaluators ─────────────────────────────────────────────────────────

def _check_condition_would_fail(cond: dict, actual_value) -> bool:
    """Quick check whether a single filter condition would reject an asset.

    Used only for diagnostic logging — not for actual filtering decisions.
    """
    op_str = cond.get("operator", ">=")
    target = cond.get("value")
    if target is None:
        return False
    try:
        av = float(actual_value) if not isinstance(actual_value, bool) else actual_value
        tv = float(target) if not isinstance(target, bool) else target
        ops = {
            ">=": av >= tv, "<=": av <= tv, ">": av > tv, "<": av < tv,
            "==": av == tv, "=": av == tv, "!=": av != tv,
        }
        return not ops.get(op_str, True)
    except (TypeError, ValueError):
        return False

class _RobustScoreShim:
    """Stand-in for ``ScoreEngine`` used inside ``ProfileEngine`` after
    the Phase 4 cleanup.

    Returns the pre-computed robust score that ``_apply_robust_authoritative_scoring``
    already wrote onto each asset (under ``_score`` / ``alpha_score`` /
    ``score``). The legacy 4-bucket math is *not* executed — keeps the
    robust engine the single source of truth for L2 / L3 gating and for
    every score consumed by signal / entry evaluation.
    """

    def __init__(self, thresholds: Optional[dict] = None) -> None:
        self.thresholds = thresholds or {
            "strong_buy": 80,
            "buy": 65,
            "neutral": 40,
        }

    def _classify(self, score: float) -> str:
        if score >= self.thresholds.get("strong_buy", 80):
            return "strong_buy"
        if score >= self.thresholds.get("buy", 65):
            return "buy"
        if score >= self.thresholds.get("neutral", 40):
            return "neutral"
        return "avoid"

    def compute_score(self, eval_data: dict) -> dict:
        raw = (
            eval_data.get("_score")
            if eval_data.get("_score") is not None
            else eval_data.get("alpha_score")
            if eval_data.get("alpha_score") is not None
            else eval_data.get("score")
        )
        try:
            score = float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            score = 0.0
        context = eval_data.get("_score_components") or {}
        component_fields = (
            (context.get("component_fields") or {})
            if isinstance(context, dict) else {}
        )
        components = {
            "liquidity_score": component_fields.get("liquidity_score", 0.0) or 0.0,
            "market_structure_score": component_fields.get("market_structure_score", 0.0) or 0.0,
            "momentum_score": component_fields.get("momentum_score", 0.0) or 0.0,
            "signal_score": component_fields.get("signal_score", 0.0) or 0.0,
            "engine": "robust",
        }
        if isinstance(context, dict):
            components["score_confidence"] = context.get("score_confidence", 0.0) or 0.0
            components["global_confidence"] = context.get("global_confidence", 0.0) or 0.0
        return {
            "total_score": round(score, 2),
            "components": components,
            "matched_rules": (
                context.get("matched_rule_ids", [])
                if isinstance(context, dict) else []
            ),
            "classification": self._classify(score),
        }


def _apply_level_filter(
    assets: list,
    profile_config: Optional[dict],
    level: str,
    score_config: Optional[dict] = None,
    apply_profile_filters: bool = True,
) -> tuple[list, list]:
    """
    Apply ProfileEngine filters for a given level.
    Returns (passed, all_scored).

    score_config: thresholds-only — used to drive the score classification
    bands. The actual numeric score comes from the robust engine
    (``asset["_score"]``) via ``_RobustScoreShim``; legacy ``ScoreEngine``
    rule math is no longer invoked.
    """
    from ..services.profile_engine import ProfileEngine

    is_mtf_layer = bool((profile_config or {}).get("mtf_layer"))
    engine = ProfileEngine(
        profile_config, strict_timeframe_mode=is_mtf_layer
    )

    # Replace the profile's internal ScoreEngine with a thin shim that
    # returns the asset's pre-computed robust score. This guarantees L2 /
    # L3 gating reads the robust value, not the legacy 4-bucket math.
    engine.score_engine = _RobustScoreShim(
        thresholds=(score_config or {}).get("thresholds")
        or (profile_config or {}).get("scoring", {}).get("thresholds"),
    )

    min_score = 0.0

    # L2: min alpha score gate
    if level == "L2":
        min_score = float((profile_config or {}).get("filters", {}).get("min_score", 0))

    # ── Diagnostic: analyse rejections per filter condition ────────────────
    filter_conditions = (profile_config or {}).get("filters", {}).get("conditions", [])
    if apply_profile_filters and filter_conditions and len(assets) > 0:
        rejection_counts: dict[str, int] = {}
        null_counts: dict[str, int] = {}

        for asset in assets:
            indicators = asset.get("indicators", {})
            flat = {**asset, **{k: v for k, v in indicators.items() if isinstance(v, (int, float, bool, str))}}
            for cond in filter_conditions:
                field = cond.get("field", "")
                if not field:
                    continue
                if is_mtf_layer:
                    timeframe = cond.get("timeframe") or (
                        profile_config or {}
                    ).get("default_timeframe")
                    val = (
                        (asset.get("_indicators_by_tf") or {})
                        .get(timeframe, {})
                        .get(field)
                    )
                else:
                    val = flat.get(field)
                if val is None:
                    null_counts[field] = null_counts.get(field, 0) + 1
                    if field in _DIAG_STRICT_META:
                        rejection_counts[field + " (NULL→FAIL)"] = rejection_counts.get(field + " (NULL→FAIL)", 0) + 1
                else:
                    if _check_condition_would_fail(cond, val):
                        rejection_counts[field] = rejection_counts.get(field, 0) + 1

        # Task #232 — publish per-reason rejection_rate so dashboards
        # can break down the profile_filter stage by which condition
        # rejected the candidate (was previously only a log line).
        try:
            from ..services.execution_gate_metrics import record_pipeline_rejection_reason
            entered = len(assets)
            for reason, cnt in rejection_counts.items():
                record_pipeline_rejection_reason("profile_filter", reason, cnt, entered)
        except Exception as exc:
            logger.debug("[PipelineScan] rejection-reason metrics failed: %s", exc)

        if rejection_counts or null_counts:
            logger.info(
                "[PipelineScan] %s filter diagnostics (%d assets):\n"
                "  NULL fields: %s\n"
                "  Rejection causes: %s",
                level, len(assets),
                {k: f"{v}/{len(assets)}" for k, v in sorted(null_counts.items(), key=lambda x: -x[1])},
                {k: f"{v}/{len(assets)}" for k, v in sorted(rejection_counts.items(), key=lambda x: -x[1])},
            )

    # Apply structural filters.
    # strict_indicators=True: assets with missing indicator data FAIL indicator
    # conditions rather than skipping them.  This prevents assets that have never
    # had indicators computed (e.g. newly-added pool coins) from bypassing EMA /
    # RSI / ADX conditions and incorrectly appearing in pipeline stages.
    filtered = (
        engine._apply_filters(assets, strict_indicators=True)
        if apply_profile_filters
        else list(assets)
    )

    if apply_profile_filters:
        logger.info(
            "[PipelineScan] %s profile filters: %d → %d assets (rejected %d)",
            level, len(assets), len(filtered), len(assets) - len(filtered),
        )
    else:
        logger.info(
            "[PipelineScan] %s monitoring mode: keeping all %d assets visible (profile filters bypassed)",
            level, len(filtered),
        )

    # Compute scores for all passing assets
    scored = []
    below_min_score = 0
    for asset in filtered:
        processed = engine._process_single_asset(asset, include_details=True)
        total = processed.get("score", {}).get("total_score", 0)
        if total >= min_score:
            scored.append({**asset, "_score": total, "_processed": processed})
        else:
            below_min_score += 1

    if below_min_score:
        logger.info(
            "[PipelineScan] %s min_score gate (%.1f): rejected %d/%d filtered assets",
            level, min_score, below_min_score, len(filtered),
        )

    return scored, filtered


def _evaluate_l3_signals(assets: list, profile_config: Optional[dict], score_config: Optional[dict] = None) -> list:
    """
    Apply L3 signal conditions and return triggered assets.

    If the profile has NO signal conditions configured, fall back to scoring-only
    mode: return all assets that passed the profile filters, sorted by score.
    This prevents L3 from being permanently empty just because no signal conditions
    have been set up yet.

    Score values come from the robust engine via ``_RobustScoreShim``.
    """
    from ..services.profile_engine import ProfileEngine

    engine = ProfileEngine(profile_config)
    engine.score_engine = _RobustScoreShim(
        thresholds=(score_config or {}).get("thresholds")
        or (profile_config or {}).get("scoring", {}).get("thresholds"),
    )

    # Check if the profile has any signal conditions at all.
    # Signal conditions may be stored under 'entry_triggers' OR 'signals'.
    sig_conditions = (
        (profile_config or {}).get("entry_triggers", {}).get("conditions") or
        (profile_config or {}).get("signals", {}).get("conditions") or
        []
    )
    has_signal_conditions = bool(sig_conditions)

    result = engine.process_watchlist(assets, include_details=True)

    if has_signal_conditions:
        # Signal evaluation mode: only return assets with triggered signals
        signals = []
        for asset in result.get("assets", []):
            sig = asset.get("signal", {})
            if sig.get("triggered"):
                signals.append({
                    "symbol":             asset["symbol"],
                    "score":              asset.get("score", {}).get("total_score", 0),
                    "price":              asset.get("price", 0),
                    "change_24h":         asset.get("change_24h", 0),
                    "volume_24h":         asset.get("volume_24h"),
                    "market_cap":         asset.get("market_cap"),
                    "matched_conditions": sig.get("matched_conditions", []),
                })
        signals.sort(key=lambda x: x["score"], reverse=True)
        return signals
    else:
        # No signal conditions — fall back to scoring mode: return all filtered
        # assets sorted by score (same as L2 behavior)
        logger.info(
            "[PipelineScan] L3: no signal conditions in profile — using scoring fallback (%d assets)",
            len(result.get("assets", [])),
        )
        fallback = []
        for asset in result.get("assets", []):
            total = asset.get("score", {}).get("total_score", 0)
            fallback.append({
                "symbol":             asset["symbol"],
                "score":              total,
                "price":              asset.get("price", 0),
                "change_24h":         asset.get("change_24h", 0),
                "volume_24h":         asset.get("volume_24h"),
                "market_cap":         asset.get("market_cap"),
                "matched_conditions": [],
            })
        fallback.sort(key=lambda x: x["score"], reverse=True)
        return fallback


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _decision_reason_map(processed: dict, has_signal_conditions: bool) -> dict:
    reasons: dict[str, str] = {}

    evaluation = processed.get("_evaluation") or {}
    for rule in evaluation.get("score_matched_rules") or []:
        reason_key = None
        if isinstance(rule, dict):
            reason_key = rule.get("indicator") or rule.get("id")
        elif isinstance(rule, str):
            reason_key = rule
        elif isinstance(rule, (int, float)):
            reason_key = str(rule)
        if isinstance(reason_key, str) and reason_key:
            reasons[reason_key] = "OK"

    signal = processed.get("signal") or {}
    for matched in signal.get("matched_conditions", []):
        reasons[str(matched)] = "OK"
    for failed in signal.get("failed_required", []):
        reasons[str(failed)] = "FAIL"

    entry = processed.get("entry") or {}
    for matched in entry.get("matched", []):
        reasons[str(matched)] = "OK"
    for failed in entry.get("failed_required", []):
        reasons[str(failed)] = "FAIL"

    if processed.get("blocked"):
        # Block rules use circuit-breaker vocabulary (Task #253): TRIPPED
        # means the block fired and the asset is rejected. Filters /
        # signals / entry triggers keep PASS/FAIL — their polarity is
        # positive so the legacy vocabulary still reads naturally.
        reasons["block_rules"] = "TRIPPED"
    if processed.get("passed_filter") is False:
        for failed in processed.get("filter_failed", []):
            reasons[str(failed)] = "FAIL"
    if not has_signal_conditions and processed.get("passed_filter"):
        reasons.setdefault("scoring_fallback", "OK")

    if not reasons:
        reasons["pipeline"] = "OK" if processed.get("passed_filter") else "FAIL"
    return reasons


def _decision_metrics(asset: dict, processed: dict) -> dict:
    score = processed.get("score", {}) or {}
    robust_context = asset.get("_score_components") or {}
    component_fields = (
        (robust_context.get("component_fields") or {})
        if isinstance(robust_context, dict) else {}
    )
    flat_indicators = asset.get("indicators") or {}
    if not component_fields and isinstance(flat_indicators, dict):
        component_fields = {
            key: flat_indicators.get(key)
            for key in (
                "liquidity_score",
                "market_structure_score",
                "momentum_score",
                "signal_score",
            )
            if flat_indicators.get(key) is not None
        }
    score_components = (
        score.get("components")
        or component_fields
        or {}
    )
    metrics = {
        **(asset.get("indicators") or {}),
        "score": asset.get("_score", asset.get("alpha_score")),
        "price": asset.get("price"),
        "price_envelope": {
            "value": asset.get("price"),
            "source": "market_metadata",
            "source_at": _jsonable(asset.get("_price_source_at")),
            "semantics": "DECISION_REFERENCE_NOT_FILL",
            "clock_semantics": "METADATA_REFRESH_NOT_MARKET_EVENT",
            "verified_for_execution": False,
        },
        "change_24h": asset.get("change_24h"),
        "volume_24h": asset.get("volume_24h"),
        "market_cap": asset.get("market_cap"),
        "score_components": score_components,
        "score_provenance": asset.get('_score_provenance'),
        "score_classification": score.get("classification"),
        "signal_direction": (processed.get("signal") or {}).get("direction"),
        # Observational lineage only. These keys remain top-level and are
        # deliberately excluded from indicators_snapshot/features_snapshot.
        "technical_score": asset.get("_technical_score", asset.get("_score")),
        "final_score": asset.get("_score"),
        "social_score": dict(asset.get("_social_score") or {}),
        # AUD-002 (auditoria shadow SL_HIT 2026-09-11): per-condition evidence
        # of a candle-timeframe identity mismatch -- one entry per
        # filters/signals/entry_triggers condition whose indicator has a
        # candle-timeframe identity at all (see indicator_classifier.
        # timeframe_semantics; composite scores, live order-book snapshots
        # and rolling-flow windows are excluded, they have no "5m vs 30m" to
        # compare). Each entry's "mismatch" field (requested_timeframe !=
        # selected_timeframe) is the operational signal, not the coarser
        # "timeframe_conflict" alone -- an indicator legitimately existing
        # at multiple timeframes is not, by itself, evidence of anything.
        # Observability only -- see profile_engine._build_eval_data for why
        # this isn't enforced yet.
        "timeframe_integrity": asset.get("_condition_timeframe_evidence") or [],
    }
    for component_name in (
        "liquidity_score",
        "momentum_score",
        "signal_score",
        "market_structure_score",
    ):
        component_value = component_fields.get(component_name)
        if component_value is not None:
            metrics[component_name] = component_value

    # Task #215 / P0-empty-metrics fix:
    #
    # indicators_snapshot MUST always be present in metrics so that
    # _build_features_snapshot (shadow_trade_service) always produces a
    # non-empty features_snapshot on shadow trades. Two gaps fixed here:
    #
    # Gap A — missing snapshot: the original code only added
    #   indicators_snapshot when _merged_indicators was non-None. While the
    #   quarantine guard should prevent None reaching here, a defensive
    #   fallback is cheaper than debugging a silent empty-features_snapshot.
    #
    # Gap B — live injection skew: _inject_live_order_flow overwrites
    #   asset["indicators"] with live values for taker_ratio / volume_delta
    #   / spread_pct / vwap_distance_pct etc. BEFORE the decision is made,
    #   but build_indicators_snapshot reads from merged.values (pre-injection
    #   DB snapshot). The persisted snapshot therefore doesn't match the
    #   values that actually drove the decision — a train-serve skew source.
    #   Fix: after building from merged, overlay asset["indicators"] for any
    #   live-injection field so the snapshot is always decision-time-accurate.
    merged = asset.get("_merged_indicators")

    if merged is not None:
        from ..services.indicators_provider import build_indicators_snapshot
        consumed_keys: set[str] = set()
        components = score.get("components") or {}
        if isinstance(components, dict):
            for comp_value in components.values():
                if isinstance(comp_value, dict):
                    # Component contributions can be either {"value": …,
                    # "indicator": "rsi"} or nested {"rsi": …, "adx": …}
                    if "indicator" in comp_value and isinstance(comp_value["indicator"], str):
                        consumed_keys.add(comp_value["indicator"])
                    consumed_keys.update(
                        k for k in comp_value.keys()
                        if isinstance(k, str) and k in (merged.values or {})
                    )
        # P0-A (auditoria captura L3 2026-07-24): capturar o conjunto COMPLETO
        # de indicadores merged, não apenas o escopo ``consumed_keys``. O escopo
        # antigo excluía as 20 features direcionais/estendidas (rsi_slope_*,
        # macd_hist_slope_*, adx_slope_3, higher_highs/lows_5, bb_width,
        # volume_spike, ema*_gt_*, vwap_distance_pct …) do snapshot, deixando o
        # dataset de treino do L3 com ~33% de cobertura (restante NaN). Enquanto
        # não há modelo ML elegível, o native capture (ml_result) não roda e o
        # shadow L3 cai neste snapshot — que precisa ser completo por si só.
        # ``merged.values`` já contém as direcionais (mesma fonte SSoT que
        # L1_SPECTRUM usa em create_l1_spectrum_shadows). ``extract_features``
        # seleciona só FEATURE_COLUMNS e ignora chaves extras; ML_EXCLUDED_FIELDS
        # segue filtrando score* (sem leakage).
        snapshot_keys = set(merged.values or {}) | consumed_keys
        snapshot = build_indicators_snapshot(merged, keys=snapshot_keys)

        # Gap B fix: overlay live-injected values onto snapshot entries so the
        # persisted snapshot matches what the decision engine actually saw.
        # Only keys present in _LIVE_ORDER_FLOW_FIELDS are candidates — those
        # are the only fields that _inject_live_order_flow can override.
        live_meta = flat_indicators.get("_l3_live_order_flow_meta") or {}
        for key in _LIVE_ORDER_FLOW_FIELDS:
            if key in flat_indicators:
                live_val = flat_indicators[key]
                if key in snapshot:
                    # Preserve existing metadata (source_group, ts, stale) but
                    # overwrite value to match the live-injected value that drove
                    # the decision.
                    if snapshot[key].get("value") != live_val or key in live_meta.get("overridden_fields", []):
                        snapshot[key] = {
                            **snapshot[key],
                            "value": live_val,
                            "source_group": "live_injection",
                            "ts": live_meta.get("source_at"),
                        }
                else:
                    snapshot[key] = {"value": live_val, "source_group": "live_injection", "ts": live_meta.get("source_at")}

        for key in _DECISION_CONTEXT_SNAPSHOT_FIELDS:
            if key in component_fields and component_fields.get(key) is not None:
                snapshot[key] = {
                    "value": component_fields.get(key),
                    "source_group": "decision_context",
                    "ts": _jsonable(asset.get("_score_source_at")),
                }
            elif key in asset and asset.get(key) is not None:
                snapshot[key] = {
                    "value": asset.get(key),
                    "source_group": "decision_context",
                    "ts": _jsonable(asset.get("_score_source_at")),
                }
            elif key in flat_indicators and flat_indicators.get(key) is not None:
                snapshot[key] = {
                    "value": flat_indicators.get(key),
                    "source_group": "decision_context",
                    "ts": _jsonable(asset.get("_score_source_at")),
                }

        metrics["indicators_snapshot"] = snapshot

    else:
        # Gap A fallback: merged unavailable (quarantine should prevent this,
        # but be defensive). Build snapshot from flat indicators so
        # features_snapshot is never empty. _build_features_snapshot handles
        # both {"value": v} dict form and flat scalar form.
        metrics["indicators_snapshot"] = {
            k: {"value": v, "source_group": "fallback_no_merged"}
            for k, v in flat_indicators.items()
            if isinstance(v, (int, float, bool, type(None)))
        }
        for key in _DECISION_CONTEXT_SNAPSHOT_FIELDS:
            if key in component_fields and component_fields.get(key) is not None:
                metrics["indicators_snapshot"][key] = {
                    "value": component_fields.get(key),
                    "source_group": "decision_context",
                    "ts": _jsonable(asset.get("_score_source_at")),
                }
            elif key in asset and asset.get(key) is not None:
                metrics["indicators_snapshot"][key] = {
                    "value": asset.get(key),
                    "source_group": "decision_context",
                    "ts": _jsonable(asset.get("_score_source_at")),
                }

    if asset.get('_entry_exhaustion'):
        contract = asset['_entry_exhaustion']
        metrics['entry_exhaustion'] = _jsonable(contract)
        metrics.setdefault('indicators_snapshot', {})['entry_exhaustion_score'] = {
            'value': contract['score'], 'source_group': 'configured_exhaustion',
            'ts': (asset.get('_configured_exhaustion_candidate') or {}).get('source_timestamp'),
            'config_hash': contract['config_hash'], 'stale': contract['status'] != 'VALID',
            'timeframe': contract['config_snapshot']['timeframe'],
        }
    return _jsonable(metrics)


_L3_PROVENANCE_FIELDS = (
    "score",
    "liquidity_score",
    "momentum_score",
    "signal_score",
    "market_structure_score",
)


def _l3_metric_projection(metrics: dict) -> dict:
    return {field: metrics.get(field) for field in _L3_PROVENANCE_FIELDS}


def _build_l3_persisted_metrics(
    *,
    raw_asset: dict,
    evaluated_asset: dict,
    processed: dict,
    runtime_policy: dict,
) -> dict:
    """Serialize the gate-evaluated object while retaining raw audit context."""

    provenance_enabled = bool(runtime_policy.get("l3_metrics_provenance"))
    source_asset = evaluated_asset if provenance_enabled else raw_asset
    persisted = _decision_metrics(source_asset, processed)
    if not provenance_enabled:
        return persisted

    evaluated_components = (
        (evaluated_asset.get("_score_components") or {}).get("component_fields")
        or {}
    )
    if evaluated_components:
        persisted["score_components"] = _jsonable(evaluated_components)

    raw_metrics = _decision_metrics(raw_asset, processed)
    raw_components = (
        (raw_asset.get("_score_components") or {}).get("component_fields") or {}
    )
    if raw_components:
        raw_metrics["score_components"] = _jsonable(raw_components)
    evaluated_projection = _l3_metric_projection(persisted)
    raw_projection = _l3_metric_projection(raw_metrics)
    persisted["metrics_evaluated"] = evaluated_projection
    persisted["metrics_raw"] = raw_projection
    persisted["provenance"] = {
        "contract_version": "l3_metrics_provenance_v1",
        "top_level_source": "v2_asset_evaluated",
        "metrics_evaluated_source": "v2_asset_evaluated",
        "metrics_raw_source": "pipeline_asset_before_gate_rescore",
        "field_sources": {
            field: "v2_asset_evaluated" for field in _L3_PROVENANCE_FIELDS
        },
        "runtime_policy_config_version": runtime_policy.get("contract_version"),
        "runtime_policy_config_hash": runtime_policy.get("config_hash"),
    }
    return persisted


def _rewrite_l3_decision_metrics_after_social(decision: dict) -> None:
    """Refresh mutable presentation metrics without dropping audit contracts."""

    policy = decision.get("_l3_gate_runtime_policy") or {}
    raw_asset = decision.get("_asset") or {}
    evaluated_asset = decision.get("_asset_evaluated") or raw_asset
    replacement = _build_l3_persisted_metrics(
        raw_asset=raw_asset,
        evaluated_asset=evaluated_asset,
        processed=decision.get("_processed") or {},
        runtime_policy=policy,
    )
    # Social scoring belongs to the legacy operational object.  Keep its
    # context explicit without replacing the gate-evaluated score fields.
    replacement["social_score"] = dict(raw_asset.get("_social_score") or {})
    replacement["technical_score"] = raw_asset.get(
        "_technical_score", raw_asset.get("_score")
    )
    replacement["final_score"] = raw_asset.get("_score")

    previous = decision.get("metrics") or {}
    if policy.get("l3_v3_contract_preserve"):
        merged = deepcopy(previous)
        merged.update(replacement)
        decision["metrics"] = merged
    else:
        decision["metrics"] = replacement
        gate_v2 = decision.get("gate_evaluation_v2")
        if isinstance(gate_v2, dict):
            decision["metrics"]["l3_gate_v2"] = gate_v2


async def _inject_live_order_flow(
    *,
    symbol: str,
    indicators: dict,
    db,
    user_id,
    pool_id,
    profile_config=None,
) -> tuple[dict, bool]:
    """Sobrescrever indicadores de fluxo do ``indicators`` (DB) com o
    snapshot ao vivo do buffer Redis antes da regra L3 avaliar.

    Retorna ``(updated_indicators, ok)``:
      * ``updated_indicators`` — cópia rasa de ``indicators`` com as
        chaves de :data:`_LIVE_ORDER_FLOW_FIELDS` substituídas pelos
        valores do live, quando o respectivo valor live é não-nulo.
        Quando o live é indisponível (buffer + REST falham), retorna o
        ``indicators`` original (fail-soft: nunca pior que o estado
        atual baseado em DB).
      * ``ok`` — ``True`` quando a decisão pode prosseguir; ``False``
        APENAS quando o snapshot live foi obtido mas o trade mais
        recente excede ``l3_order_flow_max_age_seconds``. Caller deve
        usar ``continue`` (skip do ciclo, re-tentada no próximo).

    Falhas (config_service indisponível, exceção ao ler Redis,
    get_order_flow_data raise) NUNCA bloqueiam a decisão — log
    estruturado + fallback ao DB. O bloqueio por idade é a ÚNICA
    decisão "fail-closed" desta função.

    Configuração (Zero Hardcode):
      * ``l3_order_flow_window_seconds`` (default :data:`_ORDER_FLOW_WINDOW_DEFAULT`)
      * ``l3_order_flow_max_age_seconds`` (default :data:`_ORDER_FLOW_MAX_AGE_DEFAULT`,
        valor ``<= 0`` desabilita o gate de idade)

    Lidos via ``ConfigProfile(config_type="pipeline")``; pool-scoped
    quando ``pool_id`` é não-nulo, senão global por usuário.

    A descrição fail-soft acima aplica-se apenas a profiles legados. Quando
    o profile seleciona explicitamente l3_order_flow_window_seconds, essa
    janela prevalece e dados incompletos/indisponíveis aguardam o próximo
    ciclo: nunca substituímos a janela solicitada por outro agregado do DB.
    """
    from ..services.config_service import config_service
    from ..services.order_flow_service import get_order_flow_data
    from ..services.profile_flow_window import profile_flow_window

    # PROFILE_SCOPED_FLOW_WINDOW: an explicit profile window governs both
    # the flat operational values and the immutable provenance snapshot.
    requested_window = profile_flow_window(profile_config)

    # ── Config (best-effort) ─────────────────────────────────────────────
    window = _ORDER_FLOW_WINDOW_DEFAULT
    max_age = _ORDER_FLOW_MAX_AGE_DEFAULT
    provider_policy_id = None
    diagnostic_retention = 300
    try:
        cfg = await config_service.get_config(
            db, "pipeline", user_id, pool_id=pool_id,
        )
        if isinstance(cfg, dict):
            window = int(cfg.get(_ORDER_FLOW_WINDOW_CONFIG_KEY, window))
            max_age = int(cfg.get(_ORDER_FLOW_MAX_AGE_CONFIG_KEY, max_age))
            provider_policy_id = cfg.get(_ORDER_FLOW_PROVIDER_POLICY_CONFIG_KEY)
            diagnostic_retention = max(1, int(cfg.get("l3_flow_diagnostic_retention_seconds", diagnostic_retention)))
    except Exception as exc:
        logger.warning(
            "[L3][%s] live_order_flow config read failed (%s) — using defaults",
            symbol, exc,
        )

    def observation(status, live=None):
        live = live or {}
        return {
            "status": status,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "source": live.get("taker_source"),
            "data_age_seconds": live.get("data_age_seconds"),
            "max_age_seconds": max_age,
            "window_seconds": window,
            "retention_seconds": diagnostic_retention,
            "partial_window": live.get("partial_window"),
            "window_complete": live.get("window_complete"),
        }

    if requested_window is not None:
        window = requested_window

    # ── Live snapshot ────────────────────────────────────────────────────
    try:
        live = await get_order_flow_data(
            symbol=symbol, window_seconds=window,
            **({"require_full_window": True} if requested_window is not None else {}),
        )
    except Exception as exc:
        logger.error(
            "[L3][%s] live_order_flow fetch failed (%r)",
            symbol, exc,
        )
        return {**indicators, "_l3_flow_check": observation("UNAVAILABLE")}, requested_window is None

    if not isinstance(live, dict):
        logger.warning("[L3][%s] live_order_flow returned non-dict", symbol)
        return {**indicators, "_l3_flow_check": observation("UNAVAILABLE")}, requested_window is None

    if requested_window is not None and (
        live.get("taker_window") != f"{window}s"
        or live.get("window_complete") is not True
        or live.get("partial_window")
        or live.get("taker_ratio") is None
        or live.get("volume_delta") is None
        or live.get("data_age_seconds") is None
    ):
        return {**indicators, "_l3_flow_check": observation("INCOMPLETE_WINDOW", live)}, False

    # ── Stale guard ──────────────────────────────────────────────────────
    age = live.get("data_age_seconds")
    if age is not None and max_age > 0 and age > max_age:
        logger.warning(
            "[L3][%s] live_order_flow STALE: age=%.1fs > max=%ds — blocking decision this cycle",
            symbol, age, max_age,
        )
        return {**indicators, "_l3_flow_check": observation("STALE", live)}, False

    # ── Merge (live wins quando não-nulo) ─────────────────────────────────
    updated = dict(indicators) if isinstance(indicators, dict) else {}
    updated["_l3_flow_check"] = observation("CURRENT" if age is not None else "UNAVAILABLE", live)
    overridden: list[str] = []
    for asset_key, live_key in _LIVE_ORDER_FLOW_FIELDS.items():
        live_val = live.get(live_key)
        if live_val is not None:
            updated[asset_key] = live_val
            overridden.append(asset_key)
    _captured_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    _source_at = (
        live.get("source_at")
        or live.get("latest_trade_time")
        or live.get("last_trade_time")
        or live.get("timestamp")
    )
    if _source_at is None and live.get("newest_trade_ms") is not None:
        try:
            _source_at = datetime.fromtimestamp(
                float(live["newest_trade_ms"]) / 1000.0, tz=timezone.utc
            ).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError, OSError):
            _source_at = None
    _source_provider = live.get("taker_source")
    _fallback_used = not str(_source_provider or "").startswith("gate_trades_ws_")
    updated["_l3_live_order_flow_meta"] = {
        "captured_at": _captured_at,
        "source_at": _source_at,
        "data_age_seconds": age,
        "window_seconds": window,
        "source": _source_provider,
        "provider_policy_id": provider_policy_id,
        "fallback_used": _fallback_used,
        "overridden_fields": overridden,
    }
    # Namespaced v3 candidate.  The legacy flat overrides above remain intact
    # during SHADOW, while the contract evaluator consumes this object and can
    # never confuse it with an OHLCV candidate sharing the logical name.
    updated["_l3_live_order_flow_snapshot"] = {
        "values": {
            asset_key: live.get(live_key)
            for asset_key, live_key in _LIVE_ORDER_FLOW_FIELDS.items()
            if live.get(live_key) is not None
        },
        "meta": {
            "source_provider": _source_provider,
            "provider_policy_id": provider_policy_id,
            "source_label": live.get("taker_source"),
            "window_seconds": window,
            "source_timestamp": _source_at,
            "computed_at": _captured_at,
            "available_at": _captured_at,
            "age_seconds": age,
            "stale": bool(age is not None and max_age > 0 and age > max_age),
            "max_age_seconds": max_age,
            "fallback_used": _fallback_used,
            "partial_window": bool(live.get("partial_window", False)),
            "coverage_pct": live.get("coverage_pct"),
            "window_complete": live.get("window_complete"),
            "window_start_ms": live.get("window_start_ms"),
            "window_end_ms": live.get("window_end_ms"),
            "captured_at": _captured_at,
        },
    }

    logger.debug(
        "[L3][%s] live_order_flow injected age=%s window=%ds source=%s overrode=%s",
        symbol, age, window, live.get("taker_source"), overridden,
    )
    return updated, True


async def _prepare_profile_flow_before_rejections(
    assets, profile_config, *, db, user_id, pool_id, watchlist_id,
):
    """Use the selected flow window before any L3 profile gate can reject.

    Copies isolate watchlists sharing upstream assets. The returned snapshots
    are reused by the decision evaluator so both gates see the same trades.
    """
    from ..services.profile_flow_window import profile_flow_window
    from ..services.l3_flow_diagnostics import record_flow_check

    if profile_flow_window(profile_config) is None:
        return assets, False
    prepared = []
    for original in assets:
        updated, ok = await _inject_live_order_flow(
            symbol=original.get("symbol"), indicators=original.get("indicators") or {},
            db=db, user_id=user_id, pool_id=pool_id, profile_config=profile_config,
        )
        await record_flow_check(
            user_id=user_id, watchlist_id=watchlist_id, symbol=original.get("symbol"),
            observation=updated.get("_l3_flow_check"),
        )
        if not ok:
            continue
        asset = dict(original)
        asset["indicators"] = updated
        asset["_l3_live_order_flow_snapshot"] = updated.get("_l3_live_order_flow_snapshot")
        for key in _LIVE_ORDER_FLOW_FIELDS:
            if updated.get(key) is not None:
                asset[key] = updated[key]
        prepared.append(asset)
    return prepared, True


async def _evaluate_l3_decisions(
    assets: list,
    profile_config: Optional[dict],
    strategy_level: str,
    score_config: Optional[dict] = None,
    *,
    db=None,
    user_id=None,
    pool_id=None,
    watchlist_id=None,
    profile_id=None,
    profile_name=None,
    profile_version=None,
    watchlist_name=None,
    watchlist_level=None,
    source_watchlist_id=None,
    read_only=False,
    order_flow_prepared=False,
    contract_inputs_prepared=False,
) -> list[dict]:
    """Avaliar candidatos L3 (rules + entry triggers) e produzir decisions.

    Quando ``db``, ``user_id`` recebidos: para cada asset, sobrescrevemos
    indicadores de fluxo (taker_*, buy_pressure, volume_delta) com o
    snapshot live do Redis ANTES de avaliar a regra (Task: live order
    flow injection). Sem esses parâmetros (call sites legados), o
    comportamento é o original (lê só do DB).
    """
    from ..services.l3_gate_compiler_v2 import evaluate_l3_gate_v2
    from ..services.l3_gate_v2_metrics import observe_block_rules, observe_gate_v2
    from ..services.l3_authorization_contract_v3 import build_authorization_contract
    from ..services.l3_gate_runtime_policy import policy_from_profile
    from ..services.profile_engine import ProfileEngine

    from ..services.block_condition_timeframe import prepare_block_candle_inputs
    assets = await prepare_block_candle_inputs(db, assets, profile_config or {}, user_id=user_id)
    runtime_policy = policy_from_profile(profile_config)
    from ..services.l3_contract_inputs import prepare_l3_contract_inputs
    if not contract_inputs_prepared:
        assets = await prepare_l3_contract_inputs(db, assets, profile_config or {}, runtime_policy)
    engine = ProfileEngine(profile_config)
    engine.score_engine = _RobustScoreShim(
        thresholds=(score_config or {}).get("thresholds")
        or (profile_config or {}).get("scoring", {}).get("thresholds"),
    )

    sig_conditions = (
        (profile_config or {}).get("entry_triggers", {}).get("conditions")
        or (profile_config or {}).get("signals", {}).get("conditions")
        or []
    )
    has_signal_conditions = bool(sig_conditions)
    timeframe = (profile_config or {}).get("default_timeframe", "5m")

    # AUD-002 Etapa B (2026-09-11 SL_HIT audit, Ponto 3): pre-fetch, by exact
    # (timeframe, scheduler_group) identity, every CANDLE_TIMEFRAME timeframe
    # this profile's own filters/signals/entry_triggers actually reference --
    # populating asset["_indicators_by_tf"] so ProfileEngine's Etapa A
    # (_apply_exact_timeframe_override, profile_engine.py) has real data to
    # prefer over the flat merge that collapses e.g. compute_30m and
    # compute_structural_5m's rows (both scheduler_group='structural') by
    # "whichever ran last", independent of what timeframe a condition asked
    # for. asset["indicators"] (the flat merge feeding features_snapshot/ML)
    # is untouched either way. Flag-gated: default "false" leaves every L3
    # decision byte-identical to before this fix.
    if db is not None and assets and _l3_exact_timeframe_resolution_enabled():
        try:
            from ..services.indicator_classifier import timeframe_semantics
            from ..services.indicators_provider import get_timeframe_indicators
            from ..services.profile_engine import _collect_required_timeframes

            candle_timeframes = {
                tf_key
                for tf_key, conds in _collect_required_timeframes(profile_config or {}).items()
                if any(
                    timeframe_semantics(c.get("field") or c.get("indicator") or "")
                    == "CANDLE_TIMEFRAME"
                    for c in conds
                )
            }
            symbols = [a.get("symbol") for a in assets if a.get("symbol")]
            for tf_key in candle_timeframes:
                try:
                    exact = await get_timeframe_indicators(
                        db, symbols, timeframe=tf_key, market_type="spot",
                    )
                except Exception:
                    logger.exception(
                        "[L3_EXACT_TF] fetch failed profile=%s timeframe=%s",
                        profile_name, tf_key,
                    )
                    continue
                for asset in assets:
                    merged = exact.get(asset.get("symbol"))
                    if merged is None:
                        continue
                    asset.setdefault("_indicators_by_tf", {})[tf_key] = merged.as_flat_dict()
        except Exception:
            logger.exception(
                "[L3_EXACT_TF] pre-fetch setup failed profile=%s; falling back to flat merge",
                profile_name,
            )

    inject_live = db is not None and user_id is not None
    mtf_observations: dict[str, dict] = {}
    if inject_live and assets and not read_only:
        try:
            from ..services.mtf_observation_service import (
                build_observations_for_assets,
            )
            mtf_observations = await build_observations_for_assets(
                db, user_id=user_id, assets=assets
            )
        except Exception:
            logger.exception(
                "[MTF-SHADOW] preload failed; legacy decisions remain authoritative"
            )
    decisions: list[dict] = []
    for asset in assets:
        operational_flow_pending = None
        # ── L3 LIVE ORDER FLOW INJECTION ─────────────────────────────────
        # Sobrescreve indicators de fluxo com snapshot live do Redis
        # antes da regra avaliar. Stale blocks operation, not profile-data audit.
        if inject_live and not order_flow_prepared:
            symbol = asset.get("symbol")
            current_indicators = asset.get("indicators") or {}
            updated_indicators, order_flow_ok = await _inject_live_order_flow(
                symbol=symbol,
                indicators=current_indicators,
                db=db,
                user_id=user_id,
                pool_id=pool_id,
                profile_config=profile_config,
            )
            if not read_only:
                from ..services.l3_flow_diagnostics import record_flow_check
                await record_flow_check(
                    user_id=user_id, watchlist_id=watchlist_id, symbol=symbol,
                    observation=updated_indicators.get("_l3_flow_check"),
                )
            if not order_flow_ok:
                # PROFILE_REFRESH_WITH_FLOW_PENDING: keep evaluating authored
                # candle rules so a healthy RSI does not retain an expired audit.
                # The operational decision remains BLOCK, with no Shadow route.
                operational_flow_pending = updated_indicators.get("_l3_flow_check") or {
                    "status": "UNAVAILABLE",
                }
                logger.info(
                    "[L3][%s] refreshing profile audit with operational flow blocked",
                    symbol,
                )
            # Re-flatten escalares no top-level do asset (mesmo padrão
            # de ``_build_pipeline_asset``) para que ``ProfileEngine``
            # leia as overrides via ``asset[key]`` quando aplicável.
            asset["indicators"] = updated_indicators
            asset["_l3_live_order_flow_snapshot"] = updated_indicators.get(
                "_l3_live_order_flow_snapshot"
            )
            for k, v in updated_indicators.items():
                if isinstance(v, (int, float, bool, str)) and k in _LIVE_ORDER_FLOW_FIELDS:
                    asset[k] = v

        # ── GATE V2 POINT-IN-TIME ENVELOPE ───────────────────────────────
        # Re-score an isolated copy after live flow injection. The gate only
        # becomes authoritative through the governed runtime promotion flag.
        evaluated_at = datetime.now(timezone.utc)
        v2_asset = deepcopy(asset)
        v2_error: Exception | None = None
        try:
            await _apply_robust_authoritative_scoring(
                [v2_asset],
                score_config=score_config,
                is_futures=bool(asset.get("is_futures")),
                db=None,
                user_id=None,
                watchlist_id=None,
                emit_metrics=False,
            )
        except Exception as exc:
            v2_error = exc
            logger.exception(
                "[L3_GATE_V2] evaluation failed symbol=%s; promotion policy will apply",
                asset.get("symbol"),
            )

        started_at = datetime.now(timezone.utc)
        processed = engine.evaluate_asset(asset)
        latency_ms = int((datetime.now(timezone.utc) - started_at).total_seconds() * 1000)
        score = (processed.get("score") or {}).get("total_score", 0)
        decision = "BLOCK"
        l3_pass = False

        if not processed.get("blocked") and processed.get("passed_filter", False):
            if has_signal_conditions:
                l3_pass = bool((processed.get("signal") or {}).get("triggered"))
                decision = "ALLOW" if l3_pass else "BLOCK"
            else:
                l3_pass = True
                decision = "ALLOW"

        if operational_flow_pending is not None:
            decision, l3_pass = "BLOCK", False

        if v2_error is None:
            v2_score = float(v2_asset.get("_score") or 0.0)
            gate_profile_config = deepcopy(profile_config or {})
            execution_contract = deepcopy(
                gate_profile_config.get("_execution_contract") or {}
            )
            if not execution_contract:
                execution_contract = {
                    "contract_version": "l3_profile_execution_contract_v1",
                    "contract_valid": False,
                    "status": "MISMATCH",
                    "reason_codes": ["EXECUTION_CONTRACT_NOT_CAPTURED"],
                }
            execution_contract["operational_effect"] = (
                _l3_profile_contract_operational_enabled()
            )
            gate_profile_config["_execution_contract"] = execution_contract
            gate_v2 = evaluate_l3_gate_v2(
                asset=v2_asset,
                profile_config=gate_profile_config,
                score=v2_score,
                score_context=v2_asset.get("_score_components") or {},
                evaluated_at=evaluated_at,
                base_eligible=bool(
                    not processed.get("blocked")
                    and processed.get("passed_filter", False)
                ),
                legacy_decision=decision,
                block_rules_audit=processed.get("block_rules_audit"),
            )
        else:
            error_execution_contract = deepcopy(
                (profile_config or {}).get("_execution_contract") or {}
            )
            error_execution_contract["operational_effect"] = (
                _l3_profile_contract_operational_enabled()
            )
            gate_v2 = {
                "contract_version": "l3_gate_v2",
                "envelope_contract_version": "l3_gate_evaluation_envelope_v3",
                "runtime_policy": runtime_policy,
                "runtime_policy_config_version": runtime_policy.get(
                    "contract_version"
                ),
                "runtime_policy_config_hash": runtime_policy.get("config_hash"),
                "promotion_status": "SHADOW_ONLY",
                "operational_effect": False,
                "human_approval_required": True,
                "evaluated_at": evaluated_at.isoformat().replace("+00:00", "Z"),
                "evaluation_envelope_hash": None,
                "profile_id": error_execution_contract.get("profile_id"),
                "profile_version_id": error_execution_contract.get(
                    "profile_version_id"
                ),
                "profile_config_hash": error_execution_contract.get(
                    "profile_projection_hash"
                ),
                "runtime_config_hash": error_execution_contract.get(
                    "runtime_hash"
                ),
                "score": {"value": None, "evaluation_envelope_hash": None},
                "base_eligible": None,
                "filters": {
                    "gate_passed": False, "reason_codes": ["EVALUATION_ERROR"],
                    "failed": [], "skipped": [], "conditions": [],
                },
                "signals": {
                    "gate_passed": False, "reason_codes": ["EVALUATION_ERROR"],
                    "failed": [], "skipped": [], "conditions": [],
                },
                "entry_triggers": {
                    "gate_passed": False, "reason_codes": ["EVALUATION_ERROR"],
                    "failed": [], "skipped": [], "conditions": [],
                },
                "global_entry_triggers": {
                    "gate_passed": False, "reason_codes": ["EVALUATION_ERROR"],
                    "failed": [], "skipped": [], "conditions": [],
                },
                "execution_contract": error_execution_contract,
                "block_rules": {
                    "configured": bool(
                        ((profile_config or {}).get("block_rules") or {}).get(
                            "blocks"
                        )
                    ),
                    "evaluated": [],
                    "matched": [],
                    "blocked": bool(processed.get("blocked")),
                    "blocked_by": processed.get("block_reasons") or [],
                    "skipped": [],
                    "reason_codes": ["EVALUATION_ERROR"],
                },
                "legacy_decision": decision,
                "shadow_decision": "ERROR",
                "would_authorize": False,
                "decision_drift": False,
                "reason_codes": ["EVALUATION_ERROR"],
            }
        legacy_decision = decision
        decision, l3_pass = _apply_l3_gate_v2_operational_promotion(
            legacy_decision=legacy_decision,
            legacy_l3_pass=l3_pass,
            gate_v2=gate_v2,
        )
        if operational_flow_pending is not None:
            decision, l3_pass = "BLOCK", False
        observe_gate_v2(gate_v2)
        observe_block_rules(gate_v2["block_rules"])
        block_lineage = (profile_config or {}).get("_block_rules_lineage") or {}
        logger.info(
            "[L3_BLOCK_RULES] symbol=%s profile_id=%s profile_version_id=%s "
            "profile_rules_count=%s global_rules_count=%s effective_rules_count=%s "
            "blocked=%s blocked_by=%s effective_block_rules_hash=%s",
            asset.get("symbol"),
            block_lineage.get("profile_id") or profile_id,
            block_lineage.get("profile_version_id"),
            block_lineage.get("profile_rules_count"),
            block_lineage.get("global_rules_count"),
            block_lineage.get("effective_rules_count"),
            gate_v2["block_rules"]["blocked"],
            gate_v2["block_rules"]["blocked_by"],
            block_lineage.get("effective_block_rules_hash"),
        )
        reasons = _decision_reason_map(processed, has_signal_conditions)
        reasons["_sections"] = {
            "score_rules": {
                "score": gate_v2["score"]["value"],
                "evaluation_envelope_hash": gate_v2["evaluation_envelope_hash"],
            },
            "signals": {
                "gate_passed": gate_v2["signals"]["gate_passed"],
                "reason_codes": gate_v2["signals"]["reason_codes"],
                "failed": gate_v2["signals"]["failed"],
                "skipped": gate_v2["signals"]["skipped"],
            },
            "entry_triggers": {
                "gate_passed": gate_v2["entry_triggers"]["gate_passed"],
                "reason_codes": gate_v2["entry_triggers"]["reason_codes"],
                "failed": gate_v2["entry_triggers"]["failed"],
                "skipped": gate_v2["entry_triggers"]["skipped"],
            },
            "global_entry_triggers": {
                "gate_passed": gate_v2["global_entry_triggers"]["gate_passed"],
                "reason_codes": gate_v2["global_entry_triggers"]["reason_codes"],
                "failed": gate_v2["global_entry_triggers"]["failed"],
                "skipped": gate_v2["global_entry_triggers"]["skipped"],
            },
            "execution_contract": {
                "contract_valid": gate_v2["execution_contract"].get("contract_valid"),
                "status": gate_v2["execution_contract"].get("status"),
                "reason_codes": gate_v2["execution_contract"].get("reason_codes") or [],
                "profile_version_id": gate_v2["execution_contract"].get("profile_version_id"),
                "profile_projection_hash": gate_v2["execution_contract"].get("profile_projection_hash"),
                "version_config_hash": gate_v2["execution_contract"].get("version_config_hash"),
                "sections": gate_v2["execution_contract"].get("sections") or {},
            },
            "block_rules": {
                "configured": gate_v2["block_rules"]["configured"],
                "matched": gate_v2["block_rules"]["matched"],
                "blocked": gate_v2["block_rules"]["blocked"],
                "blocked_by": gate_v2["block_rules"]["blocked_by"],
                "skipped": gate_v2["block_rules"]["skipped"],
                "profile_block_rules_hash": gate_v2["block_rules"].get(
                    "profile_block_rules_hash"
                ),
                "global_block_rules_hash": gate_v2["block_rules"].get(
                    "global_block_rules_hash"
                ),
                "effective_block_rules_hash": gate_v2["block_rules"].get(
                    "effective_block_rules_hash"
                ),
            },
            "authorization": {
                "mode": "L3_GATE_V2" if gate_v2["operational_effect"] else "LEGACY",
                "legacy_decision": legacy_decision,
                "gate_v2_decision": gate_v2["shadow_decision"],
                "final_decision": decision,
                "operational_effect": gate_v2["operational_effect"],
                # AUD-001 (auditoria shadow SL_HIT 2026-09-11): entry_triggers
                # has precedence over signals whenever entry_triggers has any
                # conditions (see ProfileEngine.__init__, self.signals_config).
                # When both are populated, signals is evaluated for nothing --
                # record that here so it's visible per-decision, not just at
                # profile-save time (profile_config_warnings).
                "signals_shadowed_by_entry_triggers": bool(
                    (profile_config or {}).get("entry_triggers", {}).get("conditions")
                    and (profile_config or {}).get("signals", {}).get("conditions")
                ),
            },
        }
        metrics = _build_l3_persisted_metrics(
            raw_asset=asset,
            evaluated_asset=v2_asset if v2_error is None else asset,
            processed=processed,
            runtime_policy=runtime_policy,
        )
        if operational_flow_pending is not None:
            reasons["_sections"]["operational_data"] = {
                "status": "BLOCK", "reason_codes": ["LIVE_ORDER_FLOW_PENDING"],
                "observation": operational_flow_pending,
            }
            metrics["operational_data"] = reasons["_sections"]["operational_data"]
        metrics["l3_gate_v2"] = gate_v2
        metrics["block_rules_audit"] = gate_v2["block_rules"]
        metrics["block_rules_lineage"] = (
            (profile_config or {}).get("_block_rules_lineage") or {}
        )
        mtf_observation = mtf_observations.get(str(asset.get("symbol") or ""))
        if mtf_observation:
            mtf_context_key = str(
                mtf_observation.get("decision_context_version")
                or "multilayer_decision_context_v3"
            )
            if mtf_context_key not in {
                "multilayer_decision_context_v3",
                "multilayer_decision_context_v4",
                "multilayer_decision_context_v5",
            }:
                mtf_context_key = "multilayer_decision_context_v3"
            if mtf_observation.get("l1") and mtf_observation.get("l2"):
                try:
                    from ..services.mtf_observation_service import (
                        build_l3_confirmation,
                        build_multilayer_context,
                    )
                    from ..services.indicators_provider import (
                        build_grouped_indicators_snapshot,
                    )
                    l3_layer_config = mtf_observation.get("l3_layer_config") or {}
                    merged_for_mtf = asset.get("_mtf_merged_indicators")
                    mtf_snapshot = (
                        build_grouped_indicators_snapshot(
                            merged_for_mtf,
                            required_by_group=(
                                l3_layer_config.get("required_indicators_by_group") or {}
                            ),
                            timeframe="5m",
                            market_type="spot",
                        )
                        if merged_for_mtf is not None else {}
                    )
                    metrics["mtf_indicators_snapshot"] = mtf_snapshot
                    l3_confirmation = build_l3_confirmation(
                        legacy_decision=decision,
                        indicators_snapshot=metrics.get("indicators_snapshot") or {},
                        grouped_indicators_snapshot=mtf_snapshot,
                        gate_evaluation_hash=gate_v2.get("evaluation_envelope_hash"),
                        layer_config=l3_layer_config,
                        now=evaluated_at,
                    )
                    mtf_context = build_multilayer_context(
                            l1=mtf_observation["l1"],
                            l2=mtf_observation["l2"],
                            l3_confirmation=l3_confirmation,
                            canonical_score=float(score) if score is not None else None,
                            calibration_run_id=str(mtf_observation["calibration_run_id"]),
                            statistical_gate=(
                                mtf_observation.get("statistical_gate") or None
                            ),
                            now=evaluated_at,
                        )
                    metrics[str(mtf_context["contract_version"])] = mtf_context
                except Exception as exc:
                    metrics[mtf_context_key] = {
                        "contract_version": mtf_context_key,
                        "mode": "SHADOW",
                        "operational_effect": False,
                        "observational_decision": "WAIT",
                        "reason_codes": ["CONTEXT_BUILD_ERROR"],
                        "error_type": type(exc).__name__,
                        "statistical_gate": (
                            mtf_observation.get("statistical_gate") or {}
                        ),
                    }
            else:
                metrics[mtf_context_key] = {
                    "contract_version": mtf_context_key,
                    "mode": "SHADOW",
                    "operational_effect": False,
                    **mtf_observation,
                }
        # MTF remains intentionally observational in this release. Its source-aware
        # decision is persisted beside the current deterministic authority and
        # can never change ``decision`` or ``l3_pass`` while mode=SHADOW.
        try:
            metrics["l3_authorization_contract_v3"] = build_authorization_contract(
                asset=v2_asset if v2_error is None else asset,
                profile_config=profile_config or {},
                legacy_decision=decision,
                evaluated_at=evaluated_at,
                profile_id=profile_id,
                profile_name=profile_name,
                profile_version=profile_version,
                watchlist_id=watchlist_id,
                watchlist_name=watchlist_name,
                watchlist_level=watchlist_level,
                source_watchlist_id=source_watchlist_id,
                market_type="futures" if asset.get("is_futures") else "spot",
                gate_evaluation=gate_v2,
                runtime_policy=runtime_policy,
            )
        except Exception as exc:
            logger.exception(
                "[L3_CONTRACT_V3] build failed symbol=%s; legacy path preserved",
                asset.get("symbol"),
            )
            metrics["l3_authorization_contract_v3"] = {
                "contract_version": "l3_authorization_contract_v3",
                "mode": "SHADOW",
                "operational_effect": False,
                "authorization_status": "CONTRACT_REJECT",
                "legacy_technical_decision": decision,
                "technical_decision": decision,
                "contract_technical_decision": "BLOCK",
                "final_decision": decision,
                "reason_codes": ["CONTRACT_BUILD_ERROR"],
                "error_type": type(exc).__name__,
                "authorization_contract_hash": None,
            }
        logger.info(
            "[L3_GATE_V2] symbol=%s legacy=%s v2=%s final=%s drift=%s hash=%s operational=%s",
            asset.get("symbol"), legacy_decision, gate_v2["shadow_decision"], decision,
            gate_v2["decision_drift"], gate_v2["evaluation_envelope_hash"],
            gate_v2["operational_effect"],
        )

        decisions.append({
            "symbol": asset.get("symbol"),
            "strategy": strategy_level,
            "timeframe": timeframe,
            "score": score,
            "decision": decision,
            "l1_pass": True,
            "l2_pass": True,
            "l3_pass": l3_pass,
            "reasons": reasons,
            "metrics": metrics,
            "gate_evaluation_v2": gate_v2,
            "latency_ms": latency_ms,
            # Defesa em profundidade (Task #292): se _apply_robust_authoritative_scoring
            # não rodou (fallback path) ou um caller futuro montar dict sem
            # passar pelo setter, ainda gravamos valor canônico em vez de NULL.
            # Pool atual é spot-only; ``is_futures`` flag determina o default.
            "direction": (
                asset.get("futures_direction")
                or ("NEUTRAL" if asset.get("is_futures") else "SPOT")
            ),
            "created_at": datetime.now(timezone.utc),
            "_processed": processed,
            "_asset": asset,
            "_asset_evaluated": v2_asset if v2_error is None else asset,
            "_l3_gate_runtime_policy": runtime_policy,
        })

    # Durable capture is deliberately placed here, before the caller applies
    # edge-triggered decision-log filtering. Stable ALLOW/BLOCK evaluations
    # must remain auditable even when no decisions_log transition is emitted.
    if not read_only and db is not None and user_id is not None and watchlist_id is not None and decisions:
        try:
            from ..services.l3_gate_evaluation_store import (
                persist_gate_evaluations,
            )

            async with db.begin_nested():
                await persist_gate_evaluations(
                    db,
                    decisions,
                    user_id=user_id,
                    watchlist_id=watchlist_id,
                    profile_id=profile_id,
                    profile_name=profile_name,
                )
        except Exception:
            from ..services.l3_gate_v2_metrics import observe_gate_capture

            observe_gate_capture("error")
            logger.exception(
                "[L3_GATE_V2_CAPTURE] status=ERROR expected=%d "
                "watchlist_id=%s profile_id=%s; legacy path preserved",
                len(decisions), watchlist_id, profile_id,
            )

    return decisions


async def _persist_decision_logs(db, user_id, decisions: list[dict]):
    from ..models.backoffice import DecisionLog, L3AuthorizationOutbox
    from ..services.l3_authorization_contract_v3 import (
        canonical_hash,
        contract_authorizes_shadow_capture,
    )
    from sqlalchemy import or_, and_, select

    if not decisions:
        return []

    # DEDUPLICATION: Check for recent duplicate decisions (last 5 minutes).
    # Previously used raw SQL ``(col1, col2) IN :checks`` which is not
    # supported by asyncpg's parameter binding and could silently match nothing,
    # allowing duplicate rows on Redis restarts. Replaced with ORM-native
    # ``or_()`` conditions which are always correctly parameterised.
    now = datetime.now(timezone.utc)
    recent_window = now - timedelta(minutes=5)

    dedup_checks = []
    for decision in decisions:
        dedup_checks.append((
            decision["symbol"],
            decision["strategy"],
            decision.get("direction"),
            decision.get("_profile_id"),
        ))

    if dedup_checks:
        unique_checks = list(set(dedup_checks))

        # Build ORM-safe OR clause: each tuple becomes an AND condition.
        #
        # Profile identity is part of the dedup key. Multiple L3 watchlists
        # evaluate the same symbol in the same scan cycle; collapsing their
        # decisions by symbol/strategy/direction prevents Profile Intelligence
        # candidates from receiving profile-attributed shadow trades.
        row_conditions = []
        for s, st, d, profile_id in unique_checks:
            dir_cond = (DecisionLog.direction == d) if d is not None else DecisionLog.direction.is_(None)
            profile_cond = (
                (DecisionLog.profile_id == profile_id)
                if profile_id is not None
                else DecisionLog.profile_id.is_(None)
            )
            row_conditions.append(and_(
                DecisionLog.symbol == s,
                DecisionLog.strategy == st,
                dir_cond,
                profile_cond,
            ))

        existing_result = await db.execute(
            select(
                DecisionLog.symbol,
                DecisionLog.strategy,
                DecisionLog.direction,
                DecisionLog.profile_id,
            )
            .where(and_(
                DecisionLog.user_id == user_id,
                DecisionLog.created_at >= recent_window,
                or_(*row_conditions),
            ))
            .distinct()
        )

        existing_decisions = {
            (
                row.symbol,
                row.strategy,
                row.direction or None,
                row.profile_id,
            )
            for row in existing_result.fetchall()
        }

        decisions_to_insert = []
        skipped_count = 0
        for decision in decisions:
            key = (
                decision["symbol"],
                decision["strategy"],
                decision.get("direction"),
                decision.get("_profile_id"),
            )
            if (
                (decision.get("reasons") or {}).get("ml_gate")
                or decision.get("event_type") in {
                    "L3_CONSOLIDATION_CANDIDATE",
                    "L3_CONTRACT_V3_SHADOW_EVALUATED",
                    "ML_ADVISORY_EVALUATED",
                    "L3_PUBLIC_AUTHORIZATION_EVALUATED",
                    "L3_REJECTED_PROFILE_AUDIT",
                }
            ):
                decisions_to_insert.append(decision)
            elif key in existing_decisions:
                logger.debug(
                    "[Decision] SKIP duplicate: %s | strategy=%s | direction=%s (logged in last 5 min)",
                    key[0], key[1], key[2] or "—",
                )
                skipped_count += 1
            else:
                decisions_to_insert.append(decision)

        if skipped_count > 0:
            logger.info(
                "[Decision] dedup_conflict: skipped %d duplicate(s), inserting %d new decision(s)",
                skipped_count, len(decisions_to_insert),
            )

        decisions = decisions_to_insert

    if not decisions:
        return []

    rows = []
    for decision in decisions:
        m = decision.get("metrics") or {}
        contract_v3 = m.get("l3_authorization_contract_v3")
        if isinstance(contract_v3, dict) and (contract_v3.get("lineage") or {}).get("watchlist_level") == "L3":
            from ..services.l3_public_authorization import authorization_expiry
            expiry = authorization_expiry(contract_v3)
            strict_allow = (decision.get("decision") == "ALLOW"
                            and contract_v3.get("valid") is True
                            and contract_v3.get("authorization_status") == "ALLOW"
                            and contract_v3.get("contract_technical_decision") == "ALLOW"
                            and expiry is not None and expiry > now)
            decision["_public_authorization_v1"] = True
            if not strict_allow:
                decision["_shadow_creation_required"] = False
                decision["_consolidation_required"] = False
        if isinstance(contract_v3, dict) and not contract_v3.get(
            "authorization_contract_hash"
        ):
            contract_v3 = dict(contract_v3)
            contract_v3.pop("authorization_contract_hash", None)
            contract_v3["authorization_contract_hash"] = canonical_hash(contract_v3)
            m["l3_authorization_contract_v3"] = contract_v3
        if isinstance(contract_v3, dict):
            from ..services.l3_authorization_metrics import (
                observe_authorization_contract,
            )
            observe_authorization_contract(contract_v3)
        capture_authorized = contract_authorizes_shadow_capture(
            contract_v3,
            legacy_decision=decision.get("decision"),
        )
        if decision.get("decision") == "ALLOW" and not capture_authorized:
            logger.error(
                "[L3_AUTHORIZATION_INVARIANT] status=ERROR "
                "reason=ALLOW_WITHOUT_CAPTURE_AUTHORITY symbol=%s profile_id=%s "
                "contract_present=%s contract_status=%s",
                decision.get("symbol"),
                decision.get("_profile_id"),
                isinstance(contract_v3, dict),
                contract_v3.get("authorization_status")
                if isinstance(contract_v3, dict)
                else None,
            )
        elif (
            decision.get("decision") == "ALLOW"
            and isinstance(contract_v3, dict)
            and contract_v3.get("valid") is not True
        ):
            logger.warning(
                "[L3_AUTHORIZATION_INVARIANT] status=OBSERVATIONAL "
                "reason=ALLOW_WITHOUT_VALID_V3_OBSERVATIONAL symbol=%s "
                "profile_id=%s contract_status=%s",
                decision.get("symbol"),
                decision.get("_profile_id"),
                contract_v3.get("authorization_status"),
            )
        if not m or not m.get("indicators_snapshot"):
            logger.warning(
                "[Decision] METRICS_EMPTY symbol=%s decision=%s — "
                "indicators_snapshot absent; shadow features_snapshot will be empty. "
                "Check _decision_metrics / _inject_live_order_flow path.",
                decision.get("symbol"), decision.get("decision"),
            )
        persisted_reason_codes = list(decision.get("reason_codes") or [])
        if isinstance(contract_v3, dict):
            for code in contract_v3.get("reason_codes") or []:
                if code not in persisted_reason_codes:
                    persisted_reason_codes.append(code)
        if decision.get("decision") == "ALLOW" and not persisted_reason_codes:
            persisted_reason_codes.append("L3_AUTHORIZATION_ALLOW")
        rows.append(DecisionLog(
            symbol=decision["symbol"],
            strategy=decision["strategy"],
            timeframe=decision.get("timeframe"),
            score=decision.get("score"),
            decision=decision["decision"],
            l1_pass=decision.get("l1_pass"),
            l2_pass=decision.get("l2_pass"),
            l3_pass=decision.get("l3_pass"),
            reasons=decision.get("reasons"),
            metrics=m or None,
            latency_ms=decision.get("latency_ms"),
            direction=decision.get("direction"),
            event_type=decision.get("event_type"),
            user_id=user_id,
            created_at=decision.get("created_at"),
            profile_id=decision.get("_profile_id"),
            profile_name=decision.get("_profile_name"),
            profile_version=decision.get("_profile_version"),
            ranking_id=_uuid_or_none(decision.get("ranking_id")),
            model_id=_uuid_or_none(decision.get("model_id")),
            model_version=decision.get("model_version"),
            model_lane=decision.get("model_lane"),
            probability=decision.get("probability"),
            threshold_used=decision.get("threshold_used"),
            score_status=decision.get("score_status"),
            gate_action=decision.get("gate_action"),
            reason_codes=persisted_reason_codes,
            orchestrator_payload=decision.get("orchestrator_payload"),
            ml_gate_enabled=bool(decision.get("ml_gate_enabled", False)),
        ))
    db.add_all(rows)
    await db.flush()

    # Durable with decisions; canonical display chooses the representative now.
    from ..services.mtf_live_jobs import reconcile as request_mtf_live
    await request_mtf_live(db, user_id, symbols={r.symbol for r in rows}, reason='PROFILE_DECISION')

    # DecisionLog + AuthorizationContract + OutboxEvent are committed by the
    # caller as one transaction.  The post-commit worker may retry safely using
    # (decision_id, authorization_contract_hash) as its canonical idempotency
    # identity.
    outbox_rows = []
    outbox_by_decision_id = {}
    for row, source_decision in zip(rows, decisions):
        # Diagnostic-only pre-gate snapshots must never enqueue Shadow work.
        if source_decision.get("event_type") == "L3_REJECTED_PROFILE_AUDIT":
            continue
        contract_v3 = (row.metrics or {}).get("l3_authorization_contract_v3")
        if not isinstance(contract_v3, dict):
            continue
        contract_hash = contract_v3.get("authorization_contract_hash")
        if not contract_hash:
            continue
        consolidation_required = bool(
            source_decision.get("_consolidation_required", False)
        )
        outbox_event_type = (
            "CONSOLIDATE_SHADOW_IF_ALLOWED"
            if consolidation_required
            else "CREATE_SHADOW_IF_ALLOWED"
        )
        outbox_row = L3AuthorizationOutbox(
            decision_id=row.id,
            authorization_contract_hash=contract_hash,
            event_type=outbox_event_type,
            status="PENDING",
            available_at=(
                now + timedelta(minutes=2) if consolidation_required else now
            ),
            payload={
                "public_authorization_v1": bool(source_decision.get("_public_authorization_v1")),
                "contract_mode": contract_v3.get("mode"),
                "legacy_decision": row.decision,
                "contract_technical_decision": contract_v3.get(
                    "contract_technical_decision"
                ),
                "user_id": str(user_id) if user_id else None,
                "shadow_creation_required": bool(
                    source_decision.get(
                        "_shadow_creation_required",
                        False,
                    )
                ),
                "consolidation_required": consolidation_required,
                "scan_run_id": source_decision.get("_scan_run_id"),
                "consolidation_rule_version": source_decision.get(
                    "_consolidation_rule_version"
                ),
                "buy_threshold": source_decision.get("_buy_threshold"),
                "strong_buy_threshold": source_decision.get(
                    "_strong_buy_threshold"
                ),
                "ml_score": {
                    "probability": row.probability,
                    "model_id": str(row.model_id) if row.model_id else None,
                    "model_version": row.model_version,
                    "model_lane": row.model_lane,
                    "threshold": row.threshold_used,
                    "score_status": row.score_status,
                    "gate_action": row.gate_action,
                    "reason_codes": row.reason_codes or [],
                },
            },
        )
        outbox_rows.append(outbox_row)
        outbox_by_decision_id[row.id] = outbox_row
    if outbox_rows:
        db.add_all(outbox_rows)
        await db.flush()

    payloads = []
    for row, source_decision in zip(rows, decisions):
        payload = {
            "id": row.id,
            "symbol": row.symbol,
            "strategy": row.strategy,
            "timeframe": row.timeframe,
            "score": row.score,
            "decision": row.decision,
            "l1_pass": row.l1_pass,
            "l2_pass": row.l2_pass,
            "l3_pass": row.l3_pass,
            "reasons": row.reasons or {},
            "metrics": row.metrics or {},
            "latency_ms": row.latency_ms,
            "direction": row.direction,
            "event_type": row.event_type,
            "ranking_id": str(row.ranking_id) if row.ranking_id else None,
            "model_id": str(row.model_id) if row.model_id else None,
            "model_version": row.model_version,
            "model_lane": row.model_lane,
            "probability": row.probability,
            "threshold_used": row.threshold_used,
            "score_status": row.score_status,
            "gate_action": row.gate_action,
            "reason_codes": row.reason_codes or [],
            "orchestrator_payload": row.orchestrator_payload or {},
            "ml_gate_enabled": row.ml_gate_enabled,
            "shadow_creation_required": bool(
                source_decision.get(
                    "_shadow_creation_required",
                    False,
                )
            ),
            "consolidation_required": bool(
                source_decision.get("_consolidation_required", False)
            ),
            "created_at": row.created_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        _outbox_row = outbox_by_decision_id.get(row.id)
        if _outbox_row is not None:
            # S0.1 (2026-09-17 shadow-trade collapse fix): only the caller
            # knows when this watchlist's own transaction actually commits.
            # Exposing the freshly-flushed outbox row's id/type lets it
            # process a DIRECT event immediately after that commit, instead
            # of waiting for the rest of the scan's watchlists.
            payload["_outbox_event_id"] = str(_outbox_row.id)
            payload["_outbox_event_type"] = _outbox_row.event_type
        logger.info(
            "[Decision] PERSISTED | id=%s | %s | score=%s | %s | event=%s",
            row.id, row.symbol, round(float(row.score or 0), 2), row.decision, row.event_type or "—",
        )
        payloads.append(payload)

    # Optional denormalized linkage. The dedicated evaluation row already
    # exists before edge filtering; this link only makes later audits cheaper.
    # A rolling deploy where the migration is not visible yet must never roll
    # back the canonical decisions_log insert.
    if any((payload.get("metrics") or {}).get("l3_gate_v2") for payload in payloads):
        try:
            from ..services.l3_gate_evaluation_store import (
                link_decision_evaluation,
            )

            async with db.begin_nested():
                for payload in payloads:
                    await link_decision_evaluation(
                        db,
                        decision_id=payload["id"],
                        payload=payload,
                    )
        except Exception:
            logger.warning(
                "[L3_GATE_V2_CAPTURE] decision linkage failed; "
                "hash-based audit remains available",
                exc_info=True,
            )

    # Log summary
    logger.info(
        "[Decision] Batch persisted: %d decision(s) successfully logged to decisions_log table",
        len(payloads)
    )

    return payloads


async def _run_staleness_only(
    db,
    watchlist_id: str,
    filters_json: dict | None = None,
    execution_id: Optional[str] = None,
):
    """Run ONLY staleness expiry + cleanup — no active/down marking.

    Called when a pipeline scan cannot fetch market data, so we don't want to
    wipe the watchlist. Instead, we only expire assets whose refreshed_at is
    older than staleness_minutes (default 30 min).
    """
    from sqlalchemy import text
    now = datetime.now(timezone.utc)

    staleness_minutes = int((filters_json or {}).get("staleness_minutes", _DEFAULT_STALENESS_MINUTES))
    staleness_cutoff = now - timedelta(minutes=staleness_minutes)
    stale_result = await db.execute(text("""
        UPDATE pipeline_watchlist_assets
        SET level_direction = 'down',
            level_change_at = :now,
            execution_id = :execution_id
        WHERE watchlist_id = :wid
          AND level_direction IS NULL
          AND refreshed_at IS NOT NULL
          AND refreshed_at < :cutoff
        RETURNING symbol
    """), {"wid": watchlist_id, "now": now, "cutoff": staleness_cutoff, "execution_id": execution_id})
    stale_rows = stale_result.fetchall()
    if stale_rows:
        logger.info(
            "[PipelineScan] Staleness-only expiry (%d min): marked %d assets as 'down' "
            "in watchlist %s (no market data): %s",
            staleness_minutes, len(stale_rows), watchlist_id,
            [r.symbol for r in stale_rows],
        )

    # Cleanup: remove 'down' records older than 2h
    await db.execute(text("""
        DELETE FROM pipeline_watchlist_assets
        WHERE watchlist_id = :wid
          AND level_direction = 'down'
          AND level_change_at < now() - interval '2 hours'
    """), {"wid": watchlist_id})

    await db.commit()


# NOTE: ``_robust_futures_direction_bias`` was lifted into
# ``app.services.robust_indicators.asset_score.robust_futures_direction_bias``
# in Phase 4 so the API drilldown panels can import it without depending on
# the Celery task module. This shim is kept only for historical references.
from ..services.robust_indicators import (
    robust_futures_direction_bias as _robust_futures_direction_bias,
)


async def _apply_robust_authoritative_scoring(
    assets: list,
    *,
    score_config: dict | None,
    is_futures: bool,
    db=None,
    user_id=None,
    watchlist_id=None,
    emit_metrics: bool = True,
) -> dict[str, int]:
    """Apply the authoritative robust score to every asset.

    Mutates each asset dict in place, persists the per-symbol envelope
    snapshot to ``indicator_snapshots`` (best-effort), and emits the
    standard robust-engine metrics.

      * Always sets ``engine_tag = "robust"`` so the upsert path can
        persist the column for the asset row.
      * For robust-succeeded assets, overrides ``_score`` /
        ``alpha_score`` (spot) and ``confidence_score`` /
        ``score_long`` / ``score_short`` (futures) with the robust
        score. For futures, the LONG / SHORT split is derived from
        indicator envelopes via ``_robust_futures_direction_bias`` —
        legacy score columns are never read.
      * When the robust engine cannot produce a value (missing
        indicators, validation failure, etc.) every score column is
        zeroed so a pre-existing legacy numeric value is never
        persisted and the symbol is naturally suppressed downstream.

    Returns counters: ``{"bucketed", "robust_used", "fallbacks"}``
    so the caller can log a single "rollout summary" line per scan.
    """
    from ..services.robust_indicators import (
        calculate_score_with_confidence,
        envelope_indicators,
        normalize_component_scores,
        persist_snapshot,
        score_component_fields,
        validate_indicator_integrity,
    )
    from ..services.robust_indicators.metrics import (
        increment_rejection,
        set_indicator_confidence,
        set_indicator_staleness,
    )
    from ..services.seed_service import DEFAULT_SCORE

    counters = {"bucketed": 0, "robust_used": 0, "fallbacks": 0}
    if not assets:
        return counters

    rules = (
        (score_config or {}).get("scoring_rules")
        or (score_config or {}).get("rules")
        or DEFAULT_SCORE.get("scoring_rules")
        or []
    )

    for asset in assets:
        symbol = asset.get("symbol")
        if not symbol:
            continue

        indicators = asset.get("indicators") or {}
        flow_hint = (
            indicators.get("taker_source")
            if isinstance(indicators, dict) else None
        )
        asset["engine_tag"] = "robust"
        # Task #292: propagar is_futures (parâmetro da função) para o asset
        # de modo que o fallback em ``_evaluate_l3_decisions`` consiga
        # decidir entre 'SPOT' e 'NEUTRAL' mesmo quando esta função não
        # roda até o fim (fallback path, exceções, etc).
        asset["is_futures"] = bool(is_futures)
        counters["bucketed"] += 1

        envelopes = None
        validation = None
        result = None
        new_score: float | None = None

        try:
            envelopes = envelope_indicators(
                str(symbol), indicators, flow_source_hint=flow_hint,
                indicator_metadata=asset.get("_score_indicator_metadata"),
            )
            validation = validate_indicator_integrity(envelopes)
            result = calculate_score_with_confidence(envelopes, rules)
            if not result.rejected and result.score is not None:
                new_score = float(result.score)
        except Exception as exc:
            logger.debug(
                "[PipelineScan] robust score failed for %s: %s",
                symbol, exc,
            )

        # MTF_CANONICAL_PROFILE_SCORE: freeze the actual scoring input identity;
        # readers must never attribute an old score to today's matrix.
        from ..services.profile_runtime_config import canonical_hash
        asset['_score_provenance'] = {
            'matrix_hash': canonical_hash(score_config or DEFAULT_SCORE),
            'available': new_score is not None,
            'breakdown': dict(getattr(result, 'components', {}) or {}),
        }

        # Emit retained Phase 1 metrics for every symbol with envelopes.
        if envelopes and emit_metrics:
            try:
                if result is not None:
                    set_indicator_confidence(
                        str(symbol), float(result.global_confidence)
                    )
                for name, env in envelopes.items():
                    set_indicator_staleness(
                        str(symbol), name, float(env.staleness_seconds or 0.0)
                    )
            except Exception:
                pass

        if (
            emit_metrics
            and result is not None
            and result.rejected
            and result.rejection_reason
        ):
            try:
                reason_key = result.rejection_reason.split(":", 1)[0]
                increment_rejection(reason_key)
            except Exception:
                pass

        if result is not None:
            component_scores = normalize_component_scores(
                rules, getattr(result, "components", {}) or {}
            )
            component_fields = score_component_fields(component_scores)
            matched_rule_ids = [
                str(rule.get("rule_id"))
                for rule in (getattr(result, "matched_rules", []) or [])
                if isinstance(rule, dict) and rule.get("rule_id") is not None
            ]
            asset["_score_components"] = {
                "engine": "robust",
                "components": dict(getattr(result, "components", {}) or {}),
                "component_scores": component_scores,
                "component_fields": component_fields,
                "score_confidence": float(
                    getattr(result, "score_confidence", 0.0) or 0.0
                ),
                "global_confidence": float(
                    getattr(result, "global_confidence", 0.0) or 0.0
                ),
                "matched_rule_ids": matched_rule_ids,
                "evaluated_rule_ids": list(getattr(result, "evaluated_rule_ids", []) or []),
            }
            asset['_score_provenance']['breakdown'] = dict(asset['_score_components'])
            asset['_score_provenance']['calculation'] = deepcopy(getattr(result, 'calculation', {}) or {})
            for field, value in component_fields.items():
                if value is None:
                    continue
                asset[field] = value
                if isinstance(indicators, dict):
                    indicators[field] = value

        # Best-effort snapshot persistence for ops visibility. Skipped
        # silently when the caller did not pass a session — keeps the
        # function callable from places that lack a DB handle.
        if (
            db is not None
            and envelopes is not None
            and validation is not None
            and result is not None
        ):
            try:
                await persist_snapshot(
                    db,
                    symbol=str(symbol),
                    envelopes=envelopes,
                    validation=validation,
                    score=result,
                    user_id=user_id,
                    watchlist_id=watchlist_id,
                )
            except Exception as exc:
                logger.debug(
                    "[PipelineScan] snapshot persist failed for %s: %s",
                    symbol, exc,
                )

        if new_score is None:
            counters["fallbacks"] += 1
            asset["_technical_score"] = 0.0
            asset["_score"] = 0.0
            asset["score"] = 0.0
            asset["alpha_score"] = 0.0
            if is_futures:
                asset["confidence_score"] = 0.0
                if asset.get("score_long") is not None:
                    asset["score_long"] = 0.0
                if asset.get("score_short") is not None:
                    asset["score_short"] = 0.0
            continue

        counters["robust_used"] += 1

        if is_futures:
            asset["confidence_score"] = round(new_score, 2)
            bias = _robust_futures_direction_bias(indicators)
            long_mult = 1.0 - max(0.0, -bias)
            short_mult = 1.0 - max(0.0, bias)
            asset["score_long"] = round(
                max(0.0, min(100.0, new_score * long_mult)), 2
            )
            asset["score_short"] = round(
                max(0.0, min(100.0, new_score * short_mult)), 2
            )
            asset["_technical_score_long"] = asset["score_long"]
            asset["_technical_score_short"] = asset["score_short"]
            # Direction tag derived from the robust bias — replaces the
            # legacy ``futures_direction`` field that used to come from
            # ``score_futures``. Threshold mirrors the spirit of the old
            # ``direction_gap_min`` (small bias → NEUTRAL).
            if bias >= 0.1:
                asset["futures_direction"] = "LONG"
            elif bias <= -0.1:
                asset["futures_direction"] = "SHORT"
            else:
                asset["futures_direction"] = "NEUTRAL"
            asset.setdefault("block_both", False)
            asset.setdefault("entry_long_blocked", False)
            asset.setdefault("entry_short_blocked", False)
        else:
            # SPOT path (Task #292, Bug B fix): spot é long-only por
            # natureza — qualquer ALLOW spot é semanticamente uma
            # "compra". Setar 'SPOT' aqui garante que
            # ``decisions_log.direction`` seja populado (antes ficava
            # NULL no path SPOT, o que travava o gate Shadow Portfolio
            # que filtra por direction IN ('SPOT','LONG')).
            asset["futures_direction"] = "SPOT"
        asset["_technical_score"] = new_score
        asset["_score"] = new_score
        asset["score"] = new_score
        asset["alpha_score"] = new_score

    return counters


async def _replace_rejection_snapshot(
    db,
    watchlist_id: str,
    user_id,
    profile_id,
    rows: list[dict],
    execution_id: Optional[str] = None,
):
    from sqlalchemy import text

    await db.execute(
        text("DELETE FROM pipeline_watchlist_rejections WHERE watchlist_id = :wid"),
        {"wid": watchlist_id},
    )
    now = datetime.now(timezone.utc)
    # Task #273: sort by symbol — defensive ordering so concurrent
    # rejection-snapshot writes for overlapping watchlists never
    # acquire FK locks (``user_id`` / ``profile_id``) in cross order.
    rows = sorted(rows, key=lambda r: r.get("symbol", ""))
    for row in rows:
        await db.execute(text("""
            INSERT INTO pipeline_watchlist_rejections (
                id, watchlist_id, user_id, profile_id, symbol, stage,
                failed_type, failed_indicator, condition_text, current_value,
                expected_value, evaluation_trace, analysis_snapshot, recorded_at, execution_id,
                engine_tag
            )
            VALUES (
                :id, :watchlist_id, :user_id, :profile_id, :symbol, :stage,
                :failed_type, :failed_indicator, :condition_text, CAST(:current_value AS jsonb),
                :expected_value, CAST(:evaluation_trace AS jsonb), CAST(:analysis_snapshot AS jsonb),
                :recorded_at, :execution_id, :engine_tag
            )
        """), {
            "id": str(uuid4()),
            "watchlist_id": watchlist_id,
            "user_id": str(user_id),
            "profile_id": str(profile_id) if profile_id else None,
            "symbol": row["symbol"],
            "stage": row["stage"],
            "failed_type": row["failed_type"],
            "failed_indicator": row["failed_indicator"],
            "condition_text": row["condition"],
            "current_value": json.dumps(_jsonable(row.get("current_value"))),
            "expected_value": row.get("expected"),
            "evaluation_trace": json.dumps(_jsonable(row.get("evaluation_trace") or [])),
            "analysis_snapshot": json.dumps(_jsonable(row.get("analysis_snapshot") or {})),
            "recorded_at": now,
            "execution_id": execution_id,
            "engine_tag": row.get("engine_tag"),
        })


# ─── Futures scoring injection ────────────────────────────────────────────────

# NOTE: The legacy ``_tag_futures_scores`` helper that wrapped
# ``app.scoring.futures_pipeline_scorer.score_futures`` was removed in
# Phase 4 — futures direction + score split are now derived directly
# from the robust envelopes inside ``_apply_robust_authoritative_scoring``.


# ─── DB upsert ────────────────────────────────────────────────────────────────

async def _watchlist_profile_is_active(
    db, watchlist_id: str, *, lock_for_write: bool = True,
) -> bool:
    """Lock same-session writes; own-session Shadow writers recheck and lock.

    A preflight for an own-session writer must not hold this row lock while
    awaiting that writer: it would wait for the caller's transaction forever.
    """
    from sqlalchemy import text

    lock_clause = "FOR UPDATE OF p" if lock_for_write else ""
    return bool(await db.scalar(text("""
        SELECT p.id
          FROM pipeline_watchlists pw
          JOIN profiles p ON p.id = pw.profile_id
         WHERE pw.id = CAST(:watchlist_id AS UUID)
           AND pw.auto_refresh IS TRUE
           AND p.is_active IS TRUE
           AND p.user_id = pw.user_id
    """ + lock_clause), {"watchlist_id": watchlist_id}))


async def _upsert_assets(
    db,
    watchlist_id: str,
    assets: list,
    filters_json: dict | None = None,
    execution_id: Optional[str] = None,
):
    """Upsert current pipeline_watchlist_assets snapshot for a watchlist.

    Symbols in `assets` → INSERT or UPDATE (level_direction stays/becomes NULL).
    Symbols previously saved but not in `assets` → UPDATE level_direction = 'down'.
    Records with level_direction = 'down' older than 2h are cleaned up.
    If filters_json contains max_stay_minutes, assets older than that are expired.
    Staleness expiry: assets not refreshed in staleness_minutes (default 30) are marked 'down'.
    """
    from sqlalchemy import text

    now = datetime.now(timezone.utc)

    if not await _watchlist_profile_is_active(db, watchlist_id):
        await db.execute(
            text("DELETE FROM pipeline_watchlist_assets WHERE watchlist_id = CAST(:wid AS UUID)"),
            {"wid": watchlist_id},
        )
        await db.execute(
            text("DELETE FROM pipeline_watchlist_rejections WHERE watchlist_id = CAST(:wid AS UUID)"),
            {"wid": watchlist_id},
        )
        await db.commit()
        return

    if assets:
        # Task #273: sort by symbol before per-row UPSERT — multiple
        # watchlists may share symbols and run concurrent scans, so
        # iterating in non-deterministic order would risk deadlocks
        # on the ``(watchlist_id, symbol)`` unique index. Same root
        # cause as #251.
        assets_sorted = sorted(assets, key=lambda a: a.get("symbol", ""))
        # Upsert active symbols (preserve entered_at on conflict, update refreshed_at)
        for a in assets_sorted:
            await db.execute(text("""
                INSERT INTO pipeline_watchlist_assets
                    (id, watchlist_id, symbol, current_price, price_change_24h,
                      volume_24h, market_cap, alpha_score, entered_at, refreshed_at,
                      level_direction, analysis_snapshot, execution_id,
                      score_long, score_short, confidence_score,
                      futures_direction, entry_long_blocked, entry_short_blocked,
                      engine_tag)
                VALUES
                    (gen_random_uuid(), :wid, :sym, :price, :chg,
                     :vol, :mc, :score, :now, :now, NULL, CAST(:analysis_snapshot AS jsonb), :execution_id,
                     :score_long, :score_short, :confidence_score,
                     :futures_direction, :entry_long_blocked, :entry_short_blocked,
                     :engine_tag)
                ON CONFLICT (watchlist_id, symbol)
                DO UPDATE SET
                    current_price       = EXCLUDED.current_price,
                    price_change_24h    = EXCLUDED.price_change_24h,
                    volume_24h          = EXCLUDED.volume_24h,
                    market_cap          = EXCLUDED.market_cap,
                    alpha_score         = EXCLUDED.alpha_score,
                    refreshed_at        = EXCLUDED.refreshed_at,
                    level_direction     = NULL,
                    analysis_snapshot   = EXCLUDED.analysis_snapshot,
                    execution_id        = EXCLUDED.execution_id,
                    score_long          = EXCLUDED.score_long,
                    score_short         = EXCLUDED.score_short,
                    confidence_score    = EXCLUDED.confidence_score,
                    futures_direction   = EXCLUDED.futures_direction,
                    entry_long_blocked  = EXCLUDED.entry_long_blocked,
                    entry_short_blocked = EXCLUDED.entry_short_blocked,
                    engine_tag          = EXCLUDED.engine_tag
            """), {
                "wid":                watchlist_id,
                "sym":                a["symbol"],
                "price":              a.get("price"),
                "chg":                a.get("change_24h"),
                "vol":                a.get("volume_24h"),
                "mc":                 a.get("market_cap"),
                "score":              a.get("_score", a.get("score")),
                "analysis_snapshot":  json.dumps(_jsonable(a.get("analysis_snapshot") or {})),
                "now":                now,
                "execution_id":       execution_id,
                "score_long":         a.get("score_long"),
                "score_short":        a.get("score_short"),
                "confidence_score":   a.get("confidence_score"),
                "futures_direction":  a.get("futures_direction"),
                "entry_long_blocked": bool(a.get("entry_long_blocked", False)),
                "entry_short_blocked": bool(a.get("entry_short_blocked", False)),
                "engine_tag":         a.get("engine_tag"),
            })

        # Mark symbols that are no longer passing as 'down'
        active_syms = [a["symbol"] for a in assets]
        await db.execute(
            text("""
                UPDATE pipeline_watchlist_assets
                SET level_direction = 'down',
                    level_change_at = :now,
                    execution_id = :execution_id
                WHERE watchlist_id = :wid
                  AND NOT (symbol = ANY(:active_syms))
                  AND (level_direction IS NULL OR level_direction != 'down')
            """),
            {"wid": watchlist_id, "now": now, "active_syms": active_syms, "execution_id": execution_id},
        )

    else:
        # No assets passed — mark all as 'down'
        await db.execute(text("""
            UPDATE pipeline_watchlist_assets
            SET level_direction = 'down',
                level_change_at = :now,
                execution_id = :execution_id
            WHERE watchlist_id = :wid
              AND (level_direction IS NULL OR level_direction != 'down')
        """), {"wid": watchlist_id, "now": now, "execution_id": execution_id})

    # Expire assets that have exceeded max_stay_minutes (GUI-configurable per watchlist)
    max_stay = (filters_json or {}).get("max_stay_minutes")
    if max_stay:
        cutoff = now - timedelta(minutes=int(max_stay))
        await db.execute(text("""
            UPDATE pipeline_watchlist_assets
            SET level_direction = 'down',
                level_change_at = :now,
                execution_id = :execution_id
            WHERE watchlist_id = :wid
              AND level_direction IS NULL
              AND entered_at < :cutoff
        """), {"wid": watchlist_id, "now": now, "cutoff": cutoff, "execution_id": execution_id})

    # Staleness expiry: assets not re-confirmed by a pipeline scan within
    # staleness_minutes (default 30 min) are marked 'down'.
    # This prevents assets from lingering when the scan skips due to
    # missing market data or upstream failures.
    staleness_minutes = int((filters_json or {}).get("staleness_minutes", _DEFAULT_STALENESS_MINUTES))
    staleness_cutoff = now - timedelta(minutes=staleness_minutes)
    stale_result = await db.execute(text("""
        UPDATE pipeline_watchlist_assets
        SET level_direction = 'down',
            level_change_at = :now,
            execution_id = :execution_id
        WHERE watchlist_id = :wid
          AND level_direction IS NULL
          AND refreshed_at IS NOT NULL
          AND refreshed_at < :cutoff
        RETURNING symbol
    """), {"wid": watchlist_id, "now": now, "cutoff": staleness_cutoff, "execution_id": execution_id})
    stale_rows = stale_result.fetchall()
    if stale_rows:
        logger.info(
            "[PipelineScan] Staleness expiry (%d min): marked %d assets as 'down' in watchlist %s: %s",
            staleness_minutes, len(stale_rows), watchlist_id,
            [r.symbol for r in stale_rows],
        )

    # Cleanup: remove 'down' records older than 2h to keep the table lean
    await db.execute(text("""
        DELETE FROM pipeline_watchlist_assets
        WHERE watchlist_id = :wid
          AND level_direction = 'down'
          AND level_change_at < now() - interval '2 hours'
    """), {"wid": watchlist_id})

    await db.commit()


async def validate_pipeline_integrity(
    db,
    *,
    wl_rows: list,
    profile_config_map: dict,
    execution_id: str,
) -> dict[str, Any]:
    from sqlalchemy import text

    if not wl_rows:
        return {"violations": 0, "corrected": 0}

    watchlist_ids = [str(wl.id) for wl in wl_rows]
    active_rows = (await db.execute(
        text("""
            SELECT watchlist_id::text AS watchlist_id, symbol
            FROM pipeline_watchlist_assets
            WHERE watchlist_id::text = ANY(:watchlist_ids)
              AND (level_direction IS NULL OR level_direction = 'up')
        """),
        {"watchlist_ids": watchlist_ids},
    )).fetchall()

    symbols_by_watchlist: dict[str, set[str]] = {wid: set() for wid in watchlist_ids}
    for row in active_rows:
        symbols_by_watchlist.setdefault(row.watchlist_id, set()).add(row.symbol)

    wl_map = {str(wl.id): wl for wl in wl_rows}
    violations = 0
    corrected = 0
    for wl_id, wl in wl_map.items():
        wl_level = effective_pipeline_level(
            wl.level,
            source_pool_id=wl.source_pool_id,
            profile_config=profile_config_map.get(wl.profile_id),
        )
        if wl_level not in {"L1", "L2", "L3"}:
            continue

        parent_id = str(wl.source_watchlist_id) if wl.source_watchlist_id else None
        if not parent_id:
            continue
        parent_symbols = symbols_by_watchlist.get(parent_id, set())
        child_symbols = symbols_by_watchlist.get(wl_id, set())
        invalid_symbols = sorted(child_symbols - parent_symbols)
        if not invalid_symbols:
            continue

        for symbol in invalid_symbols:
            _log_pipeline_event(
                level=wl_level,
                execution_id=execution_id,
                event_type="PIPELINE_VIOLATION",
                watchlist_id=wl_id,
                symbol=symbol,
                reason="integrity_check_not_in_upstream",
            )
        violations += len(invalid_symbols)

        await db.execute(
            text("""
                UPDATE pipeline_watchlist_assets
                SET level_direction = 'down',
                    level_change_at = :now,
                    execution_id = :execution_id
                WHERE watchlist_id::text = :watchlist_id
                  AND symbol = ANY(:symbols)
                  AND (level_direction IS NULL OR level_direction = 'up')
            """),
            {
                "now": datetime.now(timezone.utc),
                "execution_id": execution_id,
                "watchlist_id": wl_id,
                "symbols": invalid_symbols,
            },
        )
        corrected += len(invalid_symbols)

    await db.commit()
    return {"violations": violations, "corrected": corrected}


# ─── WebSocket broadcast ──────────────────────────────────────────────────────

async def _broadcast_pipeline_update(
    watchlist_id: str,
    watchlist_name: str,
    level: str,
    new_symbols: list,
    all_signals: list,
):
    """Broadcast new L3 signals via the 'signals' WebSocket channel."""
    try:
        from ..api.websocket import manager
        from datetime import datetime, timezone

        payload = {
            "type":           "pipeline_signal",
            "level":          level,
            "watchlist_id":   watchlist_id,
            "watchlist_name": watchlist_name,
            "new_signals":    new_symbols,
            "all_signals":    all_signals[:20],  # cap at 20 for WS payload
            "ts":             datetime.now(timezone.utc).isoformat(),
        }

        await manager.broadcast("signals", payload)
        logger.info(
            "[PipelineScan] Broadcast %d new L3 signals for watchlist %s",
            len(new_symbols), watchlist_name,
        )
    except Exception as exc:
        logger.warning("[PipelineScan] WebSocket broadcast failed: %s", exc)


async def _broadcast_scan_funnel(
    watchlist_id: str,
    watchlist_name: str,
    level: str,
    pool_total: int,
    with_metadata: int,
    profile_candidates: int,
    after_profile_filter: int,
    after_blocking: int,
):
    """Broadcast scan funnel stats via 'pipeline' WebSocket channel for frontend diagnostics."""
    try:
        from ..api.websocket import manager

        payload = {
            "type":           "scan_funnel",
            "level":          level,
            "watchlist_id":   watchlist_id,
            "watchlist_name": watchlist_name,
            "funnel": {
                "pool_total":            pool_total,
                "with_metadata":         with_metadata,
                "no_metadata":           pool_total - with_metadata,
                "profile_candidates":    profile_candidates,
                "after_profile_filter":  after_profile_filter,
                "rejected_by_profile":   max(0, profile_candidates - after_profile_filter),
                "after_blocking":        after_blocking,
                "blocked":               after_profile_filter - after_blocking,
            },
            "ts": datetime.now(timezone.utc).isoformat(),
        }

        await manager.broadcast("pipeline", payload)
    except Exception as exc:
        logger.debug("[PipelineScan] Funnel broadcast failed: %s", exc)

    # Task #232 — publish funnel observations to Prometheus so the
    # dashboards can chart universe → throughput → rejection rate
    # per stage without scraping log lines.
    try:
        from ..services.execution_gate_metrics import record_pipeline_stage
        record_pipeline_stage("pool", "metadata", pool_total, with_metadata)
        record_pipeline_stage("metadata", "profile_filter",
                              profile_candidates, after_profile_filter)
        record_pipeline_stage("profile_filter", "blocking",
                              after_profile_filter, after_blocking)
    except Exception as exc:
        logger.debug("[PipelineScan] funnel metrics failed: %s", exc)


# ─── core async pipeline ──────────────────────────────────────────────────────

async def _run_pipeline_scan():
    from ..database import CeleryAsyncSessionLocal as AsyncSessionLocal
    from ..models.pipeline_watchlist import PipelineWatchlist
    from ..models.pool import Pool, PoolCoin
    from ..models.config_profile import ConfigProfile
    from ..models.profile import Profile
    from ..models.shadow_trade import ShadowTrade
    from ..schemas.spot_engine_config import SpotEngineConfig
    from sqlalchemy import or_, select, text
    from ..utils.symbol_filters import filter_real_assets
    from ..services.l3_authorization_contract_v3 import (
        contract_authorizes_shadow_capture,
    )

    redis = _get_redis()
    execution_id = str(uuid4())
    scan_started_at = datetime.now(timezone.utc)
    stats = {"watchlists": 0, "new_signals": 0, "errors": 0, "funnels": [], "execution_id": execution_id}

    async with AsyncSessionLocal() as db:
        # Task #232 — orphan cleanup. ``pipeline_watchlist_assets`` rows
        # whose backing ``pool_coins`` entry was deleted between two
        # scans would otherwise stay forever (the upsert path only
        # touches symbols it sees in the current cycle). One bounded
        # DELETE per scan keeps the watchlist faithful to the pool.
        try:
            # Task #232 — orphan = no row in the *ingestion-active*
            # universe. A row that exists in pool_coins but has been
            # toggled to is_active=false is no longer being ingested
            # / scored, so its watchlist asset entry is just as stale
            # as a fully deleted row.
            orphan_res = await db.execute(text("""
                DELETE FROM pipeline_watchlist_assets pwa
                 WHERE NOT EXISTS (
                       SELECT 1 FROM pool_coins pc
                        WHERE pc.symbol    = pwa.symbol
                          AND pc.is_active = true
                 )
                RETURNING pwa.symbol
            """))
            orphan_rows = orphan_res.fetchall()
            if orphan_rows:
                from ..services.execution_gate_metrics import record_orphans_cleaned
                record_orphans_cleaned(len(orphan_rows))
                await db.commit()
                logger.info(
                    "[PipelineScan] Cleaned %d orphan watchlist asset(s) "
                    "(symbol no longer in pool_coins): %s",
                    len(orphan_rows),
                    sorted({r.symbol for r in orphan_rows})[:20],
                )
            else:
                # Roll back the empty DELETE so we do not hold a
                # write lock on the table while the scan loop runs.
                await db.rollback()
        except Exception as exc:
            logger.warning("[PipelineScan] orphan cleanup failed: %s", exc)
            try:
                await db.rollback()
            except Exception:
                pass

        # Load all pipeline watchlists with auto_refresh=true
        wl_rows = (await db.execute(
            select(PipelineWatchlist)
            .join(Profile, Profile.id == PipelineWatchlist.profile_id)
            .where(
                PipelineWatchlist.auto_refresh == True,
                Profile.is_active.is_(True),
                Profile.user_id == PipelineWatchlist.user_id,
            )
        )).scalars().all()

        if not wl_rows:
            logger.debug("[PipelineScan] No pipeline watchlists with auto_refresh — skipping.")
            return stats

        # Materialise watchlists into primitive snapshots BEFORE any further
        # work. The session is guaranteed healthy here (we just loaded the
        # rows). After this point, the per-watchlist loop and integrity check
        # operate exclusively on these snapshots and never touch ORM
        # attributes — so a rollback in any iteration cannot expire fields
        # that subsequent iterations need, which eliminates the
        # MissingGreenlet lazy-load on aborted sessions and the resulting
        # InFailedSQLTransactionError cascade (Task #114).
        wl_snapshots = [
            SimpleNamespace(
                id=wl.id,
                name=wl.name,
                level=wl.level,
                market_mode=wl.market_mode,
                profile_id=wl.profile_id,
                source_pool_id=wl.source_pool_id,
                source_watchlist_id=wl.source_watchlist_id,
                user_id=wl.user_id,
                filters_json=wl.filters_json,
                created_at=wl.created_at,
            )
            for wl in wl_rows
        ]

        profile_ids = {wl.profile_id for wl in wl_snapshots if wl.profile_id}
        profile_config_map = {}
        profile_meta_map: dict = {}
        if profile_ids:
            profile_meta_map = await load_profile_execution_snapshots(
                db, profile_ids
            )
            profile_config_map = {
                profile_id: meta["config"]
                for profile_id, meta in profile_meta_map.items()
            }

        watchlist_user_ids = {wl.user_id for wl in wl_snapshots}
        spot_engine_config_map: dict[Any, SpotEngineConfig] = {
            user_id: SpotEngineConfig() for user_id in watchlist_user_ids
        }
        if watchlist_user_ids:
            spot_rows = (
                await db.execute(
                    select(ConfigProfile).where(
                        ConfigProfile.user_id.in_(watchlist_user_ids),
                        ConfigProfile.config_type == "spot_engine",
                        ConfigProfile.is_active.is_(True),
                    )
                )
            ).scalars().all()
            for row in spot_rows:
                spot_engine_config_map[row.user_id] = (
                    SpotEngineConfig.from_config_json(row.config_json or {})
                )

        wl_snapshots.sort(
            key=lambda wl: (
                WATCHLIST_STAGE_ORDER.get(
                    effective_pipeline_level(
                        wl.level,
                        source_pool_id=wl.source_pool_id,
                        profile_config=profile_config_map.get(wl.profile_id),
                    ),
                    len(WATCHLIST_STAGE_ORDER),
                ),
                wl.created_at or datetime.min.replace(tzinfo=timezone.utc),
            )
        )

        logger.info(
            "[PipelineScan] Processing %d pipeline watchlists… execution_id=%s",
            len(wl_snapshots),
            execution_id,
        )

        stage_buckets: dict[str, list] = {stage: [] for stage in (*_PIPELINE_EXECUTION_ORDER, "custom")}
        effective_level_map: dict[str, str] = {}
        pool_gate_watchlist_map: dict[tuple[str, str], str] = {}
        for _wl in wl_snapshots:
            _eff = effective_pipeline_level(
                _wl.level,
                source_pool_id=_wl.source_pool_id,
                profile_config=profile_config_map.get(_wl.profile_id),
            )
            effective_level_map[str(_wl.id)] = _eff
            stage_buckets.setdefault(_eff, []).append(_wl)
            if _eff == "POOL" and _wl.source_pool_id:
                pool_gate_watchlist_map[(str(_wl.user_id), str(_wl.source_pool_id))] = str(_wl.id)

        # Rejected candidates must cross the same global watchlist boundary as
        # approved candidates before a winner can be selected.
        l3_rejected_consolidation_candidates: list = []
        from ..services.pipeline_auxiliary_work import (
            WatchlistAuxiliaryWork, run_watchlist_auxiliary_work,
        )
        l3_auxiliary_jobs: list[WatchlistAuxiliaryWork] = []

        async def _process_one_watchlist(wl) -> None:
            # `wl` is a SimpleNamespace primitive snapshot — never an ORM
            # object — so attribute access here cannot trigger lazy-load
            # IO and cannot raise MissingGreenlet (Task #114).
            wl_id = str(wl.id)
            # Each watchlist gets its own isolated DB session (2026-09-17
            # shadow-trade collapse investigation): a slow or failed
            # watchlist can no longer abort/contaminate another watchlist's
            # transaction on a shared connection, and the caller's
            # per-watchlist timeout can safely cancel just this one
            # watchlist's work without touching anyone else's session.
            async with AsyncSessionLocal() as db:
                stats["watchlists"] += 1
                level = (wl.level or "L1").upper()
                _profile_template = (
                    profile_config_map.get(wl.profile_id)
                    if wl.profile_id
                    else None
                )
                profile_config = (
                    deepcopy(_profile_template)
                    if isinstance(_profile_template, dict)
                    else None
                )
                _current_spot_cfg = spot_engine_config_map.get(
                    wl.user_id, SpotEngineConfig()
                )
                if profile_config is not None:
                    from ..services.l3_gate_runtime_policy import (
                        build_policy_snapshot,
                    )

                    profile_config["_l3_gate_runtime_policy"] = (
                        build_policy_snapshot(
                            _current_spot_cfg.scanner,
                            profile_id=str(wl.profile_id) if wl.profile_id else None,
                        )
                    )
                effective_level = effective_pipeline_level(
                    level,
                    source_pool_id=wl.source_pool_id,
                    profile_config=profile_config,
                )
                filters_json = wl.filters_json or {}

                source_watchlist_level = (
                    effective_level_map.get(str(wl.source_watchlist_id))
                    if wl.source_watchlist_id
                    else None
                )
                pool_gate_watchlist_id = None
                if effective_level == "L1" and wl.source_pool_id:
                    pool_gate_watchlist_id = pool_gate_watchlist_map.get(
                        (str(wl.user_id), str(wl.source_pool_id))
                    )
                    if pool_gate_watchlist_id == wl_id:
                        pool_gate_watchlist_id = None
                dependency = resolve_pipeline_dependency(
                    level=effective_level,
                    source_pool_id=wl.source_pool_id,
                    source_watchlist_id=wl.source_watchlist_id,
                    source_watchlist_level=source_watchlist_level,
                    pool_gate_watchlist_id=pool_gate_watchlist_id,
                )
                source_pool_id = dependency["source_pool_id"]
                source_watchlist_id = dependency["source_watchlist_id"]
                if dependency["error"]:
                    logger.error(
                        {
                            "type": "INVALID_SOURCE_CONFIG",
                            "watchlist_id": wl_id,
                            "level": effective_level,
                            "execution_id": execution_id,
                            "message": "Missing explicit upstream dependency for pipeline stage.",
                            "expected_upstream_level": dependency["expected_upstream_level"],
                            "source_pool_id": str(wl.source_pool_id) if wl.source_pool_id else None,
                            "source_watchlist_id": str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
                            "source_watchlist_level": source_watchlist_level,
                            "error": dependency["error"],
                        }
                    )
                elif dependency["resolution"] == "implicit_pool_gate":
                    logger.info(
                        "[PipelineScan] %s (%s): resolved legacy POOL dependency via watchlist %s",
                        wl.name,
                        effective_level,
                        source_watchlist_id,
                    )

                def _normalize_sym(s: str) -> str:
                    s = s.upper().strip()
                    if "_" not in s and s.endswith("USDT"):
                        return s[:-4] + "_USDT"
                    return s

                symbols: list[str] = []
                upstream_symbols: set[str] = set()

                if source_watchlist_id:
                    upstream_rows = (await db.execute(text("""
                        SELECT a.symbol
                        FROM pipeline_watchlist_assets a
                        JOIN pipeline_watchlists parent ON parent.id = a.watchlist_id
                        WHERE a.watchlist_id = :wid
                          AND parent.user_id = :user_id
                          AND parent.market_mode = :market_type
                          AND (a.level_direction IS NULL OR a.level_direction = 'up')
                        ORDER BY a.alpha_score DESC NULLS LAST
                    """), {"wid": source_watchlist_id, "user_id": wl.user_id,
                            "market_type": wl.market_mode or "spot"})).fetchall()
                    symbols = filter_real_assets([_normalize_sym(r.symbol) for r in upstream_rows])
                    upstream_symbols = set(symbols)
                    logger.info(
                        "[PipelineScan] %s (%s): upstream watchlist %s → %d symbols",
                        wl.name, effective_level, source_watchlist_id, len(symbols),
                    )
                elif source_pool_id:
                    wl_market_mode = wl.market_mode or "spot"
                    if not wl.market_mode:
                        logger.warning(
                            "[PipelineScan] %s: market_mode is unset — defaulting to 'spot'. "
                            "Set market_mode explicitly on the watchlist to avoid this fallback.",
                            wl.name,
                        )
                    # Task #232: pipeline funnel entry uses the
                    # ingestion gate only. Execution authorisation
                    # (``is_tradable``) is enforced downstream.
                    # Preserve non-radar discovery's existing held policy.
                    # The independent radar-membership gate below applies to
                    # every layer, including snapshots whose parent is stale.
                    held_with_open_trade = (await db.execute(
                        select(ShadowTrade.symbol).where(
                            ShadowTrade.user_id == wl.user_id,
                            ShadowTrade.source == "L3",
                            ShadowTrade.status.in_(["PENDING", "RUNNING"]),
                            (ShadowTrade.direction == "SPOT") if wl_market_mode == "spot"
                            else ShadowTrade.direction.in_(["LONG", "SHORT"]),
                        ).distinct()
                    )).scalars().all()
                    coin_rows = (await db.execute(
                        select(PoolCoin).join(Pool, Pool.id == PoolCoin.pool_id).where(
                            Pool.user_id == wl.user_id,
                            Pool.market_type == wl_market_mode,
                            PoolCoin.pool_id == source_pool_id,
                            PoolCoin.is_active == True,
                            PoolCoin.market_type == wl_market_mode,
                            or_(
                                PoolCoin.held_for_open_position == False,
                                PoolCoin.symbol.in_(held_with_open_trade),
                            ),
                        )
                    )).scalars().all()
                    symbols = filter_real_assets([_normalize_sym(c.symbol) for c in coin_rows])
                    # BLOCO A — hard structural filter (new_arch_capture_enabled)
                    # Gated flag: when False leaves behavior IDENTICAL to current.
                    # Only STRUCTURAL criteria (volume/spread/depth) — never RSI/ADX/score.
                    try:
                        from ..services.config_service import config_service
                        from ..services.pool_service import apply_structural_pool_filter
                        async with db.begin_nested():
                            _pool_cfg = await config_service.get_config(
                                db, "pool_config", wl.user_id
                            )
                        if _pool_cfg.get("new_arch_capture_enabled", False):
                            symbols = await apply_structural_pool_filter(
                                symbols, db, _pool_cfg
                            )
                    except Exception as _sf_exc:
                        logger.warning(
                            "[PipelineScan] %s: structural pool filter skipped (%s)",
                            wl.name, _sf_exc,
                        )
                    upstream_symbols = set(symbols)
                    logger.info(
                        "[PipelineScan] %s (%s): pool %s → %d symbols",
                        wl.name, effective_level, source_pool_id, len(symbols),
                    )

                from ..services.pool_service import load_radar_watchlist_eligibility
                radar_memberships = await load_radar_watchlist_eligibility(
                    db, user_id=wl.user_id, watchlist_ids=[wl.id],
                    market_type=wl.market_mode or "spot",
                )
                if wl.id in radar_memberships:
                    eligible = radar_memberships[wl.id]
                    symbols = [symbol for symbol in symbols if symbol in eligible]
                    upstream_symbols.intersection_update(eligible)

                if effective_level in {"L1", "L2", "L3"}:
                    symbols = _intersect_with_upstream(
                        symbols=symbols,
                        upstream_symbols=upstream_symbols,
                        level=effective_level,
                        watchlist_id=wl_id,
                        execution_id=execution_id,
                    )
                    assert set(symbols).issubset(upstream_symbols)

                if not symbols:
                    if source_watchlist_id or wl.id in radar_memberships:
                        # Upstream watchlist was consulted and approved 0 symbols.
                        # Immediately clear all active assets in this stage so the
                        # downstream reflects the upstream's 0-approved state.
                        logger.info(
                            "[PipelineScan] %s (%s): upstream watchlist %s approved 0 symbols — clearing active assets.",
                            wl.name, effective_level, source_watchlist_id,
                        )
                        await _upsert_assets(db, wl_id, [], filters_json, execution_id=execution_id)
                    else:
                        logger.info(
                            "[PipelineScan] %s (%s): no symbols from upstream — running staleness check.",
                            wl.name, effective_level,
                        )
                        await _run_staleness_only(db, wl_id, filters_json, execution_id=execution_id)
                    await _update_last_scanned(db, wl_id)
                    return

                mtf_contract = _current_spot_cfg.scanner.multilayer_contract
                mtf_timeframe, mtf_layer_config = _resolve_mtf_market_data_layer(
                    effective_level=effective_level,
                    profile_config=profile_config,
                    mtf_contract=mtf_contract,
                )
                assets = await _fetch_market_data(
                    db,
                    symbols,
                    mtf_timeframe=mtf_timeframe,
                    mtf_layer_config=mtf_layer_config,
                )
                if assets is None or not assets:
                    logger.warning(
                        "[PipelineScan] %s (%s): no market data available — running staleness check.",
                        wl.name, effective_level,
                    )
                    await _run_staleness_only(db, wl_id, filters_json, execution_id=execution_id)
                    await _update_last_scanned(db, wl_id)
                    return

                # Mandatory core-indicator completeness guard.
                # Assets with null ADX, RSI, or MACD are quarantined here and
                # never allowed to advance to any pipeline stage (POOL → L3).
                assets, quarantined = _filter_incomplete_indicators(assets)
                if quarantined and effective_level in {"POOL", "L1", "L2", "L3"}:
                    logger.info(
                        "[PipelineScan] %s (%s): %d asset(s) quarantined for null core indicators "
                        "and excluded from this scan cycle.",
                        wl.name, effective_level, len(quarantined),
                    )

                assets_with_metadata = sum(1 for a in assets if a.get("_has_market_metadata"))
                profile_candidate_count = len(assets)

                score_config: Optional[dict] = None
                # Best-effort score config read.  Wrapped in a SAVEPOINT so a
                # DB-level failure (e.g. timeout, missing column) only rolls
                # back the savepoint and leaves the parent session healthy
                # for the rest of this watchlist's writes.  Without this,
                # asyncpg's poisoned-tx state cascades to _upsert_assets
                # below and ultimately to validate_pipeline_integrity at the
                # end of the cycle (Task #125).
                from ..services.seed_service import DEFAULT_SCORE
                try:
                    from ..services.config_service import config_service
                    async with db.begin_nested():
                        score_config = await config_service.get_config(db, "score", wl.user_id)
                    if not score_config:
                        score_config = DEFAULT_SCORE
                except Exception as _sc_exc:
                    logger.error(
                        "[PipelineScan] %s: score config read failed (%s) — aborting evaluation; tenant configuration cannot be replaced",
                        wl.name, _sc_exc,
                    )
                    raise

                # Load block_config (block_rules, entry_triggers) from config_profiles.
                # Connects Autopilot Caminho B write path to the pipeline read path (L-02, L-03 fix).
                # Universal global rules compose with strategy-specific profile rules.
                _block_cfg: dict = {}
                if profile_config:
                    try:
                        from ..services.config_service import config_service as _block_cs
                        async with db.begin_nested():
                            _block_cfg = await _block_cs.get_config(db, "block", wl.user_id)
                        _runtime_profile_meta = (
                            profile_meta_map.get(wl.profile_id)
                            if wl.profile_id else {}
                        ) or {}
                        profile_config = merge_profile_runtime_block_config(
                            profile_config,
                            _block_cfg or {},
                            profile_id=wl.profile_id,
                            profile_version_id=_runtime_profile_meta.get(
                                "version_id"
                            ),
                        )
                    except (BlockRuleConfigConflict, ProfileBlockRulesDropped):
                        logger.exception(
                            "[PipelineScan] %s: unsafe block-rule assembly; "
                            "watchlist evaluation aborted fail-closed",
                            wl.name,
                        )
                        raise
                    except Exception as _bc_exc:
                        logger.warning(
                            "[PipelineScan] %s: block config read failed (%s) — using profile.config block_rules",
                            wl.name, _bc_exc,
                        )
                    _runtime_profile_meta = (
                        profile_meta_map.get(wl.profile_id)
                        if wl.profile_id else {}
                    ) or {}
                    execution_contract = deepcopy(
                        _runtime_profile_meta.get("contract") or {}
                    )
                    execution_contract["watchlist_profile_id"] = (
                        str(wl.profile_id) if wl.profile_id else None
                    )
                    if execution_contract.get("profile_id") != execution_contract.get(
                        "watchlist_profile_id"
                    ):
                        reasons = list(execution_contract.get("reason_codes") or [])
                        if "PROFILE_ID_MISMATCH" not in reasons:
                            reasons.append("PROFILE_ID_MISMATCH")
                        execution_contract.update(
                            {
                                "contract_valid": False,
                                "status": "MISMATCH",
                                "reason_codes": reasons,
                            }
                        )
                    profile_config["_execution_contract"] = execution_contract

                is_futures = getattr(wl, "market_mode", "spot") == "futures"

                from ..services.block_condition_timeframe import prepare_block_candle_inputs
                assets = await prepare_block_candle_inputs(db, assets, profile_config or {}, user_id=wl.user_id)

                if (score_config or {}).get('entry_exhaustion') and wl.level != 'POOL':
                    from ..services.exhaustion_runtime import prepare_user_exhaustion
                    assets = await prepare_user_exhaustion(db, [{**a,'is_futures':is_futures} for a in assets], score_config['entry_exhaustion'], wl.user_id)

                # ── Robust authoritative scoring ─────────────────────
                # POOL-level watchlists have no score config in their
                # profile and must never store score data — leaking score
                # into POOL assets contaminates the ML pipeline (assets
                # flow POOL → L1 → shadow trades, and score values
                # bleeding into that path create data-leakage in the
                # training set). Skip scoring entirely for POOL and
                # explicitly remove any score that _build_pipeline_asset
                # may have populated from the alpha_scores table.
                # L1/L2 watchlists that belong to a score-free pool chain
                # can opt out via filters_json.no_score = true — the same
                # cleanup is applied so no score leaks into the DB row.
                _no_score = (
                    effective_level == "POOL"
                    or bool((filters_json or {}).get("no_score"))
                )
                if _no_score:
                    for asset in assets:
                        asset.pop("score", None)
                        asset.pop("_score", None)
                        asset.pop("alpha_score", None)
                        asset.pop("score_long", None)
                        asset.pop("score_short", None)
                        asset.pop("confidence_score", None)
                        asset.pop("futures_direction", None)
                        asset.pop("engine_tag", None)
                else:
                    # The robust deterministic score becomes the
                    # authoritative value on the asset dict; downstream
                    # rejection / upsert / UI all read from the mutated
                    # dict. For futures the LONG / SHORT split + direction
                    # tag are derived from the robust direction bias —
                    # the legacy ``futures_pipeline_scorer`` is no longer
                    # invoked. When the robust step itself raises we
                    # fail-closed: every asset score is zeroed and the
                    # row is tagged ``robust`` so a pre-existing legacy
                    # number is never persisted under an audited tag.
                    try:
                        rollout_counters = await _apply_robust_authoritative_scoring(
                            assets,
                            score_config=score_config,
                            is_futures=is_futures,
                            db=db,
                            user_id=getattr(wl, "user_id", None),
                            watchlist_id=wl_id,
                        )
                        if rollout_counters["bucketed"] or rollout_counters["fallbacks"]:
                            logger.info(
                                "[PipelineScan] %s (%s): robust scoring — bucketed=%d "
                                "robust_used=%d fallbacks=%d",
                                wl.name, effective_level,
                                rollout_counters["bucketed"],
                                rollout_counters["robust_used"],
                                rollout_counters["fallbacks"],
                            )
                    except Exception as _rollout_exc:
                        logger.error(
                            "[PipelineScan] %s (%s): robust scoring step failed "
                            "(%s) — failing CLOSED (zeroing scores)",
                            wl.name, effective_level, _rollout_exc,
                        )
                        for asset in assets:
                            asset["engine_tag"] = "robust"
                            asset["_score"] = 0.0
                            asset["score"] = 0.0
                            asset["alpha_score"] = 0.0
                            if is_futures:
                                asset["confidence_score"] = 0.0
                                if asset.get("score_long") is not None:
                                    asset["score_long"] = 0.0
                                if asset.get("score_short") is not None:
                                    asset["score_short"] = 0.0

                # Load immutable social lineage once per scored watchlist.
                # This step is observational only: technical/profile gates
                # below still run against the untouched robust score.
                if not _no_score and effective_level in {"L2", "L3", "custom"}:
                    try:
                        from ..services.social_intelligence_service import attach_social_context
                        await attach_social_context(
                            db,
                            assets,
                            user_id=wl.user_id,
                            is_futures=is_futures,
                            as_of=datetime.now(timezone.utc),
                        )
                    except Exception as _social_context_exc:
                        logger.warning(
                            "[SocialScore] wl=%s context unavailable (%s) — technical score preserved",
                            wl.name,
                            _social_context_exc,
                        )

                if effective_level == "custom":
                    existing_symbols = {a.get("symbol") for a in assets}
                    missing_symbols = [sym for sym in symbols if sym not in existing_symbols]
                    if missing_symbols:
                        assets.extend([_placeholder_asset_without_market_data(sym) for sym in missing_symbols])
                    monitored, _ = _apply_level_filter(
                        assets,
                        profile_config,
                        effective_level,
                        score_config=score_config,
                        apply_profile_filters=False,
                    )
                    # Minimum score gate.
                    # PRIMARY: score_config.minimum_score (managed by Auto-Pilot via config_profiles).
                    # DEPRECATED FALLBACK: filters_json.min_alpha_score (watchlist-level override).
                    _autopilot_min = (score_config or {}).get("minimum_score")
                    _legacy_min = float((filters_json or {}).get("min_alpha_score") or 0)
                    if _legacy_min > 0 and _autopilot_min is None:
                        logger.warning(
                            "[PipelineScan] %s: min_alpha_score via filters_json is DEPRECATED — "
                            "migrate to config_profiles(score).minimum_score for autopilot management",
                            wl.name,
                        )
                    _wl_min_score = float(_autopilot_min if _autopilot_min is not None else _legacy_min)
                    if _wl_min_score > 0:
                        _pre = len(monitored)
                        monitored = [
                            a for a in monitored
                            if (a.get("_score") or a.get("alpha_score") or 0) >= _wl_min_score
                        ]
                        if len(monitored) < _pre:
                            logger.info(
                                "[PipelineScan] custom min_alpha_score gate (%.1f): %d → %d approved",
                                _wl_min_score, _pre, len(monitored),
                            )
                    try:
                        from ..services.social_intelligence_service import apply_social_score_to_asset
                        _social_technical_threshold = float(
                            ((score_config or {}).get("thresholds") or {}).get("buy", 0)
                        )
                        for _asset in monitored:
                            apply_social_score_to_asset(
                                _asset,
                                is_futures=is_futures,
                                technical_threshold=max(_wl_min_score, _social_technical_threshold),
                            )
                        if _wl_min_score > 0:
                            monitored = [
                                _asset for _asset in monitored
                                if float(_asset.get("_score") or 0) >= _wl_min_score
                            ]
                    except Exception as _social_apply_exc:
                        logger.warning(
                            "[SocialScore] wl=%s modifier failed (%s) — technical score preserved",
                            wl.name,
                            _social_apply_exc,
                        )
                    await _replace_rejection_snapshot(
                        db, wl_id, wl.user_id, wl.profile_id, [], execution_id=execution_id
                    )
                    await _upsert_assets(db, wl_id, monitored, filters_json, execution_id=execution_id)
                    await _update_last_scanned(db, wl_id)
                    return

                if effective_level in ("POOL", "L1", "L2"):
                    effective_profile_config = profile_config
                    selected_filter_conditions = None
                    if profile_config:
                        filter_cfg = (profile_config.get("filters") or {})
                        selected = select_profile_filter_conditions(
                            filter_cfg.get("conditions"),
                            total_symbols=len(symbols),
                            symbols_with_meta=assets_with_metadata,
                        )
                        selected_filter_conditions = selected["conditions"]
                        if selected["relaxed_strict_meta"]:
                            effective_profile_config = {
                                **profile_config,
                                "filters": {**filter_cfg, "conditions": selected["conditions"]},
                            }

                    profile_passed, rejected_rows = evaluate_rejections(
                        assets,
                        profile_config=effective_profile_config,
                        stage=effective_level,
                        profile_id=str(wl.profile_id) if wl.profile_id else None,
                        selected_filter_conditions=selected_filter_conditions,
                    )
                    _log_stage_processing_summary(
                        level=effective_level,
                        input_count=len(symbols),
                        approved_count=len(profile_passed),
                        rejected_count=len(rejected_rows),
                        watchlist_id=wl_id,
                        execution_id=execution_id,
                    )
                    passed, _ = _apply_level_filter(
                        profile_passed,
                        effective_profile_config,
                        effective_level,
                        score_config=score_config,
                        apply_profile_filters=False,
                    )
                    if effective_level == "L2":
                        try:
                            from ..services.social_intelligence_service import apply_social_score_to_asset
                            _profile_min_score = float(
                                ((effective_profile_config or {}).get("filters") or {}).get("min_score", 0)
                            )
                            _configured_min_score = (score_config or {}).get("minimum_score")
                            _buy_threshold = float(
                                ((score_config or {}).get("thresholds") or {}).get("buy", 0)
                            )
                            _social_threshold = max(
                                _profile_min_score,
                                float(_configured_min_score) if _configured_min_score is not None else _buy_threshold,
                            )
                            _social_blocked = []
                            _social_passed = []
                            for _asset in passed:
                                _context = apply_social_score_to_asset(
                                    _asset,
                                    is_futures=is_futures,
                                    technical_threshold=_social_threshold,
                                )
                                if _context.get("applied") and float(_asset.get("_score") or 0) < _social_threshold:
                                    _social_blocked.append(_asset)
                                else:
                                    _social_passed.append(_asset)
                            passed = _social_passed
                            for _asset in _social_blocked:
                                rejected_rows.append({
                                    "symbol": _asset.get("symbol", ""),
                                    "score": _asset.get("_score") or 0,
                                    "stage": "L2",
                                    "status": "rejected",
                                    "failed_type": "social_score_gate",
                                    "failed_indicator": "social_score",
                                    "condition": f"final score >= {_social_threshold:g}",
                                    "current_value": _asset.get("_score") or 0,
                                    "expected": f">= {_social_threshold:g}",
                                    "analysis_snapshot": _asset.get("analysis_snapshot") or {},
                                })
                        except Exception as _social_apply_exc:
                            logger.warning(
                                "[SocialScore] wl=%s L2 modifier failed (%s) — technical score preserved",
                                wl.name,
                                _social_apply_exc,
                            )
                    await _replace_rejection_snapshot(
                        db,
                        wl_id,
                        wl.user_id,
                        wl.profile_id,
                        rejected_rows,
                        execution_id=execution_id,
                    )

                    if effective_level in {"L1", "L2"}:
                        normalized_passed = []
                        for asset in passed:
                            symbol = asset.get("symbol")
                            if symbol in upstream_symbols:
                                normalized_passed.append(asset)
                            else:
                                _log_pipeline_event(
                                    level=effective_level,
                                    execution_id=execution_id,
                                    event_type="PIPELINE_VIOLATION",
                                    watchlist_id=wl_id,
                                    symbol=symbol,
                                    reason="persist_not_in_upstream",
                                )
                        passed = normalized_passed
                        assert {a.get("symbol") for a in passed}.issubset(upstream_symbols)

                    await _broadcast_scan_funnel(
                        wl_id, wl.name, effective_level,
                        pool_total=len(symbols),
                        with_metadata=assets_with_metadata,
                        profile_candidates=profile_candidate_count,
                        after_profile_filter=len(profile_passed),
                        after_blocking=len(passed),
                    )
                    await _upsert_assets(db, wl_id, passed, filters_json, execution_id=execution_id)
                    await _update_last_scanned(db, wl_id)

                    # L1_SPECTRUM capture — after upsert, before continue.
                    # Pureza invariant: no quality conditionals between here
                    # and shadow creation (only structural: sampling + reentry).
                    if effective_level == "L1":
                        try:
                            from ..services.shadow_trade_service import (
                                create_l1_spectrum_shadows,
                            )
                            _l1_profile_meta = (
                                profile_meta_map.get(wl.profile_id)
                                if wl.profile_id else {}
                            ) or {}
                            await create_l1_spectrum_shadows(
                                user_id=wl.user_id,
                                symbols=[a["symbol"] for a in passed],
                                execution_id=str(execution_id),
                                assets_by_symbol={a["symbol"]: a for a in passed},
                                promotion_at=datetime.now(timezone.utc),
                                watchlist_id=str(wl.id),
                                watchlist_name=wl.name,
                                watchlist_level=wl.level,
                                source_watchlist_id=str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
                                profile_id=str(wl.profile_id) if wl.profile_id else None,
                                profile_name=_l1_profile_meta.get("name"),
                                profile_version=_l1_profile_meta.get("version"),
                            )
                        except Exception as _l1cap_exc:
                            logger.warning(
                                "[PipelineScan] L1_SPECTRUM capture failed (%s)"
                                " — L3 stream unaffected",
                                _l1cap_exc,
                            )

                    return

                # PROFILE_FLOW_BEFORE_REJECTIONS: every gate must consume the
                # selected window, including the initial signal/filter pass.
                assets, order_flow_prepared = await _prepare_profile_flow_before_rejections(
                    assets, profile_config, db=db, user_id=wl.user_id,
                    pool_id=wl.source_pool_id, watchlist_id=wl.id,
                )
                # L3_DECLARED_INPUTS_BEFORE_REJECTIONS: initial and final gates
                # must read the same requested candle and observed book.
                from ..services.l3_contract_inputs import prepare_l3_contract_inputs
                assets = await prepare_l3_contract_inputs(
                    db, assets, profile_config or {},
                    (profile_config or {}).get("_l3_gate_runtime_policy") or {},
                )
                profile_passed, rejected_rows = evaluate_rejections(
                    assets,
                    profile_config=profile_config,
                    stage=effective_level,
                    profile_id=str(wl.profile_id) if wl.profile_id else None,
                )
                # Minimum score gate for L3.
                # PRIMARY: score_config.minimum_score (managed by Auto-Pilot via config_profiles).
                # DEPRECATED FALLBACK: filters_json.min_alpha_score (watchlist-level override).
                _autopilot_min = (score_config or {}).get("minimum_score")
                _legacy_min = float((filters_json or {}).get("min_alpha_score") or 0)
                if _legacy_min > 0 and _autopilot_min is None:
                    logger.warning(
                        "[PipelineScan] %s: min_alpha_score via filters_json is DEPRECATED — "
                        "migrate to config_profiles(score).minimum_score for autopilot management",
                        wl.name,
                    )
                _wl_min_score = float(_autopilot_min if _autopilot_min is not None else _legacy_min)
                # Assets captured here are injected as BLOCK decisions after
                # _evaluate_l3_decisions so the L3_REJECTED edge trigger logs them
                # to decisions_log for ML data collection.
                _gate_rejected: list = []
                if _wl_min_score > 0:
                    _pre = len(profile_passed)
                    _low_score = [
                        a for a in profile_passed
                        if (a.get("_score") or a.get("alpha_score") or 0) < _wl_min_score
                    ]
                    profile_passed = [
                        a for a in profile_passed
                        if (a.get("_score") or a.get("alpha_score") or 0) >= _wl_min_score
                    ]
                    if _low_score:
                        _gate_rejected = list(_low_score)
                        logger.info(
                            "[PipelineScan] L3 min_alpha_score gate (%.1f): %d → %d passed (%d below threshold)",
                            _wl_min_score, _pre, len(profile_passed), len(_low_score),
                        )
                        # Merge low-score assets into rejected_rows so they appear in the Rejected tab.
                        for _a in _low_score:
                            rejected_rows.append({
                                "symbol": _a.get("symbol", ""),
                                "score": _a.get("_score") or _a.get("alpha_score") or 0,
                                "rejection_reasons": [{"reason": f"score < min_alpha_score ({_wl_min_score:g})", "stage": "L3"}],
                                "stage": "L3",
                                "status": "rejected",
                                # Required keys for _replace_rejection_snapshot (line 1725-1727).
                                # Missing them raised KeyError 'failed_type' and aborted the
                                # entire L3 watchlist iteration, preventing _evaluate_l3_decisions
                                # from running and zeroing decisions_log persistence.
                                "failed_type": "score_gate",
                                "failed_indicator": "alpha_score",
                                "condition": f"alpha_score >= {_wl_min_score:g}",
                                "current_value": _a.get("_score") or _a.get("alpha_score") or 0,
                                "expected": f">= {_wl_min_score:g}",
                            })
                await _replace_rejection_snapshot(
                    db,
                    wl_id,
                    wl.user_id,
                    wl.profile_id,
                    rejected_rows,
                    execution_id=execution_id,
                )
                _capture_prof_meta = (
                    profile_meta_map.get(wl.profile_id)
                    if wl.profile_id else {}
                ) or {}
                _capture_profile_name = _capture_prof_meta.get("name")
                from ..services.l3_rejected_profile_audit import build_rejected_profile_audits
                try:
                    _rejected_audits = build_rejected_profile_audits(
                        assets, profile_passed, profile_config=profile_config,
                        watchlist=wl, profile_meta=_capture_prof_meta,
                    )
                    if _rejected_audits:
                        async with db.begin_nested():
                            await _persist_decision_logs(db, wl.user_id, _rejected_audits)
                except Exception:
                    logger.exception("[L3_PROFILE_AUDIT] pre-gate refresh failed wl=%s", wl_id)
                decisions = await _evaluate_l3_decisions(
                    profile_passed,
                    profile_config,
                    level,
                    score_config=score_config,
                    # Live order flow injection: pré-fetch do snapshot
                    # WS/Redis por candidato antes da regra L3 avaliar.
                    # Sem esses kwargs o helper degrada para o
                    # comportamento legado (lê só do DB).
                    db=db,
                    user_id=wl.user_id,
                    pool_id=wl.source_pool_id,
                    watchlist_id=wl.id,
                    profile_id=wl.profile_id,
                    profile_name=_capture_profile_name,
                    profile_version=_capture_prof_meta.get("version"),
                    watchlist_name=wl.name,
                    watchlist_level=wl.level,
                    source_watchlist_id=wl.source_watchlist_id,
                    order_flow_prepared=order_flow_prepared,
                    contract_inputs_prepared=True,
                )
                # Technical filters/signals have now passed. Only at this
                # point may Social Score change ranking or block a final
                # score; it can never rescue a technical rejection.
                try:
                    from ..services.social_intelligence_service import apply_social_score_to_asset
                    _buy_threshold = float(
                        ((score_config or {}).get("thresholds") or {}).get("buy", 0)
                    )
                    _social_threshold = max(_wl_min_score, _buy_threshold)
                    _social_rejected_rows = []
                    for _decision in decisions:
                        if _decision.get("decision") != "ALLOW":
                            continue
                        _asset = _decision.get("_asset") or {}
                        _context = apply_social_score_to_asset(
                            _asset,
                            is_futures=is_futures,
                            technical_threshold=_social_threshold,
                        )
                        _decision["score"] = float(_asset.get("_score") or _decision.get("score") or 0)
                        _rewrite_l3_decision_metrics_after_social(_decision)
                        _decision.setdefault("reasons", {})["social_score"] = {
                            "applied": bool(_context.get("applied")),
                            "fallback_reason": _context.get("fallback_reason"),
                            "technical_score": _context.get("technical_score"),
                            "final_score": _context.get("final_score"),
                        }
                        if _context.get("applied") and _decision["score"] < _social_threshold:
                            _decision["decision"] = "BLOCK"
                            _decision["l3_pass"] = False
                            _social_rejected_rows.append({
                                "symbol": _decision.get("symbol", ""),
                                "score": _decision["score"],
                                "stage": "L3",
                                "status": "rejected",
                                "failed_type": "social_score_gate",
                                "failed_indicator": "social_score",
                                "condition": f"final score >= {_social_threshold:g}",
                                "current_value": _decision["score"],
                                "expected": f">= {_social_threshold:g}",
                                "analysis_snapshot": _asset.get("analysis_snapshot") or {},
                            })
                    if _social_rejected_rows:
                        rejected_rows.extend(_social_rejected_rows)
                        await _replace_rejection_snapshot(
                            db,
                            wl_id,
                            wl.user_id,
                            wl.profile_id,
                            rejected_rows,
                            execution_id=execution_id,
                        )
                except Exception as _social_apply_exc:
                    logger.warning(
                        "[SocialScore] wl=%s L3 modifier failed (%s) — technical score preserved",
                        wl.name,
                        _social_apply_exc,
                    )
                # Inject gate-rejected assets as BLOCK decisions so they flow through
                # the L3_REJECTED edge trigger → decisions_log → shadow trade (ML data).
                # Uses _decision_metrics with empty processed ({}) — indicators are
                # captured from the asset; score components / signal fields are absent
                # but that is expected for score-gate rejections.
                if _gate_rejected:
                    _gate_timeframe = (profile_config or {}).get("default_timeframe", "5m")
                    for _ga in _gate_rejected:
                        decisions.append({
                            "symbol": _ga.get("symbol"),
                            "strategy": level,
                            "timeframe": _gate_timeframe,
                            "score": float(_ga.get("_score") or _ga.get("alpha_score") or 0),
                            "decision": "BLOCK",
                            "l1_pass": True,
                            "l2_pass": True,
                            "l3_pass": False,
                            "reasons": {
                                "score_gate": f"score below min_alpha_score ({_wl_min_score:g})",
                            },
                            "metrics": _decision_metrics(_ga, {}),
                            "latency_ms": 0,
                            "direction": (
                                _ga.get("futures_direction")
                                or ("NEUTRAL" if _ga.get("is_futures") else "SPOT")
                            ),
                            "created_at": datetime.now(timezone.utc),
                        })
                # ── ML Gate (pós-L3) ─────────────────────────────────────────────────
                # Runs the XGBoost WIN_FAST model on every ALLOW decision and overrides
                # to BLOCK when the model rejects the signal.
                #
                # Activation: env ML_GATE_ENABLED=true (default false — model needs
                # enough labeled shadow data before gating real signals).
                #
                # Design contracts:
                # * Never blocks the pipeline on failure — any exception falls through
                #   with model_approved=True (safe default).
                # * Stores win_fast_probability in decision["metrics"] so it flows
                #   into decisions_log.metrics for downstream analysis.
                # * ML-blocked decisions become BLOCK with reason "ml_gate" and are
                #   treated as L3_REJECTED by the edge trigger below (ML data capture).
                # * ml_predictions rows are written post-persist (after decision IDs
                #   are known) via _ml_gate_log_predictions().
                import os as _os
                _ml_gate_enabled = _os.getenv("ML_GATE_ENABLED", "false").lower() == "true"
                # BLOCO D — new_arch_l3_uses_ml_score: alternativa DB-based ao env var.
                # Permite ativar o ML gate via pool_config sem redeploy.
                # Gated: quando false E ML_GATE_ENABLED=false → comportamento IDÊNTICO ao atual.
                if not _ml_gate_enabled and effective_level == "L3":
                    try:
                        from ..services.config_service import config_service
                        async with db.begin_nested():
                            _pool_cfg_l3 = await config_service.get_config(
                                db, "pool_config", wl.user_id
                            )
                        if _pool_cfg_l3.get("new_arch_l3_uses_ml_score", False):
                            _ml_gate_enabled = True
                            logger.info(
                                "[MLGate] new_arch_l3_uses_ml_score=true — "
                                "ML gate activado via pool_config wl=%s",
                                wl.name,
                            )
                    except Exception as _dblk_exc:
                        logger.debug(
                            "[MLGate] pool_config read failed (%s) — "
                            "usando ML_GATE_ENABLED env",
                            _dblk_exc,
                        )
                # Dict[symbol → {"probability": float|None, "approved": bool}]
                # populated here, consumed post-persist to write ml_predictions rows.
                _ml_gate_scores: dict = {}

                if _ml_gate_enabled:
                    _ml_allow_decisions = [
                        d for d in decisions if d.get("decision") == "ALLOW"
                    ]
                    if _ml_allow_decisions:
                        try:
                            from ..ml.prediction_service import predictor as _ml_predictor

                            # ML Opportunity Ranking producer (audit 2026-06-24,
                            # item 7 of the post-VALIDACAO_GERAL punch list).
                            # One run_id per watchlist scan cycle that reaches
                            # the ML gate — groups every symbol scored in this
                            # batch for later reconstruction of "the full
                            # ranking of that cycle".
                            _ml_run_id = uuid4()

                            async def _record_ml_opportunity_ranking(
                                d: dict, ml_result: dict
                            ):
                                """Insert one ML gate ranking row without poisoning the parent tx."""
                                from sqlalchemy import text as _ranking_text
                                try:
                                    async with db.begin_nested():
                                        _res = await db.execute(
                                        _ranking_text(
                                            """
                                            INSERT INTO ml_opportunity_rankings (
                                                id, run_id, symbol, profile_id, watchlist_id,
                                                model_lane, model_id, model_version,
                                                promotion_gate_status,
                                                win_fast_probability, score_status, reason_code,
                                                threshold_used, gate_action, used_by_gate,
                                                p_l1_win, rank_position, rank_percentile,
                                                p_l3_profile_win,
                                                l1_ranker_mode, selected_by_l1_ranker,
                                                reason_codes, orchestrator_payload, source,
                                                features_snapshot
                                            ) VALUES (
                                                gen_random_uuid(), :run_id, :symbol,
                                                CAST(:profile_id AS UUID), CAST(:watchlist_id AS UUID),
                                                :model_lane, CAST(:model_id AS UUID), :model_version,
                                                :promotion_gate_status,
                                                :win_fast_probability, :score_status, :reason_code,
                                                :threshold_used, :gate_action, TRUE,
                                                :p_l1_win, :rank_position, :rank_percentile,
                                                :p_l3_profile_win,
                                                :l1_ranker_mode, :selected_by_l1_ranker,
                                                CAST(:reason_codes AS JSONB),
                                                CAST(:orchestrator_payload AS JSONB), :source,
                                                CAST(:features_snapshot AS JSONB)
                                            )
                                            RETURNING id
                                            """
                                        ),
                                        {
                                            "run_id": str(_ml_run_id),
                                            "symbol": d.get("symbol"),
                                            "source": "L3_ML_ADVISORY",
                                            "profile_id": d.get("profile_id"),
                                            "watchlist_id": str(wl.id),
                                            "model_lane": "L3_PROFILE",
                                            "model_id": ml_result.get("model_id"),
                                            "model_version": ml_result.get("model_version"),
                                            "promotion_gate_status": (
                                                "APPROVED" if ml_result.get("model_id") else None
                                            ),
                                            "win_fast_probability": ml_result.get("win_fast_probability"),
                                            "score_status": ml_result.get("score_status") or (
                                                "OK" if ml_result.get("model_id") else "SKIPPED"
                                            ),
                                            "reason_code": ml_result.get("reason_code"),
                                            "threshold_used": ml_result.get("threshold_used"),
                                            "gate_action": None,
                                            "p_l1_win": ml_result.get("p_l1_win"),
                                            "rank_position": ml_result.get("l1_rank_position"),
                                            "rank_percentile": ml_result.get("l1_rank_percentile"),
                                            "p_l3_profile_win": (
                                                ml_result.get("win_fast_probability")
                                                if ml_result.get("selected_by_l1_ranker")
                                                else None
                                            ),
                                            "l1_ranker_mode": ml_result.get("l1_ranker_mode"),
                                            "selected_by_l1_ranker": ml_result.get("selected_by_l1_ranker"),
                                            "reason_codes": __import__("json").dumps(
                                                [
                                                    code for code in [
                                                        *list(ml_result.get("reason_codes") or []),
                                                        ml_result.get("reason_code"),
                                                        "ML_ADVISORY_FAVORABLE" if ml_result.get("model_approved") else "ML_ADVISORY_UNFAVORABLE",
                                                    ]
                                                    if code
                                                ]
                                            ),
                                            "orchestrator_payload": __import__("json").dumps({
                                                "p_l1_win": ml_result.get("p_l1_win"),
                                                "l1_model_id": ml_result.get("l1_model_id"),
                                                "l1_model_version": ml_result.get("l1_model_version"),
                                                "l1_rank_position": ml_result.get("l1_rank_position"),
                                                "l1_rank_percentile": ml_result.get("l1_rank_percentile"),
                                                "l1_ranker_mode": ml_result.get("l1_ranker_mode"),
                                                "selected_by_l1_ranker": ml_result.get("selected_by_l1_ranker"),
                                                "p_l3_profile_win": ml_result.get("win_fast_probability"),
                                                "l3_model_id": ml_result.get("model_id"),
                                                "l3_model_version": ml_result.get("model_version"),
                                                "threshold_l3": ml_result.get("threshold_used"),
                                                "score_status": ml_result.get("score_status") or (
                                                    "OK" if ml_result.get("model_id") else "SKIPPED"
                                                ),
                                                "gate_action": None,
                                            }),
                                            "features_snapshot": __import__("json").dumps(
                                                ml_result.get("features_snapshot") or {}
                                            ),
                                        },
                                        )
                                        _row = _res.fetchone()
                                        return _row[0] if _row is not None else None
                                except Exception as _rank_exc:
                                    logger.warning(
                                        "[MLOpportunityRanking] insert failed for %s: %s "
                                        "transaction_rolled_back=true watchlist_id=%s "
                                        "profile_id=%s lane=%s reason_code=%s exception_type=%s",
                                        d.get("symbol"), _rank_exc, wl.id,
                                        d.get("profile_id"), "L3_PROFILE",
                                        ml_result.get("reason_code"),
                                        type(_rank_exc).__name__,
                                    )
                                    return None

                            async def _ml_predict_one(d: dict) -> dict:
                                try:
                                    return await _ml_predictor.predict(
                                        metrics=d.get("metrics") or {},
                                        db=db,
                                        symbol=d.get("symbol"),
                                        # decision_id not yet known — ml_predictions
                                        # row written post-persist below.
                                        decision_id=None,
                                        profile_id=d.get("profile_id"),
                                        # Audit P2-5 fix: this gate runs only
                                        # inside the L3 block (effective_level
                                        # == "L3", checked above) — the
                                        # intended lane is always L3_PROFILE.
                                        model_lane="L3_PROFILE",
                                    )
                                except Exception as _exc:
                                    logger.warning(
                                        "[MLGate] predict failed for %s: %s",
                                        d.get("symbol"), _exc,
                                    )
                                    return {
                                        "model_approved": False,
                                        "win_fast_probability": None,
                                        "threshold_used": None,
                                        "model_id": None,
                                        "model_lane": "L3_PROFILE",
                                        "score_status": "ML_EXCEPTION_FAIL_CLOSED",
                                        "reason_code": "ML_EXCEPTION_FAIL_CLOSED",
                                        "reason": str(_exc),
                                    }

                            async def _l1_predict_one(d: dict) -> dict:
                                try:
                                    return await _ml_predictor.predict(
                                        metrics=d.get("metrics") or {},
                                        db=db,
                                        symbol=d.get("symbol"),
                                        decision_id=None,
                                        profile_id=None,
                                        model_lane="L1_SPECTRUM",
                                    )
                                except Exception as _exc:
                                    logger.warning(
                                        "[MLGate] L1 ranker failed for %s: %s",
                                        d.get("symbol"), _exc,
                                    )
                                    return {
                                        "model_approved": False,
                                        "win_fast_probability": None,
                                        "threshold_used": None,
                                        "model_id": None,
                                        "model_version": None,
                                        "model_lane": "L1_SPECTRUM",
                                        "score_status": "SKIPPED",
                                        "reason_code": "L1_MODEL_UNAVAILABLE",
                                        "reason": str(_exc),
                                    }

                            _l1_preds = await asyncio.gather(
                                *[_l1_predict_one(d) for d in _ml_allow_decisions]
                            )
                            _l1_rank_by_symbol = _rank_l1_candidates(
                                list(zip(_ml_allow_decisions, _l1_preds))
                            )
                            _ml_blocked_count = 0
                            for _d in _ml_allow_decisions:
                                _sym = _d.get("symbol")
                                _l1_rank = _l1_rank_by_symbol.get(_sym) or {
                                    "selected": False,
                                    "reason_code": "L1_MODEL_UNAVAILABLE",
                                    "reason_codes": ["L1_MODEL_UNAVAILABLE"],
                                    "selected_by_l1_ranker": False,
                                }
                                if _l1_rank.get("selected"):
                                    _ml = await _ml_predict_one(_d)
                                else:
                                    _ml = {
                                        "model_approved": False,
                                        "win_fast_probability": _l1_rank.get("p_l1_win"),
                                        "threshold_used": _l1_rank.get("threshold_l1"),
                                        "model_id": _l1_rank.get("l1_model_id"),
                                        "model_version": _l1_rank.get("l1_model_version"),
                                        "model_lane": "L1_SPECTRUM",
                                        "score_status": (
                                            "OK" if _l1_rank.get("p_l1_win") is not None else "SKIPPED"
                                        ),
                                        "reason_code": _l1_rank.get("reason_code"),
                                    }
                                _ml.update(_l1_rank)
                                _prob = _ml.get("win_fast_probability")
                                _approved = bool(_ml.get("model_approved", False))
                                # ML is advisory: it never creates or removes technical ALLOW.
                                _ml_rejects = _ml_gate_should_block(_ml)
                                _decision_after_ml = "BLOCK" if _ml_rejects else "ALLOW"
                                _ml["effective_gate_action"] = _decision_after_ml
                                _ranking_id = await _record_ml_opportunity_ranking(_d, _ml)
                                _gate_payload = _ml_gate_audit_payload(
                                    _ml,
                                    decision_before_ml="ALLOW",
                                    decision_after_ml=_decision_after_ml,
                                    model_lane="L3_PROFILE",
                                )
                                _combined_reason_codes = list(dict.fromkeys(
                                    list(_ml.get("reason_codes") or [])
                                    + list(_gate_payload.get("reason_codes") or [])
                                ))
                                _gate_payload["reason_codes"] = _combined_reason_codes
                                _ml_gate_scores[_sym] = {
                                    "probability": _prob,
                                    "approved": _approved,
                                    "threshold": _ml.get("threshold_used"),
                                    "model_id": _ml.get("model_id"),
                                    "model_version": _ml.get("model_version"),
                                    "reason_code": _gate_payload.get("reason_code"),
                                    "reason_codes": _combined_reason_codes,
                                    "score_status": _gate_payload.get("score_status"),
                                    "promotion_gate_status": (
                                        "APPROVED" if _ml.get("model_id") else None
                                    ),
                                    "gate_action": _gate_payload.get("gate_action"),
                                    "gate_payload": _gate_payload,
                                    "orchestrator_payload": {
                                        "p_l1_win": _ml.get("p_l1_win"),
                                        "l1_model_id": _ml.get("l1_model_id"),
                                        "l1_model_version": _ml.get("l1_model_version"),
                                        "l1_rank_position": _ml.get("l1_rank_position"),
                                        "l1_rank_percentile": _ml.get("l1_rank_percentile"),
                                        "l1_ranker_mode": _ml.get("l1_ranker_mode"),
                                        "selected_by_l1_ranker": _ml.get("selected_by_l1_ranker"),
                                        "p_l3_profile_win": _prob,
                                        "l3_model_id": _ml.get("model_id"),
                                        "l3_model_version": _ml.get("model_version"),
                                        "threshold_l3": _ml.get("threshold_used"),
                                        "score_status": _gate_payload.get("score_status"),
                                        "gate_action": _gate_payload.get("gate_action"),
                                        "reason_codes": _combined_reason_codes,
                                        "decision_before_ml": "ALLOW",
                                        "decision_after_ml": _decision_after_ml,
                                        "probability_valid": _prob is not None,
                                        "probability_error": _ml.get("reason") if _gate_payload.get("score_status") == "ML_EXCEPTION_FAIL_CLOSED" else None,
                                        "raw_model_output": _ml.get("raw_model_output"),
                                    },
                                    # Fase 8 lineage — this gate only runs for
                                    # effective_level == "L3", so the lane is
                                    # always L3_PROFILE (see model_lane= above).
                                    "model_lane": _gate_payload.get("model_lane"),
                                    # Fase 6/7 — ML Opportunity Ranking lineage.
                                    "ranking_id": str(_ranking_id) if _ranking_id else None,
                                }
                                _d["ranking_id"] = _ml_gate_scores[_sym]["ranking_id"]
                                _d["model_id"] = _ml.get("model_id")
                                _d["model_version"] = _ml.get("model_version")
                                _d["model_lane"] = _gate_payload.get("model_lane")
                                _d["probability"] = _prob
                                _d["threshold_used"] = _ml.get("threshold_used")
                                _d["score_status"] = _gate_payload.get("score_status")
                                _d["gate_action"] = _gate_payload.get("gate_action")
                                _d["reason_codes"] = _combined_reason_codes
                                _d["orchestrator_payload"] = _ml_gate_scores[_sym]["orchestrator_payload"]
                                _d["ml_gate_enabled"] = False
                                # Embed probability so it reaches decisions_log
                                if isinstance(_d.get("metrics"), dict):
                                    _d["metrics"]["win_fast_probability"] = _prob
                                    _d["metrics"]["ml_threshold"] = _ml.get("threshold_used")
                                    _d["metrics"]["ml_model_id"] = _ml.get("model_id")
                                    _d["metrics"]["ml_model_type"] = "xgboost"
                                    _contract_v3 = _d["metrics"].get(
                                        "l3_authorization_contract_v3"
                                    )
                                    if isinstance(_contract_v3, dict):
                                        from ..services.l3_authorization_contract_v3 import (
                                            attach_ml_advisory,
                                        )
                                        _d["metrics"]["l3_authorization_contract_v3"] = (
                                            attach_ml_advisory(
                                                _contract_v3,
                                                {
                                                    "ml_status": _gate_payload["ml_status"],
                                                    "ml_reason_code": _gate_payload["ml_reason_code"],
                                                    "ml_operational_effect": False,
                                                    "ml_probability": _gate_payload["probability"],
                                                    "ml_model_id": _gate_payload["model_id"],
                                                    "ml_model_version": _gate_payload["model_version"],
                                                    "ml_threshold": _gate_payload["threshold_used"],
                                                    "ml_advisory_decision": _gate_payload["ml_advisory_decision"],
                                                },
                                            )
                                        )
                                _reasons = _d.setdefault("reasons", {})
                                _reasons["ml_advisory"] = _gate_payload["ml_status"]
                                _reasons["model_approved"] = _gate_payload["model_approved"]
                                _reasons["reason_code"] = _gate_payload["reason_code"]
                                _reasons["score_status"] = _gate_payload["score_status"]
                                _reasons["model_lane"] = _gate_payload["model_lane"]
                                _reasons["model_id"] = _gate_payload["model_id"]
                                _reasons["decision_before_ml"] = _gate_payload["decision_before_ml"]
                                _reasons["decision_after_ml"] = _gate_payload["decision_after_ml"]
                                _reasons["fallback_used"] = _gate_payload["fallback_used"]
                                _reasons["fallback_policy"] = _gate_payload["fallback_policy"]
                                _reasons["ml_advisory_payload"] = _gate_payload
                            logger.info(
                                "[MLAdvisory] wl=%s evaluated=%d operational_effect=false",
                                wl.name, len(_ml_allow_decisions),
                            )
                        except Exception as _ml_gate_exc:
                            logger.warning(
                                "[MLAdvisory] evaluation setup failed for wl=%s, "
                                "falling through: %s",
                                wl.name, _ml_gate_exc,
                            )

                # ── L3_VISIBLE diagnostic (TEMP) — remove once root cause confirmed ──
                _allow_count = sum(1 for d in decisions if d.get("decision") == "ALLOW")
                _block_count = sum(1 for d in decisions if d.get("decision") == "BLOCK")
                logger.info(
                    "[L3_DIAG] wl=%s decisions=%d ALLOW=%d BLOCK=%d profile_passed=%d"
                    "%s",
                    wl.name, len(decisions), _allow_count, _block_count, len(profile_passed),
                    " [ML_ADVISORY_ON]" if _ml_gate_enabled else "",
                )

                # ── Opportunity Snapshots — captures every evaluated asset ──
                try:
                    from ..models.opportunity_snapshot import OpportunitySnapshot as _OppSnap
                    _opp_rows = []
                    _opp_prof_id = wl.profile_id
                    for _od in decisions:
                        _feats = (_od.get("metrics") or {}).get("indicators_snapshot") or {}
                        _is_allow = _od.get("decision") == "ALLOW"
                        _opp_rows.append(_OppSnap(
                            user_id=wl.user_id,
                            symbol=_od["symbol"],
                            watchlist_id=wl.id,
                            execution_id=str(execution_id),
                            source="L3_GATE",
                            timeframe=_od.get("timeframe"),
                            price=(_od.get("_asset") or {}).get("price"),
                            features_json=_feats,
                            profiles_evaluated=[_opp_prof_id] if _opp_prof_id else None,
                            profiles_approved=[_opp_prof_id] if (_opp_prof_id and _is_allow) else None,
                            profiles_rejected=[_opp_prof_id] if (_opp_prof_id and not _is_allow) else None,
                            rejection_reasons={"reasons": _od.get("reasons")} if _od.get("reasons") and not _is_allow else None,
                            active_profiles_result_json={"decision": _od.get("decision"), "score": _od.get("score")},
                        ))
                    if _opp_rows:
                        db.add_all(_opp_rows)
                except Exception as _opp_exc:
                    logger.debug("[OpportunitySnapshot] capture failed: %s", _opp_exc)

                signals = [
                    {
                        "symbol": decision["symbol"],
                        "score": decision.get("score", 0),
                        "price": decision["_asset"].get("price", 0),
                        "change_24h": decision["_asset"].get("change_24h", 0),
                        "volume_24h": decision["_asset"].get("volume_24h"),
                        "market_cap": decision["_asset"].get("market_cap"),
                        "analysis_snapshot": decision["_asset"].get("analysis_snapshot") or {},
                        "matched_conditions": decision["_processed"].get("signal", {}).get("matched_conditions", []),
                        # Futures scores — non-None only when is_futures and the robust
                        # scorer produced a score for the symbol.
                        "score_long":          decision["_asset"].get("score_long"),
                        "score_short":         decision["_asset"].get("score_short"),
                        "confidence_score":    decision["_asset"].get("confidence_score"),
                        "futures_direction":   decision["_asset"].get("futures_direction"),
                        "entry_long_blocked":  decision["_asset"].get("entry_long_blocked", False),
                        "entry_short_blocked": decision["_asset"].get("entry_short_blocked", False),
                    }
                    for decision in decisions
                    if decision["decision"] == "ALLOW"
                ]
                normalized_signals = []
                for asset in signals:
                    symbol = asset.get("symbol")
                    if symbol in upstream_symbols:
                        normalized_signals.append(asset)
                    else:
                        _log_pipeline_event(
                            level="L3",
                            execution_id=execution_id,
                            event_type="PIPELINE_VIOLATION",
                            watchlist_id=wl_id,
                            symbol=symbol,
                            reason="persist_not_in_upstream",
                        )
                signals = normalized_signals
                assert {a.get("symbol") for a in signals}.issubset(upstream_symbols)

                current_set = {s["symbol"] for s in signals}
                prior_set = _prior_signals(redis, wl_id)
                new_syms = sorted(current_set - prior_set)

                _save_signals(redis, wl_id, current_set)

                # ── Decision Log deduplication ────────────────────────────
                from ..services.seed_service import DEFAULT_DECISION_LOG as _DL_DEFAULTS
                dl_score_delta = float(_DL_DEFAULTS.get("score_delta_threshold", 5.0))
                dl_direction_logs = bool(_DL_DEFAULTS.get("direction_change_logs", True))
                # Best-effort decision-log config read.  SAVEPOINT-wrapped
                # for the same reason as the score config above (Task #125):
                # a swallowed exception here used to poison the parent tx
                # and cascade into the next _upsert_assets call.
                try:
                    from ..services.config_service import config_service
                    async with db.begin_nested():
                        _dl_cfg = await config_service.get_config(db, "decision_log", wl.user_id)
                    if isinstance(_dl_cfg, dict):
                        dl_score_delta = float(_dl_cfg.get("score_delta_threshold", dl_score_delta))
                        dl_direction_logs = bool(_dl_cfg.get("direction_change_logs", dl_direction_logs))
                except Exception as _dl_cfg_exc:
                    logger.warning(
                        "[PipelineScan] %s: decision_log config read failed (%s) — using defaults",
                        wl.name, _dl_cfg_exc,
                    )

                # Profile attribution for this watchlist's decisions_log rows
                _wl_prof_meta = profile_meta_map.get(wl.profile_id) if wl.profile_id else {}
                _wl_profile_name    = (_wl_prof_meta or {}).get("name")
                _wl_profile_version = (_wl_prof_meta or {}).get("version")
                _wl_profile_version_id = (_wl_prof_meta or {}).get("version_id")

                prior_states = _prior_decision_states(redis, wl_id)
                prior_visibility = _prior_l3_visibility(redis, wl_id)
                _wl_spot_cfg = _current_spot_cfg
                _wl_consolidation_enabled = bool(
                    _wl_spot_cfg.scanner.l3_single_profile_per_symbol_enabled
                )
                _wl_rejected_consolidation_enabled = bool(
                    _wl_spot_cfg.scanner.l3_rejected_single_profile_per_symbol_enabled
                )
                _wl_buy_threshold = None
                _wl_strong_buy_threshold = None
                if (
                    _wl_consolidation_enabled
                    or _wl_rejected_consolidation_enabled
                ):
                    from ..services.l3_trade_consolidation import selection_thresholds

                    _wl_buy_threshold, _wl_strong_buy_threshold = selection_thresholds(
                        profile_config=profile_config,
                        score_config=score_config,
                        spot_buy_threshold=float(
                            _wl_spot_cfg.scanner.buy_threshold_score
                        ),
                        spot_strong_buy_threshold=float(
                            _wl_spot_cfg.scanner.strong_buy_threshold
                        ),
                    )
                new_states: dict = {}
                current_l3_visibility: set = set()
                decisions_to_log: list = []
                # Task #310: deterministic symbol ordering before DB writes
                # (decisions_log INSERT downstream).
                for d in sorted(decisions, key=lambda x: x.get("symbol") or ""):
                    sym = d.get("symbol")
                    prior = prior_states.get(sym)
                    # Warn when recovering a symbol stuck due to ordering bug
                    if prior and prior.get("state") == "ALLOW" and not prior.get("db_confirmed_at"):
                        logger.warning(
                            "[Decision] Recovering unconfirmed ALLOW state for %s in watchlist %s",
                            sym, wl_id,
                        )
                    should_log, event_type = _should_log_decision(
                        d, prior,
                        score_delta_threshold=dl_score_delta,
                        direction_change_logs=dl_direction_logs,
                    )
                    # L3_VISIBLE is edge-triggered. The contract audit below
                    # can still persist a fresh evaluation for a stable ALLOW.
                    if d.get("decision") == "ALLOW":
                        current_l3_visibility.add(sym)
                        if not should_log and sym not in prior_visibility:
                            should_log = True
                            event_type = "L3_VISIBLE"
                        # Consolidation ranks every eligible profile in the
                        # current scan/candle.  The legacy decision log is
                        # edge-triggered, so a stable ALLOW would otherwise
                        # disappear from the candidate set and bias the
                        # winner toward profiles whose state just changed.
                        should_log, event_type = (
                            _ensure_l3_consolidation_candidate_logged(
                                d,
                                enabled=_wl_consolidation_enabled,
                                should_log=should_log,
                                event_type=event_type,
                            )
                        )
                    _contract_v3 = (d.get("metrics") or {}).get(
                        "l3_authorization_contract_v3"
                    )
                    _contract_shadow_eligible = contract_authorizes_shadow_capture(
                        _contract_v3,
                        legacy_decision=d.get("decision"),
                    )
                    # L3_STABLE_ALLOW_SHADOW_ROUTE: audit dedup is not capture
                    # authority. Every persisted eligible evaluation needs an
                    # outbox route, including stable ALLOW audits forced below.
                    # The consumer reconciles an existing active Shadow; the
                    # persistence boundary still rejects invalid/expired L3.
                    d["_shadow_creation_required"] = bool(
                        _contract_shadow_eligible
                        and not _wl_consolidation_enabled
                    )
                    d["_consolidation_required"] = bool(
                        _contract_shadow_eligible
                        and _wl_consolidation_enabled
                    )
                    d["_scan_run_id"] = execution_id
                    d["_consolidation_rule_version"] = (
                        _wl_spot_cfg.scanner.l3_profile_consolidation_rule_version
                    )
                    d["_buy_threshold"] = _wl_buy_threshold
                    d["_strong_buy_threshold"] = _wl_strong_buy_threshold
                    if (
                        isinstance(_contract_v3, dict)
                        and _contract_v3.get("mode") == "SHADOW"
                    ):
                        # V3 rollout audits every L3 evaluation, not only a
                        # visibility edge. This is the DecisionLog boundary
                        # that is atomically paired with its outbox event.
                        should_log = True
                        if event_type != "L3_CONSOLIDATION_CANDIDATE":
                            event_type = "L3_CONTRACT_V3_SHADOW_EVALUATED"
                    if _ml_gate_enabled and sym in _ml_gate_scores:
                        should_log = True
                        event_type = "ML_ADVISORY_EVALUATED"
                    new_states[sym] = {
                        "state": d.get("decision"),
                        "score": d.get("score"),
                        "direction": d.get("direction"),
                        "saved_at": datetime.now(timezone.utc).isoformat(),
                        # Preserve db_confirmed_at from prior for filtered symbols
                        "db_confirmed_at": prior.get("db_confirmed_at") if prior else None,
                    }
                    if should_log:
                        d["event_type"] = event_type
                        if event_type == "SIGNAL_LOST":
                            _sections = d.setdefault("reasons", {}).setdefault(
                                "_sections", {}
                            )
                            _sections["state_transition"] = {
                                "status": "BLOCK",
                                "reason_codes": ["SIGNAL_LOST"],
                                "previous_state": "ALLOW",
                                "current_state": "BLOCK",
                            }
                        d["_profile_id"]      = wl.profile_id
                        d["_profile_name"]    = _wl_profile_name
                        d["_profile_version"] = _wl_profile_version
                        d["_watchlist_id"] = str(wl.id)
                        d["_watchlist_name"] = wl.name
                        d["_watchlist_level"] = wl.level
                        d["_source_watchlist_id"] = (
                            str(wl.source_watchlist_id)
                            if wl.source_watchlist_id else None
                        )
                        d["_rules_snapshot"] = profile_config
                        decisions_to_log.append(d)
                # ── L3_VISIBLE diagnostic (TEMP) — remove once root cause confirmed ──
                _event_breakdown: dict = {}
                for _d in decisions_to_log:
                    _et = _d.get("event_type") or "?"
                    _event_breakdown[_et] = _event_breakdown.get(_et, 0) + 1
                logger.info(
                    "[L3_DIAG] wl=%s decisions_to_log=%d prior_visibility=%d current_visibility=%d events=%s",
                    wl.name, len(decisions_to_log),
                    len(prior_visibility), len(current_l3_visibility),
                    _event_breakdown or "{}",
                )
                # ─────────────────────────────────────────────────────────
                # IMPORTANT: persist to DB FIRST, then update Redis.
                # If DB fails, Redis must NOT advance — otherwise the symbol
                # gets stuck as ALLOW with no DB record and is silently
                # filtered forever (ordering bug, Task #109).
                #
                # The decision log INSERT is wrapped in a SAVEPOINT so that
                # a DB-level failure (e.g. missing columns from migration 026)
                # only rolls back the savepoint and leaves the parent session
                # healthy for _upsert_assets / _update_last_scanned below.
                decision_payloads = []
                try:
                    async with db.begin_nested():
                        decision_payloads = await _persist_decision_logs(db, wl.user_id, decisions_to_log)
                        if _ml_gate_enabled and _ml_gate_scores and decision_payloads:
                            from sqlalchemy import text as _ml_link_text
                            for _p in decision_payloads:
                                _psym = _p.get("symbol")
                                _pid = _p.get("id")
                                _pgate = _ml_gate_scores.get(_psym)
                                _ranking_id = (_pgate or {}).get("ranking_id")
                                if not _pid or not _ranking_id:
                                    continue
                                await db.execute(
                                    _ml_link_text("""
                                        UPDATE ml_opportunity_rankings
                                           SET decision_id = :decision_id
                                         WHERE id = CAST(:ranking_id AS UUID)
                                           AND decision_id IS NULL
                                    """),
                                    {
                                        "decision_id": _pid,
                                        "ranking_id": _ranking_id,
                                    },
                                )
                        # Stamp db_confirmed_at on each successfully persisted symbol
                        if decisions_to_log:
                            _confirmed_at = datetime.now(timezone.utc).isoformat()
                            for _d in decisions_to_log:
                                _sym = _d.get("symbol")
                                if _sym in new_states:
                                    new_states[_sym]["db_confirmed_at"] = _confirmed_at
                except Exception as _dl_exc:
                    logger.error(
                        "FATAL: Decision persistence failed for watchlist %s: %s "
                        "— verify migration 026 (direction/event_type columns) is applied",
                        wl_id, _dl_exc, exc_info=True
                    )
                    # CRITICAL: Re-raise exception to prevent silent failure
                    raise RuntimeError(
                        f"Decision persistence failed for watchlist {wl_id}: {_dl_exc}"
                    ) from _dl_exc
                _save_decision_states(redis, wl_id, new_states)
                # Refresh visibility sets AFTER successful DB write — same
                # ordering invariant as decision_states (Task #109): Redis
                # must never advance ahead of the DB or symbols get stuck
                # without a log row in the current presence cycle.
                _save_l3_visibility(redis, wl_id, current_l3_visibility)
                await _upsert_assets(db, wl_id, signals, filters_json, execution_id=execution_id)
                await _update_last_scanned(db, wl_id)

                if decision_payloads:
                    from ..services.mtf_live_jobs import publish_after_commit
                    await publish_after_commit(db, wl.user_id)
                    from ..services.realtime_bridge import publish_decision_event
                    for payload in decision_payloads:
                        publish_decision_event(payload)

                    # S0.1 (2026-09-17 shadow-trade collapse fix): a DIRECT
                    # event (single profile, no rival candidates) has no
                    # reason to wait for the rest of this scan's watchlists
                    # -- unlike a CONSOLIDATE event, which genuinely needs
                    # every contributing watchlist's candidate before a
                    # winner can be picked (left to the scan-end batch call
                    # below, unchanged). DecisionLog + contract + outbox
                    # were just committed by _update_last_scanned above, so
                    # it is now safe to process. Best-effort: any failure
                    # here is retried by the scan-end batch call or by
                    # beat's periodic recovery, exactly like before this fix.
                    _direct_event_ids = [
                        payload["_outbox_event_id"] for payload in decision_payloads
                        if payload.get("_outbox_event_type") == "CREATE_SHADOW_IF_ALLOWED"
                    ]
                    if _direct_event_ids:
                        try:
                            from ..services.l3_authorization_outbox_service import (
                                _process_direct as _l3_process_direct_now,
                            )

                            for _event_id in _direct_event_ids:
                                await _l3_process_direct_now(_event_id)
                        except Exception:
                            logger.exception(
                                "[L3_OUTBOX_V3] immediate post-commit processing failed "
                                "wl=%s; events remain retryable via scan-end batch/beat",
                                wl.name,
                            )

                    # Consolidated (multi-candidate) events are intentionally
                    # NOT processed here. DecisionLog + contract + outbox
                    # were committed by _update_last_scanned; the scan-end
                    # outbox consumer below owns all consolidated shadow
                    # writes once every contributing watchlist has run.

                    # ── Shadow Bypass Score Gate ──────────────────────────────────────
                    # SHADOW_BYPASS_SCORE_GATE=true: passa os assets rejeitados pelo
                    # min_alpha_score gate pelo _evaluate_l3_decisions completo e cria
                    # shadow trades para os que seriam ALLOW.
                    #
                    # Objetivo: medir se assets de baixo score teriam bom desempenho
                    # caso o gate fosse removido — sem expor capital real.
                    #
                    # Garantias:
                    # * Nunca adiciona à lista `signals` → zero risco de trade real.
                    # * Persiste em decisions_log com metrics.bypass_score_gate=True
                    #   para rastreabilidade e filtro em analytics.
                    # * Qualquer falha é suprimida (não bloqueia o pipeline).
                    import os as _bypass_os
                    _bypass_shadow_enabled = (
                        _bypass_os.getenv("SHADOW_BYPASS_SCORE_GATE", "false").lower() == "true"
                    )
                    if _bypass_shadow_enabled and _gate_rejected:
                        try:
                            _bypass_decisions = await _evaluate_l3_decisions(
                                _gate_rejected,
                                profile_config,
                                level,
                                score_config=score_config,
                                db=db,
                                user_id=wl.user_id,
                                pool_id=wl.source_pool_id,
                                watchlist_id=wl.id,
                                profile_id=wl.profile_id,
                                profile_name=_capture_profile_name,
                                profile_version=_capture_prof_meta.get("version"),
                                watchlist_name=wl.name,
                                watchlist_level=wl.level,
                                source_watchlist_id=wl.source_watchlist_id,
                            )
                            _bypass_allow = [
                                d for d in _bypass_decisions
                                if d.get("decision") == "ALLOW"
                            ]
                            if _bypass_allow:
                                for _bd in _bypass_allow:
                                    _bm = _bd.get("metrics") or {}
                                    _bm["bypass_score_gate"] = True
                                    _bm["bypass_score_value"] = float(
                                        _bd.get("score") or 0
                                    )
                                    _bd["metrics"] = _bm
                                    _bc = _bm.get(
                                        "l3_authorization_contract_v3"
                                    ) or {}
                                    _bypass_contract_allows = contract_authorizes_shadow_capture(
                                        _bc,
                                        legacy_decision=_bd.get("decision"),
                                    )
                                    _bd["_shadow_creation_required"] = bool(
                                        _bypass_contract_allows
                                        and not _wl_consolidation_enabled
                                    )
                                    _bd["_consolidation_required"] = bool(
                                        _bypass_contract_allows
                                        and _wl_consolidation_enabled
                                    )
                                    _bd["_scan_run_id"] = execution_id
                                    _bd["_consolidation_rule_version"] = (
                                        _wl_spot_cfg.scanner.l3_profile_consolidation_rule_version
                                    )
                                    _bd["_buy_threshold"] = _wl_buy_threshold
                                    _bd["_strong_buy_threshold"] = (
                                        _wl_strong_buy_threshold
                                    )
                                    _bd["_profile_id"] = wl.profile_id
                                    _bd["_profile_name"] = _wl_profile_name
                                    _bd["_profile_version"] = _wl_profile_version
                                _bypass_payloads: list = []
                                try:
                                    async with db.begin_nested():
                                        _bypass_payloads = await _persist_decision_logs(
                                            db, wl.user_id, _bypass_allow
                                        )
                                    await db.commit()
                                except Exception as _bp_persist_exc:
                                    logger.warning(
                                        "[BypassShadow] persist failed wl=%s: %s",
                                        wl.name, _bp_persist_exc,
                                    )
                                _bypass_ids = [
                                    p["id"] for p in _bypass_payloads if p.get("id")
                                ]
                                if _bypass_ids:
                                    logger.info(
                                        "[BypassShadow] wl=%s: %d score-bypassed"
                                        " → %d L3-ALLOW → %d outbox events",
                                        wl.name,
                                        len(_gate_rejected),
                                        len(_bypass_allow),
                                        len(_bypass_ids),
                                    )
                            else:
                                logger.info(
                                    "[BypassShadow] wl=%s: %d score-bypassed"
                                    " → 0 L3-ALLOW (todos falhariam L3 de qualquer forma)",
                                    wl.name, len(_gate_rejected),
                                )
                        except Exception as _bypass_exc:
                            logger.warning(
                                "[BypassShadow] wl=%s falhou (non-blocking): %s",
                                wl.name, _bypass_exc,
                            )

                async def _run_l3_auxiliary() -> None:
                    async with AsyncSessionLocal() as db:
                        # ML Gate — write ml_predictions rows now that we have decision IDs.
                        # Only fires when ML gate was active AND produced scores.
                        if decision_payloads and _ml_gate_enabled and _ml_gate_scores:
                            try:
                                from sqlalchemy import text as _sql_text
                                _ml_pred_rows = []
                                for _p in decision_payloads:
                                    _pid = _p.get("id")
                                    _psym = _p.get("symbol")
                                    _pgate = _ml_gate_scores.get(_psym)
                                    if not _pid or not _psym or not _pgate:
                                        continue
                                    _ml_pred_rows.append({
                                        "model_id": _pgate.get("model_id"),
                                        "decision_id": _pid,
                                        "symbol": _psym,
                                        "probability": _pgate.get("probability"),
                                        "approved": bool(_pgate.get("approved", False)),
                                        "threshold": _pgate.get("threshold"),
                                        "model_lane": _pgate.get("model_lane"),
                                        "reason_code": _pgate.get("reason_code"),
                                        "score_status": _pgate.get("score_status"),
                                        "promotion_gate_status": _pgate.get("promotion_gate_status"),
                                        "gate_payload": _pgate.get("gate_payload") or {},
                                    })
                                if _ml_pred_rows:
                                    async with db.begin_nested():
                                        await db.execute(
                                            _sql_text("""
                                                INSERT INTO ml_predictions
                                                    (model_id, decision_id, symbol,
                                                     win_fast_probability, model_approved,
                                                     threshold_used, model_lane, reason_code,
                                                     score_status, promotion_gate_status,
                                                     gate_payload)
                                                SELECT
                                                    CAST(NULLIF(r.model_id, '') AS UUID),
                                                    r.decision_id,
                                                    r.symbol,
                                                    r.probability,
                                                    r.approved,
                                                    r.threshold,
                                                    r.model_lane,
                                                    r.reason_code,
                                                    r.score_status,
                                                    r.promotion_gate_status,
                                                    r.gate_payload
                                                FROM jsonb_to_recordset(CAST(:rows AS jsonb))
                                                    AS r(model_id text, decision_id int,
                                                         symbol text, probability float,
                                                         approved bool, threshold float,
                                                         model_lane text, reason_code text,
                                                         score_status text,
                                                         promotion_gate_status text,
                                                         gate_payload jsonb)
                                                ON CONFLICT DO NOTHING
                                            """),
                                            {"rows": __import__("json").dumps(_ml_pred_rows)},
                                        )
                                    await db.commit()
                                    logger.info(
                                        "[MLGate] logged %d ml_predictions rows for wl=%s",
                                        len(_ml_pred_rows), wl.name,
                                    )
                            except Exception as _ml_log_exc:
                                logger.warning(
                                    "[MLGate] ml_predictions write failed for wl=%s: %s",
                                    wl.name, _ml_log_exc,
                                )

                        # ── L3_REJECTED shadows — fora de if decision_payloads ────────────────
                        # Captura TODOS os ativos que chegam ao L3 mas não recebem ALLOW:
                        # 1. Ativos que passaram os filtros do profile mas foram bloqueados
                        #    pelas entry_triggers (decisions com decision=BLOCK).
                        # 2. Ativos que foram rejeitados pelos filtros do profile antes de
                        #    chegar ao _evaluate_l3_decisions (profile_passed=0 quando mercado
                        #    não satisfaz condições de momentum/tendência dos filtros L3).
                        # Sem incluir (2), L3_REJECTED fica sistematicamente vazio sempre que
                        # o mercado não satisfaz os filtros — perdendo todos os dados ML.
                        _allowed_syms_l3 = {
                            d.get("symbol") for d in decisions if d.get("decision") == "ALLOW"
                        }
                        _all_block_decisions = [
                            d for d in decisions if d.get("decision") == "BLOCK"
                        ]
                        # Ativos rejeitados pelo filtro do profile (nunca entraram em decisions)
                        _decided_syms = {d.get("symbol") for d in decisions}
                        _filter_rejected_block = []
                        for _fa in assets:
                            _fsym = _fa.get("symbol")
                            if not _fsym or _fsym in _allowed_syms_l3 or _fsym in _decided_syms:
                                continue
                            _find = dict(_fa.get("indicators") or {})
                            for _ctx_key in _DECISION_CONTEXT_SNAPSHOT_FIELDS:
                                if _ctx_key in _fa and _fa.get(_ctx_key) is not None:
                                    _find[_ctx_key] = _fa.get(_ctx_key)
                            _filter_rejected_block.append({
                                "symbol": _fsym,
                                "strategy": level,
                                "decision": "BLOCK",
                                "score": _fa.get("_score") or _fa.get("alpha_score") or 0,
                                "direction": (
                                    _fa.get("futures_direction")
                                    or ("NEUTRAL" if _fa.get("is_futures") else "SPOT")
                                ),
                                "reasons": [{"reason": "profile_filter_rejected", "stage": "L3"}],
                                "metrics": {
                                    "indicators_snapshot": {
                                        k: {"value": v}
                                        for k, v in _find.items()
                                        if v is not None
                                    },
                                    "source": "l3_filter_rejected",
                                },
                                "_asset": _fa,
                            })
                        _all_block_candidates = _all_block_decisions + _filter_rejected_block
                        if (
                            _all_block_candidates
                            and await _watchlist_profile_is_active(db, wl_id, lock_for_write=False)
                        ):
                            try:
                                if _wl_rejected_consolidation_enabled:
                                    from ..services.l3_rejected_trade_consolidation import (
                                        rejected_candidate_from_decision,
                                    )

                                    for _rejected_decision in _all_block_candidates:
                                        l3_rejected_consolidation_candidates.append(
                                            rejected_candidate_from_decision(
                                                user_id=wl.user_id,
                                                decision=_rejected_decision,
                                                observed_at=scan_started_at,
                                                buy_threshold=float(_wl_buy_threshold),
                                                strong_buy_threshold=float(
                                                    _wl_strong_buy_threshold
                                                ),
                                                watchlist_id=str(wl.id),
                                                watchlist_name=wl.name,
                                                watchlist_level=wl.level,
                                                source_watchlist_id=(
                                                    str(wl.source_watchlist_id)
                                                    if wl.source_watchlist_id
                                                    else None
                                                ),
                                                profile_id=wl.profile_id,
                                                profile_name=_wl_profile_name,
                                                profile_version=_wl_profile_version,
                                                profile_version_id=_wl_profile_version_id,
                                                rules_snapshot=profile_config,
                                                rule_version=(
                                                    _wl_spot_cfg.scanner.
                                                    l3_profile_consolidation_rule_version
                                                ),
                                            )
                                        )
                                else:
                                    from ..services.shadow_trade_service import (
                                        create_l3_rejected_inline_shadows,
                                    )
                                    await create_l3_rejected_inline_shadows(
                                        user_id=wl.user_id,
                                        decisions=_all_block_candidates,
                                        execution_id=str(execution_id),
                                        promotion_at=datetime.now(timezone.utc),
                                        watchlist_id=str(wl.id),
                                        watchlist_name=wl.name,
                                        watchlist_level=wl.level,
                                        source_watchlist_id=str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
                                        profile_id=str(wl.profile_id) if wl.profile_id else None,
                                        profile_name=_wl_profile_name,
                                        profile_version=_wl_profile_version,
                                        rules_snapshot=profile_config,
                                    )
                            except Exception as _l3rej_exc:
                                logger.warning(
                                    "[PipelineScan] L3_REJECTED capture failed (%s)"
                                    " — L3 stream unaffected",
                                    _l3rej_exc,
                                )

                        # ── L3_SIMULATED shadows — fora de if decision_payloads ───────────────
                        # Controlado por ML config: shadow_capture_l3_simulated_enabled.
                        if decisions and await _watchlist_profile_is_active(db, wl_id, lock_for_write=False):
                            try:
                                from ..services.shadow_trade_service import (
                                    create_l3_simulated_shadows,
                                )
                                await create_l3_simulated_shadows(
                                    user_id=wl.user_id,
                                    decisions=decisions,
                                    execution_id=str(execution_id),
                                    promotion_at=datetime.now(timezone.utc),
                                    watchlist_id=str(wl.id),
                                    watchlist_name=wl.name,
                                    watchlist_level=wl.level,
                                    source_watchlist_id=str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
                                    profile_id=str(wl.profile_id) if wl.profile_id else None,
                                    profile_name=_wl_profile_name,
                                    profile_version=_wl_profile_version,
                                    rules_snapshot=profile_config,
                                )
                            except Exception as _l3sim_exc:
                                logger.warning(
                                    "[PipelineScan] L3_SIMULATED capture failed (%s)"
                                    " — L3 stream unaffected",
                                    _l3sim_exc,
                                )

                        # ── Strategy Lab: evaluate all active lab profiles against L3 assets ──
                        # Piggybacks on any L3 scan — no separate watchlist per profile needed.
                        # Each lab profile independently re-evaluates the L2-approved asset pool
                        # with its own rules. Live order flow injection is skipped for speed
                        # (lab runs on the same cached snapshot as the main L3 evaluation).
                        try:
                            import json as _json
                            _lab_rows = (await db.execute(
                                text("""
                                    SELECT id, name, config, updated_at
                                    FROM profiles
                                    WHERE is_active = true
                                      AND user_id = :uid
                                      AND name LIKE 'L3!_%' ESCAPE '!'
                                    LIMIT 50
                                """),
                                {"uid": str(wl.user_id)},
                            )).fetchall()
                            logger.info(
                                "[StrategyLab] wl=%s assets=%d lab_profiles=%d",
                                wl.name, len(assets), len(_lab_rows),
                            )
                            if _lab_rows and assets:
                                from ..services.shadow_trade_service import (
                                    create_strategy_lab_shadows as _create_lab_allow,
                                    create_strategy_lab_rejected_shadows as _create_lab_rejected,
                                )
                                _lab_assets_by_sym = {a["symbol"]: a for a in assets}
                                for _lp in _lab_rows:
                                    try:
                                        # asyncpg returns JSONB as a string from text() queries
                                        _raw_cfg = _lp.config
                                        _lp_cfg = (
                                            _json.loads(_raw_cfg)
                                            if isinstance(_raw_cfg, str)
                                            else (_raw_cfg or {})
                                        ) or {}
                                        _lp_cfg = merge_profile_runtime_block_config(
                                            _lp_cfg,
                                            _block_cfg,
                                            profile_id=_lp.id,
                                        )
                                        _lp_passed, _ = evaluate_rejections(
                                            assets,
                                            profile_config=_lp_cfg,
                                            stage="L3",
                                            profile_id=str(_lp.id),
                                        )
                                        _lp_decs = await _evaluate_l3_decisions(
                                            _lp_passed,
                                            _lp_cfg,
                                            level,
                                        )
                                        _lp_allow = [d for d in _lp_decs if d.get("decision") == "ALLOW"]
                                        _lp_block = [d for d in _lp_decs if d.get("decision") == "BLOCK"]
                                        logger.info(
                                            "[StrategyLab] %s → passed=%d ALLOW=%d BLOCK=%d",
                                            _lp.name, len(_lp_passed), len(_lp_allow), len(_lp_block),
                                        )
                                        if _lp_allow:
                                            await _create_lab_allow(
                                                user_id=wl.user_id,
                                                profile_id=_lp.id,
                                                profile_version=_lp.updated_at,
                                                profile_name=_lp.name,
                                                strategy_type="L3_STRATEGY_LAB",
                                                rules_snapshot=_lp_cfg,
                                                allow_decisions=_lp_allow,
                                                assets_by_symbol=_lab_assets_by_sym,
                                                execution_id=str(execution_id),
                                                promotion_at=datetime.now(timezone.utc),
                                                db=db,
                                                watchlist_id=str(wl.id),
                                                watchlist_name=wl.name,
                                                watchlist_level=wl.level,
                                                source_watchlist_id=str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
                                            )
                                        if _lp_block:
                                            await _create_lab_rejected(
                                                user_id=wl.user_id,
                                                profile_id=_lp.id,
                                                profile_version=_lp.updated_at,
                                                profile_name=_lp.name,
                                                strategy_type="L3_STRATEGY_LAB",
                                                rules_snapshot=_lp_cfg,
                                                block_decisions=_lp_block,
                                                assets_by_symbol=_lab_assets_by_sym,
                                                execution_id=str(execution_id),
                                                promotion_at=datetime.now(timezone.utc),
                                                db=db,
                                                watchlist_id=str(wl.id),
                                                watchlist_name=wl.name,
                                                watchlist_level=wl.level,
                                                source_watchlist_id=str(wl.source_watchlist_id) if wl.source_watchlist_id else None,
                                            )
                                    except Exception as _lp_exc:
                                        logger.warning(
                                            "[StrategyLab] profile %s failed: %s",
                                            _lp.name, _lp_exc,
                                        )
                        except Exception as _lab_exc:
                            logger.warning(
                                "[StrategyLab] multi-profile evaluation failed wl=%s: %s",
                                wl.name, _lab_exc,
                            )

                        if new_syms:
                            stats["new_signals"] += len(new_syms)
                            await _broadcast_pipeline_update(
                                watchlist_id=wl_id,
                                watchlist_name=wl.name,
                                level="L3",
                                new_symbols=new_syms,
                                all_signals=signals,
                            )

                        await db.commit()

                l3_auxiliary_jobs.append(WatchlistAuxiliaryWork(
                    watchlist_name=wl.name,
                    timeout_seconds=float(
                        _wl_spot_cfg.scanner.l3_watchlist_processing_timeout_seconds
                        or 60.0
                    ),
                    run=_run_l3_auxiliary,
                ))

        async def _run_one_watchlist_safely(wl, semaphore: asyncio.Semaphore) -> None:
            _wl_spot_cfg = spot_engine_config_map.get(
                wl.user_id, SpotEngineConfig()
            )
            _wl_timeout_s = float(
                _wl_spot_cfg.scanner.l3_watchlist_processing_timeout_seconds
                or 60.0
            )
            async with semaphore:
                try:
                    await asyncio.wait_for(
                        _process_one_watchlist(wl), timeout=_wl_timeout_s
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "[PipelineScan] watchlist %s (%s) timed out after "
                        "%.0fs — skipping for this cycle; its own session "
                        "is isolated and does not affect other watchlists",
                        wl.name, wl.id, _wl_timeout_s,
                    )
                    stats["errors"] += 1
                except Exception as exc:
                    logger.exception("[PipelineScan] Error processing watchlist %s: %s", wl.name, exc)
                    stats["errors"] += 1

        async def _run_stage_watchlists(stage: str) -> None:
            # 2026-09-18 (part 2 of the shadow-trade collapse fix): watchlists
            # within a stage are independent of one another (each filters its
            # own universe from already-materialized DB/Redis state) and each
            # already runs on its own isolated DB session (#167), so running
            # them concurrently is safe. Sequential processing of the L3
            # stage's ~13 watchlists was the actual bottleneck behind
            # consolidation candidates still expiring after #174 moved WHEN
            # consolidation runs but could not fix HOW LONG the L3 stage
            # itself took (observed 46-254s total, one watchlist at a time).
            # Stage order itself (POOL -> L1 -> L2 -> L3 -> custom) is left
            # sequential, since later stages may read state a prior stage's
            # watchlists just wrote.
            watchlists = stage_buckets.get(stage, [])
            if not watchlists:
                return
            max_concurrency = min(
                int(
                    spot_engine_config_map.get(
                        wl.user_id, SpotEngineConfig()
                    ).scanner.l3_watchlist_max_concurrency
                    or 8
                )
                for wl in watchlists
            )
            semaphore = asyncio.Semaphore(max(1, max_concurrency))
            await asyncio.gather(
                *(_run_one_watchlist_safely(wl, semaphore) for wl in watchlists)
            )

        for stage in _PIPELINE_EXECUTION_ORDER:
            await _run_stage_watchlists(stage)

        # S0.1-consolidation (2026-09-18 shadow-trade collapse fix, part 2):
        # every CONSOLIDATE_SHADOW_IF_ALLOWED candidate for this scan comes
        # from an L3-stage watchlist -- "custom" watchlists never author L3
        # authorization contracts. Consolidating here, right after the L3
        # stage's own watchlists finish, means a multi-profile candidate no
        # longer also waits on "custom" watchlists plus L3-rejected
        # consolidation plus the integrity check below, none of which can
        # ever contribute a rival candidate for it. The direct-event fix
        # (#173) already processes single-profile candidates immediately
        # per watchlist; this is the same idea for the multi-profile case,
        # bounded by what genuinely must be waited for (every L3 watchlist
        # in *this* scan) rather than the whole remaining scan tail.
        # Best-effort: the unchanged scan-end call below (and beat's
        # periodic recovery) still catches anything left PENDING/RETRY.
        try:
            from ..services.l3_authorization_outbox_service import (
                process_l3_authorization_outbox as _l3_process_outbox_after_l3_stage,
            )

            stats["l3_authorization_outbox_after_l3_stage"] = (
                await _l3_process_outbox_after_l3_stage(
                    batch_size=1000, scan_run_id=execution_id
                )
            )
        except Exception:
            logger.exception(
                "[L3_OUTBOX_V3] post-L3-stage consolidation failed scan_run_id=%s; "
                "events remain retryable via the scan-end batch call/beat",
                execution_id,
            )
            stats["errors"] += 1

        # Every L3 decision transaction has finished and the complete rival
        # candidate set has been drained. Diagnostic capture must never delay
        # that boundary or hold locks needed by canonical Shadow writers.
        if l3_auxiliary_jobs:
            stats["l3_auxiliary"] = await run_watchlist_auxiliary_work(
                l3_auxiliary_jobs,
                max_concurrency=min(
                    int(spot_engine_config_map.get(
                        wl.user_id, SpotEngineConfig()
                    ).scanner.l3_watchlist_max_concurrency or 8)
                    for wl in stage_buckets.get("L3", [])
                ),
            )
            stats["errors"] += (
                stats["l3_auxiliary"]["failed"]
                + stats["l3_auxiliary"]["timed_out"]
            )

        await _run_stage_watchlists("custom")

        if l3_rejected_consolidation_candidates:
            try:
                from ..services.l3_rejected_trade_consolidation import (
                    consolidate_l3_rejected_candidates,
                )

                _rejected_results = await consolidate_l3_rejected_candidates(
                    l3_rejected_consolidation_candidates,
                    scan_run_id=execution_id,
                )
                stats["l3_rejected_consolidation"] = [
                    {
                        "event_id": result.event_id,
                        "symbol": result.symbol,
                        "direction": result.direction,
                        "decision": result.decision,
                        "reason_code": result.reason_code,
                        "winner_profile_id": result.winner_profile_id,
                        "trade_id": result.trade_id,
                        "candidate_count": result.candidate_count,
                        "suppressed_count": result.suppressed_count,
                    }
                    for result in _rejected_results
                ]
            except Exception:
                logger.exception(
                    "[L3_REJECTED_CONSOLIDATION] post-watchlist processing failed "
                    "scan_run_id=%s; rejected lane only",
                    execution_id,
                )
                stats["errors"] += 1

        # The explicit scan_run_id means every watchlist candidate for this
        # run has already reached the committed outbox before consolidation.
        # A crash before this call leaves the same events retryable by beat.
        try:
            from ..services.l3_authorization_outbox_service import (
                process_l3_authorization_outbox,
            )

            stats["l3_authorization_outbox"] = (
                await process_l3_authorization_outbox(
                    batch_size=1000, scan_run_id=execution_id
                )
            )
        except Exception:
            logger.exception(
                "[L3_OUTBOX_V3] inline post-commit processing failed scan_run_id=%s; "
                "events remain retryable",
                execution_id,
            )
            stats["errors"] += 1

        # Run the integrity check on a *fresh* session.  Defense-in-depth: even
        # if the per-watchlist loop accidentally leaks an aborted-tx state into
        # the loop session, a brand-new session for integrity guarantees the
        # final SELECT/UPDATE pair won't see InFailedSQLTransactionError
        # (Task #125).
        async with AsyncSessionLocal() as integrity_db:
            stats["integrity"] = await validate_pipeline_integrity(
                integrity_db,
                wl_rows=wl_snapshots,
                profile_config_map=profile_config_map,
                execution_id=execution_id,
            )

    logger.info(
        "[PipelineScan] Done — watchlists=%d  new_signals=%d  errors=%d",
        stats["watchlists"], stats["new_signals"], stats["errors"],
    )
    return stats


# ─── Celery task ──────────────────────────────────────────────────────────────

@celery_app.task(name="app.tasks.pipeline_scan.scan", bind=True, max_retries=0)
def scan(self):
    """Periodic pipeline scan — L1 filter → L2 ranking → L3 signals (5 min)."""
    logger.info("[PipelineScan] Starting pipeline scan…")
    try:
        result = _run_async(_run_pipeline_scan())
        logger.info("[PipelineScan] Result: %s", result)
        return result
    except Exception as exc:
        logger.exception("[PipelineScan] Fatal error: %s", exc)
        raise


def _profile_refresh_due(rows, *, now):
    """Use the saved account cadence, never a synthesized trading-policy default."""
    import math

    for row in rows:
        scanner = (row.config_json or {}).get("scanner") or {}
        interval = scanner.get("scan_interval_seconds")
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            continue
        if not math.isfinite(interval) or interval <= 0:
            continue
        last = row.last_scanned_at
        if last is None or (now - last).total_seconds() >= interval:
            return True
    return False


async def _refresh_due_profiles():
    # L3_CONFIGURED_REFRESH: closed-candle publication is not frequent enough
    # to keep the live book predicates current. Poll the saved scanner cadence
    # on the SAME serial queue, reusing the complete canonical scan and gates.
    # Do not turn a read-only UI request into an evaluator, or extend book TTLs.
    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    from ..models.pipeline_watchlist import PipelineWatchlist
    from ..models.profile import Profile
    from sqlalchemy import select

    async with CeleryAsyncSessionLocal() as db:
        rows = (await db.execute(
            select(PipelineWatchlist.last_scanned_at, ConfigProfile.config_json)
            .join(Profile, Profile.id == PipelineWatchlist.profile_id)
            .join(ConfigProfile, ConfigProfile.user_id == PipelineWatchlist.user_id)
            .where(
                PipelineWatchlist.level == "L3",
                PipelineWatchlist.market_mode == "spot",
                PipelineWatchlist.auto_refresh.is_(True),
                Profile.is_active.is_(True),
                Profile.user_id == PipelineWatchlist.user_id,
                ConfigProfile.config_type == "spot_engine",
                ConfigProfile.is_active.is_(True),
                ConfigProfile.pool_id.is_(None),
            )
        )).all()
    if not _profile_refresh_due(rows, now=datetime.now(timezone.utc)):
        return {"refresh_due": False}
    return {"refresh_due": True, **await _run_pipeline_scan()}


@celery_app.task(name="app.tasks.pipeline_scan.refresh_due", bind=True, max_retries=0)
def refresh_due(self):
    """Bounded heartbeat; the DB configuration decides whether a scan is due."""
    return _run_async(_refresh_due_profiles())
