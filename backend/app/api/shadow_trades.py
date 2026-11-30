"""Shadow Portfolio API — read-only endpoints para a aba Shadow Trade.

Expõe três endpoints sob `/api/shadow-trades`:

* ``GET /api/shadow-trades`` — listagem paginada com filtros
  (status, symbol, min_date, max_date).
* ``GET /api/shadow-trades/summary`` — agregado single-query
  (``COUNT(*) FILTER (WHERE …)``) com win_rate / pnl total / pnl médio
  para o range filtrado.
* ``GET /api/shadow-trades/{id}`` — detalhe + ``features_snapshot`` /
  ``config_snapshot`` completos. 404 se a row não pertencer ao
  ``user_id`` autenticado.

Todos os filtros são aplicados sempre por cima de ``user_id == current
user`` — multi-tenancy é hard-required, igual aos outros routers
(``decisions.py``, ``positions.py``).
"""

from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import (
    Float,
    String,
    and_,
    case,
    cast,
    desc,
    exists,
    func,
    or_,
    select,
    text,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..config import settings
from ..database import get_db
from ..models.backoffice import DecisionLog
from ..models.shadow_trade import ShadowTrade
from ..models.shadow_trade_measurement import ShadowTradeMeasurementRevision
from ..services.exit_metrics import flatten_entry_snapshot
from ..services.l3_rejected_trade_consolidation import SELECTION_RULE
from ..services.shadow_trade_measurement_service import latest_measurement_by_trade_ids
from ..services.watchlist_performance_ranking_service import (
    RankingConfigError,
    get_performance_rankings,
)
from ..schemas.shadow_trade import (
    HoldingTimeAnalytics,
    OutcomeMetrics,
    ProfileReportRow,
    ShadowTradeAnalytics,
    ShadowTradeChartCandle,
    ShadowTradeChartResponse,
    ShadowTradeDetail,
    ShadowTradeListResponse,
    ShadowTradePricesResponse,
    ShadowTradeRead,
    ShadowTradeSummary,
    TimeoutAnalyticsResponse,
    TimeoutPostAnalysis,
)
from .config import get_current_user_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/shadow-trades", tags=["Shadow Trades"])

_ACTIVE_STATUSES = ("PENDING", "RUNNING")
_VALID_STATUSES = {"PENDING", "RUNNING", "OPEN", "COMPLETED", "ERROR"}
# Filtro de origem da promoção. ``None`` = todos (default).
_VALID_SOURCES = {"L3_CONSOLIDATED", "L3", "L3_REJECTED", "L3_SIMULATED", "L1_SPECTRUM", "L3_LAB"}
_DEFAULT_PAGE_SIZE = 50
_MAX_PAGE_SIZE = 200


def _finalized_positive_win_rate(positive_count: int, measured_count: int) -> float:
    """Return positive finalized trades as a percentage of measured finalizations."""
    return round((positive_count / measured_count) * 100, 2) if measured_count else 0.0


def _parse_iso_datetime(
    value: Optional[str], *, is_end: bool = False
) -> Optional[datetime]:
    """Aceita YYYY-MM-DD ou ISO-8601 completo (igual ``decisions.py``)."""
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        if len(raw) == 10:
            parsed_date = date.fromisoformat(raw)
            parsed = datetime.combine(parsed_date, time.max if is_end else time.min)
        else:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"Invalid datetime: {value}"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sanitize_symbol(symbol: Optional[str]) -> Optional[str]:
    if not symbol:
        return None
    cleaned = symbol.strip().upper()
    return cleaned or None


def _sanitize_status(status: Optional[str]) -> Optional[str]:
    if not status:
        return None
    cleaned = status.strip().upper()
    if not cleaned:
        return None
    if cleaned not in _VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of: {', '.join(sorted(_VALID_STATUSES))}",
        )
    return cleaned


def _sanitize_source(source: Optional[str]) -> Optional[str]:
    """Valida o filtro ``?source=l3|l3_rejected``. ``None`` = sem filtro."""
    if not source:
        return None
    cleaned = source.strip().upper()
    if not cleaned:
        return None
    if cleaned not in _VALID_SOURCES:
        raise HTTPException(
            status_code=422,
            detail=f"source must be one of: {', '.join(sorted(_VALID_SOURCES))}",
        )
    return cleaned


def _source_values(source=None, sources=None):
    if source is not None and sources is not None:
        raise HTTPException(status_code=422, detail="Use source or sources, not both")
    if sources is not None:
        values = sources.split(",")
        if any(not value.strip() for value in values):
            raise HTTPException(status_code=422, detail="sources must contain valid sources")
        return list(dict.fromkeys(_sanitize_source(value) for value in values))
    return [_sanitize_source(source)] if source else []


def _build_filters(
    *,
    user_id: UUID,
    status: Optional[str],
    symbol: Optional[str],
    min_date: Optional[str],
    max_date: Optional[str],
    source: Optional[str] = None,
    sources: Optional[str] = None,
    profile_id: Optional[UUID] = None,
    profile_version: Optional[datetime] = None,
    entry_signal: Optional[str] = None,
) -> list[Any]:
    conditions: list[Any] = [ShadowTrade.user_id == user_id]
    sanitized_status = _sanitize_status(status)
    sanitized_symbol = _sanitize_symbol(symbol)
    selected_sources = _source_values(source, sources)
    start_dt = _parse_iso_datetime(min_date)
    end_dt = _parse_iso_datetime(max_date, is_end=True)
    if sanitized_status == "OPEN":
        conditions.append(ShadowTrade.status.in_(_ACTIVE_STATUSES))
    elif sanitized_status:
        conditions.append(ShadowTrade.status == sanitized_status)
    if sanitized_symbol:
        conditions.append(ShadowTrade.symbol == sanitized_symbol)
    if selected_sources:
        conditions.append(ShadowTrade.source.in_(selected_sources))
    if start_dt is not None:
        conditions.append(ShadowTrade.created_at >= start_dt)
    if end_dt is not None:
        conditions.append(ShadowTrade.created_at <= end_dt)
    if profile_id is not None:
        conditions.append(ShadowTrade.profile_id == profile_id)
    if profile_version is not None:
        conditions.append(ShadowTrade.profile_version == profile_version)
    if entry_signal is not None:
        if entry_signal not in ("ARMED", "TRIGGERED"):
            raise HTTPException(status_code=422, detail="entry_signal must be ARMED or TRIGGERED")
        # SHADOW_ENTRY_SIGNAL_FILTER: same frozen origin as _entry_signal().
        frozen = ShadowTrade.config_snapshot["l3_consolidated"]
        conditions.extend([
            ShadowTrade.source == "L3_CONSOLIDATED",
            func.coalesce(func.nullif(frozen["entry_signal"].astext, ""),
                          frozen["mtf"]["status"].astext) == entry_signal,
        ])
    return conditions


async def _fetch_latest_prices(
    db: AsyncSession, symbols: list[str]
) -> Dict[str, float]:
    """Batch lookup do último close em ``ohlcv`` para uma lista de símbolos.

    UMA query agregada via ``DISTINCT ON (symbol) … ORDER BY symbol, time DESC``
    — O(N) em vez de N round-trips. **Multi-timeframe** intencionalmente:
    nem todo símbolo do shadow_trades tem candle 1m em ``ohlcv`` (em prod o
    coletor ingere principalmente 5m/30m). Aceitar 1m/5m/15m/30m garante
    cobertura em ~100% dos símbolos ativos do pipeline. O preço retornado é o
    close mais recente em qualquer um desses timeframes (o mais "vivo" por
    construção da ORDER BY time DESC). Símbolos sem candle nenhum simplesmente
    não aparecem no dict (caller decide fallback — frontend mostra "—").
    """
    if not symbols:
        return {}
    unique = sorted({s for s in symbols if s})
    if not unique:
        return {}
    res = await db.execute(
        text(
            """
            SELECT DISTINCT ON (symbol) symbol, close
              FROM ohlcv
             WHERE symbol = ANY(:symbols)
               AND timeframe IN ('1m','5m','15m','30m')
             ORDER BY symbol, time DESC
            """
        ),
        {"symbols": unique},
    )
    out: Dict[str, float] = {}
    for row in res.fetchall():
        if row.close is None:
            continue
        try:
            out[row.symbol] = float(row.close)
        except (TypeError, ValueError):
            continue
    return out


def _consolidation_payload(row: ShadowTrade) -> Optional[Dict[str, Any]]:
    """Project only persisted consolidation evidence; legacy rows stay null."""
    raw_snapshot = getattr(row, "config_snapshot", None)
    snapshot = raw_snapshot if isinstance(raw_snapshot, dict) else {}
    raw = snapshot.get("consolidation")
    if not isinstance(raw, dict):
        return None
    event_id = raw.get("event_id")
    rule_version = raw.get("rule_version")
    if not event_id or not rule_version:
        return None

    def profile_item(value: Dict[str, Any], rank: int) -> Dict[str, Any]:
        metrics = value.get("selection_metrics")
        return {
            "rank": int(value.get("rank") or rank),
            "profile_id": value.get("profile_id"),
            "profile_name": value.get("profile_name"),
            "profile_version": value.get("profile_version"),
            "profile_version_id": value.get("profile_version_id"),
            "watchlist_id": value.get("watchlist_id"),
            "watchlist_name": value.get("watchlist_name"),
            "rejection_stage": value.get("rejection_stage"),
            "rejection_reasons": value.get("rejection_reasons"),
            "selection_metrics": {
                key: float(metric_value)
                for key, metric_value in (metrics or {}).items()
                if isinstance(metric_value, (int, float))
            },
        }

    persisted_candidates = raw.get("candidates")
    candidates: list[Dict[str, Any]] = []
    if isinstance(persisted_candidates, list):
        candidates = [
            profile_item(item, rank)
            for rank, item in enumerate(persisted_candidates, start=1)
            if isinstance(item, dict)
        ]
    else:
        profile_ids = raw.get("candidate_profile_ids") or []
        profile_names = raw.get("candidate_profile_names") or []
        for index in range(max(len(profile_ids), len(profile_names))):
            candidates.append(
                profile_item(
                    {
                        "profile_id": profile_ids[index]
                        if index < len(profile_ids)
                        else None,
                        "profile_name": profile_names[index]
                        if index < len(profile_names)
                        else None,
                    },
                    index + 1,
                )
            )

    raw_primary = raw.get("primary_profile")
    if isinstance(raw_primary, dict):
        primary = profile_item(raw_primary, 1)
    elif candidates:
        primary = candidates[0]
    else:
        primary = profile_item(
            {
                "profile_id": raw.get("primary_profile_id"),
                "profile_name": raw.get("primary_profile_name"),
            },
            1,
        )

    raw_associated = raw.get("associated_profiles")
    if isinstance(raw_associated, list):
        associated = [
            profile_item(item, rank)
            for rank, item in enumerate(raw_associated, start=2)
            if isinstance(item, dict)
        ]
    else:
        associated = candidates[1:]

    selection_metrics = {
        key: float(value)
        for key, value in (raw.get("selection_metrics") or {}).items()
        if isinstance(value, (int, float))
    }
    return {
        "enforcement": bool(getattr(row, "l3_consolidation_enforced", False)),
        "projection": "PERSISTED",
        "event_id": str(event_id),
        "rule_version": str(rule_version),
        "lane": raw.get("lane"),
        "timeframe": raw.get("timeframe"),
        "candle_open": raw.get("candle_open"),
        "primary_profile": primary,
        "candidate_count": int(raw.get("candidate_count") or len(candidates) or 1),
        "associated_count": int(
            raw.get("associated_profile_count")
            if raw.get("associated_profile_count") is not None
            else len(associated)
        ),
        "candidates": candidates or [primary],
        "associated_profiles": associated,
        "selection_rule": list(raw.get("selection_rule") or []),
        "selection_metrics": selection_metrics,
    }


def _decision_score(decision: Optional[DecisionLog], row: ShadowTrade) -> float:
    value = getattr(decision, "score", None) if decision is not None else None
    if value is None:
        value = getattr(row, "final_priority_score", None)
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _decision_component(decision: Optional[DecisionLog], key: str) -> float:
    metrics = getattr(decision, "metrics", None) if decision is not None else None
    components = (metrics or {}).get("score_components") if isinstance(metrics, dict) else None
    value = (components or {}).get(key) if isinstance(components, dict) else None
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _legacy_active_rank_key(
    row: ShadowTrade, decisions: Dict[int, DecisionLog]
) -> tuple[Any, ...]:
    decision = decisions.get(row.decision_id) if row.decision_id is not None else None
    persisted = _consolidation_payload(row)
    normalized_margin = (
        float((persisted or {}).get("selection_metrics", {}).get("normalized_score_margin") or 0.0)
    )
    return (
        -int(bool(getattr(row, "l3_consolidation_enforced", False))),
        -normalized_margin,
        -_decision_score(decision, row),
        -_decision_component(decision, "market_structure_score"),
        -_decision_component(decision, "momentum_score"),
        -_decision_component(decision, "liquidity_score"),
        -_decision_component(decision, "signal_score"),
        (row.profile_name or "").casefold(),
        str(row.profile_id or ""),
        str(row.id),
    )


def _legacy_profile_item(
    row: ShadowTrade,
    decision: Optional[DecisionLog],
    rank: int,
) -> Dict[str, Any]:
    metrics = (
        decision.metrics
        if decision is not None and isinstance(decision.metrics, dict)
        else {}
    )
    source = metrics.get("source")
    rejection_stage = (
        "PROFILE_FILTER" if source == "l3_filter_rejected" else "ENTRY_TRIGGER"
        if source
        else None
    )
    reasons: Any = getattr(row, "reason_codes", None)
    if not reasons and decision is not None:
        reasons = decision.reasons
    return {
        "rank": rank,
        "profile_id": str(row.profile_id) if row.profile_id else None,
        "profile_name": row.profile_name,
        "profile_version": row.profile_version.isoformat()
        if isinstance(row.profile_version, datetime)
        else None,
        "profile_version_id": str(row.profile_version_id)
        if row.profile_version_id
        else None,
        "watchlist_id": str(row.watchlist_id) if row.watchlist_id else None,
        "watchlist_name": row.watchlist_name,
        "rejection_stage": rejection_stage,
        "rejection_reasons": reasons,
        "selection_metrics": {
            "decision_score": _decision_score(decision, row),
            "market_structure_score": _decision_component(
                decision, "market_structure_score"
            ),
            "momentum_score": _decision_component(decision, "momentum_score"),
            "liquidity_score": _decision_component(decision, "liquidity_score"),
            "signal_score": _decision_component(decision, "signal_score"),
        },
    }


def _active_read_projection(
    primary: ShadowTrade,
    members: List[ShadowTrade],
    decisions: Dict[int, DecisionLog],
) -> Dict[str, Any]:
    """Build an auditable, non-persisted consolidation for active legacy rows."""
    ranked = sorted(members, key=lambda row: _legacy_active_rank_key(row, decisions))
    if ranked and ranked[0].id != primary.id:
        ranked = [primary, *[row for row in ranked if row.id != primary.id]]

    persisted = _consolidation_payload(primary)
    candidates: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def append_candidate(item: Dict[str, Any]) -> None:
        identity = (
            str(item.get("profile_id") or ""),
            str(item.get("profile_name") or "").casefold(),
        )
        if identity in seen:
            return
        seen.add(identity)
        candidates.append({**item, "rank": len(candidates) + 1})

    if persisted:
        for item in persisted.get("candidates") or []:
            if isinstance(item, dict):
                append_candidate(item)
    for row in ranked:
        decision = decisions.get(row.decision_id) if row.decision_id is not None else None
        append_candidate(_legacy_profile_item(row, decision, len(candidates) + 1))

    if not candidates:
        candidates.append(_legacy_profile_item(primary, None, 1))

    raw_identity = "|".join(
        (str(primary.user_id), primary.symbol, primary.direction or "SPOT")
    )
    return {
        "enforcement": bool(primary.l3_consolidation_enforced),
        "projection": (
            "PERSISTED"
            if persisted and len(members) == 1
            else "LEGACY_ACTIVE_READ"
        ),
        "event_id": (persisted or {}).get("event_id")
        or f"legacy-active-{hashlib.sha256(raw_identity.encode('utf-8')).hexdigest()}",
        "rule_version": (persisted or {}).get("rule_version")
        or "single_profile_per_symbol_v1",
        "lane": "L3_REJECTED",
        "timeframe": (persisted or {}).get("timeframe") or primary.timeframe,
        "candle_open": (persisted or {}).get("candle_open"),
        "primary_profile": candidates[0],
        "candidate_count": len(candidates),
        "associated_count": max(len(candidates) - 1, 0),
        "candidates": candidates,
        "associated_profiles": candidates[1:],
        "selection_rule": list(SELECTION_RULE),
        "selection_metrics": candidates[0].get("selection_metrics") or {},
    }


def _json_float(column: Any, *path: str) -> Any:
    value = column
    for part in path:
        value = value[part]
    return cast(value.astext, Float)


def _rejected_active_order() -> list[Any]:
    return [
        desc(ShadowTrade.l3_consolidation_enforced),
        desc(
            func.coalesce(
                _json_float(
                    ShadowTrade.config_snapshot,
                    "consolidation",
                    "selection_metrics",
                    "normalized_score_margin",
                ),
                0.0,
            )
        ),
        desc(
            func.coalesce(
                DecisionLog.score, ShadowTrade.final_priority_score, 0.0
            )
        ),
        desc(
            func.coalesce(
                _json_float(
                    DecisionLog.metrics,
                    "score_components",
                    "market_structure_score",
                ),
                0.0,
            )
        ),
        desc(
            func.coalesce(
                _json_float(DecisionLog.metrics, "score_components", "momentum_score"),
                0.0,
            )
        ),
        desc(
            func.coalesce(
                _json_float(DecisionLog.metrics, "score_components", "liquidity_score"),
                0.0,
            )
        ),
        desc(
            func.coalesce(
                _json_float(DecisionLog.metrics, "score_components", "signal_score"),
                0.0,
            )
        ),
        func.lower(func.coalesce(ShadowTrade.profile_name, "")),
        cast(ShadowTrade.profile_id, String),
        cast(ShadowTrade.id, String),
    ]


def _rejected_projected_ids_query(
    *,
    user_id: UUID,
    status: Optional[str],
    symbol: Optional[str],
    min_date: Optional[str],
    max_date: Optional[str],
    profile_id: Optional[UUID],
    profile_version: Optional[datetime],
) -> Any:
    sanitized_status = _sanitize_status(status)
    base = _build_filters(
        user_id=user_id,
        status=None,
        symbol=symbol,
        min_date=min_date,
        max_date=max_date,
        source="L3_REJECTED",
        profile_id=None,
        profile_version=None,
    )
    if sanitized_status in {"PENDING", "RUNNING"}:
        active_status = ShadowTrade.status == sanitized_status
        include_terminal = False
    else:
        active_status = ShadowTrade.status.in_(_ACTIVE_STATUSES)
        include_terminal = sanitized_status not in {"OPEN"}

    member_filter = None
    if profile_id is not None or profile_version is not None:
        member = aliased(ShadowTrade)
        member_conditions = [
            member.user_id == ShadowTrade.user_id,
            member.source == "L3_REJECTED",
            member.status.in_(_ACTIVE_STATUSES),
            member.symbol == ShadowTrade.symbol,
            func.coalesce(member.direction, "SPOT")
            == func.coalesce(ShadowTrade.direction, "SPOT"),
        ]
        if profile_id is not None:
            member_conditions.append(member.profile_id == profile_id)
        if profile_version is not None:
            member_conditions.append(member.profile_version == profile_version)
        member_filter = exists(select(1).where(and_(*member_conditions)))

    active_conditions = [*base, active_status]
    if member_filter is not None:
        active_conditions.append(member_filter)
    direction_group = func.coalesce(ShadowTrade.direction, "SPOT")
    active_ranked = (
        select(ShadowTrade.id.label("id"))
        .outerjoin(DecisionLog, DecisionLog.id == ShadowTrade.decision_id)
        .where(and_(*active_conditions))
        .distinct(
            ShadowTrade.user_id,
            ShadowTrade.symbol,
            direction_group,
        )
        .order_by(
            ShadowTrade.user_id,
            ShadowTrade.symbol,
            direction_group,
            *_rejected_active_order(),
        )
        .subquery("rejected_active_ranked")
    )
    active_ids = select(active_ranked.c.id)
    if not include_terminal:
        return active_ids

    terminal_filters = _build_filters(
        user_id=user_id,
        status=status,
        symbol=symbol,
        min_date=min_date,
        max_date=max_date,
        source="L3_REJECTED",
        profile_id=profile_id,
        profile_version=profile_version,
    )
    terminal_filters.append(~ShadowTrade.status.in_(_ACTIVE_STATUSES))
    terminal_ids = select(ShadowTrade.id.label("id")).where(and_(*terminal_filters))
    return union_all(terminal_ids, active_ids)


def _rejected_active_summary_groups_query(filters: List[Any]):
    """Group active rejected Shadows without duplicate bind parameters.

    PostgreSQL requires the grouped expression to be structurally identical to
    the selected expression. Grouping by the stored column preserves the same
    NULL bucket while avoiding two separately-bound COALESCE fallback values.
    """
    return (
        select(
            ShadowTrade.user_id,
            ShadowTrade.symbol,
            func.coalesce(ShadowTrade.direction, "SPOT").label("direction"),
        )
        .where(and_(*filters))
        .group_by(
            ShadowTrade.user_id,
            ShadowTrade.symbol,
            ShadowTrade.direction,
        )
    )


async def _active_projection_overrides(
    db: AsyncSession, rows: List[ShadowTrade]
) -> Dict[UUID, Dict[str, Any]]:
    active = [
        row
        for row in rows
        if row.source == "L3_REJECTED" and row.status in _ACTIVE_STATUSES
    ]
    if not active:
        return {}
    group_conditions = [
        and_(
            ShadowTrade.user_id == row.user_id,
            ShadowTrade.symbol == row.symbol,
            func.coalesce(ShadowTrade.direction, "SPOT")
            == (row.direction or "SPOT"),
        )
        for row in active
    ]
    member_q = select(ShadowTrade).where(
        ShadowTrade.source == "L3_REJECTED",
        ShadowTrade.status.in_(_ACTIVE_STATUSES),
        or_(*group_conditions),
    )
    members = (await db.execute(member_q)).scalars().all()
    decision_ids = sorted(
        {row.decision_id for row in members if row.decision_id is not None}
    )
    decisions: Dict[int, DecisionLog] = {}
    if decision_ids:
        decision_rows = (
            await db.execute(select(DecisionLog).where(DecisionLog.id.in_(decision_ids)))
        ).scalars().all()
        decisions = {row.id: row for row in decision_rows}

    grouped: Dict[tuple[str, str, str], List[ShadowTrade]] = {}
    for member in members:
        key = (str(member.user_id), member.symbol, member.direction or "SPOT")
        grouped.setdefault(key, []).append(member)

    overrides: Dict[UUID, Dict[str, Any]] = {}
    for requested_row in active:
        key = (
            str(requested_row.user_id),
            requested_row.symbol,
            requested_row.direction or "SPOT",
        )
        group = grouped.get(key, [requested_row])
        primary = sorted(
            group, key=lambda row: _legacy_active_rank_key(row, decisions)
        )[0]
        overrides[requested_row.id] = _active_read_projection(
            primary, group, decisions
        )
    return overrides


def _entry_signal(row):
    """Immutable entry origin; never infer it from today's MTF status."""
    if getattr(row, 'source', None) != 'L3_CONSOLIDATED':
        return None
    snapshot = getattr(row, 'config_snapshot', None)
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    consolidated = snapshot.get('l3_consolidated') or {}
    signal = consolidated.get('entry_signal') or (consolidated.get('mtf') or {}).get('status')
    return signal if signal in ('ARMED', 'TRIGGERED') else None


def _to_read(
    row: ShadowTrade,
    *,
    current_price: Optional[float] = None,
    measurement: Any = None,
    consolidation_override: Optional[Dict[str, Any]] = None,
) -> ShadowTradeRead:
    measurement_ready = measurement is not None and measurement.status == "READY"
    consolidation = consolidation_override or _consolidation_payload(row)
    trailing_view = getattr(row, "trailing_view", None)
    if trailing_view is not None:
        current_price = trailing_view.observed.price
    return ShadowTradeRead(
        id=row.id,
        source=getattr(row, "source", None),
        mtf_observation_id=getattr(row, "mtf_observation_id", None),
        entry_signal=_entry_signal(row),
        symbol=row.symbol,
        direction=row.direction,
        entry_price=float(row.entry_price) if row.entry_price is not None else None,
        current_price=current_price,
        exit_price=float(row.exit_price) if row.exit_price is not None else None,
        l3_exit=getattr(row, "l3_exit", None),
        trailing_view=getattr(row, "trailing_view", None),
        tp_price=float(row.tp_price) if row.tp_price is not None else None,
        sl_price=float(row.sl_price) if row.sl_price is not None else None,
        amount_usdt=float(row.amount_usdt or 0.0),
        outcome=row.outcome,
        pnl_pct=float(row.pnl_pct) if row.pnl_pct is not None else None,
        pnl_usdt=float(row.pnl_usdt) if row.pnl_usdt is not None else None,
        status=row.status,
        skip_reason=row.skip_reason,
        rejected_by_layer=row.rejected_by_layer,
        rejected_by_rule=row.rejected_by_rule,
        layer_verdicts=row.layer_verdicts,
        holding_seconds=row.holding_seconds,
        created_at=row.created_at,
        completed_at=row.completed_at,
        entry_timestamp=row.entry_timestamp,
        profile_id=row.profile_id,
        profile_name=row.profile_name,
        consolidation=consolidation,
        btc_price_at_entry=float(row.btc_price_at_entry)
        if row.btc_price_at_entry is not None else None,
        btc_change_1h_pct=float(row.btc_change_1h_pct)
        if row.btc_change_1h_pct is not None else None,
        funding_rate_at_entry=float(row.funding_rate_at_entry)
        if row.funding_rate_at_entry is not None else None,
        n_concurrent_signals=row.n_concurrent_signals,
        mae_pct=float(measurement.mae_pct) if measurement_ready and measurement.mae_pct is not None else None,
        mfe_pct=float(measurement.mfe_pct) if measurement_ready and measurement.mfe_pct is not None else None,
        measurement_status=measurement.status if measurement is not None else None,
        measurement_source=measurement.mfe_mae_source if measurement is not None else None,
        max_drawdown_pct=float(row.max_drawdown_pct)
        if row.max_drawdown_pct is not None else None,
        max_profit_pct=float(row.max_profit_pct)
        if row.max_profit_pct is not None else None,
    )


def _to_detail(
    row: ShadowTrade,
    *,
    decision: Optional[DecisionLog] = None,
    measurement: Any = None,
    consolidation_override: Optional[Dict[str, Any]] = None,
) -> ShadowTradeDetail:
    # Task #316 — pair entry/exit para o painel lado-a-lado.
    # ``features_snapshot`` já é flat (gotcha #290). Fallback para o
    # entry da decision quando o shadow não capturou (shadows legados).
    entry_metrics: Optional[Dict[str, Any]] = None
    exit_metrics: Optional[Dict[str, Any]] = None
    if settings.ENABLE_EXIT_METRICS_UI:
        if isinstance(row.features_snapshot, dict):
            entry_metrics = dict(row.features_snapshot)
        elif decision is not None and isinstance(decision.metrics, dict):
            snap = decision.metrics.get("indicators_snapshot")
            if isinstance(snap, dict):
                entry_metrics = flatten_entry_snapshot(snap)
        if isinstance(row.features_snapshot_exit, dict) and (
            row.features_snapshot_exit.get("_capture_failed") is not True
        ):
            exit_metrics = dict(row.features_snapshot_exit)

    from ..services.shadow_entry_capture import detail_entry_capture
    entry_capture = detail_entry_capture(row)
    if entry_capture and entry_capture.get("status") == "CAPTURED":
        entry_metrics = flatten_entry_snapshot(entry_capture["indicators"])
    measurement_ready = measurement is not None and measurement.status == "READY"
    consolidation = consolidation_override or _consolidation_payload(row)
    return ShadowTradeDetail(
        id=row.id,
        source=getattr(row, "source", None),
        mtf_observation_id=getattr(row, "mtf_observation_id", None),
        entry_signal=_entry_signal(row),
        l3_exit=getattr(row, "l3_exit", None),
        trailing_view=getattr(row, "trailing_view", None),
        symbol=row.symbol,
        direction=row.direction,
        entry_price=float(row.entry_price) if row.entry_price is not None else None,
        tp_price=float(row.tp_price) if row.tp_price is not None else None,
        sl_price=float(row.sl_price) if row.sl_price is not None else None,
        amount_usdt=float(row.amount_usdt or 0.0),
        outcome=row.outcome,
        pnl_pct=float(row.pnl_pct) if row.pnl_pct is not None else None,
        pnl_usdt=float(row.pnl_usdt) if row.pnl_usdt is not None else None,
        status=row.status,
        skip_reason=row.skip_reason,
        rejected_by_layer=row.rejected_by_layer,
        rejected_by_rule=row.rejected_by_rule,
        layer_verdicts=row.layer_verdicts,
        holding_seconds=row.holding_seconds,
        created_at=row.created_at,
        completed_at=row.completed_at,
        strategy=row.strategy,
        entry_timestamp=row.entry_timestamp,
        exit_price=float(row.exit_price) if row.exit_price is not None else None,
        exit_price_nominal=float(row.exit_price_nominal) if row.exit_price_nominal is not None else None,
        exit_price_observed=float(row.exit_price_observed) if row.exit_price_observed is not None else None,
        exit_price_semantics=row.exit_price_semantics,
        barrier_overshoot_pct=float(row.barrier_overshoot_pct) if row.barrier_overshoot_pct is not None else None,
        exit_timestamp=row.exit_timestamp,
        tp_pct=float(row.tp_pct) if row.tp_pct is not None else None,
        sl_pct=float(row.sl_pct) if row.sl_pct is not None else None,
        timeout_candles=row.timeout_candles,
        decision_id=row.decision_id,
        last_processed_time=row.last_processed_time,
        updated_at=row.updated_at,
        config_snapshot=row.config_snapshot
        if isinstance(row.config_snapshot, dict)
        else None,
        decision_strategy=decision.strategy if decision else None,
        decision_score=float(decision.score)
        if decision and decision.score is not None
        else None,
        decision_decision=decision.decision if decision else None,
        decision_event_type=decision.event_type if decision else None,
        decision_l1_pass=decision.l1_pass if decision else None,
        decision_l2_pass=decision.l2_pass if decision else None,
        decision_l3_pass=decision.l3_pass if decision else None,
        decision_latency_ms=decision.latency_ms if decision else None,
        decision_created_at=decision.created_at if decision else None,
        decision_reasons=(decision.reasons or {})
        if decision and isinstance(decision.reasons, dict)
        else None,
        decision_metrics=(decision.metrics or {})
        if decision and isinstance(decision.metrics, dict)
        else None,
        features_snapshot=row.features_snapshot
        if isinstance(row.features_snapshot, dict)
        else None,
        features_snapshot_exit=row.features_snapshot_exit
        if isinstance(row.features_snapshot_exit, dict)
        else None,
        entry_risk_features=row.entry_risk_features_json
        if isinstance(row.entry_risk_features_json, dict)
        else None,
        entry_risk_capture_status=row.entry_risk_capture_status,
        entry_risk_captured_at=row.entry_risk_captured_at,
        btc_price_at_entry=float(row.btc_price_at_entry)
        if row.btc_price_at_entry is not None else None,
        btc_change_1h_pct=float(row.btc_change_1h_pct)
        if row.btc_change_1h_pct is not None else None,
        funding_rate_at_entry=float(row.funding_rate_at_entry)
        if row.funding_rate_at_entry is not None else None,
        n_concurrent_signals=row.n_concurrent_signals,
        entry_metrics=entry_metrics,
        entry_capture=entry_capture,
        exit_metrics=exit_metrics,
        mae_pct=float(measurement.mae_pct) if measurement_ready and measurement.mae_pct is not None else None,
        mfe_pct=float(measurement.mfe_pct) if measurement_ready and measurement.mfe_pct is not None else None,
        measurement_status=measurement.status if measurement is not None else None,
        measurement_source=measurement.mfe_mae_source if measurement is not None else None,
        max_drawdown_pct=float(row.max_drawdown_pct)
        if row.max_drawdown_pct is not None else None,
        max_profit_pct=float(row.max_profit_pct)
        if row.max_profit_pct is not None else None,
        min_price_post_entry=float(row.min_price_post_entry)
        if row.min_price_post_entry is not None else None,
        max_price_post_entry=float(row.max_price_post_entry)
        if row.max_price_post_entry is not None else None,
        exit_metrics_json=row.exit_metrics_json
        if isinstance(row.exit_metrics_json, dict)
        else None,
        # Strategy Lab fields (migration 077)
        profile_id=row.profile_id if hasattr(row, "profile_id") else None,
        profile_version=row.profile_version if hasattr(row, "profile_version") else None,
        profile_name=row.profile_name if hasattr(row, "profile_name") else None,
        strategy_type=row.strategy_type if hasattr(row, "strategy_type") else None,
        rules_snapshot=row.rules_snapshot
        if hasattr(row, "rules_snapshot") and isinstance(row.rules_snapshot, dict)
        else None,
        ml_probability=float(row.ml_probability)
        if hasattr(row, "ml_probability") and row.ml_probability is not None else None,
        ml_model_id=row.ml_model_id if hasattr(row, "ml_model_id") else None,
        final_priority_score=float(row.final_priority_score)
        if hasattr(row, "final_priority_score") and row.final_priority_score is not None else None,
        consolidation=consolidation,
    )


@router.get("", response_model=ShadowTradeListResponse)
async def list_shadow_trades(
    status: Optional[str] = Query(None),
    symbol: Optional[str] = Query(None),
    min_date: Optional[str] = Query(None),
    max_date: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    sources: Annotated[Optional[str], Query(description="Comma-separated source IDs")] = None,
    entry_signal: Annotated[Optional[str], Query(description="Frozen signal origin at entry", enum=["ARMED", "TRIGGERED"])] = None,
    profile_id: Optional[UUID] = Query(None, description="Filter by Strategy Lab profile"),
    profile_version: Optional[datetime] = Query(None, description="Filter by profile version"),
    page: int = Query(1, ge=1),
    page_size: int = Query(_DEFAULT_PAGE_SIZE, ge=1, le=_MAX_PAGE_SIZE),
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> ShadowTradeListResponse:
    """Lista paginada de shadow trades do usuário autenticado."""
    try:
        offset = (page - 1) * page_size
        selected_sources = _source_values(source, sources)
        sanitized_source = selected_sources[0] if len(selected_sources) == 1 else None
        sanitized_status = _sanitize_status(status)
        project_rejected_active = entry_signal is None and sanitized_source == "L3_REJECTED" and (
            sanitized_status is None
            or sanitized_status in {"OPEN", "PENDING", "RUNNING"}
        )
        if project_rejected_active:
            projected_ids = _rejected_projected_ids_query(
                user_id=user_id,
                status=status,
                symbol=symbol,
                min_date=min_date,
                max_date=max_date,
                profile_id=profile_id,
                profile_version=profile_version,
            ).subquery("rejected_projected_ids")
            total_q = select(func.count()).select_from(projected_ids)
            total = int((await db.execute(total_q)).scalar_one() or 0)
            page_q = (
                select(ShadowTrade)
                .join(projected_ids, projected_ids.c.id == ShadowTrade.id)
                .order_by(desc(ShadowTrade.created_at), desc(ShadowTrade.id))
                .offset(offset)
                .limit(page_size)
            )
        else:
            filters = _build_filters(
                user_id=user_id,
                status=status,
                symbol=symbol,
                min_date=min_date,
                max_date=max_date,
                source=source, sources=sources, entry_signal=entry_signal,
                profile_id=profile_id,
                profile_version=profile_version,
            )
            total_q = select(func.count(ShadowTrade.id)).where(and_(*filters))
            total = int((await db.execute(total_q)).scalar_one() or 0)
            page_q = (
                select(ShadowTrade)
                .where(and_(*filters))
                .order_by(desc(ShadowTrade.created_at), desc(ShadowTrade.id))
                .offset(offset)
                .limit(page_size)
            )
        rows = (await db.execute(page_q)).scalars().all()

        from ..services.shadow_l3_exit_service import attach_states
        await attach_states(db, rows, user_id)
        from ..services.shadow_trailing_view import attach_trailing_views
        await attach_trailing_views(db, rows, user_id)

        prices = await _fetch_latest_prices(db, [r.symbol for r in rows])
        measurements = await latest_measurement_by_trade_ids(db, [r.id for r in rows])
        consolidation_overrides = await _active_projection_overrides(db, rows)

        return ShadowTradeListResponse(
            items=[
                _to_read(
                    r,
                    current_price=prices.get(r.symbol),
                    measurement=measurements.get(r.id),
                    consolidation_override=consolidation_overrides.get(r.id),
                )
                for r in rows
            ],
            total=total,
            page=page,
            page_size=page_size,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to list shadow trades: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to list shadow trades"
        ) from exc


@router.get("/summary", response_model=ShadowTradeSummary)
async def shadow_trades_summary(
    status: Optional[str] = Query(None),
    symbol: Optional[str] = Query(None),
    min_date: Optional[str] = Query(None),
    max_date: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    sources: Annotated[Optional[str], Query(description="Comma-separated source IDs")] = None,
    entry_signal: Annotated[Optional[str], Query(description="Frozen signal origin at entry", enum=["ARMED", "TRIGGERED"])] = None,
    profile_id: Optional[UUID] = Query(None, description="Filter by Strategy Lab profile"),
    profile_version: Optional[datetime] = Query(None, description="Filter by profile version"),
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> ShadowTradeSummary:
    """Agregado do range filtrado; Win Rate mede P&L positivo nos finalizados."""
    try:
        filters = _build_filters(
            user_id=user_id,
            status=status,
            symbol=symbol,
            min_date=min_date,
            max_date=max_date,
            source=source, sources=sources, entry_signal=entry_signal,
            profile_id=profile_id,
            profile_version=profile_version,
        )

        # Avg de pnl_pct deve considerar APENAS trades com outcome
        # finalizado (TP/SL/TRAILING/TIMEOUT) — pendentes não têm pnl.
        completed_filter = ShadowTrade.outcome.in_(
            ("TP_HIT", "SL_HIT", "TRAILING_STOP", "TIMEOUT")
        )
        # O retorno líquido é canônico quando foi persistido. Trades legados sem
        # custo calculado continuam mensuráveis pelo pnl_pct bruto já persistido.
        realized_return_pct = func.coalesce(
            ShadowTrade.net_return_pct,
            ShadowTrade.pnl_pct,
        )

        stats_q = select(
            func.count(ShadowTrade.id).label("total"),
            func.count(ShadowTrade.id)
            .filter(ShadowTrade.status.in_(("PENDING", "RUNNING")))
            .label("pending"),
            func.count(ShadowTrade.id)
            .filter(ShadowTrade.status == "COMPLETED")
            .label("completed"),
            func.count(ShadowTrade.id)
            .filter(ShadowTrade.outcome == "TP_HIT")
            .label("win"),
            func.count(ShadowTrade.id)
            .filter(ShadowTrade.outcome == "SL_HIT")
            .label("loss"),
            func.count(ShadowTrade.id)
            .filter(ShadowTrade.outcome == "TRAILING_STOP")
            .label("trailing"),
            func.count(ShadowTrade.id)
            .filter(ShadowTrade.outcome == "TIMEOUT")
            .label("timeout"),
            func.count(ShadowTrade.id)
            .filter(completed_filter, realized_return_pct > 0)
            .label("positive"),
            func.count(ShadowTrade.id)
            .filter(completed_filter, realized_return_pct.isnot(None))
            .label("measured"),
            func.coalesce(
                func.sum(
                    case((ShadowTrade.pnl_usdt.isnot(None), ShadowTrade.pnl_usdt), else_=0.0)
                ),
                0.0,
            ).label("total_pnl_usdt"),
            func.avg(case((completed_filter, ShadowTrade.pnl_pct), else_=None)).label(
                "avg_pnl_pct"
            ),
            func.min(ShadowTrade.created_at).label("period_start"),
            func.max(ShadowTrade.created_at).label("period_end"),
        ).where(and_(*filters))

        row = (await db.execute(stats_q)).one()
        total = int(row.total or 0)
        pending = int(row.pending or 0)
        if _source_values(source, sources) == ["L3_REJECTED"]:
            active_filters = [
                *filters,
                ShadowTrade.status.in_(_ACTIVE_STATUSES),
            ]
            active_raw = int(
                (
                    await db.execute(
                        select(func.count(ShadowTrade.id)).where(
                            and_(*active_filters)
                        )
                    )
                ).scalar_one()
                or 0
            )
            active_groups = _rejected_active_summary_groups_query(
                active_filters
            ).subquery("rejected_active_summary_groups")
            projected_pending = int(
                (
                    await db.execute(
                        select(func.count()).select_from(active_groups)
                    )
                ).scalar_one()
                or 0
            )
            total = total - active_raw + projected_pending
            pending = projected_pending
        completed = int(row.completed or 0)
        win = int(row.win or 0)
        loss = int(row.loss or 0)
        positive = int(row.positive or 0)
        measured = int(row.measured or 0)
        win_rate = _finalized_positive_win_rate(positive, measured)

        return ShadowTradeSummary(
            total=total,
            pending=pending,
            completed=completed,
            win=win,
            loss=loss,
            trailing=int(row.trailing or 0),
            timeout=int(row.timeout or 0),
            positive=positive,
            measured=measured,
            win_rate=win_rate,
            total_pnl_usdt=round(float(row.total_pnl_usdt or 0.0), 4),
            avg_pnl_pct=round(float(row.avg_pnl_pct or 0.0), 4),
            period_start=row.period_start,
            period_end=row.period_end,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to summarize shadow trades: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to summarize shadow trades"
        ) from exc


@router.get("/prices", response_model=ShadowTradePricesResponse)
async def shadow_trade_prices(
    symbols: str = Query(
        ...,
        description="CSV de símbolos (ex.: BTC_USDT,ETH_USDT). Limite 200.",
    ),
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> ShadowTradePricesResponse:
    """Lookup leve de preços correntes — usado pelo polling do frontend.

    Sem checagem de ownership por símbolo (preços de OHLCV são públicos
    e não revelam nada sobre o portfólio do usuário). Limita a 200
    símbolos por chamada para evitar abuso.
    """
    parsed = [s.strip().upper() for s in (symbols or "").split(",") if s.strip()]
    if not parsed:
        return ShadowTradePricesResponse(prices={}, fetched_at=datetime.now(timezone.utc))
    if len(parsed) > 200:
        raise HTTPException(status_code=422, detail="too many symbols (max 200)")
    try:
        prices = await _fetch_latest_prices(db, parsed)
        return ShadowTradePricesResponse(
            prices=prices, fetched_at=datetime.now(timezone.utc)
        )
    except Exception as exc:
        logger.error("Failed to fetch shadow prices: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to fetch prices"
        ) from exc


@router.get("/analytics", response_model=ShadowTradeAnalytics)
async def shadow_trades_analytics(
    min_date: Optional[str] = Query(None),
    max_date: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    sources: Annotated[Optional[str], Query(description="Comma-separated source IDs")] = None,
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> ShadowTradeAnalytics:
    """Analytics segmentado por outcome — Fase Quant 3.

    Retorna taxas por outcome (TP/SL/TIMEOUT), holding times médios,
    e métricas MAE/MFE por grupo (requer migration 062).

    Recovery analysis:
    - near_sl_winners_pct: % de TP_HIT com mae_pct < -2% (quase bateram SL)
    - sl_after_strong_mfe_pct: % de SL_HIT com mfe_pct > 1% (SL após forte MFE)
    - avg_recovery_pct: avg(mfe_pct - mae_pct) nos TP_HIT (spread de excursão)
    """
    try:
        start_dt = _parse_iso_datetime(min_date)
        end_dt = _parse_iso_datetime(max_date, is_end=True)
        selected_sources = _source_values(source, sources)
        sanitized_source = selected_sources[0] if len(selected_sources) == 1 else None

        conditions = ["user_id = :uid", "status = 'COMPLETED'"]
        params: Dict[str, Any] = {"uid": str(user_id)}
        if start_dt is not None:
            conditions.append("created_at >= :start_dt")
            params["start_dt"] = start_dt
        if end_dt is not None:
            conditions.append("created_at <= :end_dt")
            params["end_dt"] = end_dt
        if selected_sources:
            conditions.append("source = ANY(CAST(:sources AS text[]))")
            params["sources"] = selected_sources

        where_clause = " AND ".join(conditions)

        # Single-query aggregate — todos os outcomes em paralelo.
        q = text(f"""
            SELECT
                COUNT(*) FILTER (WHERE outcome = 'TP_HIT')       AS tp_count,
                COUNT(*) FILTER (WHERE outcome = 'SL_HIT')       AS sl_count,
                COUNT(*) FILTER (WHERE outcome = 'TIMEOUT')      AS to_count,
                COUNT(*)                                          AS total,
                -- avg pnl por outcome
                AVG(pnl_pct) FILTER (WHERE outcome = 'TP_HIT')   AS tp_avg_pnl,
                AVG(pnl_pct) FILTER (WHERE outcome = 'SL_HIT')   AS sl_avg_pnl,
                AVG(pnl_pct) FILTER (WHERE outcome = 'TIMEOUT')  AS to_avg_pnl,
                -- avg holding por outcome
                AVG(holding_seconds) FILTER (WHERE outcome = 'TP_HIT')  AS tp_avg_hold,
                AVG(holding_seconds) FILTER (WHERE outcome = 'SL_HIT')  AS sl_avg_hold,
                AVG(holding_seconds) FILTER (WHERE outcome = 'TIMEOUT') AS to_avg_hold,
                -- MAE/MFE por grupo (nullable: None antes da migration 062)
                AVG(measured_mae_pct) FILTER (WHERE outcome = 'TP_HIT')   AS tp_avg_mae,
                AVG(measured_mfe_pct) FILTER (WHERE outcome = 'TP_HIT')   AS tp_avg_mfe,
                AVG(measured_mae_pct) FILTER (WHERE outcome = 'SL_HIT')   AS sl_avg_mae,
                AVG(measured_mfe_pct) FILTER (WHERE outcome = 'SL_HIT')   AS sl_avg_mfe,
                -- Recovery: TP_HIT com mae < -2% (quase perdeu mas venceu)
                COUNT(*) FILTER (WHERE outcome = 'TP_HIT' AND measured_mae_pct < -2.0)  AS near_sl_winners,
                -- SL após forte MFE: SL_HIT com mfe > 1%
                COUNT(*) FILTER (WHERE outcome = 'SL_HIT' AND measured_mfe_pct > 1.0)   AS sl_after_mfe,
                -- avg recovery spread em TP_HIT (mfe - mae = spread de excursão)
                AVG(measured_mfe_pct - measured_mae_pct) FILTER (
                    WHERE outcome = 'TP_HIT' AND measured_mae_pct IS NOT NULL AND measured_mfe_pct IS NOT NULL
                ) AS avg_recovery,
                MIN(created_at) AS period_start,
                MAX(created_at) AS period_end
            FROM (
                SELECT st.*,
                       CASE WHEN smr.status = 'READY' THEN smr.mae_pct END AS measured_mae_pct,
                       CASE WHEN smr.status = 'READY' THEN smr.mfe_pct END AS measured_mfe_pct
                  FROM shadow_trades st
                  LEFT JOIN LATERAL (
                      SELECT status, mae_pct, mfe_pct
                        FROM shadow_trade_measurement_revisions
                       WHERE shadow_trade_id = st.id
                       ORDER BY created_at DESC, id DESC
                       LIMIT 1
                  ) smr ON TRUE
            ) shadow_trades
            WHERE {where_clause}
        """)

        row = (await db.execute(q, params)).one()

        total = int(row.total or 0)
        tp_count = int(row.tp_count or 0)
        sl_count = int(row.sl_count or 0)
        to_count = int(row.to_count or 0)

        def _rate(n: int) -> float:
            return round((n / total) * 100, 2) if total else 0.0

        def _f(v) -> Optional[float]:
            return round(float(v), 4) if v is not None else None

        near_sl_winners = int(row.near_sl_winners or 0)
        sl_after_mfe = int(row.sl_after_mfe or 0)

        return ShadowTradeAnalytics(
            total_completed=total,
            tp=OutcomeMetrics(
                count=tp_count,
                rate_pct=_rate(tp_count),
                avg_pnl_pct=_f(row.tp_avg_pnl),
                avg_holding_seconds=_f(row.tp_avg_hold),
                avg_mae_pct=_f(row.tp_avg_mae),
                avg_mfe_pct=_f(row.tp_avg_mfe),
            ),
            sl=OutcomeMetrics(
                count=sl_count,
                rate_pct=_rate(sl_count),
                avg_pnl_pct=_f(row.sl_avg_pnl),
                avg_holding_seconds=_f(row.sl_avg_hold),
                avg_mae_pct=_f(row.sl_avg_mae),
                avg_mfe_pct=_f(row.sl_avg_mfe),
            ),
            timeout=OutcomeMetrics(
                count=to_count,
                rate_pct=_rate(to_count),
                avg_pnl_pct=_f(row.to_avg_pnl),
                avg_holding_seconds=_f(row.to_avg_hold),
                avg_mae_pct=None,
                avg_mfe_pct=None,
            ),
            avg_mae_winners=_f(row.tp_avg_mae),
            avg_mfe_winners=_f(row.tp_avg_mfe),
            avg_mae_losers=_f(row.sl_avg_mae),
            avg_mfe_losers=_f(row.sl_avg_mfe),
            near_sl_winners_pct=round((near_sl_winners / tp_count) * 100, 2)
                if tp_count else None,
            sl_after_strong_mfe_pct=round((sl_after_mfe / sl_count) * 100, 2)
                if sl_count else None,
            avg_recovery_pct=_f(row.avg_recovery),
            period_start=row.period_start,
            period_end=row.period_end,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to compute shadow analytics: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to compute shadow analytics"
        ) from exc


@router.get("/timeout-analysis", response_model=TimeoutAnalyticsResponse)
async def shadow_trades_timeout_analysis(
    min_date: Optional[str] = Query(None),
    max_date: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> TimeoutAnalyticsResponse:
    """Timeout Post-Analysis + Holding Time Validation (Fases Quant 1+2).

    Retorna métricas observacionais sobre o comportamento de preço
    após trades TIMEOUT: recovery rate, delayed TP, MFE/MAE adicionais,
    e validação do holding time por outcome.

    Todos os campos são puramente analíticos — outcomes originais
    nunca são alterados por este endpoint.
    """
    try:
        dt_min = _parse_iso_datetime(min_date, is_end=False)
        dt_max = _parse_iso_datetime(max_date, is_end=True)

        base_filters = [ShadowTrade.user_id == user_id]
        if dt_min:
            base_filters.append(ShadowTrade.created_at >= dt_min)
        if dt_max:
            base_filters.append(ShadowTrade.created_at <= dt_max)

        # ── Fase 1: Timeout Post-Analysis ────────────────────────────────
        timeout_filter = base_filters + [ShadowTrade.outcome == "TIMEOUT"]

        row = await db.execute(
            select(
                func.count().label("total"),
                func.count(
                    case((ShadowTrade.timeout_post_analysis_done.is_(True), 1))
                ).label("analyzed"),
                func.count(
                    case((ShadowTrade.delayed_tp.is_(True), 1))
                ).label("delayed_tp_count"),
                func.avg(ShadowTrade.delayed_tp_hours).label("avg_delayed_tp_hours"),
                func.percentile_cont(0.5).within_group(
                    ShadowTrade.delayed_tp_hours
                ).label("median_delayed_tp_hours"),
                func.avg(ShadowTrade.max_profit_after_timeout_pct).label("avg_mfe_after"),
                func.avg(ShadowTrade.max_drawdown_after_timeout_pct).label("avg_mae_after"),
                # Variação pós-timeout relativa ao entry_price
                func.avg(
                    case(
                        (
                            and_(
                                ShadowTrade.price_after_1h.is_not(None),
                                ShadowTrade.entry_price.is_not(None),
                                ShadowTrade.entry_price > 0,
                            ),
                            (ShadowTrade.price_after_1h - ShadowTrade.entry_price)
                            / ShadowTrade.entry_price * 100,
                        )
                    )
                ).label("avg_chg_1h"),
                func.avg(
                    case(
                        (
                            and_(
                                ShadowTrade.price_after_2h.is_not(None),
                                ShadowTrade.entry_price.is_not(None),
                                ShadowTrade.entry_price > 0,
                            ),
                            (ShadowTrade.price_after_2h - ShadowTrade.entry_price)
                            / ShadowTrade.entry_price * 100,
                        )
                    )
                ).label("avg_chg_2h"),
                func.avg(
                    case(
                        (
                            and_(
                                ShadowTrade.price_after_4h.is_not(None),
                                ShadowTrade.entry_price.is_not(None),
                                ShadowTrade.entry_price > 0,
                            ),
                            (ShadowTrade.price_after_4h - ShadowTrade.entry_price)
                            / ShadowTrade.entry_price * 100,
                        )
                    )
                ).label("avg_chg_4h"),
                func.avg(
                    case(
                        (
                            and_(
                                ShadowTrade.price_after_12h.is_not(None),
                                ShadowTrade.entry_price.is_not(None),
                                ShadowTrade.entry_price > 0,
                            ),
                            (ShadowTrade.price_after_12h - ShadowTrade.entry_price)
                            / ShadowTrade.entry_price * 100,
                        )
                    )
                ).label("avg_chg_12h"),
                func.avg(
                    case(
                        (
                            and_(
                                ShadowTrade.price_after_24h.is_not(None),
                                ShadowTrade.entry_price.is_not(None),
                                ShadowTrade.entry_price > 0,
                            ),
                            (ShadowTrade.price_after_24h - ShadowTrade.entry_price)
                            / ShadowTrade.entry_price * 100,
                        )
                    )
                ).label("avg_chg_24h"),
                func.min(ShadowTrade.exit_timestamp).label("period_start"),
                func.max(ShadowTrade.exit_timestamp).label("period_end"),
            ).where(and_(*timeout_filter))
        )
        tr = row.fetchone()

        total = int(tr.total or 0)
        analyzed = int(tr.analyzed or 0)
        delayed_tp_count = int(tr.delayed_tp_count or 0)
        recovery_rate = (delayed_tp_count / analyzed * 100.0) if analyzed > 0 else 0.0

        timeout_post_analysis = TimeoutPostAnalysis(
            total_timeouts=total,
            analyzed=analyzed,
            pending_analysis=total - analyzed,
            delayed_tp_count=delayed_tp_count,
            timeout_recovery_rate_pct=round(recovery_rate, 2),
            avg_delayed_tp_hours=float(tr.avg_delayed_tp_hours)
                if tr.avg_delayed_tp_hours is not None else None,
            median_delayed_tp_hours=float(tr.median_delayed_tp_hours)
                if tr.median_delayed_tp_hours is not None else None,
            avg_mfe_after_timeout_pct=float(tr.avg_mfe_after)
                if tr.avg_mfe_after is not None else None,
            avg_mae_after_timeout_pct=float(tr.avg_mae_after)
                if tr.avg_mae_after is not None else None,
            avg_price_change_1h_pct=float(tr.avg_chg_1h)
                if tr.avg_chg_1h is not None else None,
            avg_price_change_2h_pct=float(tr.avg_chg_2h)
                if tr.avg_chg_2h is not None else None,
            avg_price_change_4h_pct=float(tr.avg_chg_4h)
                if tr.avg_chg_4h is not None else None,
            avg_price_change_12h_pct=float(tr.avg_chg_12h)
                if tr.avg_chg_12h is not None else None,
            avg_price_change_24h_pct=float(tr.avg_chg_24h)
                if tr.avg_chg_24h is not None else None,
            period_start=tr.period_start,
            period_end=tr.period_end,
        )

        # ── Fase 2: Holding Time Validation ──────────────────────────────
        completed_filter = base_filters + [ShadowTrade.status == "COMPLETED"]
        latest_measurement = (
            select(
                ShadowTradeMeasurementRevision.status.label("measurement_status"),
                ShadowTradeMeasurementRevision.mae_pct.label("measured_mae_pct"),
                ShadowTradeMeasurementRevision.mfe_pct.label("measured_mfe_pct"),
            )
            .where(ShadowTradeMeasurementRevision.shadow_trade_id == ShadowTrade.id)
            .order_by(
                ShadowTradeMeasurementRevision.created_at.desc(),
                ShadowTradeMeasurementRevision.id.desc(),
            )
            .limit(1)
            .lateral("latest_measurement")
        )

        ht_row = await db.execute(
            select(
                func.avg(
                    case((ShadowTrade.outcome == "TP_HIT", ShadowTrade.holding_seconds))
                ).label("avg_hold_tp"),
                func.avg(
                    case((ShadowTrade.outcome == "SL_HIT", ShadowTrade.holding_seconds))
                ).label("avg_hold_sl"),
                func.avg(
                    case((ShadowTrade.outcome == "TIMEOUT", ShadowTrade.holding_seconds))
                ).label("avg_hold_timeout"),
                # Delayed TP holding (TIMEOUT trades que teriam batido TP)
                func.avg(
                    case(
                        (
                            and_(
                                ShadowTrade.outcome == "TIMEOUT",
                                ShadowTrade.delayed_tp.is_(True),
                            ),
                            ShadowTrade.holding_seconds,
                        )
                    )
                ).label("avg_hold_delayed_tp"),
                # Slow winners: TP_HIT com mae_pct < -2% (passaram por drawdown significativo)
                func.count(
                    case(
                        (
                            and_(
                                ShadowTrade.outcome == "TP_HIT",
                                latest_measurement.c.measurement_status == "READY",
                                latest_measurement.c.measured_mae_pct < -2.0,
                            ),
                            1,
                        )
                    )
                ).label("slow_winners"),
                func.count(case((ShadowTrade.outcome == "TP_HIT", 1))).label("tp_count"),
                # Fast winners: TP_HIT com mfe_pct > 1% (movimento explosivo)
                func.count(
                    case(
                        (
                            and_(
                                ShadowTrade.outcome == "TP_HIT",
                                latest_measurement.c.measurement_status == "READY",
                                latest_measurement.c.measured_mfe_pct > 1.0,
                                latest_measurement.c.measured_mae_pct.is_not(None),
                                latest_measurement.c.measured_mae_pct > -0.5,
                            ),
                            1,
                        )
                    )
                ).label("fast_winners"),
                # Fake momentum: SL_HIT com mfe_pct > 1%
                func.count(
                    case(
                        (
                            and_(
                                ShadowTrade.outcome == "SL_HIT",
                                latest_measurement.c.measurement_status == "READY",
                                latest_measurement.c.measured_mfe_pct > 1.0,
                            ),
                            1,
                        )
                    )
                ).label("fake_momentum"),
                func.count(case((ShadowTrade.outcome == "SL_HIT", 1))).label("sl_count"),
            )
            .select_from(ShadowTrade)
            .join(latest_measurement, true(), isouter=True)
            .where(and_(*completed_filter))
        )
        ht = ht_row.fetchone()

        tp_count = int(ht.tp_count or 0)
        sl_count = int(ht.sl_count or 0)
        slow_w = int(ht.slow_winners or 0)
        fast_w = int(ht.fast_winners or 0)
        fake_m = int(ht.fake_momentum or 0)

        holding_time = HoldingTimeAnalytics(
            avg_holding_tp_seconds=float(ht.avg_hold_tp) if ht.avg_hold_tp is not None else None,
            avg_holding_sl_seconds=float(ht.avg_hold_sl) if ht.avg_hold_sl is not None else None,
            avg_holding_timeout_seconds=float(ht.avg_hold_timeout)
                if ht.avg_hold_timeout is not None else None,
            avg_holding_delayed_tp_seconds=float(ht.avg_hold_delayed_tp)
                if ht.avg_hold_delayed_tp is not None else None,
            slow_winners_count=slow_w,
            slow_winners_pct=round(slow_w / tp_count * 100, 2) if tp_count > 0 else None,
            fast_winners_count=fast_w,
            fast_winners_pct=round(fast_w / tp_count * 100, 2) if tp_count > 0 else None,
            fake_momentum_count=fake_m,
            fake_momentum_pct=round(fake_m / sl_count * 100, 2) if sl_count > 0 else None,
        )

        return TimeoutAnalyticsResponse(
            timeout_post_analysis=timeout_post_analysis,
            holding_time=holding_time,
        )

    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to compute timeout analytics: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to compute timeout analytics"
        ) from exc


@router.get("/profile-report", response_model=List[ProfileReportRow])
async def profile_report(
    order_by: str = Query("ev_score", pattern="^(ev_score|performance_priority)$"),
    direction: str = Query("desc", pattern="^(asc|desc)$"),
    sources: Annotated[Optional[str], Query()] = None,
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> List[ProfileReportRow]:
    """Canonical performance ranking shared by Shadow Portfolio and L3."""
    try:
        rows = await get_performance_rankings(db, user_id, source_filter=_source_values(sources=sources) or None)
        if direction == "asc":
            rows.reverse()
        return rows
    except RankingConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to compute performance ranking: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to compute performance ranking") from exc


@router.get("/source-policy")
async def shadow_source_policy(db: AsyncSession = Depends(get_db), user_id: UUID = Depends(get_current_user_id)):
    from ..services.shadow_approved_source import configured_source
    return {"approved_source": await configured_source(db, user_id)}


@router.get("/{shadow_id}/chart", response_model=ShadowTradeChartResponse)
async def get_shadow_trade_chart(
    shadow_id: UUID,
    context_minutes: int = Query(default=30, ge=5, le=120),
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> ShadowTradeChartResponse:
    """OHLCV do trade com contexto simétrico antes da entrada e após a saída.

    O endpoint é estritamente read-only e mantém o mesmo isolamento por
    ``user_id`` do detalhe. Prefere candles de 1 minuto; quando o símbolo não
    possui esse timeframe na janela, usa o timeframe mais granular disponível.
    """
    q = select(ShadowTrade).where(
        and_(ShadowTrade.id == shadow_id, ShadowTrade.user_id == user_id)
    )
    row = (await db.execute(q)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Shadow trade not found")

    entry_ts = row.entry_timestamp or row.created_at
    exit_ts = row.exit_timestamp or row.completed_at
    if entry_ts is None or exit_ts is None:
        raise HTTPException(
            status_code=422,
            detail="Shadow trade does not have a complete entry/exit timeline",
        )

    window_start = entry_ts - timedelta(minutes=context_minutes)
    window_end = exit_ts + timedelta(minutes=context_minutes)
    candle_rows = (
        await db.execute(
            text(
                """
                WITH selected_timeframe AS (
                    SELECT timeframe
                      FROM ohlcv
                     WHERE symbol = :symbol
                       AND time BETWEEN :window_start AND :window_end
                       AND timeframe IN ('1m', '5m', '15m', '30m')
                       AND open IS NOT NULL
                       AND high IS NOT NULL
                       AND low IS NOT NULL
                       AND close IS NOT NULL
                     GROUP BY timeframe
                     ORDER BY CASE timeframe
                         WHEN '1m' THEN 1
                         WHEN '5m' THEN 2
                         WHEN '15m' THEN 3
                         WHEN '30m' THEN 4
                         ELSE 5
                     END
                     LIMIT 1
                ), ranked AS (
                    SELECT
                        time,
                        open,
                        high,
                        low,
                        close,
                        volume,
                        timeframe,
                        exchange,
                        ROW_NUMBER() OVER (
                            PARTITION BY time
                            ORDER BY
                                CASE WHEN exchange = :exchange THEN 0 ELSE 1 END,
                                CASE WHEN market_type = 'spot' THEN 0 ELSE 1 END,
                                exchange
                        ) AS row_rank
                      FROM ohlcv
                     WHERE symbol = :symbol
                       AND time BETWEEN :window_start AND :window_end
                       AND timeframe = (SELECT timeframe FROM selected_timeframe)
                       AND open IS NOT NULL
                       AND high IS NOT NULL
                       AND low IS NOT NULL
                       AND close IS NOT NULL
                )
                SELECT time, open, high, low, close, volume, timeframe, exchange
                  FROM ranked
                 WHERE row_rank = 1
                 ORDER BY time ASC
                """
            ),
            {
                "symbol": row.symbol,
                "exchange": row.exchange,
                "window_start": window_start,
                "window_end": window_end,
            },
        )
    ).fetchall()

    candles = [
        ShadowTradeChartCandle(
            time=candle.time,
            open=float(candle.open),
            high=float(candle.high),
            low=float(candle.low),
            close=float(candle.close),
            volume=float(candle.volume) if candle.volume is not None else None,
        )
        for candle in candle_rows
    ]
    selected_timeframe = candle_rows[0].timeframe if candle_rows else None
    selected_exchange = candle_rows[0].exchange if candle_rows else row.exchange

    return ShadowTradeChartResponse(
        shadow_id=row.id,
        symbol=row.symbol,
        timeframe=selected_timeframe,
        exchange=selected_exchange,
        context_minutes=context_minutes,
        window_start=window_start,
        window_end=window_end,
        entry_timestamp=entry_ts,
        exit_timestamp=exit_ts,
        entry_price=float(row.entry_price) if row.entry_price is not None else None,
        exit_price=float(row.exit_price) if row.exit_price is not None else None,
        tp_price=float(row.tp_price) if row.tp_price is not None else None,
        sl_price=float(row.sl_price) if row.sl_price is not None else None,
        outcome=row.outcome,
        candles=candles,
    )


@router.get("/entry-risk/reconciliation")
async def get_entry_risk_reconciliation(
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> Dict[str, Any]:
    # Report is tenant-scoped at the query boundary.  Keep the public helper
    # generic for offline/operator reports and use the scoped query here.
    rows = (await db.execute(text("""
        SELECT entry_risk_capture_status AS status, count(*) AS count,
               min(created_at) AS oldest_created_at
          FROM shadow_trades
         WHERE user_id = :user_id
         GROUP BY entry_risk_capture_status
         ORDER BY entry_risk_capture_status
    """), {"user_id": user_id})).mappings().all()
    quality = (await db.execute(text("""
        SELECT
          count(*) FILTER (
            WHERE entry_risk_capture_status = 'PENDING'
              AND created_at < now() - interval '10 minutes'
          ) AS pending_over_sla,
          count(*) FILTER (
            WHERE entry_risk_capture_status IN ('VALID','PARTIAL')
              AND entry_risk_features_json #>> '{candle_window,candle_window_hash}' IS NULL
          ) AS missing_candle_hash,
          count(*) FILTER (
            WHERE entry_risk_features_json #> '{contract_status,reason_codes}'
                  ? 'LEGACY_SNAPSHOT_MISMATCH'
          ) AS legacy_snapshot_mismatch
        FROM shadow_trades
        WHERE user_id = :user_id
    """), {"user_id": user_id})).mappings().one()
    return {
        "schema_version": "entry_risk_reconciliation_v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "by_status": [dict(row) for row in rows],
        "pending_over_sla": int(quality["pending_over_sla"] or 0),
        "missing_candle_hash": int(quality["missing_candle_hash"] or 0),
        "legacy_snapshot_mismatch": int(
            quality["legacy_snapshot_mismatch"] or 0
        ),
    }


@router.get("/entry-risk/dataset")
async def get_entry_risk_dataset(
    limit: int = Query(default=1000, ge=1, le=10000),
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Analytical projection; it is not consumed by production ML training."""
    rows = (await db.execute(text("""
        SELECT id, symbol, profile_id, source, entry_timestamp, outcome, pnl_pct,
               entry_risk_capture_status, entry_risk_features_json
          FROM shadow_trades
         WHERE user_id = :user_id
           AND entry_risk_features_json IS NOT NULL
         ORDER BY entry_timestamp DESC NULLS LAST
         LIMIT :limit
    """), {"user_id": user_id, "limit": limit})).mappings().all()
    items: list[dict[str, Any]] = []
    for row in rows:
        payload = row["entry_risk_features_json"] or {}
        legacy = payload.get("legacy") or {}
        momentum = payload.get("momentum_intensity") or {}
        exhaustion = payload.get("exhaustion_risk") or {}
        contract = payload.get("contract_status") or {}
        items.append({
            "trade_id": str(row["id"]),
            "symbol": row["symbol"],
            "profile_id": str(row["profile_id"]) if row["profile_id"] else None,
            "source": row["source"],
            "entry_timestamp": row["entry_timestamp"],
            "outcome": row["outcome"],
            "pnl_pct": row["pnl_pct"],
            "entry_risk_capture_status": row["entry_risk_capture_status"],
            "legacy_entry_exhaustion_score": legacy.get("entry_exhaustion_score"),
            "momentum_intensity_score": momentum.get("momentum_intensity_score"),
            "exhaustion_risk_score": exhaustion.get("exhaustion_risk_score"),
            "momentum_intensity_components": momentum.get("components"),
            "exhaustion_risk_components": exhaustion.get("dimensions"),
            "entry_risk_contract_valid": contract.get("entry_risk_contract_valid", False),
            "entry_risk_eligible_for_training": contract.get(
                "entry_risk_eligible_for_training", False
            ),
        })
    return {
        "schema_version": "entry_risk_analytical_dataset_v1",
        "training_consumer_enabled": False,
        "items": items,
    }


@router.get("/{shadow_id}", response_model=ShadowTradeDetail)
async def get_shadow_trade(
    shadow_id: UUID,
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> ShadowTradeDetail:
    """Detalhe de um shadow trade. 404 se não pertencer ao user."""
    try:
        q = select(ShadowTrade).where(
            and_(ShadowTrade.id == shadow_id, ShadowTrade.user_id == user_id)
        )
        row = (await db.execute(q)).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Shadow trade not found")
        decision: Optional[DecisionLog] = None
        if row.decision_id is not None:
            # Defesa em profundidade: shadow já foi filtrado por user_id, mas
            # restringimos a decision_log pelo mesmo user_id para evitar
            # vazamento entre tenants caso decision_id seja "envenenado".
            dq = select(DecisionLog).where(
                and_(
                    DecisionLog.id == row.decision_id,
                    DecisionLog.user_id == user_id,
                )
            )
            decision = (await db.execute(dq)).scalar_one_or_none()
        measurement = (await latest_measurement_by_trade_ids(db, [row.id])).get(row.id)
        consolidation_override = (
            await _active_projection_overrides(db, [row])
        ).get(row.id)
        from ..services.shadow_l3_exit_service import attach_states
        await attach_states(db, [row], user_id)
        from ..services.shadow_trailing_view import attach_trailing_views
        await attach_trailing_views(db, [row], user_id)
        return _to_detail(
            row,
            decision=decision,
            measurement=measurement,
            consolidation_override=consolidation_override,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to fetch shadow trade %s: %s", shadow_id, exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to fetch shadow trade"
        ) from exc


@router.post("/monitor/trigger", status_code=202)
async def trigger_monitor(
    user_id: UUID = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Dispara o shadow_trade_monitor ad-hoc na fila de execução.

    Útil para recuperação de produção quando o beat não está processando
    (ex.: após deploy, janela entre ticks, debug). Requer autenticação normal.
    A task é idempotente e usa FOR UPDATE SKIP LOCKED — múltiplos disparos
    simultâneos são seguros.
    """
    try:
        from ..tasks.shadow_trade_monitor import run as _shadow_monitor_task
        result = _shadow_monitor_task.apply_async(queue="execution")
        return {
            "dispatched": True,
            "task_id": result.id,
            "queue": "execution",
            "message": "Shadow monitor task dispatched. Check logs in ~5s.",
        }
    except Exception as exc:
        logger.error("Failed to dispatch shadow monitor: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Dispatch failed: {exc}"
        ) from exc


@router.get("/barrier-status")
async def shadow_barrier_status(
    db: AsyncSession = Depends(get_db),
    user_id: UUID = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Relatório de barreiras TP/SL rompidas em trades shadow abertos.

    Retorna contagem por source de trades RUNNING/PENDING cujo preço atual
    (market_metadata) já cruzou TP ou SL mas ainda não foram fechados pelo
    monitor. Útil para detectar atraso no shadow closer.

    Stale guard: market_metadata sem last_updated ou com last_updated
    anterior a 10 min não é considerado preço válido para esta contagem.
    """
    from datetime import timedelta

    stale_cutoff = datetime.now(timezone.utc) - timedelta(seconds=600)

    try:
        res = await db.execute(
            text("""
                SELECT
                    st.source,
                    COUNT(*) FILTER (WHERE mm.price <= st.sl_price) AS open_below_sl,
                    COUNT(*) FILTER (WHERE mm.price >= st.tp_price) AS open_above_tp,
                    COUNT(*) AS open_total
                FROM shadow_trades st
                JOIN market_metadata mm ON mm.symbol = st.symbol
                WHERE st.user_id = :uid
                  AND st.status IN ('RUNNING', 'PENDING')
                  AND st.tp_price IS NOT NULL
                  AND st.sl_price IS NOT NULL
                  AND (mm.last_updated IS NULL OR mm.last_updated >= :stale_cutoff)
                GROUP BY st.source
                ORDER BY st.source
            """),
            {"uid": str(user_id), "stale_cutoff": stale_cutoff},
        )
        rows = res.fetchall()

        by_source = {}
        total_below_sl = 0
        total_above_tp = 0
        for row in rows:
            src = row[0] or "UNKNOWN"
            below = int(row[1] or 0)
            above = int(row[2] or 0)
            total_below_sl += below
            total_above_tp += above
            by_source[src] = {
                "open_below_sl": below,
                "open_above_tp": above,
                "open_breached": below + above,
                "open_total": int(row[3] or 0),
            }

        open_breached = total_below_sl + total_above_tp
        closer_status = "OK" if open_breached == 0 else "BARRIER_BREACH_DETECTED"

        # Last closure audit row (best-effort)
        last_run_res = await db.execute(
            text("""
                SELECT MAX(created_at) AS last_at
                FROM shadow_trade_closure_audit
            """)
        )
        last_run_row = last_run_res.fetchone()
        last_closer_run_at = last_run_row[0] if last_run_row else None

        return {
            "open_below_sl": total_below_sl,
            "open_above_tp": total_above_tp,
            "open_breached_barriers": open_breached,
            "closer_status": closer_status,
            "last_closer_run_at": last_closer_run_at.isoformat() if last_closer_run_at else None,
            "by_source": by_source,
            "price_freshness_cutoff_seconds": 600,
        }
    except Exception as exc:
        logger.error("Failed to compute barrier status: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to compute barrier status"
        ) from exc
