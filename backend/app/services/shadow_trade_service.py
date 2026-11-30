"""Shadow Portfolio service — record promoções L3 que não viraram trade real.

Toda chamada pública deste módulo usa **own-session** (assim como
``decision_audit_service.safe_record_decision``): abre uma
``AsyncSessionLocal`` própria, faz INSERT/SELECT, commita e sai. Isso
garante que:

* nunca poisona a transação do caller (gotcha nested-savepoint
  documentada em ``replit.md``);
* nunca bloqueia o fluxo de execução real — todos os helpers ``safe_*``
  retornam silenciosamente em caso de erro (apenas loga);
* o pool budget aceita esses INSERTs (audit volume — ver
  ``docs/db-pool-budget.md``).

Princípios:

* ZERO HARDCODE: todo valor de negócio vem do ``user_config`` persistido em
  ``config_profiles`` e congelado no snapshot do trade.
* IDEMPOTENTE: dois calls com a mesma ``decision_id`` resultam em uma
  única row em ``shadow_trades``.
* ADDITIVE: nada existente é alterado por este módulo.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.backoffice import DecisionLog
from ..models.shadow_trade import ShadowTrade
from . import shadow_metrics

logger = logging.getLogger(__name__)


# ── Synthetic decision (Task #303) ──────────────────────────────────────────
#
# ``pipeline_scan._should_log_decision`` só grava em ``decisions_log`` em
# transições (BLOCK→ALLOW, mudança de direção, delta de score). Símbolos
# cronicamente aprovados em L3 com score estável NUNCA têm uma DecisionLog
# correspondente. Para o Shadow promover esses símbolos, construímos uma
# "decisão sintética" a partir do snapshot vivo de
# ``pipeline_watchlist_assets`` — mesmos atributos esperados por
# ``_create_from_decision`` (duck-typing), mas ``id=None`` para que o
# INSERT em ``shadow_trades`` grave ``decision_id=NULL`` (migration 057).

@dataclass
class _SyntheticDecision:
    """Decisão construída a partir do estado vivo da L3.

    Compatível por duck-typing com ``DecisionLog`` no único caminho que
    consome o objeto (``_create_from_decision``): acesso a ``.id``,
    ``.user_id``, ``.symbol``, ``.strategy``, ``.direction``, ``.metrics``
    e ``.created_at``. ``id=None`` é o sinal canônico de "sem decision_id
    real" — propagado como NULL na coluna ``shadow_trades.decision_id``.
    """
    user_id: Any
    symbol: str
    direction: str = "SPOT"
    strategy: Optional[str] = None
    id: Optional[int] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    metrics: Dict[str, Any] = field(default_factory=dict)


SHADOW_LOOKBACK_MINUTES = int(os.environ.get("SHADOW_LOOKBACK_MINUTES", "10"))
# Technical protocol identifier, not a business threshold. The operator still
# selects this implemented version through spot_engine.shadow.
SHADOW_TRAILING_CONTRACT_VERSION = "shadow_hwm_trailing_v1"


def _trailing_policy_from_spot_config(spot_config: Any) -> Dict[str, Any]:
    """Freeze the GUI-backed trailing contract for a new shadow trade."""
    trailing = spot_config.sell_flow.trailing
    selling = spot_config.selling
    return {
        "enabled": bool(trailing.enabled),
        "activation_profit_pct": float(trailing.activation_profit_pct),
        "hwm_trail_pct": float(trailing.hwm_trail_pct),
        "never_sell_at_loss": bool(selling.never_sell_at_loss),
        "min_profit_pct": float(selling.min_profit_pct),
        "safety_margin_above_entry_pct": float(
            selling.safety_margin_above_entry_pct
        ),
        "contract_version": str(spot_config.shadow.trailing_contract_version),
    }


def _shadow_user_config_from_spot_config(spot_config: Any) -> Dict[str, Any]:
    """Build the complete point-in-time Spot exit policy used by shadows."""
    return {
        "approved_source": spot_config.shadow.approved_source,
        "tp_pct": float(spot_config.selling.take_profit_pct),
        "sl_pct": float(spot_config.sell_flow.kill_switch.max_drawdown_from_hwm_pct),
        "amount_usdt": float(spot_config.shadow.amount_usdt),
        "timeout_candles": int(spot_config.shadow.timeout_candles),
        "ttt_enabled": bool(spot_config.shadow.ttt.enabled),
        "ttt_tp_pct": float(spot_config.shadow.ttt.tp_pct),
        "ttt_timeout_minutes": int(spot_config.shadow.ttt.timeout_minutes),
        "trailing": _trailing_policy_from_spot_config(spot_config),
        "l3_single_profile_per_symbol_enabled": bool(
            spot_config.scanner.l3_single_profile_per_symbol_enabled
        ),
        "l3_rejected_single_profile_per_symbol_enabled": bool(
            spot_config.scanner.l3_rejected_single_profile_per_symbol_enabled
        ),
        "l3_profile_consolidation_rule_version": (
            spot_config.scanner.l3_profile_consolidation_rule_version
        ),
    }


def _shadow_user_config_from_persisted(raw_config: Any) -> Dict[str, Any]:
    """Validate the persisted Shadow block without schema-default fallback."""
    from ..schemas.spot_engine_config import SpotEngineConfig

    if not isinstance(raw_config, dict) or not isinstance(raw_config.get("shadow"), dict):
        raise ValueError("shadow_config_missing: spot_engine.shadow is required")
    shadow = raw_config["shadow"]
    required = {"amount_usdt", "timeout_candles", "trailing_contract_version", "ttt"}
    missing = sorted(required - set(shadow))
    if missing:
        raise ValueError(f"shadow_config_missing: spot_engine.shadow missing {missing}")
    if not isinstance(shadow.get("ttt"), dict):
        raise ValueError("shadow_config_missing: spot_engine.shadow.ttt is required")
    missing_ttt = sorted({"enabled", "tp_pct", "timeout_minutes"} - set(shadow["ttt"]))
    if missing_ttt:
        raise ValueError(f"shadow_config_missing: spot_engine.shadow.ttt missing {missing_ttt}")
    return _shadow_user_config_from_spot_config(
        SpotEngineConfig.from_config_json(raw_config)
    )


def _require_persisted_ml_shadow_config(raw_config: Any) -> Dict[str, Any]:
    """Require the complete persisted ML Shadow projection for new trades."""
    from ..schemas.strategy_settings import MLShadowConfig, ML_SHADOW_KEYS

    if not isinstance(raw_config, dict):
        raise ValueError("ml_shadow_config_missing: config_type=ml is required")
    missing = sorted(set(ML_SHADOW_KEYS) - set(raw_config))
    if missing:
        raise ValueError(f"ml_shadow_config_missing: ml missing {missing}")
    projection = {key: raw_config[key] for key in ML_SHADOW_KEYS}
    MLShadowConfig.model_validate(projection)
    return dict(raw_config)


def _apply_barrier_params(user_config: dict, ml_config: dict) -> dict:
    """Merge ML-owned barrier parameters into the strategy config.

    When shadow_barrier_mode='ATR_DYNAMIC', _create_from_decision overrides
    sl_pct using per-asset atr_percent. Fase 1 (D1=A, shadow_atr_dynamic_v2):
    when shadow_atr_multiplier_tp is configured, tp_pct is ATR-scaled too,
    under the same clamp [shadow_barrier_min_pct, shadow_barrier_max_pct].
    Without that key the TP keeps following the Strategies Module (v1).
    """
    ml_config = ml_config or {}
    active_contract = ml_config.get("ml_active_barrier_contract_version")
    # Carimbo do contrato ativo propagado para o write path — _create_from_decision
    # usa isto para exigir fail-closed as chaves do contrato v2 (P1 Fase 1.6).
    user_config["ml_active_barrier_contract_version"] = active_contract
    user_config["ml_l3_managed_exit"] = deepcopy(ml_config.get("ml_l3_managed_exit"))
    user_config["ml_feature_contract"] = deepcopy(ml_config.get("ml_feature_contract") or {})
    user_config["shadow_barrier_mode"] = ml_config.get("shadow_barrier_mode")
    # SHADOW_FIXED_EXIT_POLICY: explicit Shadow values never write into Spot.
    fixed_tp = ml_config.get("shadow_fixed_tp_pct")
    fixed_sl = ml_config.get("shadow_fixed_sl_pct")
    only_tp_sl = ml_config.get("shadow_only_tp_sl") is True
    if (fixed_tp is None) != (fixed_sl is None):
        raise ValueError("shadow_fixed_barriers_incomplete")
    if fixed_tp is not None:
        if not (0 < float(fixed_tp) <= 100 and 0 < float(fixed_sl) < 100):
            raise ValueError("shadow_fixed_barriers_invalid")
        if user_config["shadow_barrier_mode"] == "FIXED":
            user_config["tp_pct"] = float(fixed_tp)
            user_config["sl_pct"] = float(fixed_sl)
    if only_tp_sl:
        if user_config["shadow_barrier_mode"] != "FIXED" or fixed_tp is None:
            raise ValueError("shadow_only_tp_sl_requires_fixed_barriers")
        user_config["timeout_candles"] = 0
        user_config["trailing"] = {**(user_config.get("trailing") or {}), "enabled": False}
    user_config["shadow_only_tp_sl"] = only_tp_sl

    user_config["shadow_atr_timeframe"] = ml_config.get("shadow_atr_timeframe")
    user_config["tp_atr_multiplier"] = ml_config.get("shadow_atr_multiplier_tp")
    user_config["sl_atr_multiplier"] = ml_config.get("shadow_atr_multiplier_sl")
    user_config["sl_min_pct"] = ml_config.get("shadow_barrier_min_pct")
    user_config["sl_max_pct"] = ml_config.get("shadow_barrier_max_pct")
    user_config["ml_fee_roundtrip_pct"] = ml_config.get("ml_fee_roundtrip_pct")
    user_config["shadow_measurement_timeframe_priority"] = ml_config.get(
        "shadow_measurement_timeframe_priority"
    )
    user_config["shadow_entry_max_lag_seconds"] = ml_config.get(
        "shadow_entry_max_lag_seconds"
    )
    user_config["shadow_barrier_geometry_policy"] = ml_config.get(
        "shadow_barrier_geometry_policy", "LEGACY_INDEPENDENT_CLAMP"
    )
    user_config["shadow_canonical_barrier_enabled"] = bool(
        ml_config.get("shadow_canonical_barrier_enabled", False)
    )
    user_config["shadow_canonical_barrier_profile_allowlist"] = deepcopy(
        ml_config.get("shadow_canonical_barrier_profile_allowlist") or []
    )
    user_config["shadow_canonical_barrier_policy_version"] = ml_config.get(
        "shadow_canonical_barrier_policy_version",
        "shadow_closed_ohlcv_first_touch_v2",
    )
    user_config["ml_win_fast_threshold_seconds"] = ml_config.get(
        "ml_win_fast_threshold_seconds"
    )
    # Bloco A.3: per-source monitoring mode map, resolved to the concrete
    # mode for this Shadow's own source by the caller (which knows it) at
    # snapshot-build time -- see _resolve_shadow_monitor_mode.
    user_config["shadow_monitor_mode_by_source"] = deepcopy(
        ml_config.get("shadow_monitor_mode_by_source") or {}
    )
    user_config.pop("shadow_tp_pct", None)
    return user_config


def _resolve_shadow_monitor_mode(user_config: dict, source: str) -> str:
    """Bloco A.3: resolve the per-source monitoring mode frozen for a new
    Shadow. An unmapped source defaults to CONTINUOUS -- fail-open on
    cadence, never silently drops a Shadow into OFF because of a missing
    map entry."""
    modes = user_config.get("shadow_monitor_mode_by_source") or {}
    mode = str(modes.get(source) or "CONTINUOUS")
    if mode not in ("CONTINUOUS", "BATCH", "OFF"):
        return "CONTINUOUS"
    return mode


def _resolve_atr_barriers(
    atr_pct: float, tp_pct: float, sl_pct: float, user_config: dict
) -> tuple:
    """Fase 1 (D1=A): barreiras ATR-dinâmicas sob clamp compartilhado.

    SL é sempre ATR-escalado quando há ATR válido; TP só quando
    tp_atr_multiplier está configurado (contrato shadow_atr_dynamic_v2).
    ATR ausente/zero preserva os valores recebidos (v1 behaviour).
    """
    if atr_pct <= 0.0:
        return tp_pct, sl_pct
    _sl_mult = float(user_config["sl_atr_multiplier"])
    _clamp_min = float(user_config["sl_min_pct"])
    _clamp_max = float(user_config["sl_max_pct"])
    geometry_policy = user_config.get(
        "shadow_barrier_geometry_policy", "LEGACY_INDEPENDENT_CLAMP"
    )
    _tp_mult = user_config.get("tp_atr_multiplier")
    if geometry_policy == "LEGACY_INDEPENDENT_CLAMP":
        sl_pct = max(_clamp_min, min(_clamp_max, atr_pct * _sl_mult))
        if _tp_mult is not None:
            tp_pct = max(_clamp_min, min(_clamp_max, atr_pct * float(_tp_mult)))
    elif geometry_policy == "SL_ANCHORED_RATIO":
        sl_pct = max(_clamp_min, min(_clamp_max, atr_pct * _sl_mult))
        if _tp_mult is not None:
            tp_pct = sl_pct * (float(_tp_mult) / _sl_mult)
    elif geometry_policy == "ATR_CLAMPED_BEFORE_MULTIPLY":
        atr_base = max(_clamp_min, min(_clamp_max, atr_pct))
        sl_pct = atr_base * _sl_mult
        if _tp_mult is not None:
            tp_pct = atr_base * float(_tp_mult)
    else:
        raise ValueError(f"shadow_barrier_geometry_policy_invalid: {geometry_policy!r}")
    return tp_pct, sl_pct


def _resolve_barrier_contract_version(
    barrier_mode: str, tp_atr_mult, active_contract: str | None = None
) -> str:
    """Carimbo do contrato de barreira gravado no INSERT (imutável depois).

    v2 exige ATR_DYNAMIC com multiplicador de TP configurado; qualquer outra
    combinação mantém o carimbo v1 do modo vigente.
    """
    if barrier_mode == "ATR_DYNAMIC" and tp_atr_mult is not None:
        if active_contract == BARRIER_CONTRACT_ATR_DYNAMIC_V3:
            return BARRIER_CONTRACT_ATR_DYNAMIC_V3
        return BARRIER_CONTRACT_ATR_DYNAMIC_V2
    return f"shadow_{str(barrier_mode).lower()}_v1"


def _require_v2_barrier_config(user_config: dict, symbol: str) -> None:
    """Fail-closed do contrato de barreira ATR-dinâmico v2 (P1 Fase 1.6).

    Quando o contrato ATIVO declarado em config é ``shadow_atr_dynamic_v2``,
    TODAS as chaves de barreira devem estar presentes e numéricas e o modo deve
    ser ``ATR_DYNAMIC``. Chave ausente/inválida levanta ``ValueError`` — a linha
    NÃO é criada, em vez de degradar silenciosamente para uma barreira fixa.
    Mesmo padrão fail-closed dos helpers ``_require_*_config`` da Fase 1.5.
    """
    required = (
        ("shadow_atr_multiplier_tp", user_config.get("tp_atr_multiplier")),
        ("shadow_atr_multiplier_sl", user_config.get("sl_atr_multiplier")),
        ("shadow_barrier_min_pct", user_config.get("sl_min_pct")),
        ("shadow_barrier_max_pct", user_config.get("sl_max_pct")),
    )
    for cfg_key, value in required:
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"barrier_v2_missing_{cfg_key}: contrato ativo "
                f"{BARRIER_CONTRACT_ATR_DYNAMIC_V2} exige {cfg_key} numérico em "
                f"config_profiles(config_type='ml'); symbol={symbol} "
                f"value={value!r} — linha NÃO criada"
            )
    timeframe = user_config.get("shadow_atr_timeframe")
    if not isinstance(timeframe, str) or not timeframe.strip():
        raise ValueError(
            f"barrier_v2_missing_shadow_atr_timeframe: contrato ativo "
            f"{BARRIER_CONTRACT_ATR_DYNAMIC_V2} exige shadow_atr_timeframe "
            f"em config_profiles(config_type='ml'); symbol={symbol} "
            f"value={timeframe!r} — linha NÃO criada"
        )
    mode = user_config.get("shadow_barrier_mode")
    if mode != "ATR_DYNAMIC":
        raise ValueError(
            f"barrier_v2_mode_mismatch: contrato ativo "
            f"{BARRIER_CONTRACT_ATR_DYNAMIC_V2} exige shadow_barrier_mode="
            f"ATR_DYNAMIC, got {mode!r}; symbol={symbol} — linha NÃO criada"
        )


async def _load_point_in_time_atr_pct(
    db: AsyncSession,
    *,
    symbol: str,
    timeframe: str,
    as_of: datetime,
) -> tuple[Optional[float], Optional[datetime]]:
    """SHADOW_STRUCTURAL_ATR: read its owning group at/before the decision.

    A newer microstructure row is intentionally partial and cannot erase ATR.
    Keep the latest structural row even when invalid: never fall back past an
    invalid structural measurement or to a value computed after the decision.
    """
    result = await db.execute(
        text(
            """
            SELECT time,
                   COALESCE(
                       indicators_json #>> '{atr_percent,value}',
                       indicators_json #>> '{atr_pct,value}'
                   ) AS atr_pct
              FROM indicators
             WHERE symbol = :symbol
               AND market_type = 'spot'
               AND timeframe = :timeframe
               AND scheduler_group = 'structural'
               AND time <= :as_of
             ORDER BY time DESC
             LIMIT 1
            """
        ),
        {"symbol": symbol, "timeframe": timeframe, "as_of": as_of},
    )
    row = result.fetchone()
    if row is None or row.atr_pct is None:
        return None, None
    try:
        atr_pct = float(row.atr_pct)
    except (TypeError, ValueError):
        return None, row.time
    return (atr_pct if atr_pct > 0 else None), row.time


async def _load_point_in_time_atr_map(
    db: AsyncSession,
    *,
    symbols: List[str],
    timeframe: str,
    as_of: datetime,
) -> Dict[str, tuple[float, datetime]]:
    """Batch variant used by Strategy Lab shadow writers."""
    if not symbols:
        return {}
    result = await db.execute(
        text(
            """
            SELECT DISTINCT ON (symbol)
                   symbol,
                   time,
                   COALESCE(
                       indicators_json #>> '{atr_percent,value}',
                       indicators_json #>> '{atr_pct,value}'
                   ) AS atr_pct
              FROM indicators
             WHERE symbol = ANY(CAST(:symbols AS varchar[]))
               AND market_type = 'spot'
               AND timeframe = :timeframe
               AND scheduler_group = 'structural'
               AND time <= :as_of
             ORDER BY symbol, time DESC
            """
        ),
        {
            "symbols": sorted(set(symbols)),
            "timeframe": timeframe,
            "as_of": as_of,
        },
    )
    out: Dict[str, tuple[float, datetime]] = {}
    for row in result.fetchall():
        try:
            value = float(row.atr_pct)
        except (TypeError, ValueError):
            continue
        if value > 0:
            out[str(row.symbol)] = (value, row.time)
    return out


async def _load_lab_barrier_config(user_id) -> dict:
    """Carrega config_profiles(ml) e devolve os parâmetros de barreira do lab.

    Mesma fonte de verdade do L3 canônico (``_apply_barrier_params``). Ausência
    ou falha de carga bloqueia a criação; nunca degrada para FIXED.
    """
    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile

    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            row = res.scalar_one_or_none()
            if row is None:
                raise ValueError("ml_shadow_config_missing: config_type=ml is required")
            ml_cfg = _require_persisted_ml_shadow_config(row.config_json)
    except Exception:
        logger.exception(
            "[StrategyLab] persisted ML barrier config load failed user=%s; fail closed",
            user_id,
        )
        raise
    return _apply_barrier_params({}, ml_cfg)


def _resolve_lab_barrier(
    features_flat: Dict[str, Any],
    tp_pct: float,
    sl_pct: float,
    barrier_cfg: dict,
    *,
    symbol: str,
    log_tag: str,
) -> Optional[tuple]:
    """Resolve ``(barrier_mode, tp_eff, sl_eff, contract_version)`` para o lab.

    Espelha o write-path canônico (``_create_from_decision`` :938-964):
    - contrato v2 ativo + ATR ausente/zero → ``None`` (linha NÃO criada, fail-closed)
    - contrato v2 ativo → TP/SL = clamp(atr×mult) e carimbo shadow_atr_dynamic_v2
    - sem contrato v2 ativo → legacy FIXED com carimbo shadow_fixed_v1 (inalterado)

    Pré-condição: sob contrato v2 o caller já validou as chaves via
    ``_require_v2_barrier_config`` (uma vez, antes do loop de símbolos).
    """
    active = barrier_cfg.get("ml_active_barrier_contract_version")
    if active not in {
        BARRIER_CONTRACT_ATR_DYNAMIC_V2,
        BARRIER_CONTRACT_ATR_DYNAMIC_V3,
    }:
        return "FIXED", barrier_cfg.get("tp_pct", tp_pct), barrier_cfg.get("sl_pct", sl_pct), "shadow_fixed_v1"
    _atr_raw = features_flat.get("atr_percent")
    if _atr_raw is None:
        _atr_raw = features_flat.get("atr_pct")
    try:
        _atr = float(_atr_raw if _atr_raw is not None else 0.0)
    except (TypeError, ValueError):
        _atr = 0.0
    if _atr <= 0.0:
        logger.info(
            "[%s] barrier_v2_atr_unavailable symbol=%s atr=%r — linha NÃO criada",
            log_tag, symbol, _atr_raw,
        )
        return None
    tp_eff, sl_eff = _resolve_atr_barriers(_atr, tp_pct, sl_pct, barrier_cfg)
    mode = barrier_cfg.get("shadow_barrier_mode")
    version = _resolve_barrier_contract_version(
        mode, barrier_cfg.get("tp_atr_multiplier"), active
    )
    if version != active:
        # Defensivo: após _require_v2_barrier_config isto não deve ocorrer.
        raise ValueError(
            f"barrier_contract_degraded: active={active} produced={version} "
            f"symbol={symbol} — linha NÃO criada"
        )
    return mode, tp_eff, sl_eff, version


def _build_economic_config_snapshot(
    *,
    tp_pct,
    sl_pct,
    timeout_candles,
    amount_usdt,
    ttt_enabled,
    ttt_tp_pct,
    ttt_timeout_minutes,
    user_config,
    barrier_mode,
    tp_atr_mult,
    barrier_contract_version,
    native_capture,
    barrier_atr_pct_used=None,
    barrier_atr_timeframe=None,
    barrier_atr_source_at=None,
) -> dict:
    """Fase 1 B.1 — contrato econômico completo, cópia point-in-time da
    config vigente na criação (nunca referência à config viva)."""
    return {
        "shadow_only_tp_sl": bool(user_config.get("shadow_only_tp_sl")),
        "tp_pct": tp_pct,
        "sl_pct": sl_pct,
        "timeout_candles": timeout_candles,
        "amount_usdt": amount_usdt,
        # TTT policy snapshot (migration 065)
        "ttt_enabled": ttt_enabled,
        "ttt_tp_pct": ttt_tp_pct,
        "ttt_timeout_minutes": ttt_timeout_minutes,
        # ML fee key: monitor reads this to compute net_return_pct at close (B1 fix)
        "ml_fee_roundtrip_pct": user_config.get("ml_fee_roundtrip_pct"),
        "barrier_mode": barrier_mode,
        "barrier_atr_pct_used": barrier_atr_pct_used,
        "barrier_atr_timeframe": barrier_atr_timeframe,
        "barrier_atr_source_at": (
            barrier_atr_source_at.isoformat()
            if isinstance(barrier_atr_source_at, datetime)
            else None
        ),
        "atr_multiplier_tp": tp_atr_mult,
        "atr_multiplier_sl": user_config.get("sl_atr_multiplier"),
        "clamp_min": user_config.get("sl_min_pct"),
        "clamp_max": user_config.get("sl_max_pct"),
        "win_fast_threshold_seconds": user_config.get("ml_win_fast_threshold_seconds"),
        "feature_schema_version": native_capture.feature_schema_version,
        "label_contract_version": LABEL_CONTRACT_VERSION,
        "barrier_contract_version": barrier_contract_version,
        "barrier_geometry_policy": user_config.get(
            "shadow_barrier_geometry_policy", "LEGACY_INDEPENDENT_CLAMP"
        ),
        "barrier_configured_ratio": (
            float(tp_atr_mult) / float(user_config.get("sl_atr_multiplier"))
            if tp_atr_mult is not None and user_config.get("sl_atr_multiplier")
            else None
        ),
        "barrier_effective_ratio": (
            float(tp_pct) / float(sl_pct) if sl_pct else None
        ),
        "canonical_barrier_evaluator": {
            "enabled": bool(user_config.get("shadow_canonical_barrier_enabled")),
            "profile_allowlist": deepcopy(
                user_config.get("shadow_canonical_barrier_profile_allowlist") or []
            ),
            "policy_version": user_config.get(
                "shadow_canonical_barrier_policy_version"
            ),
            "source": "ohlcv",
            "timeframe": "1m",
            "candle_policy": "CLOSED_ONLY",
            "intrabar_convention": "SL_FIRST",
        },
        "capture_contract_version": native_capture.capture_contract_version,
        "trailing": deepcopy(user_config.get("trailing")),
        "shadow_measurement_timeframe_priority": deepcopy(
            user_config.get("shadow_measurement_timeframe_priority")
        ),
        "shadow_entry_max_lag_seconds": user_config.get(
            "shadow_entry_max_lag_seconds"
        ),
    }


def _merge_ml_shadow_config(user_config: dict, ml_config: dict) -> dict:
    """Return a copy carrying the complete ML shadow economic contract."""
    merged = dict(user_config or {})
    _apply_barrier_params(merged, ml_config or {})
    return merged


def _resolve_shadow_tp_pct(user_config: Dict[str, Any]) -> float:
    """Resolve TP exclusively from the active Strategies Module payload."""
    return float(user_config.get("tp_pct") or 0.0)


async def _load_ml_shadow_config(user_id, user_config: dict) -> dict:
    """Load the active ML config for legacy execution-gate shadow writers.

    execute_buy passes the spot-engine barrier to safe_create_from_symbol_skip
    and safe_bulk_create_from_user_skip.  Without this merge those canonical
    L3 writers receive the ML-owned SL barrier policy while preserving the
    Strategies Module TP.
    """
    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    ml_config: Dict[str, Any] = {}
    merged = dict(user_config or {})
    try:
        async with CeleryAsyncSessionLocal() as db:
            result = await db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            row = result.scalar_one_or_none()
            if row is None:
                raise ValueError("ml_shadow_config_missing: config_type=ml is required")
            ml_config = _require_persisted_ml_shadow_config(row.config_json)
            if not merged:
                spot_result = await db.execute(
                    select(ConfigProfile).where(
                        ConfigProfile.user_id == user_id,
                        ConfigProfile.config_type == "spot_engine",
                        ConfigProfile.is_active.is_(True),
                    ).limit(1)
                )
                spot_row = spot_result.scalar_one_or_none()
                if spot_row is None:
                    raise ValueError(
                        "shadow_config_missing: config_type=spot_engine is required"
                    )
                merged = _shadow_user_config_from_persisted(
                    spot_row.config_json
                )
    except Exception:
        logger.exception("[shadow] ML barrier config load failed user=%s", user_id)
        raise
    if not merged:
        raise ValueError("shadow_config_missing: persisted spot_engine config is required")
    return _merge_ml_shadow_config(merged, ml_config)

SHADOW_SOURCE_L3 = "L3"
SHADOW_SOURCE_L3_CONSOLIDATED = "L3_CONSOLIDATED"
APPROVED_SHADOW_SOURCES = (SHADOW_SOURCE_L3, SHADOW_SOURCE_L3_CONSOLIDATED)
# Shadows de ativos rejeitados na L3 — usados exclusivamente para dados ML.
# Segregados por source para nunca contaminar métricas de aprovados.
SHADOW_SOURCE_L3_REJECTED = "L3_REJECTED"
# BLOCO B — espectro completo da watchlist L1 spot (nova arquitetura ML).
# Captura TODOS os símbolos pós-filtro estrutural, não apenas aprovados L3.
# Isso elimina o viés de seleção que causava winrate ~76% no dataset antigo.
# WATCHLIST_FUT reservado para fase futures (não criar agora).
SHADOW_SOURCE_WATCHLIST_SPOT = "WATCHLIST_SPOT"
# L1_SPECTRUM — fonte exclusiva de treino do ML (migration 073+).
# Capturado na promoção L1, ANTES de qualquer filtro de qualidade.
# Stream B (L3) continua em paralelo para validação de política.
SHADOW_SOURCE_L1_SPECTRUM = "L1_SPECTRUM"
# Camada contrafactual: shadow para TODOS os ativos que chegaram ao gate L3,
# independente da decisão ALLOW/BLOCK. Usado para análise de política e ML.
SHADOW_SOURCE_L3_SIMULATED = "L3_SIMULATED"
# Strategy Lab attributed shadows — distinct from canonical L3 so the
# ux_shadow_running_user_source partial index (profile_id IS NULL) never fires.
# Multiple profiles can shadow the same symbol simultaneously.
SHADOW_SOURCE_L3_LAB = "L3_LAB"
_VALID_SHADOW_SOURCES = (
    SHADOW_SOURCE_L3_CONSOLIDATED,
    SHADOW_SOURCE_L3,
    SHADOW_SOURCE_L3_REJECTED,
    SHADOW_SOURCE_WATCHLIST_SPOT,
    SHADOW_SOURCE_L1_SPECTRUM,
    SHADOW_SOURCE_L3_SIMULATED,
    SHADOW_SOURCE_L3_LAB,
)

# ── Contract version stamps (Fase 1) — fonte única em app/ml/dataset_config.
# BARRIER v2 é estampado apenas quando o multiplicador de TP está configurado;
# linhas criadas sem shadow_atr_multiplier_tp mantêm o carimbo v1 (TP segue o
# Strategies Module).
try:
    from ..ml.dataset_config import (
        BARRIER_CONTRACT_ATR_DYNAMIC_V2,
        BARRIER_CONTRACT_ATR_DYNAMIC_V3,
        LABEL_CONTRACT_VERSION,
    )
except ImportError:  # pragma: no cover
    from backend.app.ml.dataset_config import (
        BARRIER_CONTRACT_ATR_DYNAMIC_V2,
        BARRIER_CONTRACT_ATR_DYNAMIC_V3,
        LABEL_CONTRACT_VERSION,
    )

_ACTIVE_PROFILE_SHADOW_STATUSES = ("RUNNING", "PENDING")
_ACTIVE_PROFILE_SHADOW_EXISTS_SQL = text("""
    SELECT 1
      FROM shadow_trades
     WHERE profile_id = CAST(:profile_id AS UUID)
       AND symbol = :symbol
       AND source = :source
       AND status IN ('RUNNING', 'PENDING')
     LIMIT 1
""")
_ACTIVE_PROFILE_SHADOW_SYMBOLS_SQL = text("""
    SELECT DISTINCT symbol
      FROM shadow_trades
     WHERE profile_id = CAST(:profile_id AS UUID)
       AND source = :source
       AND status IN ('RUNNING', 'PENDING')
""")


# ── helpers internos ─────────────────────────────────────────────────────────


def _integrity_error_constraint_name(exc: IntegrityError) -> Optional[str]:
    """Best-effort extraction of the PostgreSQL constraint/index name."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    if name:
        return str(name)

    message = str(orig or exc)
    for known in ("uq_shadow_lab_active_profile_symbol", "ux_shadow_l1_symbol_entry"):
        if known in message:
            return known
    return None


def _is_active_profile_shadow_conflict(exc: IntegrityError) -> bool:
    """Return True when the partial unique active-profile dedup fired."""
    return _integrity_error_constraint_name(exc) == "uq_shadow_lab_active_profile_symbol"


def _is_l1_duplicate_conflict(exc: IntegrityError) -> bool:
    """Return True when the L1_SPECTRUM natural-key dedup index fired.

    Fase 1.3 (I10): ux_shadow_l1_symbol_entry impede duas capturas do mesmo
    (user_id, symbol, entry_timestamp) por scans consecutivos do pipeline_scan.
    """
    return _integrity_error_constraint_name(exc) == "ux_shadow_l1_symbol_entry"


async def _has_active_profile_shadow(
    db: AsyncSession,
    profile_id: Any,
    symbol: str,
    source: str,
) -> bool:
    """Fast preflight for active profile-attributed shadows."""
    if not profile_id or not symbol or not source:
        return False
    result = await db.execute(
        _ACTIVE_PROFILE_SHADOW_EXISTS_SQL,
        {
            "profile_id": str(profile_id),
            "symbol": symbol,
            "source": source,
        },
    )
    return result.first() is not None


async def _load_active_profile_shadow_symbols(
    db: AsyncSession,
    profile_id: Any,
    source: str,
) -> set[str]:
    """Load currently active symbols for one profile/source pair."""
    if not profile_id or not source:
        return set()
    result = await db.execute(
        _ACTIVE_PROFILE_SHADOW_SYMBOLS_SQL,
        {
            "profile_id": str(profile_id),
            "source": source,
        },
    )
    return {row.symbol for row in result.fetchall()}


def _validate_temporal_param(
    value: Any,
    *,
    param_name: str,
    symbol: Optional[str] = None,
    decision_id: Optional[Any] = None,
) -> Optional[datetime]:
    """Valida que ``value`` pode ser bound como timestamptz numa query raw.

    Defesa contra o storm Cloud SQL 2026-05-19/20 (Task #309): qualquer
    `timedelta`, `None`, `str`, `int`, etc. passado como parâmetro de
    `time <= :param` quebra com ``operator does not exist: timestamp
    with time zone <= interval`` (asyncpg encoda timedelta como
    INTERVAL). A transação aborta, e toda statement subsequente naquela
    sessão cai em cascata com ``current transaction is aborted``.

    Retorna o próprio ``datetime`` se válido; ``None`` (com log de erro
    estruturado) caso contrário. O caller DEVE abortar APENAS o bloco
    que depende desse parâmetro — não a função inteira — para preservar
    enriquecimento parcial.
    """
    if isinstance(value, datetime):
        return value
    logger.error(
        "[shadow] temporal param inválido (%s=%r type=%s symbol=%s decision_id=%s) "
        "— bloco pulado para evitar 'timestamptz <= interval' (storm 2026-05-19, Task #309)",
        param_name, value, type(value).__name__, symbol, decision_id,
    )
    return None


async def _next_1m_open(
    db: AsyncSession, symbol: str, after_ts: datetime
) -> tuple[Optional[float], Optional[datetime]]:
    """Open + timestamp da próxima candle 1m de ``ohlcv`` após ``after_ts``.

    Mantido como **fallback** legado para shadows criados antes do fluxo
    "entry-at-decision-time" (Task 2026-05-13). Novo fluxo prefere
    :func:`_get_current_price_multi_tf` para nunca deixar um shadow em
    PENDING — a entrada é o preço corrente no instante da decisão.
    """
    res = await db.execute(
        text(
            """
            SELECT open, time
              FROM ohlcv
             WHERE symbol = :s
               AND timeframe = '1m'
               AND time > :t
             ORDER BY time ASC
             LIMIT 1
            """
        ),
        {"s": symbol, "t": after_ts},
    )
    row = res.fetchone()
    if row is None or row.open is None:
        return None, None
    if not isinstance(row.time, datetime):
        logger.error(
            "[shadow] _next_1m_open: ohlcv.time não-datetime "
            "(type=%s value=%r symbol=%s) — retornando None",
            type(row.time).__name__, row.time, symbol,
        )
        return None, None
    return float(row.open), row.time


async def _get_current_price_multi_tf(
    db: AsyncSession,
    symbol: str,
    *,
    as_of: Optional[datetime] = None,
) -> tuple[Optional[float], Optional[datetime]]:
    """Último ``close`` disponível de ``ohlcv`` em qualquer timeframe rápido.

    Por que multi-timeframe: em produção o coletor não ingere 1m
    universalmente — muitos símbolos só têm 5m / 15m / 30m. Limitar a
    1m deixava o shadow eternamente sem entry_price (status PENDING),
    quebrando a expectativa do usuário de "executar trade simulado com
    o preço do momento" assim que a decisão ALLOW chega.

    Estratégia: pegar a candle MAIS RECENTE entre 1m/5m/15m/30m e usar
    ``close`` como preço de entrada simulado + ``time`` como
    ``entry_timestamp``. Cobertura prática perto de 100% do pool ativo.
    """
    res = await db.execute(
        text(
            """
            SELECT close, time
              FROM ohlcv
             WHERE symbol = :s
               AND timeframe IN ('1m', '5m', '15m', '30m')
               AND (
                   CAST(:as_of AS timestamptz) IS NULL
                   OR time <= CAST(:as_of AS timestamptz)
               )
             ORDER BY time DESC
             LIMIT 1
            """
        ),
        {"s": symbol, "as_of": as_of},
    )
    row = res.fetchone()
    if row is None or row.close is None:
        return None, None
    if not isinstance(row.time, datetime):
        logger.error(
            "[shadow] _get_current_price_multi_tf: ohlcv.time não-datetime "
            "(type=%s value=%r symbol=%s) — retornando None",
            type(row.time).__name__, row.time, symbol,
        )
        return None, None
    return float(row.close), row.time


async def _get_current_ohlc_multi_tf(
    db: AsyncSession,
    symbol: str,
    *,
    as_of: Optional[datetime] = None,
) -> tuple[Optional[float], Optional[float], Optional[datetime]]:
    """``high``/``low`` da candle mais recente de ``ohlcv`` (1m/5m/15m/30m).

    Sibling de ``_get_current_price_multi_tf`` (que só expõe ``close``).
    Existe para alimentar o tracking de MAE/MFE (``min_price_post_entry``/
    ``max_price_post_entry``) com os extremos reais da candle, em vez de
    apenas o ``close`` — sem alterar o retorno/contrato da função original,
    que tem outros 2 call sites (resolução de entry_price) cujo comportamento
    não deve mudar.
    """
    res = await db.execute(
        text(
            """
            SELECT high, low, time
              FROM ohlcv
             WHERE symbol = :s
               AND timeframe IN ('1m', '5m', '15m', '30m')
               AND (
                   CAST(:as_of AS timestamptz) IS NULL
                   OR time <= CAST(:as_of AS timestamptz)
               )
             ORDER BY time DESC
             LIMIT 1
            """
        ),
        {"s": symbol, "as_of": as_of},
    )
    row = res.fetchone()
    if row is None or row.high is None or row.low is None:
        return None, None, None
    if not isinstance(row.time, datetime):
        logger.error(
            "[shadow] _get_current_ohlc_multi_tf: ohlcv.time não-datetime "
            "(type=%s value=%r symbol=%s) — retornando None",
            type(row.time).__name__, row.time, symbol,
        )
        return None, None, None
    return float(row.high), float(row.low), row.time


async def _get_market_metadata_price(
    db: AsyncSession, symbol: str
) -> tuple[Optional[float], Optional[datetime]]:
    """Preço corrente vindo de ``market_metadata`` (ticker REST, refresh ~60s).

    Por que não ``ohlcv`` aqui (Task #292): muitos símbolos do pool só têm
    candle 5m/15m/30m. ``_get_current_price_multi_tf`` lê o close da candle
    fechada mais recente — pode ter até 30 min de defasagem em relação ao
    preço real do mercado. ``market_metadata.price`` é atualizado a cada
    ciclo de ``collect_all`` (≈60s) com o ticker REST do Gate.io e é
    exatamente a fonte que o frontend mostra como "current_price" para o
    usuário. Usar a mesma fonte garante que o monitor feche os trades
    consistentemente com o que o usuário vê na UI (TP/SL visíveis ⇒ TP/SL
    fechados).
    """
    res = await db.execute(
        text(
            """
            SELECT price, last_updated
              FROM market_metadata
             WHERE symbol = :s
            """
        ),
        {"s": symbol},
    )
    row = res.fetchone()
    if row is None or row.price is None:
        return None, None
    try:
        price = float(row.price)
    except (TypeError, ValueError):
        return None, None
    if row.last_updated is not None and not isinstance(row.last_updated, datetime):
        logger.error(
            "[shadow] _get_market_metadata_price: last_updated não-datetime "
            "(type=%s value=%r symbol=%s) — retornando ts=None",
            type(row.last_updated).__name__, row.last_updated, symbol,
        )
        return price, None
    return price, row.last_updated


async def _resolve_decision(
    db: AsyncSession,
    user_id,
    symbol: str,
    lookback_minutes: Optional[int] = SHADOW_LOOKBACK_MINUTES,
) -> Optional[DecisionLog]:
    """Mais recente promoção L3 spot (decision='ALLOW' AND direction='SPOT')
    para (user_id, symbol).

    ``lookback_minutes=None`` desativa o filtro de tempo — útil para o
    backfill do monitor, onde o símbolo pode estar em ALLOW estável há
    horas sem nova transição de estado (``_should_log_decision`` só grava
    transições). O ``ON CONFLICT (decision_id) DO NOTHING`` em
    ``_create_from_decision`` garante idempotência mesmo sem janela de tempo.

    Vocabulário canônico (Task #292): ``decisions_log.direction`` usa
    ``'LONG' | 'SHORT' | 'NEUTRAL' | 'SPOT'`` (uppercase). Shadow é
    **spot-only** hoje (capital simulado U$1000 USDT, sem leverage,
    long-only) — por isso filtramos APENAS por ``'SPOT'``, NÃO por
    ``'LONG'``. Aceitar ``'LONG'`` aqui contaminaria shadow_trades com
    decisões futures cuja semântica de TP/SL/timeout é diferente.

    Quando o Shadow para futures for habilitado (follow-up), criar um
    helper separado ``_resolve_futures_decision`` ou expandir o filtro
    com guard explícito de ``market_mode``.
    """
    q = (
        select(DecisionLog)
        .where(
            DecisionLog.user_id == user_id,
            DecisionLog.symbol == symbol,
            DecisionLog.decision == "ALLOW",
            DecisionLog.direction == "SPOT",
        )
        .order_by(DecisionLog.created_at.desc())
        .limit(1)
    )
    if lookback_minutes is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)
        q = q.where(DecisionLog.created_at >= cutoff)
    res = await db.execute(q)
    return res.scalar_one_or_none()


def _build_features_snapshot(decision: DecisionLog) -> Dict[str, Any]:
    """Constrói features_snapshot FLAT a partir de ``decision.metrics``.

    Crítico para Fase 6 (ML): ``DatasetBuilder.extract_features`` lê
    ``features_snapshot.get(feat)`` esperando escalares (float/bool/None)
    e chama ``float(value)`` se não for None. Mas
    ``decisions_log.metrics["indicators_snapshot"]`` (escrito por
    ``indicators_provider.build_indicators_snapshot``) tem forma
    ``{key: {"value": …, "source_group": …, "ts": …, "stale": …}}``.
    Copiar essa estrutura crua quebra o DatasetBuilder
    (``float({"value": …})`` → TypeError) e contamina o dataset com
    NaNs/zeros mascarados.

    Aqui achatamos para ``{key: scalar}`` extraindo apenas ``value``.
    Forward-compatible: qualquer key extra (além das ALL_BASE_FEATURES
    do builder) é preservada — ``.get()`` simplesmente ignora as
    desconhecidas. Keys ausentes (ex.: ``ema9``, ``volume_24h_usdt``)
    viram None no extract e são preenchidas com 0.0 pelo
    ``prepare_dataset.fillna``.

    Macro features (vix_value, btc_dominance, fear_greed_index, etc.) foram
    removidas das capturas — coleta de macro desativada.
    """
    metrics = decision.metrics or {}
    snap = metrics.get("indicators_snapshot") or {}
    if not isinstance(snap, dict):
        return {}
    flat: Dict[str, Any] = {}
    for key, entry in snap.items():
        if isinstance(entry, dict) and "value" in entry:
            value = entry.get("value")
        else:
            # Defensive: se um caller futuro persistir flat direto, mantém.
            value = entry
        # Indicator merge metadata can occasionally leak temporal values into
        # the flat map. Datetimes are context, not ML features, and break the
        # deterministic JSON hash used by capture_native_snapshot.
        if value is None or isinstance(value, (bool, int, float, str)):
            flat[key] = value
    return flat


# ── market context enrichment (migration 052, ML Fase 6) ────────────────────


# Símbolo canônico do BTC no banco (mesmo formato dos demais ativos —
# subscrito por `_USDT`). Usado pelas duas leituras de contexto BTC.
BTC_CONTEXT_SYMBOL = os.environ.get("SHADOW_BTC_CONTEXT_SYMBOL", "BTC_USDT")


async def enrich_market_context(
    db: AsyncSession,
    *,
    symbol: str,
    entry_timestamp: datetime,
    decision_id: Optional[int] = None,
) -> Dict[str, Optional[float]]:
    """Calcula os 4 campos de contexto de mercado para um shadow trade.

    Retorna sempre um dict com as 4 chaves (``btc_price_at_entry``,
    ``btc_change_1h_pct``, ``funding_rate_at_entry``,
    ``n_concurrent_signals``); valores faltantes vêm como ``None``
    (o caller decide se sobrescreve a coluna ou mantém o que já tinha).

    NUNCA falha: qualquer exceção isolada de cada query é convertida em
    ``None`` para a chave correspondente. Esse contrato garante que
    o monitor pode chamar essa função no caminho quente sem afetar
    TP/SL/timeout em caso de schema parcial / lock momentâneo.

    Fontes
    ------
    * ``btc_price_at_entry`` / ``btc_change_1h_pct``: ``ohlcv`` para
      ``BTC_USDT`` no timeframe ``1h``. Pega a candle mais recente
      ``time <= entry_timestamp`` (close = preço BTC âncora) e a candle
      anterior dentro de uma janela de 75 min para cobrir gaps de
      ingestão.
    * ``funding_rate_at_entry``: ``funding_rates`` (schema:
      ``time TIMESTAMPTZ, symbol VARCHAR(20), exchange VARCHAR(50),
      rate NUMERIC(10,6)``) — última leitura ``time <= entry_timestamp``
      do mesmo símbolo. Spot puro pode não ter funding (NULL — não
      falha).
    * ``n_concurrent_signals``: contagem de ``DISTINCT symbol`` em
      ``decisions_log`` com ``decision='ALLOW'`` no MESMO minuto da
      entrada. Inclui o próprio sinal (proxy de "concorrência" que o
      ML pode normalizar dividindo por 1).
    """
    out: Dict[str, Optional[float]] = {
        "btc_price_at_entry": None,
        "btc_change_1h_pct": None,
        "funding_rate_at_entry": None,
        "n_concurrent_signals": None,
    }
    # Defesa contra produtor errôneo (storm Cloud SQL 2026-05-19/20,
    # char 183 do `time <= :t` em ohlcv/funding_rates/decisions_log):
    # asyncpg encoda `timedelta` Python como INTERVAL no Postgres, então
    # `timestamptz <= :param` quebra com ``operator does not exist:
    # timestamp with time zone <= interval``. Sem guard, um único shadow
    # corrompido produz 3 erros raiz + 9 erros de cascata (transação
    # abortada) por ciclo do shadow_trade_monitor (Task #309).
    #
    # Estratégia (Task #309): validar TODOS os parâmetros temporais
    # bound em CADA bloco (`:t` ohlcv, `:t_anchor` ohlcv prev,
    # `:t` funding_rates, `:t` decisions_log). Se algum vier não-datetime,
    # abortamos APENAS o bloco afetado — campos não-afetados continuam
    # sendo enriquecidos (retorno parcial com None nos campos quebrados).
    entry_ts = _validate_temporal_param(
        entry_timestamp,
        param_name="entry_timestamp",
        symbol=symbol,
        decision_id=decision_id,
    )
    if entry_ts is None:
        return out

    # ── BTC anchor + 1h change ────────────────────────────────────────────
    try:
        res = await db.execute(
            text(
                """
                SELECT close, time
                  FROM ohlcv
                 WHERE symbol = :s
                   AND timeframe = '1h'
                   AND time <= :t
                 ORDER BY time DESC
                 LIMIT 1
                """
            ),
            {"s": BTC_CONTEXT_SYMBOL, "t": entry_ts},
        )
        cur_row = res.fetchone()
        if cur_row is not None and cur_row.close is not None:
            cur_close = float(cur_row.close)
            out["btc_price_at_entry"] = cur_close

            # Guard adicional: `cur_row.time` é coluna timestamptz, mas
            # se driver/migration corrompida devolver algo diferente
            # (timedelta, None, str), passar como :t_anchor reintroduz
            # o storm. Validar antes de bind. (Task #309)
            t_anchor = _validate_temporal_param(
                cur_row.time,
                param_name="t_anchor",
                symbol=symbol,
                decision_id=decision_id,
            )
            if t_anchor is not None:
                # Task #309 follow-up: mover a aritmética de intervalo para
                # Python elimina o padrão `:param - interval '...'` do SQL.
                # Esse padrão causa ``operator does not exist: timestamptz <=
                # interval`` porque asyncpg/PostgreSQL pode inferir :t_anchor
                # como INTERVAL (ao invés de TIMESTAMPTZ) durante o PREPARE,
                # mesmo quando o valor Python é um datetime válido — o
                # prepared-statement cache contaminado por uma execução
                # anterior com timedelta perpetua o tipo errado na sessão.
                # Passando datetimes pré-computados, asyncpg envia OID 1184
                # (TIMESTAMPTZ) e o PostgreSQL resolve ``TIMESTAMPTZ <=
                # TIMESTAMPTZ`` sem ambiguidade.
                t_60m_before = t_anchor - timedelta(minutes=60)
                t_135m_before = t_anchor - timedelta(minutes=135)
                prev_res = await db.execute(
                    text(
                        """
                        SELECT close
                          FROM ohlcv
                         WHERE symbol = :s
                           AND timeframe = '1h'
                           AND time <= :t_60m_before
                           AND time >= :t_135m_before
                         ORDER BY time DESC
                         LIMIT 1
                        """
                    ),
                    {"s": BTC_CONTEXT_SYMBOL, "t_60m_before": t_60m_before, "t_135m_before": t_135m_before},
                )
                prev_row = prev_res.fetchone()
                if prev_row is not None and prev_row.close is not None:
                    prev_close = float(prev_row.close)
                    if prev_close > 0:
                        out["btc_change_1h_pct"] = (
                            (cur_close - prev_close) / prev_close * 100.0
                        )
    except Exception:
        logger.exception(
            "[shadow] enrich_market_context: BTC OHLCV lookup failed "
            "(symbol=%s entry_ts=%s)",
            symbol, entry_ts,
        )

    # ── funding rate ──────────────────────────────────────────────────────
    try:
        res = await db.execute(
            text(
                """
                SELECT rate
                  FROM funding_rates
                 WHERE symbol = :s
                   AND time <= :t
                 ORDER BY time DESC
                 LIMIT 1
                """
            ),
            {"s": symbol, "t": entry_ts},
        )
        row = res.fetchone()
        if row is not None and row.rate is not None:
            out["funding_rate_at_entry"] = float(row.rate)
    except Exception:
        logger.exception(
            "[shadow] enrich_market_context: funding_rates lookup failed "
            "(symbol=%s entry_ts=%s)",
            symbol, entry_ts,
        )

    # ── concurrent signals (mesmo minuto, ALLOW) ─────────────────────────
    try:
        res = await db.execute(
            text(
                """
                SELECT COUNT(DISTINCT symbol) AS n
                  FROM decisions_log
                 WHERE decision = 'ALLOW'
                   AND date_trunc('minute', created_at)
                     = date_trunc('minute', CAST(:t AS timestamptz))
                """
            ),
            {"t": entry_ts},
        )
        row = res.fetchone()
        if row is not None and row.n is not None:
            out["n_concurrent_signals"] = int(row.n)
    except Exception:
        logger.exception(
            "[shadow] enrich_market_context: concurrent_signals lookup failed "
            "(symbol=%s entry_ts=%s decision_id=%s)",
            symbol, entry_ts, decision_id,
        )

    return out


# ── core: criação a partir de uma DecisionLog ────────────────────────────────

_INSERT_SHADOW_SQL = text("""
    INSERT INTO shadow_trades (
        id,
        decision_id, user_id, symbol, strategy, direction,
        amount_usdt, entry_price, entry_timestamp,
        tp_price, sl_price, tp_pct, sl_pct, timeout_candles,
        status, skip_reason, source, config_snapshot, features_snapshot,
        l3_consolidation_enforced, mtf_observation_id,
        last_processed_time,
        ttt_enabled, ttt_tp_pct, ttt_timeout_minutes,
        barrier_mode, tp_pct_applied, sl_pct_applied, atr_pct_at_entry,
        profile_id, profile_version, profile_name, strategy_type, rules_snapshot,
        watchlist_id, watchlist_name, watchlist_level, source_watchlist_id,
        lineage_confidence, lineage_source, lineage_resolved_at,
        ml_model_id, ml_probability, final_priority_score, model_lane, ranking_id,
        model_version, threshold_used, score_status, gate_action, reason_codes,
        ml_gate_enabled, orchestrator_payload,
        event_id, snapshot_id, exchange, timeframe,
        profile_version_id, score_engine_version_id,
        feature_schema_version, feature_extractor_version, capture_contract_version,
        label_contract_version, barrier_contract_version,
        feature_source_at, feature_source_times,
        features_captured_at, features_coverage, feature_hash,
        profile_config_hash, score_engine_config_hash,
        lineage_status, eligible_for_training,
        entry_risk_features_json, entry_risk_capture_status,
        rejected_by_layer, rejected_by_rule, layer_verdicts
    ) VALUES (
        gen_random_uuid(),
        :decision_id, :user_id, :symbol, :strategy, :direction,
        :amount_usdt, :entry_price, :entry_timestamp,
        :tp_price, :sl_price, :tp_pct, :sl_pct, :timeout_candles,
        :status, :skip_reason, :source,
        CAST(:config_snapshot AS JSONB),
        CAST(:features_snapshot AS JSONB),
        :l3_consolidation_enforced, :mtf_observation_id,
        :last_processed_time,
        :ttt_enabled, :ttt_tp_pct, :ttt_timeout_minutes,
        :barrier_mode, :tp_pct_applied, :sl_pct_applied, :atr_pct_at_entry,
        :profile_id, :profile_version, :profile_name, :strategy_type,
        CAST(:rules_snapshot AS JSONB),
        CAST(:watchlist_id AS UUID), :watchlist_name, :watchlist_level,
        CAST(:source_watchlist_id AS UUID),
        :lineage_confidence, :lineage_source, :lineage_resolved_at,
        CAST(:ml_model_id AS UUID), :ml_probability, :final_priority_score,
        :model_lane, CAST(:ranking_id AS UUID),
        :model_version, :threshold_used, :score_status, :gate_action,
        CAST(:reason_codes AS JSONB), :ml_gate_enabled,
        CAST(:orchestrator_payload AS JSONB),
        CAST(:event_id AS UUID), CAST(:snapshot_id AS UUID), :exchange, :timeframe,
        CAST(:profile_version_id AS UUID), CAST(:score_engine_version_id AS UUID),
        :feature_schema_version, :feature_extractor_version, :capture_contract_version,
        :label_contract_version, :barrier_contract_version,
        :feature_source_at, CAST(:feature_source_times AS JSONB),
        :features_captured_at, :features_coverage, :feature_hash,
        :profile_config_hash, :score_engine_config_hash,
        :lineage_status, :eligible_for_training,
        CAST(:entry_risk_features_json AS JSONB), :entry_risk_capture_status,
        :rejected_by_layer, :rejected_by_rule, CAST(:layer_verdicts AS JSONB)
    )
    ON CONFLICT DO NOTHING
    RETURNING id
""")


async def _create_from_decision(
    db: AsyncSession,
    decision: DecisionLog,
    skip_reason: str,
    user_config: Dict[str, Any],
    source: str = SHADOW_SOURCE_L3,
    extra_config: Optional[Dict[str, Any]] = None,
    lineage: Optional[Any] = None,
    consolidation_enforced: Optional[bool] = None,
    mtf_observation_id: Optional[UUID] = None,
) -> Optional[UUID]:
    """Insere uma row em ``shadow_trades`` para a ``decision`` informada.

    Idempotente em nível de banco via ``ON CONFLICT (decision_id) DO
    NOTHING`` (UNIQUE INDEX criado na migration 047). Retorna o ``id``
    da row criada, ou ``None`` se já existia (race entre workers
    concorrentes ou re-call).

    Caller deve estar dentro de uma sessão own-session (usar
    ``safe_create_*`` abaixo).
    """
    from ..ml.feature_contract_v2 import (
        capture_native_snapshot,
        coverage as feature_coverage,
    )

    from .shadow_approved_source import admission
    if not await admission(db, user_id=decision.user_id, symbol=decision.symbol,
        direction=(getattr(decision, "direction", None) or "SPOT").upper(), source=source):
        return None
    if source == SHADOW_SOURCE_L3_CONSOLIDATED and mtf_observation_id is None:
        raise ValueError("SHADOW_MTF_OBSERVATION_REQUIRED")

    tp_pct = _resolve_shadow_tp_pct(user_config)
    sl_pct = float(user_config.get("sl_pct") or 0.0)
    required_runtime = {
        "amount_usdt",
        "timeout_candles",
        "ttt_enabled",
        "ttt_tp_pct",
        "ttt_timeout_minutes",
        "trailing",
    }
    missing_runtime = sorted(required_runtime - set(user_config))
    if missing_runtime:
        raise ValueError(
            f"shadow_config_missing: runtime fields missing {missing_runtime}"
        )
    # Bloco A.3: OFF stops new Shadows of this source from being created at
    # all -- never touches an already-open Shadow (this check only runs at
    # creation), and never affects live-spot execution (this function only
    # ever writes shadow_trades).
    shadow_monitor_mode = _resolve_shadow_monitor_mode(user_config, source)
    if shadow_monitor_mode == "OFF":
        logger.info(
            "[shadow] creation skipped: shadow_monitor_mode=OFF source=%s "
            "symbol=%s decision_id=%s",
            source, decision.symbol, getattr(decision, "id", None),
        )
        return None

    amount_usdt = float(user_config["amount_usdt"])
    timeout_candles = int(user_config["timeout_candles"])
    ttt_enabled = bool(user_config["ttt_enabled"])
    ttt_tp_pct = float(user_config["ttt_tp_pct"])
    ttt_timeout_minutes = int(user_config["ttt_timeout_minutes"])
    # Fase 3 (migration 071) — barreira mode e pcts aplicados (snapshot na abertura).
    barrier_mode = user_config.get("shadow_barrier_mode", "FIXED")

    # P0-1: ATR_DYNAMIC — SL computed per-asset from atr_percent at entry.
    # Fase 1 (D1=A): TP is ATR-scaled too when shadow_atr_multiplier_tp is
    # configured (barrier contract shadow_atr_dynamic_v2). Without the key,
    # TP keeps following the Strategies Module (v1 behaviour, unchanged).
    _tp_atr_mult = user_config.get("tp_atr_multiplier")
    # P1 Fase 1.6 — fail-closed do contrato de barreira. Quando o contrato ATIVO
    # declarado em config é v2, toda chave de barreira deve existir/ser válida e o
    # ATR do símbolo deve ser > 0; caso contrário a linha NÃO é criada (nunca
    # degradar de contrato). O raise vive aqui, dentro da cobertura try/except do
    # caller (safe_*_create), garantindo blast radius de uma única linha.
    _active_barrier_contract = user_config.get("ml_active_barrier_contract_version")
    _barrier_v2_active = _active_barrier_contract in {
        BARRIER_CONTRACT_ATR_DYNAMIC_V2,
        BARRIER_CONTRACT_ATR_DYNAMIC_V3,
    }
    _barrier_atr_pct_used: Optional[float] = None
    _barrier_atr_source_at: Optional[datetime] = None
    _barrier_atr_timeframe = user_config.get("shadow_atr_timeframe")
    if _barrier_v2_active:
        _require_v2_barrier_config(user_config, decision.symbol)
    if barrier_mode == "ATR_DYNAMIC":
        if _barrier_v2_active:
            _barrier_atr_pct_used, _barrier_atr_source_at = (
                await _load_point_in_time_atr_pct(
                    db,
                    symbol=decision.symbol,
                    timeframe=str(_barrier_atr_timeframe),
                    as_of=decision.created_at,
                )
            )
            _atr_pct = float(_barrier_atr_pct_used or 0.0)
        else:
            _feats_early = _build_features_snapshot(decision)
            _atr_pct = float(_feats_early.get("atr_percent") or 0.0)
            _barrier_atr_pct_used = _atr_pct if _atr_pct > 0.0 else None
        if _barrier_v2_active and _atr_pct <= 0.0:
            raise ValueError(
                f"barrier_v2_atr_unavailable: contrato "
                f"{BARRIER_CONTRACT_ATR_DYNAMIC_V2} exige atr>0 para escalar a "
                f"barreira; symbol={decision.symbol} atr_pct={_atr_pct} — "
                f"linha NÃO criada"
            )
        tp_pct, sl_pct = _resolve_atr_barriers(_atr_pct, tp_pct, sl_pct, user_config)
    _barrier_contract_version = _resolve_barrier_contract_version(
        barrier_mode, _tp_atr_mult, _active_barrier_contract
    )
    if _barrier_v2_active and _barrier_contract_version != _active_barrier_contract:
        # Defensivo: após a validação acima isto não deve ocorrer. Se ocorrer, o
        # contrato produzido divergiu do ativo — aborta antes de persistir.
        raise ValueError(
            f"barrier_contract_degraded: active={_active_barrier_contract} "
            f"produced={_barrier_contract_version} symbol={decision.symbol} — "
            f"linha NÃO criada"
        )

    # Task #303: ``decision.id`` é ``None`` para ``_SyntheticDecision``
    # (fallback "live_l3") — vira NULL na coluna após migration 057.
    # Lineage resolution: prefer explicit lineage over decision attributes.
    # For canonical L3, decision.profile_id is NULL but lineage.profile_id
    # carries wl.profile_id — fills the gap without touching existing L3_LAB logic.
    _lin_profile_id = (
        lineage.profile_id
        if lineage and lineage.profile_id
        else getattr(decision, "profile_id", None)
    )
    _lin_profile_name = (
        lineage.profile_name
        if lineage and lineage.profile_name
        else getattr(decision, "profile_name", None)
    )
    _lin_profile_version = (
        lineage.profile_version
        if lineage and lineage.profile_version
        else getattr(decision, "profile_version", None)
    )
    _lin_rules_snapshot = (
        lineage.rules_snapshot
        if lineage and lineage.rules_snapshot is not None
        else getattr(decision, "rules_snapshot", None)
    )
    normalized_source = (
        source if source in _VALID_SHADOW_SOURCES else SHADOW_SOURCE_L3
    )

    # Canonical L3 is reportable/analyzable only when its immutable watchlist
    # and profile identity is captured at the write boundary.  The two legacy
    # safety-net callers used to omit this envelope, creating rows that could
    # never satisfy the governed Shadow report contract.  Fail closed before
    # any market lookup or INSERT; safe callers contain the failure and never
    # affect live execution.
    if normalized_source in APPROVED_SHADOW_SOURCES:
        _require_canonical_l3_lineage(decision, lineage)

    # New L3-family shadows are authorized only while their immutable entry
    # profile remains operationally active.  The row lock serializes this
    # final insert boundary with the dedicated profile status endpoint.  Open
    # shadows never call this creation function and continue to be monitored.
    if normalized_source in {
        SHADOW_SOURCE_L3_CONSOLIDATED,
        SHADOW_SOURCE_L3,
        SHADOW_SOURCE_L3_REJECTED,
        SHADOW_SOURCE_L3_SIMULATED,
        SHADOW_SOURCE_L3_LAB,
    }:
        if not _lin_profile_id:
            logger.warning(
                "[shadow] creation skipped: PROFILE_ID_REQUIRED source=%s symbol=%s",
                normalized_source,
                decision.symbol,
            )
            return None
        from ..models.profile import Profile

        active_profile_id = await db.scalar(
            select(Profile.id)
            .where(
                Profile.id == _lin_profile_id,
                Profile.user_id == decision.user_id,
                Profile.is_active.is_(True),
            )
            .with_for_update()
        )
        if active_profile_id is None:
            logger.info(
                "[shadow] creation skipped: PROFILE_INACTIVE profile_id=%s source=%s symbol=%s",
                _lin_profile_id,
                normalized_source,
                decision.symbol,
            )
            return None

    # Contract-v3 L3 rows have exactly one authorized writer: the outbox
    # consumer (direct or consolidation). Historical decisions without v3 keep
    # their legacy safety-net behavior, but a new v3 decision can never bypass
    # its committed envelope/outbox through the ordinary monitor.
    _authorization_v3 = (
        (getattr(decision, "metrics", None) or {}).get(
            "l3_authorization_contract_v3"
        )
    )
    if isinstance(_authorization_v3, dict) and normalized_source == SHADOW_SOURCE_L3:
        from .l3_authorization_contract_v3 import (
            contract_authorizes_shadow_capture,
        )

        _outbox_writer = skip_reason in {
            "L3_AUTHORIZATION_OUTBOX_V3",
            "L3_AUTHORIZATION_OUTBOX_V3_CONSOLIDATION",
        }
        _contract_allows = contract_authorizes_shadow_capture(
            _authorization_v3,
            legacy_decision=getattr(decision, "decision", None),
        )
        if not _outbox_writer or not _contract_allows:
            logger.warning(
                "[L3_AUTHORIZATION_V3] shadow rejected decision_id=%s "
                "outbox_writer=%s contract_allows=%s",
                getattr(decision, "id", None), _outbox_writer, _contract_allows,
            )
            return None

    if consolidation_enforced is None:
        _consolidation_enforced = bool(
            user_config.get("l3_single_profile_per_symbol_enabled", False)
        ) and normalized_source == SHADOW_SOURCE_L3
    else:
        _consolidation_enforced = bool(consolidation_enforced) and (
            normalized_source in {SHADOW_SOURCE_L3, SHADOW_SOURCE_L3_REJECTED}
        )
    if _consolidation_enforced:
        from .l3_trade_consolidation import (
            acquire_consolidation_lock,
            build_consolidation_event_id,
            candle_open_for_timeframe,
            find_active_shadow_for_source,
        )

        _direction = (getattr(decision, "direction", None) or "SPOT").upper()
        _consolidation_lane = normalized_source
        await acquire_consolidation_lock(
            db,
            user_id=decision.user_id,
            symbol=decision.symbol,
            direction=_direction,
            lane=_consolidation_lane,
        )
        _active_l3 = await find_active_shadow_for_source(
            db,
            user_id=decision.user_id,
            symbol=decision.symbol,
            direction=_direction,
            source=_consolidation_lane,
        )
        if _active_l3 is not None:
            logger.info(
                "[shadow] L3 consolidation active trade skip symbol=%s "
                "direction=%s existing_trade_id=%s",
                decision.symbol,
                _direction,
                _active_l3.id,
            )
            return None

        # Safety-net writers can reach this function outside pipeline_scan's
        # full candidate aggregation. Keep those rows auditable without
        # pretending that more than the locally available candidate was seen.
        _extra = dict(extra_config or {})
        if "consolidation" not in _extra:
            _timeframe = str(getattr(decision, "timeframe", None) or "5m")
            _candle_open = candle_open_for_timeframe(
                getattr(decision, "created_at", None) or datetime.now(timezone.utc),
                _timeframe,
            )
            _extra["consolidation"] = {
                "enabled": True,
                "rule_version": user_config.get(
                    "l3_profile_consolidation_rule_version",
                    "single_profile_per_symbol_v1",
                ),
                "event_id": build_consolidation_event_id(
                    symbol=decision.symbol,
                    direction=_direction,
                    timeframe=_timeframe,
                    candle_open_timestamp=_candle_open,
                    lane=_consolidation_lane,
                ),
                "candidate_count": 1,
                "primary_profile_id": str(_lin_profile_id) if _lin_profile_id else None,
                "primary_profile_name": _lin_profile_name,
                "candidate_profile_ids": [
                    str(_lin_profile_id) if _lin_profile_id else None
                ],
                "suppressed_profile_ids": [],
                "selection_mode": "single_candidate_safety_net",
            }
        extra_config = _extra

    if _lin_profile_id and await _has_active_profile_shadow(
        db,
        _lin_profile_id,
        decision.symbol,
        normalized_source,
    ):
        logger.debug(
            "[shadow] active profile shadow already open profile_id=%s symbol=%s source=%s",
            _lin_profile_id,
            decision.symbol,
            normalized_source,
        )
        return None

    # The entry reference is the immutable price envelope consumed by the
    # decision. Looking up OHLCV after ALLOW creates a second clock and is only
    # retained as an explicitly degraded compatibility fallback.
    _price_envelope = (decision.metrics or {}).get("price_envelope") or {}
    _gate_spot_entry = (
        normalized_source in APPROVED_SHADOW_SOURCES
        and (getattr(decision, "direction", None) or "SPOT").upper() == "SPOT"
    )
    _entry_price_mode = "DECISION_ENVELOPE"
    try:
        entry_price = float(_price_envelope.get("value"))
        if entry_price <= 0:
            entry_price = None
    except (TypeError, ValueError):
        entry_price = None
    _price_source_raw = _price_envelope.get("source_at")
    if isinstance(_price_source_raw, str):
        try:
            entry_price_source_at = datetime.fromisoformat(
                _price_source_raw.replace("Z", "+00:00")
            )
        except ValueError:
            entry_price_source_at = None
    else:
        entry_price_source_at = (
            _price_source_raw if isinstance(_price_source_raw, datetime) else None
        )
    entry_ts = decision.created_at if entry_price is not None else None
    initial_status = "RUNNING"
    if entry_price is None and not _gate_spot_entry:
        _entry_price_mode = "DEGRADED_OHLCV_FALLBACK"
        entry_price, entry_price_source_at = await _get_current_price_multi_tf(
            db, decision.symbol, as_of=decision.created_at
        )
        entry_ts = decision.created_at if entry_price is not None else None
    if entry_price is None and not _gate_spot_entry:
        _entry_price_mode = "DEGRADED_NEXT_OPEN_FALLBACK"
        entry_price, entry_ts = await _next_1m_open(
            db, decision.symbol, decision.created_at
        )
        entry_price_source_at = entry_ts
        if entry_price is None:
            initial_status = "PENDING"

    _max_entry_lag = user_config.get("shadow_entry_max_lag_seconds")
    _entry_lag_seconds = (
        (decision.created_at - entry_price_source_at).total_seconds()
        if isinstance(entry_price_source_at, datetime)
        else None
    )
    if _max_entry_lag is None:
        _entry_quality = "UNCONFIGURED"
    elif _entry_price_mode != "DECISION_ENVELOPE":
        _entry_quality = "DEGRADED"
    elif _entry_lag_seconds is None:
        _entry_quality = "UNAVAILABLE"
    elif _entry_lag_seconds < 0 or _entry_lag_seconds > float(_max_entry_lag):
        _entry_quality = "DEGRADED"
    else:
        _entry_quality = "OK"

    # SHADOW_EXECUTABLE_ENTRY: the decision price is a reference, never a
    # pretend fill. New canonical spot Shadows start at the actual capture
    # time with sufficient Gate ask depth for their configured amount.
    # Existing positions and historical records are never rewritten.
    _entry_quote = None
    _decision_price_reference = entry_price
    if _gate_spot_entry:
        from .shadow_entry_quote import capture_entry_quote
        _entry_quote = await capture_entry_quote(
            symbol=decision.symbol, amount_usdt=amount_usdt,
            max_age_seconds=_max_entry_lag,
        )
        entry_price = _entry_quote["value"]
        entry_ts = datetime.fromisoformat(_entry_quote["entry_at"])
        entry_price_source_at = datetime.fromisoformat(_entry_quote["source_at"])
        _entry_lag_seconds = _entry_quote["age_seconds"]
        _entry_price_mode = "GATE_ASK_DEPTH"
        _entry_quality = "OK"
        initial_status = "RUNNING"

    if entry_price is not None and entry_price > 0 and tp_pct > 0 and sl_pct > 0:
        tp_price = entry_price * (1 + tp_pct / 100.0)
        sl_price = entry_price * (1 - sl_pct / 100.0)
    else:
        tp_price = None
        sl_price = None

    _source_snapshot = (decision.metrics or {}).get("indicators_snapshot") or {}
    from .entry_risk_features import pending_entry_risk_payload

    _entry_risk_pending = pending_entry_risk_payload(_source_snapshot)
    if (decision.metrics or {}).get('entry_exhaustion'):
        _entry_risk_pending['configured_exhaustion'] = (decision.metrics or {})['entry_exhaustion']
    capture_features = _build_features_snapshot(decision)
    projection_meta = None
    if normalized_source in ("L3", SHADOW_SOURCE_L3_CONSOLIDATED):
        from app.ml.l3_integrity import project_capture
        capture_features, projection_meta = project_capture(capture_features, _source_snapshot, user_config)
    native_capture = capture_native_snapshot(
        capture_features,
        source_snapshot=_source_snapshot,
        decision_created_at=decision.created_at,
        entry_at=entry_ts,
    )
    features_snap = native_capture.snapshot
    feature_errors = list(native_capture.errors)
    if normalized_source == SHADOW_SOURCE_L3_CONSOLIDATED:
        from .shadow_entry_capture import EntryCapturePending, validate_indicator_evidence
        if not _source_snapshot or feature_errors:
            raise EntryCapturePending(*(feature_errors or ["ENTRY_INDICATORS_EMPTY"]))
        validate_indicator_evidence(_source_snapshot, capture_features,
            decision_at=decision.created_at, now=datetime.now(timezone.utc))

    config_snap = _build_economic_config_snapshot(
        tp_pct=tp_pct,
        sl_pct=sl_pct,
        timeout_candles=timeout_candles,
        amount_usdt=amount_usdt,
        ttt_enabled=ttt_enabled,
        ttt_tp_pct=ttt_tp_pct,
        ttt_timeout_minutes=ttt_timeout_minutes,
        user_config=user_config,
        barrier_mode=barrier_mode,
        tp_atr_mult=_tp_atr_mult,
        barrier_contract_version=_barrier_contract_version,
        barrier_atr_pct_used=_barrier_atr_pct_used,
        barrier_atr_timeframe=_barrier_atr_timeframe,
        barrier_atr_source_at=_barrier_atr_source_at,
        native_capture=native_capture,
    )
    # Bloco A.3: freeze the mode this Shadow was born under -- a later
    # config change never reprocesses or re-tags an already-open Shadow.
    config_snap["shadow_monitor_mode"] = shadow_monitor_mode
    if (decision.metrics or {}).get("entry_exhaustion"):
        config_snap["entry_exhaustion"] = deepcopy(decision.metrics["entry_exhaustion"])
    config_snap["entry_price_source_at"] = (
        entry_price_source_at.isoformat()
        if isinstance(entry_price_source_at, datetime)
        else None
    )
    config_snap["entry_price_reference"] = _decision_price_reference
    config_snap["entry_price_observed"] = entry_price
    config_snap["entry_price_realized"] = None
    config_snap["entry_price_lag_seconds"] = _entry_lag_seconds
    config_snap["entry_quality"] = _entry_quality
    config_snap["entry_price_contract_version"] = "decision_price_v1"
    if _entry_quote is not None:
        config_snap["entry_price_contract_version"] = _entry_quote["contract_version"]
        config_snap["entry_quote"] = _entry_quote
        config_snap["decision_price_envelope"] = deepcopy(_price_envelope)
        config_snap["entry_decision_id"] = getattr(decision, "id", None)
        config_snap["entry_decision_at"] = decision.created_at.isoformat()
    config_snap["entry_price_mode"] = _entry_price_mode
    config_snap["feature_source_at"] = (
        native_capture.source_at.isoformat()
        if native_capture.source_at is not None
        else None
    )
    config_snap["feature_source_times"] = native_capture.source_times
    config_snap["feature_contract_errors"] = feature_errors
    if normalized_source in APPROVED_SHADOW_SOURCES and not config_snap["shadow_only_tp_sl"]:
        from .shadow_l3_exit_service import load_frozen_policy
        config_snap["shadow_l3_exit_policy"] = await load_frozen_policy(db, decision.user_id)
    # Social Score is immutable decision-time context, not an ML feature in
    # the current contract. Preserve it in config_snapshot while keeping
    # features_snapshot limited to canonical technical indicators.
    _social_context = (decision.metrics or {}).get("social_score")
    if isinstance(_social_context, dict) and _social_context:
        config_snap["social_score"] = _social_context
        config_snap["technical_score"] = (decision.metrics or {}).get("technical_score")
        config_snap["final_score"] = (decision.metrics or {}).get("final_score")
    # Gate v2 is immutable observational lineage.  Persist the exact object
    # produced by pipeline_scan so decision audit and shadow trade expose the
    # same point-in-time envelope hash.  It remains outside features_snapshot
    # and therefore outside ML training/inference.
    _l3_gate_v2 = (decision.metrics or {}).get("l3_gate_v2")
    if isinstance(_l3_gate_v2, dict):
        config_snap["l3_gate_v2"] = deepcopy(_l3_gate_v2)
    _l3_contract_v3 = (decision.metrics or {}).get(
        "l3_authorization_contract_v3"
    )
    if isinstance(_l3_contract_v3, dict):
        config_snap["l3_authorization_contract_v3"] = deepcopy(_l3_contract_v3)
    _mtf_context = (
        (decision.metrics or {}).get("multilayer_decision_context_v5")
        or (decision.metrics or {}).get("multilayer_decision_context_v4")
        or (decision.metrics or {}).get("multilayer_decision_context_v3")
        or (decision.metrics or {}).get("multilayer_decision_context_v2")
    )
    _mtf_verdicts = None
    _mtf_rejected_layer = None
    _mtf_rejected_rule = None
    if isinstance(_mtf_context, dict):
        config_snap[str(_mtf_context.get("contract_version") or "multilayer_decision_context_v2")] = deepcopy(_mtf_context)
        if isinstance(_mtf_context.get("verdicts"), dict):
            _mtf_verdicts = deepcopy(_mtf_context["verdicts"])
            for _layer in ("L1", "L2", "L3"):
                _record = _mtf_verdicts.get(_layer) or {}
                if _record.get("verdict") == "REJECT":
                    _mtf_rejected_layer = _layer
                    _mtf_rejected_rule = _record.get("rule")
                    break
    if projection_meta is not None:
        config_snap["ml_capture_projection"] = projection_meta

    if normalized_source == SHADOW_SOURCE_L3_CONSOLIDATED:
        from .shadow_entry_capture import freeze_entry_capture
        config_snap["entry_capture"] = freeze_entry_capture(decision,
            observation_id=mtf_observation_id, entry_at=entry_ts, captured_at=native_capture.captured_at)

    # Merge caller-provided metadata (e.g. l3_decision, l3_score, l3_reasons for
    # L3_REJECTED / L3_SIMULATED) into config_snapshot so outcomes can be correlated
    # with gate labels after closure.
    if extra_config:
        config_snap.update(extra_config)
    config_hash = hashlib.sha256(
        json.dumps(
            config_snap, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
    ).hexdigest()

    _lin_profile_version_id = (
        getattr(lineage, "profile_version_id", None) if lineage else None
    )
    _lin_score_engine_version_id = (
        getattr(lineage, "score_engine_version_id", None) if lineage else None
    )
    _lin_profile_config_hash = (
        ((_l3_gate_v2 or {}).get("execution_contract") or {}).get("version_config_hash")
        if normalized_source == SHADOW_SOURCE_L3_CONSOLIDATED else None
    )
    _lin_score_engine_config_hash = (
        getattr(lineage, "score_engine_config_hash", None) if lineage else None
    )
    if _lin_profile_id and not (
        _lin_profile_version_id and _lin_score_engine_version_id
    ):
        version_row = (await db.execute(text("""
            SELECT pv.id, pv.score_engine_version_id, pv.config_hash,
                   sev.config_hash AS score_engine_config_hash
              FROM profile_versions pv
              JOIN score_engine_versions sev ON sev.id = pv.score_engine_version_id
             WHERE pv.profile_id = CAST(:profile_id AS UUID)
               AND pv.status IN ('SHADOW', 'CHAMPION')
             ORDER BY pv.version_number DESC
             LIMIT 1
        """), {"profile_id": str(_lin_profile_id)})).mappings().first()
        if version_row:
            _lin_profile_version_id = version_row["id"]
            _lin_score_engine_version_id = version_row["score_engine_version_id"]
            _lin_profile_config_hash = version_row["config_hash"]
            _lin_score_engine_config_hash = version_row["score_engine_config_hash"]

    lineage_complete = bool(
        _lin_profile_version_id and _lin_score_engine_version_id
    )
    authorization_contract_valid = not (
        isinstance(_l3_contract_v3, dict)
        and _l3_contract_v3.get("authorization_status") == "CONTRACT_REJECT"
    )
    _profile_contract_status = (
        (_l3_gate_v2.get("execution_contract") or {}).get("status")
        if isinstance(_l3_gate_v2, dict)
        else None
    )
    _profile_contract_required = bool(_lin_profile_id)
    _profile_contract_valid = (
        not _profile_contract_required or _profile_contract_status == "MATCH"
    )
    lineage_status = (
        "INVALID_AUTHORIZATION_CONTRACT" if not authorization_contract_valid
        else "INVALID_PROFILE_CONTRACT" if not _profile_contract_valid
        else "INVALID_FEATURES" if feature_errors
        else "INVALID_ENTRY_QUALITY" if _entry_quality != "OK"
        else "EXACT" if lineage_complete
        else "UNRESOLVED_VERSION"
    )

    from app.ml.l3_managed_exit import freeze as freeze_managed_exit, VERSION as MANAGED_LABEL_VERSION
    managed_capture = freeze_managed_exit(config_snap, user_config, source=source,
        capture_valid=lineage_status == "EXACT" and authorization_contract_valid and _profile_contract_valid
        and isinstance(_l3_contract_v3, dict) and _l3_contract_v3.get("authorization_status") == "ALLOW")
    if managed_capture is not None:
        config_snap["l3_managed_ml"] = managed_capture
        config_snap["label_contract_version"] = MANAGED_LABEL_VERSION
        config_hash = hashlib.sha256(json.dumps(config_snap, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()

    if lineage and lineage.watchlist_id:
        from .pool_service import radar_shadow_entry_is_eligible
        if not await radar_shadow_entry_is_eligible(
            db, user_id=decision.user_id, watchlist_id=lineage.watchlist_id,
            symbol=decision.symbol,
            market_type="spot" if (getattr(decision, "direction", None) or "SPOT").upper() == "SPOT" else "futures",
        ):
            logger.info(
                "[shadow] creation skipped: RADAR_CANDIDATE_NOT_ELIGIBLE "
                "watchlist_id=%s symbol=%s source=%s",
                lineage.watchlist_id, decision.symbol, normalized_source,
            )
            return None

    if normalized_source == SHADOW_SOURCE_L3_CONSOLIDATED:
        from .shadow_approved_source import current_observation
        current, current_analysis = await current_observation(db, user_id=decision.user_id, symbol=decision.symbol,
            observation_id=mtf_observation_id)
        frozen_reference = (current_analysis.get('score') or {}).get('decision_id') or current.get('decision_id')
        if (str(frozen_reference) != str(decision.metrics.get("shadow_reference_decision_id"))
                or str(current.get("profile_id")) != str(_lin_profile_id)
                or str(current.get("watchlist_id")) != str(lineage.watchlist_id)):
            raise EntryCapturePending("REFERENCE_CHANGED_DURING_CAPTURE")
        # A refresh may arrive while fetching the quote. Validate its current
        # approval contract too, without replacing the frozen entry evidence.
        from .shadow_entry_capture import validate_reference
        current_profile = await db.scalar(select(Profile).where(
            Profile.id == _lin_profile_id, Profile.user_id == decision.user_id,
            Profile.is_active.is_(True)))
        if current_profile is None:
            raise EntryCapturePending('REFERENCE_PROFILE_UNAVAILABLE')
        latest_approval = await db.scalar(select(DecisionLog).where(
            DecisionLog.id == current.get('decision_id'), DecisionLog.user_id == decision.user_id,
            DecisionLog.symbol == decision.symbol, DecisionLog.profile_id == _lin_profile_id))
        validate_reference(latest_approval, user_id=decision.user_id, symbol=decision.symbol,
            item=current, profile=current_profile, now=datetime.now(timezone.utc))
        validate_indicator_evidence(_source_snapshot, capture_features,
            decision_at=decision.created_at, now=datetime.now(timezone.utc))
    if _entry_quote is not None:
        from .shadow_entry_quote import require_current_quote
        require_current_quote(
            _entry_quote, now=datetime.now(timezone.utc), max_age_seconds=_max_entry_lag,
        )
    try:
        async with db.begin_nested():
            res = await db.execute(
                _INSERT_SHADOW_SQL,
                {
                    "decision_id": getattr(decision, "id", None),
                    "user_id": decision.user_id,
                    "symbol": decision.symbol,
                    "strategy": decision.strategy,
                    # Vocabulário canônico (Task #292): UPPERCASE
                    # 'SPOT' | 'LONG' | 'SHORT' | 'NEUTRAL'. Herda de
                    # ``decisions_log.direction`` quando presente; fallback
                    # para 'SPOT' (shadow é spot-only por enquanto, e os 515
                    # registros antigos com direction=NULL no decisions_log
                    # eram todos spot — ver migration 049).
                    "direction": (getattr(decision, "direction", None) or "SPOT"),
                    "amount_usdt": amount_usdt,
                    "entry_price": entry_price,
                    "entry_timestamp": entry_ts,
                    "tp_price": tp_price,
                    "sl_price": sl_price,
                    "tp_pct": tp_pct or None,
                    "sl_pct": sl_pct or None,
                    "timeout_candles": timeout_candles,
                    # TTT policy snapshot (migration 065)
                    "ttt_enabled": ttt_enabled,
                    "ttt_tp_pct": ttt_tp_pct,
                    "ttt_timeout_minutes": ttt_timeout_minutes,
                    # Fase 3 barrier metadata (migration 071)
                    "barrier_mode": barrier_mode,
                    "tp_pct_applied": tp_pct or None,
                    "sl_pct_applied": sl_pct or None,
                    "atr_pct_at_entry": _barrier_atr_pct_used,
                    # Profile attribution: lineage overrides decision attrs for canonical L3.
                    "profile_id": _lin_profile_id,
                    "profile_version": _lin_profile_version,
                    "profile_name": _lin_profile_name,
                    "strategy_type": (
                        "PROFILE_L3" if _lin_profile_id else None
                    ),
                    "rules_snapshot": (
                        json.dumps(_lin_rules_snapshot, default=str)
                        if _lin_rules_snapshot is not None
                        else None
                    ),
                    "status": initial_status,
                    # skip_reason intencionalmente NULL: textos como NOT_TRADABLE/COOLDOWN
                    # poluem o dataset do XGBoost (categórica de alta cardinalidade e
                    # correlacionada ao desfecho de forma espúria — pré-execução, não pós).
                    # Mantemos a coluna para compat de schema; o motivo do skip continua
                    # logado em decisions_log/INFO logs para debugging operacional.
                    "skip_reason": None,
                    # Task #321: origem da promoção (L3 canônico vs ArrowL1
                    # custom). Default 'L3' preserva back-compat com os
                    # callers existentes (``safe_create_from_symbol_skip``,
                    # ``safe_bulk_create_from_user_skip``).
                    "source": normalized_source,
                    "config_snapshot": json.dumps(config_snap, default=str),
                    "features_snapshot": json.dumps(features_snap, default=str),
                    "l3_consolidation_enforced": _consolidation_enforced,
                    "mtf_observation_id": mtf_observation_id,
                    # Bookmark do monitor: começa em entry_ts para que a
                    # primeira janela de candles avaliada seja "tudo após a
                    # entrada" (e não tudo desde sempre).
                    "last_processed_time": entry_ts,
                    # Watchlist lineage (migration 103)
                    "watchlist_id": lineage.watchlist_id if lineage else None,
                    "watchlist_name": lineage.watchlist_name if lineage else None,
                    "watchlist_level": lineage.watchlist_level if lineage else None,
                    "source_watchlist_id": lineage.source_watchlist_id if lineage else None,
                    "lineage_confidence": lineage.lineage_confidence if lineage else None,
                    "lineage_source": lineage.lineage_source if lineage else None,
                    "lineage_resolved_at": lineage.lineage_resolved_at if lineage else None,
                    # ML lineage (migration 106, Fase 8) — only set when the caller
                    # actually computed a score for this decision; never inferred.
                    "ml_model_id": getattr(lineage, "ml_model_id", None) if lineage else None,
                    "ml_probability": getattr(lineage, "ml_probability", None) if lineage else None,
                    "final_priority_score": getattr(lineage, "final_priority_score", None) if lineage else None,
                    "model_lane": getattr(lineage, "model_lane", None) if lineage else None,
                    "ranking_id": getattr(lineage, "ranking_id", None) if lineage else None,
                    "model_version": getattr(lineage, "model_version", None) if lineage else None,
                    "threshold_used": getattr(lineage, "threshold_used", None) if lineage else None,
                    "score_status": getattr(lineage, "score_status", None) if lineage else None,
                    "gate_action": getattr(lineage, "gate_action", None) if lineage else None,
                    "reason_codes": json.dumps(getattr(lineage, "reason_codes", None) or [], default=str),
                    "ml_gate_enabled": bool(getattr(lineage, "ml_gate_enabled", False)) if lineage else False,
                    "orchestrator_payload": json.dumps(
                        getattr(lineage, "orchestrator_payload", None) or {}, default=str
                    ),
                    "event_id": str(uuid4()),
                    "snapshot_id": str(uuid4()),
                    "exchange": "gate",
                    "timeframe": "5m",
                    "profile_version_id": (
                        str(_lin_profile_version_id) if _lin_profile_version_id else None
                    ),
                    "score_engine_version_id": (
                        str(_lin_score_engine_version_id)
                        if _lin_score_engine_version_id else None
                    ),
                    "feature_schema_version": native_capture.feature_schema_version,
                    "feature_extractor_version": native_capture.feature_extractor_version,
                    "capture_contract_version": native_capture.capture_contract_version,
                    "label_contract_version": MANAGED_LABEL_VERSION if managed_capture is not None else LABEL_CONTRACT_VERSION,
                    "barrier_contract_version": _barrier_contract_version,
                    "feature_source_at": native_capture.source_at,
                    "feature_source_times": json.dumps(native_capture.source_times),
                    "features_captured_at": native_capture.captured_at,
                    "features_coverage": feature_coverage(features_snap),
                    "feature_hash": native_capture.snapshot_hash,
                    "profile_config_hash": _lin_profile_config_hash or config_hash,
                    "score_engine_config_hash": _lin_score_engine_config_hash,
                    "lineage_status": lineage_status,
                    "eligible_for_training": (
                        normalized_source != SHADOW_SOURCE_L3_CONSOLIDATED
                        and lineage_complete
                        and (config_snap.get("shadow_l3_exit_policy", {}).get("config") or {}).get("mode") != "APPLY"
                        and not feature_errors
                        and authorization_contract_valid
                        and _profile_contract_valid
                        and _entry_quality == "OK"
                    ),
                    "entry_risk_features_json": json.dumps(
                        _entry_risk_pending, default=str
                    ),
                    "entry_risk_capture_status": "PENDING",
                    "rejected_by_layer": _mtf_rejected_layer,
                    "rejected_by_rule": _mtf_rejected_rule,
                    "layer_verdicts": (
                        json.dumps(_mtf_verdicts, default=str)
                        if _mtf_verdicts is not None else None
                    ),
                },
            )
    except IntegrityError as exc:
        if _lin_profile_id and _is_active_profile_shadow_conflict(exc):
            logger.info(
                "[shadow] duplicate active profile shadow skipped profile_id=%s symbol=%s source=%s",
                _lin_profile_id,
                decision.symbol,
                normalized_source,
            )
            return None
        # Fase 1.3 (I10) — captura L1 idempotente: um segundo scan que resolve o
        # mesmo (symbol, entry_timestamp) colide no índice ux_shadow_l1_symbol_entry.
        # Skip silencioso (a primeira captura já persistiu a oportunidade).
        if _is_l1_duplicate_conflict(exc):
            logger.info(
                "[shadow] duplicate L1_SPECTRUM capture skipped symbol=%s entry=%s",
                decision.symbol,
                entry_ts,
            )
            return None
        raise

    row = res.fetchone()
    shadow_trade_id = row[0] if row is not None else None
    if shadow_trade_id is not None and normalized_source in APPROVED_SHADOW_SOURCES and not config_snap["shadow_only_tp_sl"]:
        from .shadow_l3_exit_service import register_shadow
        await register_shadow(db, shadow_trade_id, decision.user_id, config_snap["shadow_l3_exit_policy"])
    if shadow_trade_id is not None and isinstance(_l3_gate_v2, dict):
        try:
            from .l3_gate_evaluation_store import link_shadow_evaluation

            async with db.begin_nested():
                await link_shadow_evaluation(
                    db,
                    shadow_trade_id=shadow_trade_id,
                    gate_payload=_l3_gate_v2,
                )
        except Exception:
            logger.warning(
                "[L3_GATE_V2_CAPTURE] shadow linkage failed shadow_trade_id=%s; "
                "config_snapshot hash remains authoritative",
                shadow_trade_id,
                exc_info=True,
            )
    return shadow_trade_id


# ── public own-session helpers ───────────────────────────────────────────────

async def load_shadow_creation_config(user_id) -> Dict[str, Any]:
    """Load the GUI-backed Spot/ML contract used by canonical L3 writers."""
    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    try:
        async with CeleryAsyncSessionLocal() as db:
            result = await db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                    ConfigProfile.pool_id.is_(None),
                ).limit(1)
            )
            row = result.scalar_one_or_none()
            if row is None:
                raise ValueError(
                    "shadow_config_missing: config_type=spot_engine is required"
                )
            user_config = _shadow_user_config_from_persisted(row.config_json)
    except Exception:
        logger.exception(
            "[shadow] persisted spot-engine config load failed user=%s; fail closed",
            user_id,
        )
        raise

    return await _load_ml_shadow_config(user_id, user_config)


async def safe_create_from_symbol_skip(
    user_id,
    symbol: str,
    skip_reason: str,
    user_config: Dict[str, Any],
    lookback_minutes: int = SHADOW_LOOKBACK_MINUTES,
) -> None:
    """Cria 1 shadow trade para a promoção L3 mais recente desse símbolo.

    Fire-and-forget: nunca raise. Se não existe promoção recente
    matching, loga WARNING e retorna.

    Use em gates per-symbol (cooldown, per-asset capital, NOT_TRADABLE).
    """
    from ..database import CeleryAsyncSessionLocal

    user_config = await _load_ml_shadow_config(user_id, user_config)
    try:
        async with CeleryAsyncSessionLocal() as own_db:
            async with own_db.begin():
                decision = await _resolve_decision(
                    own_db, user_id, symbol, lookback_minutes
                )
                if decision is None:
                    logger.warning(
                        "[shadow] no recent L3 ALLOW/up for user=%s symbol=%s "
                        "(lookback=%dmin) — skip_reason=%s not recorded",
                        user_id, symbol, lookback_minutes, skip_reason,
                    )
                    return
                lineage = await _resolve_current_l3_lineage(own_db, decision)
                created_id = await _create_from_decision(
                    own_db,
                    decision,
                    skip_reason,
                    user_config,
                    lineage=lineage,
                )
                if created_id is not None:
                    logger.info(
                        "[shadow] created id=%s symbol=%s decision_id=%s "
                        "skip_reason=%s",
                        created_id, decision.symbol, decision.id, skip_reason,
                    )
    except Exception:
        logger.exception(
            "[shadow] safe_create_from_symbol_skip failed "
            "(user=%s symbol=%s skip_reason=%s)",
            user_id, symbol, skip_reason,
        )


async def safe_bulk_create_from_user_skip(
    user_id,
    skip_reason: str,
    user_config: Dict[str, Any],
    lookback_minutes: int = SHADOW_LOOKBACK_MINUTES,
) -> int:
    """Cria 1 shadow trade por promoção L3 recente do usuário sem shadow.

    Fire-and-forget: nunca raise. Retorna o número de shadow_trades
    criados (zero se nenhum elegível).

    Use em gates user-level (capital insuficiente, max_positions etc.)
    onde TODAS as promoções L3 daquele ciclo são barradas. Itera
    promoções recentes que ainda não têm shadow_trade.
    """
    from ..database import CeleryAsyncSessionLocal

    # Merge the full ML barrier contract, not only the fee.  This keeps the
    # canonical L3 writer aligned with L3_REJECTED/L1 capture writers.
    user_config = await _load_ml_shadow_config(user_id, user_config)

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)
    created_count = 0
    try:
        async with CeleryAsyncSessionLocal() as own_db:
            async with own_db.begin():
                # Promoções recentes do usuário ainda sem shadow_trade
                # (anti-join via NOT EXISTS para idempotência)
                rows = await own_db.execute(
                    text(
                        """
                        SELECT d.id
                          FROM decisions_log d
                         WHERE d.user_id = :uid
                           AND d.decision = 'ALLOW'
                           AND d.direction = 'SPOT'
                           AND d.created_at >= :cutoff
                           AND NOT EXISTS (
                               SELECT 1 FROM shadow_trades s
                                WHERE s.decision_id = d.id
                           )
                         ORDER BY d.created_at DESC
                        """
                    ),
                    {"uid": user_id, "cutoff": cutoff},
                )
                ids = [r.id for r in rows.fetchall()]
                current_l3 = await get_currently_approved_l3(
                    own_db, user_id, direction="SPOT"
                )
                # Determinismo: ordena IDs antes de iterar para evitar
                # deadlock 40P01 entre workers concorrentes (gotcha #251/#273).
                for did in sorted(ids):
                    res = await own_db.execute(
                        select(DecisionLog).where(DecisionLog.id == did).limit(1)
                    )
                    decision = res.scalar_one_or_none()
                    if decision is None:
                        continue
                    try:
                        lineage = _resolve_current_l3_lineage_from_snapshot(
                            decision, current_l3
                        )
                        new_id = await _create_from_decision(
                            own_db,
                            decision,
                            skip_reason,
                            user_config,
                            lineage=lineage,
                        )
                        if new_id is not None:
                            created_count += 1
                    except Exception:
                        logger.exception(
                            "[shadow] bulk create failed for decision_id=%s",
                            decision.id,
                        )
        if created_count:
            logger.info(
                "[shadow] bulk created %d shadow_trades for user=%s skip_reason=%s",
                created_count, user_id, skip_reason,
            )
    except Exception:
        logger.exception(
            "[shadow] safe_bulk_create_from_user_skip failed "
            "(user=%s skip_reason=%s)",
            user_id, skip_reason,
        )
    return created_count


async def get_currently_approved_l3(
    db: AsyncSession,
    user_id,
    direction: str = "SPOT",
) -> List[Dict[str, Any]]:
    """Snapshot vivo dos símbolos atualmente aprovados em L3 (Task #303).

    Fonte canônica da L3 "currently approved" — lê
    ``pipeline_watchlist_assets`` (atualizado a cada ciclo do
    ``pipeline_scan``, mesma tabela que serve o botão "Currently Approved
    (L3)" no Decision Log via ``/decisions/approved-snapshot`` e a aba L3
    do diagnostics page via ``/api/diagnostics/l3-queue``).

    Cada item retorna no formato:
        {
            "symbol":              str,
            "score":               float | None,
            "direction":           "SPOT" | "LONG" | "SHORT" | None,
            "approved_at":         datetime | None,
            "watchlist_id":        UUID,
            "watchlist_name":      str,
            "indicators_snapshot": dict[str, float|None]  # FLAT, contrato Task #290
        }

    ``direction='SPOT'`` (default) escopo o sweep ao Shadow Portfolio
    (spot-only por design — Task #292). Para futures, passar ``LONG`` /
    ``SHORT`` e cuidar do ``market_mode='futures'`` upstream.
    """
    return await _get_currently_approved(
        db, user_id, direction=direction
    )


async def _get_currently_approved(
    db: AsyncSession,
    user_id,
    *,
    direction: str = "SPOT",
) -> List[Dict[str, Any]]:
    """Backend para ``get_currently_approved_l3``: retorna ativos aprovados em L3."""
    direction_norm = (direction or "SPOT").upper()
    market_mode = "futures" if direction_norm in {"LONG", "SHORT"} else "spot"

    watchlist_predicate = "UPPER(pw.level) = 'L3'"
    params: Dict[str, Any] = {"uid": str(user_id), "market_mode": market_mode}

    sql = text(
        f"""
        SELECT pwa.symbol,
               pwa.alpha_score              AS alpha,
               pwa.score_long               AS score_long,
               pwa.score_short              AS score_short,
               pwa.futures_direction        AS futures_direction,
               pwa.refreshed_at             AS approved_at,
               pwa.entered_at               AS entered_at,
               pwa.analysis_snapshot        AS analysis_snapshot,
               pw.id                        AS watchlist_id,
               pw.name                      AS watchlist_name,
               pw.level                     AS watchlist_level,
               pw.source_watchlist_id       AS source_watchlist_id,
               pw.profile_id                AS profile_id,
               pw.market_mode               AS market_mode,
               p.name                       AS profile_name,
               COALESCE(p.profile_version, p.updated_at) AS profile_version,
               p.config                     AS rules_snapshot
          FROM pipeline_watchlist_assets pwa
          JOIN pipeline_watchlists pw ON pw.id = pwa.watchlist_id
          JOIN profiles p
            ON p.id = pw.profile_id
           AND p.user_id = pw.user_id
         WHERE pw.user_id = :uid
           AND {watchlist_predicate}
           AND LOWER(pw.market_mode) = :market_mode
           AND p.is_active IS TRUE
           AND (pwa.level_direction IS NULL OR pwa.level_direction = 'up')
         ORDER BY pwa.symbol ASC
        """
    )
    res = await db.execute(sql, params)
    rows = res.fetchall()

    out: List[Dict[str, Any]] = []
    for r in rows:
        # Direction canônica (Task #292): SPOT para watchlists spot; para
        # futures escolhe ``futures_direction`` (LONG/SHORT/NEUTRAL).
        if market_mode == "spot":
            row_direction = "SPOT"
        else:
            raw = (r.futures_direction or "").upper()
            row_direction = raw if raw in {"LONG", "SHORT", "NEUTRAL"} else None

        # Filtra pela direção pedida (em spot só tem SPOT mesmo, mas o
        # contrato fica simétrico para futures).
        if direction_norm == "SPOT" and row_direction != "SPOT":
            continue
        if direction_norm in {"LONG", "SHORT"} and row_direction != direction_norm:
            continue

        # Score canônico: alpha para spot, score_long/score_short para futures.
        if direction_norm == "LONG":
            score = r.score_long
        elif direction_norm == "SHORT":
            score = r.score_short
        else:
            score = r.alpha

        out.append({
            "symbol": r.symbol,
            "score": float(score) if score is not None else None,
            "direction": row_direction,
            "approved_at": r.approved_at or r.entered_at,
            "watchlist_id": r.watchlist_id,
            "watchlist_name": r.watchlist_name,
            "watchlist_level": r.watchlist_level,
            "source_watchlist_id": r.source_watchlist_id,
            "profile_id": r.profile_id,
            "profile_name": r.profile_name,
            "profile_version": r.profile_version,
            "rules_snapshot": deepcopy(r.rules_snapshot),
            "indicators_snapshot": _flatten_analysis_snapshot(r.analysis_snapshot),
        })
    return out


def _lineage_from_current_l3_snapshot(
    snap_item: Dict[str, Any],
):
    """Build the immutable lineage envelope for the live-L3 safety net.

    Missing watchlist, profile or rules identity is a fail-closed capture
    error. The safety net must never persist a partially canonical L3 row.
    """
    from ..schemas.watchlist_lineage_context import WatchlistLineageContext

    required = (
        "watchlist_id",
        "watchlist_name",
        "watchlist_level",
        "profile_id",
        "profile_name",
        "profile_version",
    )
    missing = [field for field in required if snap_item.get(field) is None]
    rules_snapshot = snap_item.get("rules_snapshot")
    if not isinstance(rules_snapshot, dict) or not rules_snapshot:
        missing.append("rules_snapshot")
    if missing:
        raise ValueError(
            "live_l3_canonical_lineage_incomplete:" + ",".join(sorted(missing))
        )

    return WatchlistLineageContext(
        watchlist_id=str(snap_item["watchlist_id"]),
        watchlist_name=str(snap_item["watchlist_name"]),
        watchlist_level=str(snap_item["watchlist_level"]),
        source_watchlist_id=(
            str(snap_item["source_watchlist_id"])
            if snap_item.get("source_watchlist_id") is not None
            else None
        ),
        profile_id=str(snap_item["profile_id"]),
        profile_name=str(snap_item["profile_name"]),
        profile_version=snap_item["profile_version"],
        rules_snapshot=deepcopy(rules_snapshot),
        lineage_confidence="EXACT",
        lineage_source="shadow_monitor_current_l3_snapshot",
    )


def _temporal_identity(value: Any) -> Optional[str]:
    """Normalize timestamps solely for exact profile-version comparison."""
    if value is None:
        return None
    if isinstance(value, datetime):
        normalized = value
        if normalized.tzinfo is None:
            normalized = normalized.replace(tzinfo=timezone.utc)
        return normalized.astimezone(timezone.utc).isoformat()
    if isinstance(value, str):
        try:
            normalized = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if normalized.tzinfo is None:
            normalized = normalized.replace(tzinfo=timezone.utc)
        return normalized.astimezone(timezone.utc).isoformat()
    return None


def _require_canonical_l3_lineage(decision: Any, lineage: Optional[Any]) -> None:
    """Reject a canonical L3 write whose immutable lineage is incomplete."""
    required = (
        "watchlist_id",
        "watchlist_name",
        "profile_id",
        "profile_name",
        "profile_version",
        "lineage_confidence",
        "lineage_source",
        "lineage_resolved_at",
    )
    missing = [
        field for field in required
        if lineage is None or getattr(lineage, field, None) is None
    ]
    watchlist_level = (
        str(getattr(lineage, "watchlist_level", "") or "").upper()
        if lineage is not None else ""
    )
    if watchlist_level != "L3":
        missing.append("watchlist_level:L3")
    rules_snapshot = getattr(lineage, "rules_snapshot", None) if lineage else None
    if not isinstance(rules_snapshot, dict) or not rules_snapshot:
        missing.append("rules_snapshot")

    decision_profile_id = getattr(decision, "profile_id", None)
    lineage_profile_id = getattr(lineage, "profile_id", None) if lineage else None
    if (
        decision_profile_id is not None
        and lineage_profile_id is not None
        and str(decision_profile_id) != str(lineage_profile_id)
    ):
        missing.append("profile_id:mismatch")

    decision_version = _temporal_identity(getattr(decision, "profile_version", None))
    lineage_version = _temporal_identity(
        getattr(lineage, "profile_version", None) if lineage else None
    )
    if decision_version is not None and decision_version != lineage_version:
        missing.append("profile_version:mismatch")

    if missing:
        raise ValueError(
            "canonical_l3_lineage_required:" + ",".join(sorted(set(missing)))
        )


def _resolve_current_l3_lineage_from_snapshot(
    decision: Any,
    current_l3: List[Dict[str, Any]],
):
    """Resolve exactly one current L3 row for the decision identity."""
    decision_profile_id = getattr(decision, "profile_id", None)
    decision_version = _temporal_identity(getattr(decision, "profile_version", None))
    if decision_profile_id is None or decision_version is None:
        raise ValueError("current_l3_lineage_identity_unavailable")

    matches = [
        item for item in current_l3
        if item.get("symbol") == getattr(decision, "symbol", None)
        and str(item.get("profile_id") or "") == str(decision_profile_id)
        and _temporal_identity(item.get("profile_version")) == decision_version
        and str(item.get("watchlist_level") or "").upper() == "L3"
    ]
    if len(matches) != 1:
        raise ValueError(
            "current_l3_lineage_not_unique:"
            f"symbol={getattr(decision, 'symbol', None)}:matches={len(matches)}"
        )
    lineage = _lineage_from_current_l3_snapshot(matches[0])
    _require_canonical_l3_lineage(decision, lineage)
    return lineage


async def _resolve_current_l3_lineage(
    db: AsyncSession,
    decision: Any,
):
    current_l3 = await get_currently_approved_l3(
        db, decision.user_id, direction="SPOT"
    )
    return _resolve_current_l3_lineage_from_snapshot(decision, current_l3)


def _flatten_analysis_snapshot(
    analysis_snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Achata ``pipeline_watchlist_assets.analysis_snapshot`` para o formato
    FLAT consumido pelo ``DatasetBuilder`` (contrato Task #290).

    O ``analysis_snapshot`` traz uma lista de dicts em
    ``["indicators"]`` ou ``["details"]["indicators"]`` com entradas no
    formato ``{"key": "rsi", "value": 42.5, ...}``. Extraímos pares
    ``{key: value}`` ignorando entradas sem ``key`` ou ``value`` válido.
    Compatível com o ``_build_features_snapshot`` legado: chave intermediária
    ``"indicators_snapshot"`` envelopa cada valor em ``{"value": v}``.
    """
    if not isinstance(analysis_snapshot, dict):
        return {}
    details = analysis_snapshot.get("details") if isinstance(
        analysis_snapshot.get("details"), dict
    ) else {}
    ind_list = (
        details.get("indicators")
        or analysis_snapshot.get("indicators")
        or []
    )
    if not isinstance(ind_list, list):
        return {}
    flat: Dict[str, Any] = {}
    for entry in ind_list:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key") or entry.get("indicator") or entry.get("name")
        if not key:
            continue
        val = entry.get("value")
        # Aceita escalar (int/float/bool/None); descarta dict/list para não
        # contaminar o dataset.
        if isinstance(val, (dict, list)):
            continue
        flat[str(key)] = val
    return flat


async def create_shadows_for_new_decisions(
    user_id,
    decision_ids: List[int],
    watchlist_id: Optional[str] = None,
    watchlist_name: Optional[str] = None,
    watchlist_level: Optional[str] = None,
    source_watchlist_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    profile_name: Optional[str] = None,
    profile_version: Optional[datetime] = None,
    rules_snapshot: Optional[Dict[str, Any]] = None,
    ml_scores_by_symbol: Optional[Dict[str, Dict[str, Any]]] = None,
) -> int:
    """Inline shadow creation triggered by pipeline_scan immediately after
    _persist_decision_logs.

    ml_scores_by_symbol: Optional[symbol -> {"probability", "model_id",
    "model_lane"}]. When the caller already ran the L3 ML gate for this
    symbol (see pipeline_scan.py _ml_gate_scores), pass it here so the
    resulting shadow carries real ML lineage from the moment it's created
    instead of relying on the separate /api/ml/orchestrator/backfill pass
    (Fase 8, audit 2026-06-24, P1: ML lineage was always written async/later,
    never at creation time).

    Eliminates the async gap between the decisions_log commit and the next
    shadow_trade_monitor beat (up to 5 min), which is the primary source of
    orphaned ALLOW decisions reported by the P0 pipeline-integrity probe.

    Strategy:
    * Loads the user's active spot_engine ConfigProfile once (tp_pct / sl_pct).
    * Opens one own-session per decision_id (deadlock-safe, same as backfill).
    * Calls _create_from_decision which is idempotent via ON CONFLICT
      (decision_id) DO NOTHING — safe to call even if the monitor beat runs
      concurrently and creates the same shadow first.

    Fire-and-forget: never raises. Returns count of new shadows created.
    """
    if not decision_ids:
        return 0

    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    from ..schemas.spot_engine_config import SpotEngineConfig

    # Load user config once; bail out silently if config is missing.
    user_config: Dict[str, Any] = {}
    _ml_config: Dict[str, Any] = {}
    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            cfg_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            cfg_row = cfg_res.scalar_one_or_none()
            if cfg_row:
                user_config = _shadow_user_config_from_persisted(cfg_row.config_json)
            # Load ML config for fee snapshot (B1 fix)
            ml_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            ml_row = ml_res.scalar_one_or_none()
            if ml_row and isinstance(ml_row.config_json, dict):
                _ml_config = ml_row.config_json
    except Exception:
        logger.exception(
            "[shadow] inline create: config load failed for user=%s", user_id
        )
        return 0

    if not user_config:
        logger.error(
            "[shadow] inline create blocked: persisted spot_engine.shadow missing user=%s",
            user_id,
        )
        return 0

    try:
        _ml_config = _require_persisted_ml_shadow_config(_ml_config)
    except Exception:
        logger.exception(
            "[shadow] inline create blocked: persisted ML Shadow config missing user=%s",
            user_id,
        )
        return 0

    _apply_barrier_params(user_config, _ml_config)
    user_config["ml_fee_roundtrip_pct"] = _ml_config.get("ml_fee_roundtrip_pct")

    from ..schemas.watchlist_lineage_context import WatchlistLineageContext
    from datetime import datetime as _dt, timezone as _tz
    _lineage: Optional[Any] = None
    if watchlist_id is not None:
        _lineage = WatchlistLineageContext(
            watchlist_id=watchlist_id,
            watchlist_name=watchlist_name,
            watchlist_level=watchlist_level,
            source_watchlist_id=source_watchlist_id,
            profile_id=profile_id,
            profile_name=profile_name,
            profile_version=profile_version,
            rules_snapshot=(
                deepcopy(rules_snapshot) if rules_snapshot is not None else None
            ),
            lineage_confidence="EXACT",
            lineage_source="pipeline_scan",
            lineage_resolved_at=_dt.now(_tz.utc),
        )

    created = 0
    # Sorted for deadlock safety (same convention as safe_backfill — gotcha #251/#273).
    for decision_id in sorted(decision_ids):
        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    res = await own_db.execute(
                        select(DecisionLog).where(DecisionLog.id == decision_id)
                    )
                    decision = res.scalar_one_or_none()
                    if decision is None:
                        # Shouldn't happen — the pipeline_scan just committed
                        # this row — but guard against any race.
                        logger.debug(
                            "[shadow] inline create: decision_id=%s not found",
                            decision_id,
                        )
                        continue
                    _ml_for_symbol = (ml_scores_by_symbol or {}).get(decision.symbol)
                    _decision_lineage = _lineage
                    if _ml_for_symbol:
                        import dataclasses as _dc
                        _base = _lineage if _lineage is not None else WatchlistLineageContext(
                            lineage_confidence="EXACT",
                            lineage_source="pipeline_scan_ml_gate",
                            lineage_resolved_at=_dt.now(_tz.utc),
                        )
                        _decision_lineage = _dc.replace(
                            _base,
                            ml_model_id=_ml_for_symbol.get("model_id"),
                            ml_probability=_ml_for_symbol.get("probability"),
                            model_lane=_ml_for_symbol.get("model_lane"),
                            ranking_id=_ml_for_symbol.get("ranking_id"),
                            model_version=_ml_for_symbol.get("model_version"),
                            threshold_used=_ml_for_symbol.get("threshold"),
                            score_status=_ml_for_symbol.get("score_status"),
                            gate_action=_ml_for_symbol.get("gate_action"),
                            reason_codes=_ml_for_symbol.get("reason_codes"),
                            orchestrator_payload=_ml_for_symbol.get("orchestrator_payload"),
                            ml_gate_enabled=True,
                        )
                    new_id = await _create_from_decision(
                        own_db, decision, "NOT_TRADABLE", user_config,
                        source=SHADOW_SOURCE_L3,
                        lineage=_decision_lineage,
                    )
                    if new_id is not None:
                        created += 1
                        logger.info(
                            "[shadow] inline created id=%s symbol=%s decision_id=%s",
                            new_id, decision.symbol, decision_id,
                        )
        except Exception:
            logger.exception(
                "[shadow] inline create failed for decision_id=%s user=%s",
                decision_id, user_id,
            )

    if created:
        logger.info(
            "[shadow] inline create: %d shadow(s) created inline for user=%s",
            created, user_id,
        )
    return created


async def create_shadows_for_rejected_decisions(user_id, decision_ids: List[int]) -> int:
    """Inline shadow creation for L3-rejected decisions (ML data collection).

    Mirror of ``create_shadows_for_new_decisions`` for BLOCK decisions.
    Simulates "what would have happened" if the rejected asset had been
    traded, giving the ML model negative examples with full indicator context.

    Key differences from approved-shadow flow:
    * ``source = 'L3_REJECTED'`` — segregated from approved shadows so
      metrics, P&L dashboards, and the ML DatasetBuilder can filter them
      independently. Never contaminate approved-asset statistics.
    * Uses ``ON CONFLICT (user_id, symbol) WHERE status = 'RUNNING' DO NOTHING``
      (same as approved) — if the same symbol already has a RUNNING shadow
      (from an approved decision in the same cycle), the rejected shadow is
      skipped. ML data from the approved period already covers that window.

    Fire-and-forget: never raises. Returns count of new shadows created.
    """
    if not decision_ids:
        return 0

    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    from ..schemas.spot_engine_config import SpotEngineConfig

    user_config: Dict[str, Any] = {}
    _ml_config: Dict[str, Any] = {}
    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            cfg_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            cfg_row = cfg_res.scalar_one_or_none()
            if cfg_row:
                user_config = _shadow_user_config_from_persisted(cfg_row.config_json)
            # Load ML config for fee snapshot (B1 fix)
            ml_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            ml_row = ml_res.scalar_one_or_none()
            if ml_row and isinstance(ml_row.config_json, dict):
                _ml_config = ml_row.config_json
    except Exception:
        logger.exception(
            "[shadow] rejected create: config load failed for user=%s", user_id
        )
        return 0

    if not user_config:
        logger.error(
            "[shadow] rejected create blocked: persisted spot_engine.shadow missing user=%s",
            user_id,
        )
        return 0

    try:
        _ml_config = _require_persisted_ml_shadow_config(_ml_config)
    except Exception:
        logger.exception(
            "[shadow] rejected create blocked: persisted ML Shadow config missing user=%s",
            user_id,
        )
        return 0

    _apply_barrier_params(user_config, _ml_config)
    user_config["ml_fee_roundtrip_pct"] = _ml_config.get("ml_fee_roundtrip_pct")

    created = 0
    for decision_id in sorted(decision_ids):
        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    res = await own_db.execute(
                        select(DecisionLog).where(DecisionLog.id == decision_id)
                    )
                    decision = res.scalar_one_or_none()
                    if decision is None:
                        logger.debug(
                            "[shadow] rejected create: decision_id=%s not found",
                            decision_id,
                        )
                        continue
                    new_id = await _create_from_decision(
                        own_db, decision, "L3_REJECTED", user_config,
                        source=SHADOW_SOURCE_L3_REJECTED,
                    )
                    if new_id is not None:
                        created += 1
                        logger.info(
                            "[shadow] rejected created id=%s symbol=%s decision_id=%s",
                            new_id, decision.symbol, decision_id,
                        )
        except Exception:
            logger.exception(
                "[shadow] rejected create failed for decision_id=%s user=%s",
                decision_id, user_id,
            )

    if created:
        logger.info(
            "[shadow] rejected create: %d shadow(s) created for user=%s",
            created, user_id,
        )
    return created


async def create_l3_rejected_inline_shadows(
    user_id,
    decisions: List[Dict[str, Any]],
    execution_id: str,
    promotion_at: "datetime",
    profile_id: Optional[Any] = None,
    profile_version: Optional[datetime] = None,
    profile_name: Optional[str] = None,
    rules_snapshot: Optional[Dict[str, Any]] = None,
    watchlist_id: Optional[str] = None,
    watchlist_name: Optional[str] = None,
    watchlist_level: Optional[str] = None,
    source_watchlist_id: Optional[str] = None,
) -> int:
    """L3_REJECTED inline capture: shadow para TODOS os ativos com decision=BLOCK no ciclo L3.

    Diferente de ``create_shadows_for_rejected_decisions`` (que depende de decision_ids
    da decisions_log), esta função opera diretamente sobre a lista ``decisions`` do ciclo,
    criando shadows sintéticos (decision_id=NULL) para TODOS os ativos BLOCK — não apenas
    os que dispararam edge-trigger em decisions_log.

    Por quê: ``_should_log_decision`` é edge-triggered (só loga mudanças de estado).
    Ativos estáveis em BLOCK por dias nunca entram em decision_payloads, fazendo
    L3_REJECTED ficar permanentemente vazio com a abordagem via IDs.

    ON CONFLICT (user_id, symbol, source) WHERE status='RUNNING' DO NOTHING garante
    que ciclos repetidos para o mesmo símbolo em BLOCK não criam duplicatas.

    Always-on: sem feature flag (espelha o comportamento ALLOW). Rate-limited por
    ML config: shadow_capture_l3_rejected_max_per_hour (default 500).

    Fire-and-forget: nunca levanta exceção. Retorna count de shadows criados.
    """
    if not decisions:
        return 0

    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    from ..schemas.spot_engine_config import SpotEngineConfig

    ml_config: Dict[str, Any] = {}
    user_config: Dict[str, Any] = {}
    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            ml_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            ml_row = ml_res.scalar_one_or_none()
            if ml_row and isinstance(ml_row.config_json, dict):
                ml_config = ml_row.config_json

            se_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            se_row = se_res.scalar_one_or_none()
            if se_row:
                user_config = _shadow_user_config_from_persisted(se_row.config_json)
    except Exception:
        logger.exception("[shadow-l3rej-inline] config load failed user=%s", user_id)
        return 0

    max_per_hour = int(ml_config.get("shadow_capture_l3_rejected_max_per_hour", 500))

    if not user_config:
        logger.error(
            "[shadow-l3rej-inline] create blocked: persisted spot_engine.shadow missing user=%s",
            user_id,
        )
        return 0
    try:
        ml_config = _require_persisted_ml_shadow_config(ml_config)
    except Exception:
        logger.exception(
            "[shadow-l3rej-inline] create blocked: persisted ML Shadow config missing user=%s",
            user_id,
        )
        return 0
    _apply_barrier_params(user_config, ml_config)
    user_config["ml_fee_roundtrip_pct"] = ml_config.get("ml_fee_roundtrip_pct")

    from ..schemas.watchlist_lineage_context import WatchlistLineageContext
    from datetime import datetime as _dt, timezone as _tz
    _lineage: Optional[Any] = None
    if watchlist_id is not None:
        _lineage = WatchlistLineageContext(
            watchlist_id=watchlist_id,
            watchlist_name=watchlist_name,
            watchlist_level=watchlist_level,
            source_watchlist_id=source_watchlist_id,
            profile_id=str(profile_id) if profile_id is not None else None,
            profile_name=profile_name,
            profile_version=profile_version,
            rules_snapshot=(
                deepcopy(rules_snapshot) if rules_snapshot is not None else None
            ),
            lineage_confidence="EXACT",
            lineage_source="pipeline_scan",
            lineage_resolved_at=_dt.now(_tz.utc),
        )

    shadows_last_hour = 0
    try:
        async with CeleryAsyncSessionLocal() as count_db:
            cnt_res = await count_db.execute(
                text("""
                    SELECT COUNT(*) FROM shadow_trades
                    WHERE user_id = :uid
                      AND source = :src
                      AND created_at > NOW() - INTERVAL '1 hour'
                """),
                {"uid": str(user_id), "src": SHADOW_SOURCE_L3_REJECTED},
            )
            shadows_last_hour = cnt_res.scalar_one() or 0
    except Exception:
        logger.warning(
            "[shadow-l3rej-inline] rate limit count failed user=%s — skipping", user_id
        )
        return 0

    created = 0
    rate_limited = 0
    rejected_features = await _load_strategy_lab_features_by_symbol(
        [str(d.get("symbol")) for d in decisions if d.get("symbol")]
    )

    for d in decisions:
        if shadows_last_hour + created >= max_per_hour:
            rate_limited += 1
            continue

        symbol = d.get("symbol")
        if not symbol:
            continue

        metrics: Dict[str, Any] = dict(d.get("metrics") or {})
        metrics["l3_decision"] = "BLOCK"
        metrics["l3_score"] = d.get("score")
        metrics["l3_reasons"] = d.get("reasons")
        metrics["source"] = "l3_rejected_inline"
        metrics["execution_id"] = execution_id
        canonical_features = rejected_features.get(symbol)
        if canonical_features:
            metrics["indicators_snapshot"] = dict(canonical_features)
        _asset = d.get("_asset") or {}
        if isinstance(_asset, dict):
            _price = _asset.get("current_price") or _asset.get("price")
            if _price is not None:
                metrics.setdefault("current_price", _price)

        synthetic = _SyntheticDecision(
            user_id=user_id,
            symbol=symbol,
            direction=d.get("direction", "SPOT"),
            strategy=d.get("strategy"),
            id=None,
            created_at=promotion_at,
            metrics=metrics,
        )

        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    new_id = await _create_from_decision(
                        own_db, synthetic, "L3_REJECTED_INLINE", user_config,
                        source=SHADOW_SOURCE_L3_REJECTED,
                        extra_config={
                            "l3_decision": "BLOCK",
                            "l3_score": d.get("score"),
                            "l3_reasons": d.get("reasons"),
                        },
                        lineage=_lineage,
                    )
                    if new_id is not None:
                        created += 1
                        logger.debug(
                            "[shadow-l3rej-inline] created id=%s symbol=%s user=%s",
                            new_id, symbol, user_id,
                        )
        except Exception:
            logger.exception(
                "[shadow-l3rej-inline] create failed symbol=%s user=%s", symbol, user_id
            )

    if created or rate_limited:
        logger.info(
            "[shadow-l3rej-inline] cycle done: created=%d rate_limited=%d block_decisions=%d user=%s",
            created, rate_limited, len(decisions), user_id,
        )
    return created


async def create_l1_spectrum_shadows(
    user_id,
    symbols: List[str],
    execution_id: str,
    assets_by_symbol: Dict[str, Dict[str, Any]],
    promotion_at: "datetime",
    watchlist_id: Optional[str] = None,
    watchlist_name: Optional[str] = None,
    watchlist_level: Optional[str] = None,
    source_watchlist_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    profile_name: Optional[str] = None,
    profile_version: Optional[datetime] = None,
) -> int:
    """L1_SPECTRUM capture: create sampled shadow trades from L1 stage promotions.

    Called inline by pipeline_scan after _upsert_assets for L1 watchlists.
    Implements deterministic hash sampling, per-source reentry policy,
    rate limiting, and skip logging — all from config_type='ml' config.

    Pureza invariant: zero quality conditionals between L1 promotion and
    shadow creation. Only structural discards: sampling, reentry policy,
    rate limit. Each discard is recorded in shadow_capture_skips.

    Fire-and-forget: never raises. Returns count of new shadows created.
    """
    import hashlib

    if not symbols:
        return 0

    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    from ..schemas.spot_engine_config import SpotEngineConfig

    # 1. Load ML + spot_engine configs in one session
    ml_config: Dict[str, Any] = {}
    user_config: Dict[str, Any] = {}
    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            ml_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            ml_row = ml_res.scalar_one_or_none()
            if ml_row and isinstance(ml_row.config_json, dict):
                ml_config = ml_row.config_json

            se_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            se_row = se_res.scalar_one_or_none()
            if se_row:
                user_config = _shadow_user_config_from_persisted(se_row.config_json)
    except Exception:
        logger.exception("[shadow-l1] config load failed user=%s", user_id)
        return 0

    if not ml_config.get("shadow_capture_l1_enabled", False):
        return 0

    sample_rate = float(ml_config.get("shadow_capture_l1_sample_rate", 0.10))
    source_label = str(ml_config.get("shadow_capture_l1_source_label", SHADOW_SOURCE_L1_SPECTRUM))
    if source_label not in _VALID_SHADOW_SOURCES:
        source_label = SHADOW_SOURCE_L1_SPECTRUM
    max_per_hour = int(ml_config.get("shadow_capture_l1_max_per_hour", 200))
    skip_log_enabled = bool(ml_config.get("shadow_skip_log_enabled", True))

    if not user_config:
        logger.error(
            "[shadow-l1] create blocked: persisted spot_engine.shadow missing user=%s",
            user_id,
        )
        return 0
    try:
        ml_config = _require_persisted_ml_shadow_config(ml_config)
    except Exception:
        logger.exception(
            "[shadow-l1] create blocked: persisted ML Shadow config missing user=%s",
            user_id,
        )
        return 0
    _apply_barrier_params(user_config, ml_config)
    user_config["ml_fee_roundtrip_pct"] = ml_config.get("ml_fee_roundtrip_pct")

    from ..schemas.watchlist_lineage_context import WatchlistLineageContext
    from datetime import datetime as _dt, timezone as _tz
    _lineage_l1: Optional[Any] = None
    if watchlist_id is not None:
        _lineage_l1 = WatchlistLineageContext(
            watchlist_id=watchlist_id,
            watchlist_name=watchlist_name,
            watchlist_level=watchlist_level,
            source_watchlist_id=source_watchlist_id,
            profile_id=profile_id,
            profile_name=profile_name,
            profile_version=profile_version,
            lineage_confidence="EXACT",
            lineage_source="pipeline_scan",
            lineage_resolved_at=_dt.now(_tz.utc),
        )

    # 2. Rate limit: count shadows from this source in the last hour
    shadows_last_hour = 0
    try:
        async with CeleryAsyncSessionLocal() as count_db:
            cnt_res = await count_db.execute(
                text("""
                    SELECT COUNT(*) FROM shadow_trades
                    WHERE user_id = :uid
                      AND source = :src
                      AND created_at > NOW() - INTERVAL '1 hour'
                """),
                {"uid": str(user_id), "src": source_label},
            )
            shadows_last_hour = cnt_res.scalar_one() or 0
    except Exception:
        logger.warning(
            "[shadow-l1] rate limit count failed user=%s — skipping cycle", user_id
        )
        return 0

    # 3. Deterministic hash sampling: hash(symbol:execution_id) % 10000 < rate*10000
    #    Same input → same decision; reproducible in audit, uniform, quality-agnostic.
    sampled: List[str] = []
    sampled_out: List[str] = []
    for symbol in sorted(symbols):
        _h = int(hashlib.sha256(f"{symbol}:{execution_id}".encode()).hexdigest(), 16) % 10000
        if _h < int(sample_rate * 10000):
            sampled.append(symbol)
        else:
            sampled_out.append(symbol)

    # Log SAMPLED_OUT aggregated (one row per cycle, not per symbol — avoids write volume)
    if sampled_out and skip_log_enabled:
        try:
            async with CeleryAsyncSessionLocal() as skip_db:
                async with skip_db.begin():
                    await skip_db.execute(
                        text("""
                            INSERT INTO shadow_capture_skips
                                (user_id, symbol, promotion_at, skip_reason, source_path)
                            VALUES (:uid, :sym, :ts, 'SAMPLED_OUT', :src)
                        """),
                        {
                            "uid": str(user_id),
                            "sym": f"[{len(sampled_out)} symbols]",
                            "ts": promotion_at,
                            "src": source_label,
                        },
                    )
        except Exception:
            logger.warning("[shadow-l1] SAMPLED_OUT skip log failed user=%s", user_id)

    if not sampled:
        return 0

    # 4. Create shadows for sampled symbols
    created = 0
    rate_limited = 0

    # B1 — bulk indicators fetch before loop (L1 assets have no analysis_snapshot).
    # Pureza invariant: low coverage is RECORDED, never a reason to skip shadow creation.
    _ind_captured_at = promotion_at.isoformat()
    _expected_n_features = 37
    features_by_symbol: Dict[str, Dict[str, Any]] = {}
    try:
        from .indicators_provider import get_merged_indicators
        async with CeleryAsyncSessionLocal() as _ind_db:
            _merged = await get_merged_indicators(_ind_db, sampled, include_stale=True)
        _now_utc = datetime.now(timezone.utc)
        for _sym in sampled:
            _mi = _merged.get(_sym)
            if _mi is not None:
                _flat = _mi.as_flat_dict()
                _n_cap = sum(1 for v in _flat.values() if v is not None)
                _coverage = _n_cap / max(_expected_n_features, 1)
                _oldest_age_s = None
                try:
                    _ts_list = [
                        _m.get("timestamp")
                        for _m in _mi.meta.values()
                        if _m.get("timestamp") is not None
                    ]
                    if _ts_list:
                        _oldest_ts = min(
                            t if t.tzinfo else t.replace(tzinfo=timezone.utc)
                            for t in _ts_list
                        )
                        _oldest_age_s = int((_now_utc - _oldest_ts).total_seconds())
                except Exception:
                    pass
                features_by_symbol[_sym] = {
                    **{k: {"value": v} for k, v in _flat.items()},
                    "_features_captured_at":   {"value": _ind_captured_at},
                    "_features_coverage":      {"value": round(_coverage, 3)},
                    "_oldest_indicator_age_s": {"value": _oldest_age_s},
                }
            else:
                features_by_symbol[_sym] = {
                    "_features_captured_at":   {"value": _ind_captured_at},
                    "_features_coverage":      {"value": 0.0},
                    "_oldest_indicator_age_s": {"value": None},
                }
    except Exception as _b1_err:
        logger.warning(
            "[shadow-l1] B1: indicators fetch failed (%s) — shadows created with empty features",
            _b1_err,
        )
        features_by_symbol = {}

    for symbol in sampled:
        if shadows_last_hour + created >= max_per_hour:
            # Hard rate ceiling hit — log per symbol (structural discard, not quality)
            rate_limited += 1
            if skip_log_enabled:
                try:
                    async with CeleryAsyncSessionLocal() as skip_db:
                        async with skip_db.begin():
                            await skip_db.execute(
                                text("""
                                    INSERT INTO shadow_capture_skips
                                        (user_id, symbol, promotion_at, skip_reason, source_path)
                                    VALUES (:uid, :sym, :ts, 'RATE_LIMITED', :src)
                                """),
                                {
                                    "uid": str(user_id), "sym": symbol,
                                    "ts": promotion_at, "src": source_label,
                                },
                            )
                except Exception:
                    pass
            continue

        # B1: use pre-fetched live indicators; fallback to empty dict on cache miss.
        asset = assets_by_symbol.get(symbol, {})
        _sym_features = features_by_symbol.get(symbol, {
            "_features_captured_at":   {"value": _ind_captured_at},
            "_features_coverage":      {"value": 0.0},
            "_oldest_indicator_age_s": {"value": None},
        })
        metrics = {
            "indicators_snapshot": _sym_features,
            "source": "l1_spectrum_inline",
            "current_price": asset.get("current_price") or asset.get("price"),
        }
        synthetic = _SyntheticDecision(
            user_id=user_id,
            symbol=symbol,
            direction="SPOT",
            strategy=None,
            id=None,
            created_at=promotion_at,
            metrics=metrics,
        )

        _scoring_id = None
        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    new_id = await _create_from_decision(
                        own_db, synthetic, "L1_SPECTRUM_CAPTURE", user_config,
                        source=source_label,
                        lineage=_lineage_l1,
                    )
                    if new_id is not None:
                        created += 1
                        _scoring_id = new_id
                        logger.debug(
                            "[shadow-l1] created id=%s symbol=%s user=%s",
                            new_id, symbol, user_id,
                        )
                    elif skip_log_enabled:
                        # ON CONFLICT (user_id, symbol, source) → RUNNING_DUPLICATE
                        # Must log unitarily: required for ML sample weights (López de Prado)
                        await own_db.execute(
                            text("""
                                INSERT INTO shadow_capture_skips
                                    (user_id, symbol, promotion_at, skip_reason, source_path)
                                VALUES (:uid, :sym, :ts, 'RUNNING_DUPLICATE', :src)
                            """),
                            {
                                "uid": str(user_id), "sym": symbol,
                                "ts": promotion_at, "src": source_label,
                            },
                        )
        except Exception:
            logger.exception(
                "[shadow-l1] create failed symbol=%s user=%s", symbol, user_id
            )

        # Forward scoring — own session, outside shadow creation transaction.
        # Passive write to ml_predictions; never influences any decision path.
        if _scoring_id is not None:
            try:
                from ..ml.forward_scorer import safe_score_shadow_trade as _fwd_score
                await _fwd_score(
                    _scoring_id,
                    _build_features_snapshot(synthetic),
                    symbol,
                )
            except Exception as _fwd_exc:
                logger.debug("[shadow-l1] forward scorer skipped: %s", _fwd_exc)

    if created or rate_limited:
        logger.info(
            "[shadow-l1] cycle done: created=%d rate_limited=%d sampled=%d eligible=%d user=%s",
            created, rate_limited, len(sampled), len(symbols), user_id,
        )
    return created


async def create_l3_simulated_shadows(
    user_id,
    decisions: List[Dict[str, Any]],
    execution_id: str,
    promotion_at: "datetime",
    profile_id: Optional[Any] = None,
    profile_version: Optional[datetime] = None,
    profile_name: Optional[str] = None,
    rules_snapshot: Optional[Dict[str, Any]] = None,
    watchlist_id: Optional[str] = None,
    watchlist_name: Optional[str] = None,
    watchlist_level: Optional[str] = None,
    source_watchlist_id: Optional[str] = None,
) -> int:
    """L3_SIMULATED capture: camada contrafactual para TODOS os ativos avaliados no gate L3.

    Chamado inline pelo pipeline_scan para TODOS os ativos que chegaram à decisão L3,
    independente de ALLOW ou BLOCK. Permite análise contrafactual: "o que teria acontecido
    se este ativo tivesse sido operado independente da decisão do filtro L3?"

    Design:
    * source = 'L3_SIMULATED' — segregado de L3 (ALLOW real) e L3_REJECTED (BLOCK real)
    * Sem sampling (100% captura — completude contrafactual)
    * decision_id = NULL — sintético, não vinculado a uma linha decisions_log
    * metrics contém l3_decision (ALLOW/BLOCK) para rotulagem contrafactual
    * Controlado por ML config: shadow_capture_l3_simulated_enabled (default False)
    * Rate limit: shadow_capture_l3_simulated_max_per_hour (default 500)

    Fire-and-forget: nunca levanta exceção. Retorna count de shadows criados.
    """
    if not decisions:
        return 0

    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    from ..schemas.spot_engine_config import SpotEngineConfig

    ml_config: Dict[str, Any] = {}
    user_config: Dict[str, Any] = {}
    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            ml_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            ml_row = ml_res.scalar_one_or_none()
            if ml_row and isinstance(ml_row.config_json, dict):
                ml_config = ml_row.config_json

            se_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            se_row = se_res.scalar_one_or_none()
            if se_row:
                user_config = _shadow_user_config_from_persisted(se_row.config_json)
    except Exception:
        logger.exception("[shadow-l3sim] config load failed user=%s", user_id)
        return 0

    if not ml_config.get("shadow_capture_l3_simulated_enabled", False):
        return 0

    max_per_hour = int(ml_config.get("shadow_capture_l3_simulated_max_per_hour", 500))

    if not user_config:
        logger.error(
            "[shadow-l3sim] create blocked: persisted spot_engine.shadow missing user=%s",
            user_id,
        )
        return 0
    try:
        ml_config = _require_persisted_ml_shadow_config(ml_config)
    except Exception:
        logger.exception(
            "[shadow-l3sim] create blocked: persisted ML Shadow config missing user=%s",
            user_id,
        )
        return 0
    _apply_barrier_params(user_config, ml_config)
    user_config["ml_fee_roundtrip_pct"] = ml_config.get("ml_fee_roundtrip_pct")

    simulated_features = await _load_strategy_lab_features_by_symbol(
        [str(d.get("symbol")) for d in decisions if d.get("symbol")]
    )

    from ..schemas.watchlist_lineage_context import WatchlistLineageContext
    from datetime import datetime as _dt, timezone as _tz
    _lineage_sim: Optional[Any] = None
    if watchlist_id is not None:
        _lineage_sim = WatchlistLineageContext(
            watchlist_id=watchlist_id,
            watchlist_name=watchlist_name,
            watchlist_level=watchlist_level,
            source_watchlist_id=source_watchlist_id,
            profile_id=str(profile_id) if profile_id else None,
            profile_name=profile_name,
            profile_version=profile_version,
            rules_snapshot=(
                deepcopy(rules_snapshot) if rules_snapshot is not None else None
            ),
            lineage_confidence="EXACT",
            lineage_source="pipeline_scan",
            lineage_resolved_at=_dt.now(_tz.utc),
        )

    shadows_last_hour = 0
    try:
        async with CeleryAsyncSessionLocal() as count_db:
            cnt_res = await count_db.execute(
                text("""
                    SELECT COUNT(*) FROM shadow_trades
                    WHERE user_id = :uid
                      AND source = :src
                      AND created_at > NOW() - INTERVAL '1 hour'
                """),
                {"uid": str(user_id), "src": SHADOW_SOURCE_L3_SIMULATED},
            )
            shadows_last_hour = cnt_res.scalar_one() or 0
    except Exception:
        logger.warning(
            "[shadow-l3sim] rate limit count failed user=%s — skipping cycle", user_id
        )
        return 0

    created = 0
    rate_limited = 0

    for d in decisions:
        if shadows_last_hour + created >= max_per_hour:
            rate_limited += 1
            continue

        symbol = d.get("symbol")
        if not symbol:
            continue

        # Mescla métricas L3 existentes + rótulo contrafactual para rastreabilidade
        metrics: Dict[str, Any] = dict(d.get("metrics") or {})
        metrics["l3_decision"] = d.get("decision")  # ALLOW ou BLOCK — label contrafactual
        metrics["l3_score"] = d.get("score")
        metrics["source"] = "l3_simulated_inline"
        metrics["execution_id"] = execution_id
        canonical_features = simulated_features.get(symbol)
        if canonical_features:
            metrics["indicators_snapshot"] = dict(canonical_features)
        _asset = d.get("_asset") or {}
        if isinstance(_asset, dict):
            _price = _asset.get("current_price") or _asset.get("price")
            if _price is not None:
                metrics.setdefault("current_price", _price)

        synthetic = _SyntheticDecision(
            user_id=user_id,
            symbol=symbol,
            direction=d.get("direction", "SPOT"),
            strategy=d.get("strategy"),
            id=None,
            created_at=promotion_at,
            metrics=metrics,
        )

        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    new_id = await _create_from_decision(
                        own_db, synthetic, "L3_SIMULATED_CAPTURE", user_config,
                        source=SHADOW_SOURCE_L3_SIMULATED,
                        extra_config={
                            "l3_decision": d.get("decision"),
                            "l3_score": d.get("score"),
                            "l3_reasons": d.get("reasons"),
                        },
                        lineage=_lineage_sim,
                    )
                    if new_id is not None:
                        created += 1
                        logger.debug(
                            "[shadow-l3sim] created id=%s symbol=%s l3_dec=%s user=%s",
                            new_id, symbol, d.get("decision"), user_id,
                        )
        except Exception:
            logger.exception(
                "[shadow-l3sim] create failed symbol=%s user=%s", symbol, user_id
            )

    if created or rate_limited:
        logger.info(
            "[shadow-l3sim] cycle done: created=%d rate_limited=%d total_decisions=%d user=%s",
            created, rate_limited, len(decisions), user_id,
        )
    return created


async def safe_backfill_watchlist_shadows(
    user_id,
    user_config: Dict[str, Any],
) -> int:
    """Cria shadow trades para símbolos aprovados na watchlist sem shadow RUNNING.

    Mecanismo de safety-net acionado pelo ``shadow_trade_monitor`` a cada
    ciclo. Cobre o gap estrutural entre:

    * ``pipeline_scan._should_log_decision`` — só grava em ``decisions_log``
      em transições de estado (BLOCK→ALLOW, ALLOW→BLOCK, ALLOW→ALLOW com
      delta de score). Símbolo em ALLOW estável NÃO gera nova linha.
    * ``_resolve_decision`` com janela de 10 min — retorna None quando a
      decisão mais recente é mais antiga que a janela, impedindo criação
      de shadow mesmo com o símbolo aprovado na watchlist.

    Usa ``_resolve_decision(lookback_minutes=None)`` (sem limite de tempo)
    e ``ON CONFLICT (decision_id) DO NOTHING`` para idempotência: se o
    shadow já existe para aquela decisão, não cria duplicata.

    Fire-and-forget: nunca raise. Retorna o número de shadows criados.
    """
    from ..database import CeleryAsyncSessionLocal

    # B2: load ml_fee_roundtrip_pct so _finalize_outcome can compute net_return_pct.
    # Identical pattern to create_shadows_for_new_decisions (lines 1029–1038 + 1059).
    _backfill_ml_fee: Any = None
    try:
        from ..models.config_profile import ConfigProfile
        async with CeleryAsyncSessionLocal() as _bcf_db:
            _bcf_res = await _bcf_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "ml",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            _bcf_row = _bcf_res.scalar_one_or_none()
            if _bcf_row and isinstance(_bcf_row.config_json, dict):
                _backfill_ml_fee = _bcf_row.config_json.get("ml_fee_roundtrip_pct")
    except Exception:
        logger.warning("[shadow] backfill: ml fee load failed user=%s", user_id)
    user_config = {**user_config, "ml_fee_roundtrip_pct": _backfill_ml_fee}

    # ── Snapshot vivo da origem L3 ───────────────────────────────────────
    snapshot_l3: List[Dict[str, Any]] = []
    running_set: set = set()
    try:
        async with CeleryAsyncSessionLocal() as read_db:
            snapshot_l3 = await get_currently_approved_l3(
                read_db, user_id, direction="SPOT"
            )
            # Tratar PENDING como aberto: shadows sintéticas (decision_id NULL)
            # podem ficar PENDING enquanto o entry_price não resolve. Sem
            # incluir PENDING, ciclos seguintes recriariam linha duplicada
            # (a UNIQUE parcial cobre RUNNING, não PENDING).
            running_rows = await read_db.execute(
                text(
                    """
                    SELECT symbol FROM shadow_trades
                     WHERE user_id = :uid AND status IN ('RUNNING', 'PENDING')
                    """
                ),
                {"uid": str(user_id)},
            )
            running_set = {r.symbol for r in running_rows.fetchall()}
    except Exception:
        logger.exception(
            "[shadow] backfill: snapshot query failed for user=%s", user_id
        )
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=SHADOW_LOOKBACK_MINUTES)
    counts_by_source: Dict[str, int] = {
        "recent_log": 0, "stale_log": 0, "live_l3": 0
    }
    created_count = 0

    snapshot_by_symbol: Dict[str, Dict[str, Any]] = {
        item["symbol"]: item for item in snapshot_l3
    }
    # Ordenação determinística antes do loop UPSERT — gotcha #251/#273/#310
    # (deadlock 40P01 quando dois workers iteram o mesmo set de
    # símbolos em ordens diferentes).
    eligible_symbols = sorted(
        s for s in snapshot_by_symbol.keys() if s not in running_set
    )

    for symbol in eligible_symbols:
        snap_item = snapshot_by_symbol[symbol]
        try:
            # Canonical fail-closed boundary: the safety-net capture carries
            # the same immutable lineage contract as inline L3 creation.
            _lineage = _lineage_from_current_l3_snapshot(snap_item)
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    decision, source = await _resolve_decision_with_fallback(
                        own_db, user_id, symbol, snap_item, cutoff
                    )
                    if decision is None:
                        logger.debug(
                            "[shadow] backfill: no resolution path for "
                            "user=%s symbol=%s",
                            user_id, symbol,
                        )
                        continue
                    # AUD12-004 (2026-09-12 audit): without this, the
                    # safety-net path had NO protection against creating a
                    # second active shadow for a symbol that already has
                    # one -- consolidation_enforced defaulted to
                    # user_config.get("l3_single_profile_per_symbol_enabled",
                    # False), a flag never turned on for any observed user.
                    # This brings the safety net to parity with the primary
                    # consolidation path (l3_trade_consolidation.py), which
                    # already enforces the same "no concurrently active
                    # shadow" invariant unconditionally. Confirmed live:
                    # trades bbb5f8a2.../6cd5e6e7.../08c58212... (UNI_USDT,
                    # 2026-09-12) were each created ~1 cycle (300s) after
                    # the previous one's administrative close, via three
                    # different profiles, with zero suppression recorded.
                    new_id = await _create_from_decision(
                        own_db, decision, "NOT_TRADABLE", user_config,
                        source=SHADOW_SOURCE_L3,
                        lineage=_lineage,
                        consolidation_enforced=True,
                    )
                    if new_id is not None:
                        created_count += 1
                        counts_by_source[source] = counts_by_source.get(source, 0) + 1
                        shadow_metrics.record_resolved_source(source)
                        running_set.add(symbol)
                        logger.info(
                            "[shadow] backfill created id=%s symbol=%s "
                            "decision_id=%s source=%s",
                            new_id, symbol,
                            getattr(decision, "id", None), source,
                        )
        except Exception:
            logger.exception(
                "[shadow] backfill failed for user=%s symbol=%s",
                user_id, symbol,
            )
    if created_count:
        logger.info(
            "[shadow] backfill total=%d new shadow(s) for user=%s by_source=%s",
            created_count, user_id, counts_by_source,
        )
    return created_count


async def _resolve_decision_with_fallback(
    db: AsyncSession,
    user_id,
    symbol: str,
    snap_item: Dict[str, Any],
    cutoff: datetime,
) -> tuple[Optional[Any], str]:
    """Resolve uma decisão para promover ao Shadow seguindo a cascata da
    Task #303:

    1. ``recent_log`` — última ``decisions_log`` ALLOW/SPOT dentro de
       ``SHADOW_LOOKBACK_MINUTES`` (default 10 min).
    2. ``stale_log``  — última ALLOW/SPOT sem janela de tempo.
    3. ``live_l3``    — snapshot vivo de ``pipeline_watchlist_assets``
       (símbolo cronicamente aprovado que nunca gerou transição em
       ``decisions_log``).

    Retorna ``(decision, source)`` onde ``decision`` é ``DecisionLog`` ou
    ``_SyntheticDecision``. ``(None, "")`` se nada disponível
    (não deveria acontecer — o caller só chama com símbolos já no
    snapshot, mas mantido por defesa).
    """
    # (a) janela de 10 min
    res = await db.execute(
        select(DecisionLog)
        .where(
            DecisionLog.user_id == user_id,
            DecisionLog.symbol == symbol,
            DecisionLog.decision == "ALLOW",
            DecisionLog.direction == "SPOT",
            DecisionLog.created_at >= cutoff,
        )
        .order_by(DecisionLog.created_at.desc())
        .limit(1)
    )
    decision = res.scalar_one_or_none()
    if decision is not None:
        return decision, "recent_log"

    # (b) sem janela
    res = await db.execute(
        select(DecisionLog)
        .where(
            DecisionLog.user_id == user_id,
            DecisionLog.symbol == symbol,
            DecisionLog.decision == "ALLOW",
            DecisionLog.direction == "SPOT",
        )
        .order_by(DecisionLog.created_at.desc())
        .limit(1)
    )
    decision = res.scalar_one_or_none()
    if decision is not None:
        return decision, "stale_log"

    # (c) snapshot vivo da L3
    if snap_item is None:
        return None, ""
    flat = snap_item.get("indicators_snapshot") or {}
    # Envelopa em ``{"indicators_snapshot": {k: {"value": v}}}`` para
    # reusar ``_build_features_snapshot`` sem ramificação adicional.
    metrics = {
        "indicators_snapshot": {k: {"value": v} for k, v in flat.items()},
        "source": "live_l3_snapshot",
        "score": snap_item.get("score"),
        "watchlist_id": (
            str(snap_item["watchlist_id"])
            if snap_item.get("watchlist_id") is not None else None
        ),
    }
    synthetic = _SyntheticDecision(
        user_id=user_id,
        symbol=symbol,
        direction=snap_item.get("direction") or "SPOT",
        strategy=None,
        id=None,
        created_at=snap_item.get("approved_at") or datetime.now(timezone.utc),
        metrics=metrics,
    )
    return synthetic, "live_l3"


_INSERT_SIM_SQL = text("""
    INSERT INTO trade_simulations (
        id, symbol, timestamp_entry, entry_price,
        tp_price, sl_price,
        exit_price, exit_timestamp,
        result, time_to_result,
        direction, is_simulated, source,
        decision_type, decision_id,
        features_snapshot, config_snapshot,
        created_at,
        mae_at, mfe_at,
        barrier_touched, barrier_touched_at, intrabar_convention,
        final_return_pct, net_return_pct, fee_roundtrip_pct_applied,
        barrier_mode, tp_pct_applied, sl_pct_applied, atr_pct_at_entry,
        min_price_post_entry, max_price_post_entry,
        max_drawdown_pct, max_profit_pct,
        mae_pct, mfe_pct,
        exit_metrics_json
    ) VALUES (
        gen_random_uuid(), :symbol, :timestamp_entry, :entry_price,
        :tp_price, :sl_price,
        :exit_price, :exit_timestamp,
        :result, :time_to_result,
        :direction, TRUE, :source,
        :decision_type, :decision_id,
        CAST(:features_snapshot AS JSONB),
        CAST(:config_snapshot AS JSONB),
        NOW(),
        :mae_at, :mfe_at,
        :barrier_touched, :barrier_touched_at, :intrabar_convention,
        :final_return_pct, :net_return_pct, :fee_roundtrip_pct_applied,
        :barrier_mode, :tp_pct_applied, :sl_pct_applied, :atr_pct_at_entry,
        :min_price_post_entry, :max_price_post_entry,
        :max_drawdown_pct, :max_profit_pct,
        :mae_pct, :mfe_pct,
        CAST(:exit_metrics_json AS JSONB)
    )
    ON CONFLICT DO NOTHING
    RETURNING id
""")


async def record_as_simulation(
    db: AsyncSession,
    shadow: ShadowTrade,
) -> Optional[UUID]:
    """Replica um ``ShadowTrade`` COMPLETED em ``trade_simulations``.

    Idempotente via WHERE NOT EXISTS (decision_id, source='SHADOW') —
    como ``trade_simulations`` não tem UNIQUE em ``decision_id`` (FK
    nullable + ondelete=SET NULL), usamos anti-join atômico no INSERT
    pra evitar race entre execuções concorrentes do monitor.

    Retorna o ``id`` da simulação criada, ou ``None`` se já existia.

    Mapeamento:
      * outcome 'TP_HIT' → result='WIN'
      * outcome 'SL_HIT' → result='LOSS'
      * outcome 'TIMEOUT' → result='TIMEOUT'
      * outcome 'TRAILING_STOP' → não entra no label fixo WIN/LOSS/TIMEOUT
      * direction sempre 'SPOT' (shadow é spot-only)
      * decision_type 'ALLOW' para shadows aprovados; 'BLOCK' para L3_REJECTED
      * source = 'SHADOW'
    """
    if shadow.source == SHADOW_SOURCE_L3_CONSOLIDATED:
        return None  # New observational population is not an authorized training source.
    if ((shadow.config_snapshot or {}).get("shadow_l3_exit_policy", {}).get("config") or {}).get("mode") == "APPLY":
        return None  # Managed policies never enter the fixed-barrier training population.
    outcome = (shadow.outcome or "").upper()
    if outcome == "TP_HIT":
        result = "WIN"
    elif outcome == "SL_HIT":
        result = "LOSS"
    elif outcome == "TIMEOUT":
        result = "TIMEOUT"
    elif outcome == "TRAILING_STOP":
        logger.info(
            "[shadow] record_as_simulation skipped — managed trailing exit "
            "is outside fixed-barrier label contract shadow_id=%s",
            shadow.id,
        )
        return None
    else:
        logger.warning(
            "[shadow] record_as_simulation skipped — unknown outcome=%r for shadow_id=%s",
            shadow.outcome, shadow.id,
        )
        return None

    if (
        shadow.entry_price is None
        or shadow.tp_price is None
        or shadow.sl_price is None
        or shadow.exit_price is None
        or shadow.entry_timestamp is None
        or shadow.exit_timestamp is None
    ):
        logger.warning(
            "[shadow] record_as_simulation skipped — missing price/timestamp "
            "for shadow_id=%s (entry=%s tp=%s sl=%s exit=%s)",
            shadow.id, shadow.entry_price, shadow.tp_price,
            shadow.sl_price, shadow.exit_price,
        )
        return None

    import json

    # Task #306: ``trade_simulations.features_snapshot`` recebe o snapshot
    # COMPLETO de saída (gravado em ``shadow_trades.features_snapshot_exit``
    # pelo monitor). Isso garante que o dataset ML tenha as ~70 chaves
    # canônicas de indicadores no instante do desfecho — alinhado com o
    # bloco "Indicadores na SAÍDA" do modal. Fallback para o snapshot de
    # entrada quando o capture de saída devolveu:
    #   * NULL (trade fechado antes do deploy da Task #306), ou
    #   * marcador ``{"_capture_failed": True, ...}`` (provider sem dados
    #     no instante do fechamento — preserva pelo menos as features de
    #     entrada para o DatasetBuilder não perder a linha).
    # Contrato flat (Task #290) preservado: ambas as colunas-fonte são
    # ``{key: scalar}``; o marcador ``_capture_failed`` é descartado para
    # não contaminar o ``float()`` do ``DatasetBuilder``.
    exit_snap = shadow.features_snapshot_exit
    if isinstance(exit_snap, dict) and exit_snap and not exit_snap.get(
        "_capture_failed"
    ):
        features_for_sim = exit_snap
    else:
        features_for_sim = shadow.features_snapshot or {}

    res = await db.execute(
        _INSERT_SIM_SQL,
        {
            "symbol": shadow.symbol,
            "timestamp_entry": shadow.entry_timestamp,
            "entry_price": shadow.entry_price,
            "tp_price": shadow.tp_price,
            "sl_price": shadow.sl_price,
            "exit_price": shadow.exit_price,
            "exit_timestamp": shadow.exit_timestamp,
            "result": result,
            "time_to_result": shadow.holding_seconds,
            "direction": "SPOT",
            "source": "SHADOW",
            # L3_REJECTED shadows usam decision_type='BLOCK' (satisfaz CHECK constraint).
            # Aprovados mantêm 'ALLOW'. O ML pode separar pelos dois valores.
            "decision_type": "BLOCK" if shadow.source == SHADOW_SOURCE_L3_REJECTED else "ALLOW",
            "decision_id": shadow.decision_id,
            "features_snapshot": json.dumps(features_for_sim, default=str),
            "config_snapshot": json.dumps(shadow.config_snapshot or {}, default=str),
            # Espelho das colunas de instrumentação (migration 071).
            "mae_at": shadow.mae_at,
            "mfe_at": shadow.mfe_at,
            "barrier_touched": shadow.barrier_touched,
            "barrier_touched_at": shadow.barrier_touched_at,
            "intrabar_convention": shadow.intrabar_convention,
            "final_return_pct": shadow.final_return_pct,
            "net_return_pct": shadow.net_return_pct,
            "fee_roundtrip_pct_applied": shadow.fee_roundtrip_pct_applied,
            "barrier_mode": shadow.barrier_mode,
            "tp_pct_applied": shadow.tp_pct_applied,
            "sl_pct_applied": shadow.sl_pct_applied,
            "atr_pct_at_entry": shadow.atr_pct_at_entry,
            # Espelho das colunas MAE/MFE (migration 062 drift — fixed in 072).
            "min_price_post_entry": shadow.min_price_post_entry,
            "max_price_post_entry": shadow.max_price_post_entry,
            "max_drawdown_pct": shadow.max_drawdown_pct,
            "max_profit_pct": shadow.max_profit_pct,
            "mae_pct": shadow.mae_pct,
            "mfe_pct": shadow.mfe_pct,
            "exit_metrics_json": json.dumps(shadow.exit_metrics_json, default=str)
            if shadow.exit_metrics_json is not None else None,
        },
    )
    row = res.fetchone()
    if row is None:
        logger.info(
            "[shadow] simulation already exists for decision_id=%s source=SHADOW "
            "(shadow_id=%s) — dedup hit",
            shadow.decision_id, shadow.id,
        )
    else:
        sim_id = row[0]
        logger.info(
            "[shadow] simulation recorded id=%s shadow_id=%s decision_id=%s "
            "result=%s symbol=%s",
            sim_id, shadow.id, shadow.decision_id, result, shadow.symbol,
        )

    # P0 fix — write pnl_pct / outcome / holding_seconds back to decisions_log.
    #
    # This is the root cause of the pnl_null_rate P0 issue: shadow trades were
    # completing (status=COMPLETED, pnl_pct set on the ShadowTrade row) but the
    # label was never propagated to decisions_log, so build_training_dataframe()
    # dropped every row (pnl_pct IS NULL → cannot label → silently skipped).
    #
    # Outcome vocabulary in decisions_log is lowercase tp/sl/timeout
    # (canonical post-14/05 regime — see feature_extractor.py build_training_dataframe).
    # WHERE pnl_pct IS NULL makes this idempotent on monitor retries.
    _outcome_dl_map = {"TP_HIT": "tp", "SL_HIT": "sl", "TIMEOUT": "timeout"}
    if shadow.decision_id is not None and shadow.pnl_pct is not None:
        dl_outcome = _outcome_dl_map.get(outcome)
        try:
            await db.execute(
                text("""
                    UPDATE decisions_log
                       SET pnl_pct         = :pnl_pct,
                           outcome         = :outcome,
                           holding_seconds = :holding_seconds
                     WHERE id = :decision_id
                       AND pnl_pct IS NULL
                """),
                {
                    "decision_id":     shadow.decision_id,
                    "pnl_pct":         shadow.pnl_pct,
                    "outcome":         dl_outcome,
                    "holding_seconds": shadow.holding_seconds,
                },
            )
            logger.info(
                "[shadow] decisions_log labelled decision_id=%s pnl_pct=%.4f "
                "outcome=%s holding_seconds=%s",
                shadow.decision_id, shadow.pnl_pct, dl_outcome, shadow.holding_seconds,
            )
        except Exception as exc:
            logger.warning(
                "[shadow] decisions_log label write failed for decision_id=%s: %s",
                shadow.decision_id, exc,
            )

    return row[0] if row is not None else None


async def backfill_decisions_log_pnl_from_shadows(limit: int = 500) -> int:
    """Back-fill pnl_pct / outcome / holding_seconds into decisions_log for
    rows that were created before the P0 writeback fix was deployed.

    Finds COMPLETED shadow trades whose linked decisions_log row still has
    pnl_pct IS NULL and applies the same outcome vocabulary mapping as
    record_as_simulation (TP_HIT→tp, SL_HIT→sl, TIMEOUT→timeout).

    Safe to call repeatedly — the UPDATE predicate (pnl_pct IS NULL) is
    idempotent. Processes up to ``limit`` rows per call so the monitor beat
    doesn't block on a large historical backlog.

    Returns the number of decisions_log rows updated.
    """
    from ..database import CeleryAsyncSessionLocal

    try:
        async with CeleryAsyncSessionLocal() as db:
            async with db.begin():
                result = await db.execute(
                    text("""
                        UPDATE decisions_log dl
                           SET pnl_pct         = st.pnl_pct,
                               outcome         = CASE st.outcome
                                                   WHEN 'TP_HIT'  THEN 'tp'
                                                   WHEN 'SL_HIT'  THEN 'sl'
                                                   WHEN 'TIMEOUT' THEN 'timeout'
                                                   ELSE lower(st.outcome)
                                                 END,
                               holding_seconds = st.holding_seconds
                          FROM shadow_trades st
                         WHERE st.decision_id  = dl.id
                           AND dl.pnl_pct      IS NULL
                           AND st.status       = 'COMPLETED'
                           AND st.pnl_pct      IS NOT NULL
                           AND dl.id IN (
                               SELECT dl2.id
                                 FROM decisions_log dl2
                                 JOIN shadow_trades st2 ON st2.decision_id = dl2.id
                                WHERE dl2.pnl_pct IS NULL
                                  AND st2.status  = 'COMPLETED'
                                  AND st2.pnl_pct IS NOT NULL
                                ORDER BY dl2.id
                                LIMIT :lim
                           )
                    """),
                    {"lim": limit},
                )
                updated = result.rowcount
        if updated:
            logger.info(
                "[shadow] backfill_decisions_log_pnl: labelled %d decisions_log row(s)",
                updated,
            )
        return updated
    except Exception:
        logger.exception("[shadow] backfill_decisions_log_pnl failed")
        return 0


async def get_pending(
    db: AsyncSession,
    user_id,
    limit: int = 100,
) -> List[ShadowTrade]:
    """Shadow trades em PENDING/RUNNING do usuário, ordenados por created_at ASC.

    Caller-session: este helper SE espera ser chamado dentro da
    sessão do caller (ex: monitor da Fase 3, endpoints da Fase 5).
    """
    q = (
        select(ShadowTrade)
        .where(
            ShadowTrade.user_id == user_id,
            ShadowTrade.status.in_(("PENDING", "RUNNING")),
        )
        .order_by(ShadowTrade.created_at.asc())
        .limit(limit)
    )
    res = await db.execute(q)
    return list(res.scalars().all())


# ── reason mapping ───────────────────────────────────────────────────────────

def map_capital_reason(reason_text: str) -> str:
    """Mapeia o texto de ``SpotCapitalManager.can_open_new_position`` para skip_reason."""
    t = (reason_text or "").lower()
    if "insufficient" in t:
        return "INSUFFICIENT_CAPITAL"
    if "max_positions_total" in t:
        return "MAX_POSITIONS"
    if "max_capital_in_use" in t:
        return "MAX_CAPITAL_IN_USE"
    return "CAPITAL_GATE"


def map_per_asset_reason(reason_text: str) -> str:
    """Mapeia o texto de ``SpotCapitalManager.can_trade_asset`` para skip_reason."""
    t = (reason_text or "").lower()
    if "max_positions_per_asset" in t:
        return "MAX_POSITIONS_PER_ASSET"
    if "max_exposure" in t:
        return "MAX_EXPOSURE_PER_ASSET"
    return "ASSET_GATE"


# ── BLOCO B — espectro completo WATCHLIST_SPOT ────────────────────────────────


async def create_watchlist_spot_shadows(
    user_id,
    user_config: Dict[str, Any],
    pool_cfg: Dict[str, Any],
) -> int:
    """Cria shadow trades source='WATCHLIST_SPOT' para todos os símbolos da L1 spot.

    Objetivo: capturar outcomes de TODA a watchlist (não apenas aprovados L3),
    eliminando o viés de seleção que causava winrate ~76% no dataset de treino
    e impedia o ML de aprender a separar vencedores de perdedores.

    Gated por ``new_arch_capture_enabled`` em pool_cfg — quando False,
    retorna 0 sem tocar nada (comportamento IDÊNTICO ao atual).

    Regras:
    - Apenas SPOT (L1 ID via ``shadow_watchlist_l1_spot_id`` em pool_cfg)
    - Ponto de captura: L1 (pass-through) — antes de qualquer filtro de qualidade
    - Fidelidade: mesmo TP/SL/timeout que o trade real (de user_config)
    - Idempotente via ON CONFLICT (user_id, symbol) WHERE status='RUNNING'
    - Append-only: nunca apaga dados existentes
    - Captura da fase futures separada (WATCHLIST_FUT reservado — NÃO criar agora)
    """
    if not pool_cfg.get("new_arch_capture_enabled", False):
        # E.2 — flags=false → comportamento idêntico ao atual. Zero impacto.
        return 0

    l1_id = pool_cfg.get("shadow_watchlist_l1_spot_id")
    if not l1_id:
        logger.warning(
            "[shadow-ws] shadow_watchlist_l1_spot_id não configurado em pool_config — "
            "WATCHLIST_SPOT shadow não criado"
        )
        return 0
    # E.4 — ponto de captura imutável: a captura DEVE ser na L1 (pass-through),
    # ANTES de qualquer filtro de qualidade. O ID é lido de config — nunca hardcoded.
    # Se shadow_watchlist_l1_spot_id apontar para uma watchlist L2/L3, o espectro
    # completo fica comprometido e o viés de seleção retorna.
    # O operador é responsável por manter este ID apontando para a L1.

    from ..database import CeleryAsyncSessionLocal

    # ── Lê símbolos aprovados na L1 (pass-through, todos os que chegaram até aqui)
    watchlist_symbols: List[str] = []
    running_set: set = set()
    try:
        async with CeleryAsyncSessionLocal() as read_db:
            sym_rows = await read_db.execute(
                text("""
                    SELECT DISTINCT symbol
                    FROM pipeline_watchlist_assets
                    WHERE watchlist_id = :wid
                      AND (level_direction IS NULL OR level_direction = '' OR level_direction = 'up')
                    ORDER BY symbol
                """),
                {"wid": str(l1_id)},
            )
            watchlist_symbols = [r.symbol for r in sym_rows.fetchall()]

            if not watchlist_symbols:
                return 0

            # Símbolos com shadow RUNNING (qualquer source) — não duplicar
            run_rows = await read_db.execute(
                text("""
                    SELECT DISTINCT symbol FROM shadow_trades
                    WHERE user_id = :uid AND status IN ('RUNNING', 'PENDING')
                """),
                {"uid": str(user_id)},
            )
            running_set = {r.symbol for r in run_rows.fetchall()}
    except Exception:
        logger.exception(
            "[shadow-ws] query L1 symbols/running failed user=%s", user_id
        )
        return 0

    eligible = sorted(s for s in watchlist_symbols if s not in running_set)
    if not eligible:
        return 0

    # ── Features: lê indicadores via indicators_provider (mesmo merge path do pipeline)
    features_by_symbol: Dict[str, Dict[str, Any]] = {}
    try:
        from ..services.indicators_provider import get_merged_indicators
        async with CeleryAsyncSessionLocal() as ind_db:
            merged = await get_merged_indicators(ind_db, eligible)
            for sym, mi in merged.items():
                flat = mi.as_flat_dict()
                # Encapsula no formato que _build_features_snapshot espera:
                # {"indicators_snapshot": {key: {"value": v}}}
                features_by_symbol[sym] = {
                    "indicators_snapshot": {k: {"value": v} for k, v in flat.items()},
                    "source": "watchlist_spot_l1",
                }
    except Exception:
        logger.exception("[shadow-ws] indicators fetch failed user=%s", user_id)
        # Continua sem features (features_snapshot vazias) — shadow ainda é criado,
        # mas sem features ML. Melhor do que não criar.

    created = 0
    for symbol in eligible:
        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    # Monta _SyntheticDecision com features da L1
                    synthetic = _SyntheticDecision(
                        user_id=user_id,
                        symbol=symbol,
                        direction="SPOT",
                        strategy=None,
                        id=None,
                        created_at=datetime.now(timezone.utc),
                        metrics=features_by_symbol.get(symbol, {}),
                    )
                    new_id = await _create_from_decision(
                        own_db,
                        synthetic,
                        "WATCHLIST_SPOT_CAPTURE",
                        user_config,
                        source=SHADOW_SOURCE_WATCHLIST_SPOT,
                    )
                    if new_id is not None:
                        created += 1
                        logger.debug(
                            "[shadow-ws] WATCHLIST_SPOT created id=%s symbol=%s user=%s",
                            new_id, symbol, user_id,
                        )
        except Exception:
            logger.exception(
                "[shadow-ws] create failed symbol=%s user=%s", symbol, user_id
            )

    # E.3 — Carga monitorada: watchlist enxuta pós-filtro estrutural deve
    # ter ~80-120 símbolos. Se count > 200, o filtro estrutural pode não
    # estar funcionando (pool bruto vindo sem filtro).
    _watchlist_size = len(watchlist_symbols)
    _warn_threshold = 200
    if _watchlist_size > _warn_threshold:
        logger.warning(
            "[shadow-ws] WATCHLIST_SPOT_LOAD_WARNING|user=%s|watchlist_size=%d "
            "(expected ~80-120 pós-filtro estrutural — verificar pool_structural_filter)",
            user_id, _watchlist_size,
        )

    logger.info(
        "[shadow-ws] WATCHLIST_SPOT|user=%s|watchlist=%d|running_skip=%d|eligible=%d|created=%d",
        user_id,
        _watchlist_size,
        len(watchlist_symbols) - len(eligible),
        len(eligible),
        created,
    )
    return created


# ── Strategy Lab: direct profile-attributed shadows ──────────────────────────
#
# These functions bypass decisions_log deduplication entirely.
# Multiple L3 profiles can capture the same symbol in parallel.
# source='L3_LAB' keeps lab shadows separate from canonical L3 so that
# ux_shadow_running_user_source (profile_id IS NULL partial) never fires.
# Multiple profiles can shadow the same symbol simultaneously.
# Idempotency is two-layered:
# 1. preflight skip for an already active (profile_id, symbol, source)
# 2. bare ON CONFLICT DO NOTHING for residual same-hour rescans/races
#    caught by uq_shadow_lab_profile_symbol_bucket.


async def _strategy_lab_snapshot_contract(
    db: AsyncSession,
    *,
    profile_id: Optional[str],
    features: Dict[str, Any],
    source_snapshot: Optional[Mapping[str, Any]] = None,
    feature_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
    decision_created_at: Optional[datetime] = None,
    entry_at: Optional[datetime] = None,
    barrier_contract_version: str = "shadow_fixed_v1",
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    from ..ml.feature_contract_v2 import (
        capture_native_snapshot,
        coverage as feature_coverage,
    )

    native_capture = capture_native_snapshot(
        features,
        source_snapshot=source_snapshot,
        feature_metadata=feature_metadata,
        decision_created_at=decision_created_at,
        entry_at=entry_at,
    )
    normalized = native_capture.snapshot
    feature_errors = list(native_capture.errors)
    version_row = None
    if profile_id:
        version_row = (await db.execute(text("""
            SELECT pv.id AS profile_version_id, pv.config_hash,
                   pv.score_engine_version_id, sev.config_hash AS score_config_hash
              FROM profile_versions pv
              JOIN score_engine_versions sev ON sev.id = pv.score_engine_version_id
             WHERE pv.profile_id = CAST(:profile_id AS UUID)
               AND pv.status IN ('SHADOW', 'CHAMPION')
             ORDER BY pv.version_number DESC
             LIMIT 1
        """), {"profile_id": profile_id})).mappings().first()
    lineage_complete = bool(
        version_row
        and version_row["profile_version_id"]
        and version_row["score_engine_version_id"]
    )
    contract = {
        "event_id": str(uuid4()),
        "snapshot_id": str(uuid4()),
        "exchange": "gate",
        "timeframe": "5m",
        "profile_version_id": (
            str(version_row["profile_version_id"]) if version_row else None
        ),
        "score_engine_version_id": (
            str(version_row["score_engine_version_id"]) if version_row else None
        ),
        "feature_schema_version": native_capture.feature_schema_version,
        "feature_extractor_version": native_capture.feature_extractor_version,
        "capture_contract_version": native_capture.capture_contract_version,
        "label_contract_version": "positive_net_return_v1",
        "barrier_contract_version": barrier_contract_version,
        "feature_source_at": native_capture.source_at,
        "feature_source_times": json.dumps(native_capture.source_times),
        "feature_source_times_map": native_capture.source_times,
        "features_captured_at": native_capture.captured_at,
        "features_coverage": feature_coverage(normalized),
        "feature_hash": native_capture.snapshot_hash,
        "profile_config_hash": version_row["config_hash"] if version_row else None,
        "score_engine_config_hash": (
            version_row["score_config_hash"] if version_row else None
        ),
        "lineage_status": (
            "INVALID_FEATURES" if feature_errors
            else "EXACT" if lineage_complete
            else "UNRESOLVED_VERSION"
        ),
        "eligible_for_training": lineage_complete and not feature_errors,
    }
    return normalized, contract


def _flatten_indicator_snapshot_values(snapshot: Any) -> Dict[str, Any]:
    """Flatten a nested ``indicators_snapshot`` payload into scalar features."""
    if not isinstance(snapshot, dict):
        return {}
    flat: Dict[str, Any] = {}
    for key, entry in snapshot.items():
        if isinstance(entry, dict) and "value" in entry:
            flat[key] = entry.get("value")
        else:
            flat[key] = entry
    return flat


async def _load_strategy_lab_features_by_symbol(
    symbols: List[str],
) -> Dict[str, Dict[str, Any]]:
    """Load the canonical merged-indicator feature set for Strategy Lab symbols."""
    unique_symbols = sorted({symbol for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    from ..database import CeleryAsyncSessionLocal
    from .indicators_provider import get_merged_indicators

    try:
        async with CeleryAsyncSessionLocal() as ind_db:
            merged = await get_merged_indicators(ind_db, unique_symbols)
            features_by_symbol: Dict[str, Dict[str, Any]] = {}
            for sym, merged_item in merged.items():
                flat = {
                    key: value
                    for key, value in merged_item.as_flat_dict().items()
                    if value is None or isinstance(value, (bool, int, float, str))
                }
                if isinstance(flat, dict) and flat:
                    features_by_symbol[sym] = {
                        "features": flat,
                        "metadata": merged_item.meta,
                    }
            return features_by_symbol
    except Exception:
        logger.exception(
            "[StrategyLab] merged indicators fetch failed symbols=%d",
            len(unique_symbols),
        )
        return {}


_INSERT_STRATEGY_LAB_SQL = text("""
    INSERT INTO shadow_trades (
        id,
        decision_id, user_id, symbol, strategy, direction,
        amount_usdt, entry_price, entry_timestamp,
        tp_price, sl_price, tp_pct, sl_pct, timeout_candles,
        status, skip_reason, source, config_snapshot, features_snapshot,
        last_processed_time,
        ttt_enabled, ttt_tp_pct, ttt_timeout_minutes,
        barrier_mode, tp_pct_applied, sl_pct_applied,
        profile_id, profile_version, profile_name, strategy_type, rules_snapshot,
        watchlist_id, watchlist_name, watchlist_level, source_watchlist_id,
        lineage_confidence, lineage_source, lineage_resolved_at,
        event_id, snapshot_id, exchange, timeframe,
        profile_version_id, score_engine_version_id,
        feature_schema_version, feature_extractor_version, capture_contract_version,
        label_contract_version, barrier_contract_version,
        feature_source_at, feature_source_times,
        features_captured_at, features_coverage, feature_hash,
        profile_config_hash, score_engine_config_hash,
        lineage_status, eligible_for_training,
        entry_risk_features_json, entry_risk_capture_status
    ) VALUES (
        gen_random_uuid(),
        NULL, :user_id, :symbol, :strategy, :direction,
        :amount_usdt, :entry_price, :entry_timestamp,
        :tp_price, :sl_price, :tp_pct, :sl_pct, :timeout_candles,
        :status, NULL, :source,
        CAST(:config_snapshot AS JSONB),
        CAST(:features_snapshot AS JSONB),
        :last_processed_time,
        :ttt_enabled, :ttt_tp_pct, :ttt_timeout_minutes,
        :barrier_mode, :tp_pct_applied, :sl_pct_applied,
        CAST(:profile_id AS UUID), :profile_version, :profile_name,
        :strategy_type, CAST(:rules_snapshot AS JSONB),
        CAST(:watchlist_id AS UUID), :watchlist_name, :watchlist_level,
        CAST(:source_watchlist_id AS UUID),
        :lineage_confidence, :lineage_source, :lineage_resolved_at,
        CAST(:event_id AS UUID), CAST(:snapshot_id AS UUID), :exchange, :timeframe,
        CAST(:profile_version_id AS UUID), CAST(:score_engine_version_id AS UUID),
        :feature_schema_version, :feature_extractor_version, :capture_contract_version,
        :label_contract_version, :barrier_contract_version,
        :feature_source_at, CAST(:feature_source_times AS JSONB),
        :features_captured_at, :features_coverage, :feature_hash,
        :profile_config_hash, :score_engine_config_hash,
        :lineage_status, :eligible_for_training,
        CAST(:entry_risk_features_json AS JSONB), :entry_risk_capture_status
    )
    ON CONFLICT DO NOTHING
    RETURNING id
""")


async def create_strategy_lab_shadows(
    user_id,
    profile_id,
    profile_version: Optional[datetime],
    profile_name: str,
    strategy_type: str,
    rules_snapshot: Optional[Dict[str, Any]],
    allow_decisions: List[Dict[str, Any]],
    assets_by_symbol: Dict[str, Dict[str, Any]],
    execution_id: str,
    promotion_at: datetime,
    db: Any,
    watchlist_id: Optional[str] = None,
    watchlist_name: Optional[str] = None,
    watchlist_level: Optional[str] = None,
    source_watchlist_id: Optional[str] = None,
) -> int:
    """Strategy Lab: create profile-attributed ALLOW shadows bypassing decisions_log dedup.

    Key design points:
    - decision_id = NULL always (bypasses _persist_decision_logs deduplication)
    - source = 'L3_LAB' (distinct from canonical L3; monitor tracks by status, not source)
    - profile_id set (distinguishes Strategy Lab from canonical L3)
    - preflight skip for existing active profile+symbol+source
    - ON CONFLICT DO NOTHING as residual same-hour/race dedup
    - Fire-and-forget pattern: logs errors, never raises

    Returns count of new shadow rows inserted.
    """
    import json as _json

    if not allow_decisions:
        return 0

    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    tp_pct = sl_pct = amount_usdt = None
    trailing_policy: Dict[str, Any] = {}
    timeout_candles = ttt_tp_pct = ttt_timeout_minutes = None
    ttt_enabled = False

    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            se_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            se_row = se_res.scalar_one_or_none()
            if se_row is None:
                raise ValueError("shadow_config_missing: config_type=spot_engine is required")
            _runtime = _shadow_user_config_from_persisted(se_row.config_json)
            tp_pct = _runtime["tp_pct"]
            sl_pct = _runtime["sl_pct"]
            amount_usdt = _runtime["amount_usdt"]
            timeout_candles = _runtime["timeout_candles"]
            ttt_enabled = _runtime["ttt_enabled"]
            ttt_tp_pct = _runtime["ttt_tp_pct"]
            ttt_timeout_minutes = _runtime["ttt_timeout_minutes"]
            trailing_policy = _runtime["trailing"]
    except Exception:
        logger.exception(
            "[StrategyLab-allow] persisted config load failed user=%s; fail closed",
            user_id,
        )
        return 0

    # Contrato de barreira — mesma fonte de verdade do L3 canônico (config ml).
    # Sob contrato v2, TP/SL do lab passam a ser ATR-dinâmicos (paridade
    # econômica com o dataset de treino da lane L3). Fail-closed: chave ausente
    # aborta a criação de TODOS os shadows deste ciclo (nunca degrada p/ FIXED
    # carimbado como v2).
    try:
        barrier_cfg = await _load_lab_barrier_config(user_id)
        if barrier_cfg.get("shadow_only_tp_sl"):
            timeout_candles = 0
            trailing_policy = {**trailing_policy, "enabled": False}
    except Exception:
        return 0
    if barrier_cfg.get("ml_active_barrier_contract_version") == BARRIER_CONTRACT_ATR_DYNAMIC_V2:
        try:
            _require_v2_barrier_config(barrier_cfg, f"L3_LAB:{profile_name}")
        except ValueError as exc:
            logger.error("[StrategyLab-allow] %s — nenhum shadow criado", exc)
            return 0

    created = 0
    profile_id_str = str(profile_id) if profile_id is not None else None
    rules_json = _json.dumps(rules_snapshot, default=str) if rules_snapshot else None
    strategy_lab_features = await _load_strategy_lab_features_by_symbol(
        [str(d.get("symbol")) for d in allow_decisions if d.get("symbol")]
    )
    barrier_atr_map: Dict[str, tuple[float, datetime]] = {}
    if barrier_cfg.get("ml_active_barrier_contract_version") == BARRIER_CONTRACT_ATR_DYNAMIC_V2:
        try:
            async with CeleryAsyncSessionLocal() as atr_db:
                barrier_atr_map = await _load_point_in_time_atr_map(
                    atr_db,
                    symbols=[str(d.get("symbol")) for d in allow_decisions if d.get("symbol")],
                    timeframe=str(barrier_cfg["shadow_atr_timeframe"]),
                    as_of=promotion_at,
                )
        except Exception:
            logger.exception(
                "[StrategyLab-allow] point-in-time ATR load failed — "
                "nenhum shadow ATR_DYNAMIC_V2 criado"
            )
            return 0
    active_symbols: set[str] = set()

    if profile_id_str:
        try:
            async with CeleryAsyncSessionLocal() as active_db:
                active_symbols = await _load_active_profile_shadow_symbols(
                    active_db,
                    profile_id_str,
                    SHADOW_SOURCE_L3_LAB,
                )
        except Exception:
            logger.debug(
                "[StrategyLab-allow] active shadow preflight load failed profile=%s",
                profile_name,
            )

    for d in allow_decisions:
        symbol = d.get("symbol")
        if not symbol:
            continue
        if symbol in active_symbols:
            logger.debug(
                "[StrategyLab-allow] active shadow already open symbol=%s profile=%s",
                symbol,
                profile_name,
            )
            continue

        # Get current market price from asset dict
        _asset = assets_by_symbol.get(symbol) or d.get("_asset") or {}
        entry_price = None
        if isinstance(_asset, dict):
            _p = _asset.get("current_price") or _asset.get("price")
            if _p is not None:
                try:
                    entry_price = float(_p)
                except (TypeError, ValueError):
                    pass

        # Build features snapshot from decision metrics — ANTES do preço:
        # o ATR do snapshot alimenta a barreira v2 (paridade com o L3).
        _metrics = d.get("metrics") or {}
        _feature_payload = strategy_lab_features.get(symbol) or {}
        features_flat = dict(_feature_payload.get("features") or {})
        feature_metadata = _feature_payload.get("metadata") or {}
        source_snapshot: Mapping[str, Any] = {}
        if not features_flat:
            _snap = _metrics.get("indicators_snapshot") or {}
            features_flat = _flatten_indicator_snapshot_values(_snap)
            source_snapshot = _snap

        _barrier_atr = barrier_atr_map.get(str(symbol))
        if barrier_cfg.get("ml_active_barrier_contract_version") == BARRIER_CONTRACT_ATR_DYNAMIC_V2:
            if _barrier_atr is None:
                logger.info(
                    "[StrategyLab-allow] barrier_v2_atr_unavailable symbol=%s "
                    "timeframe=%s — linha NÃO criada",
                    symbol, barrier_cfg.get("shadow_atr_timeframe"),
                )
                continue
            features_flat["atr_percent"] = _barrier_atr[0]

        _resolved = _resolve_lab_barrier(
            features_flat, tp_pct, sl_pct, barrier_cfg,
            symbol=symbol, log_tag="StrategyLab-allow",
        )
        if _resolved is None:
            continue
        _bmode, _tp_eff, _sl_eff, _bversion = _resolved

        if entry_price and entry_price > 0 and _tp_eff > 0 and _sl_eff > 0:
            tp_price = entry_price * (1 + _tp_eff / 100.0)
            sl_price = entry_price * (1 - _sl_eff / 100.0)
            initial_status = "RUNNING"
        else:
            tp_price = None
            sl_price = None
            initial_status = "PENDING"

        config_snap = {
            "shadow_only_tp_sl": bool(barrier_cfg.get("shadow_only_tp_sl")),
            "tp_pct": _tp_eff,
            "sl_pct": _sl_eff,
            "timeout_candles": timeout_candles,
            "amount_usdt": amount_usdt,
            "ttt_enabled": ttt_enabled,
            "ttt_tp_pct": ttt_tp_pct,
            "ttt_timeout_minutes": ttt_timeout_minutes,
            "profile_id": profile_id_str,
            "profile_name": profile_name,
            "execution_id": execution_id,
            "barrier_mode": _bmode,
            "barrier_contract_version": _bversion,
            "barrier_atr_pct_used": _barrier_atr[0] if _barrier_atr else None,
            "barrier_atr_timeframe": barrier_cfg.get("shadow_atr_timeframe"),
            "barrier_atr_source_at": (
                _barrier_atr[1].isoformat() if _barrier_atr else None
            ),
            "trailing": deepcopy(trailing_policy),
        }

        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    features_normalized, snapshot_contract = (
                        await _strategy_lab_snapshot_contract(
                            own_db,
                            profile_id=profile_id_str,
                            features=features_flat,
                            source_snapshot=source_snapshot,
                            feature_metadata=feature_metadata,
                            decision_created_at=promotion_at,
                            entry_at=promotion_at,
                            barrier_contract_version=_bversion,
                        )
                    )
                    config_snap["feature_source_times"] = snapshot_contract.get(
                        "feature_source_times_map", {}
                    )
                    from .entry_risk_features import pending_entry_risk_payload
                    _entry_risk_pending = pending_entry_risk_payload(
                        feature_metadata or source_snapshot
                    )
                    try:
                        async with own_db.begin_nested():
                            res = await own_db.execute(
                                _INSERT_STRATEGY_LAB_SQL,
                                {
                                    **snapshot_contract,
                                    "user_id": user_id,
                                    "symbol": symbol,
                                    "strategy": d.get("strategy"),
                                    "direction": d.get("direction", "SPOT"),
                                    "amount_usdt": amount_usdt,
                                    "entry_price": entry_price,
                                    "entry_timestamp": promotion_at,
                                    "tp_price": tp_price,
                                    "sl_price": sl_price,
                                    "tp_pct": _tp_eff or None,
                                    "sl_pct": _sl_eff or None,
                                    "timeout_candles": timeout_candles,
                                    "status": initial_status,
                                    "source": SHADOW_SOURCE_L3_LAB,
                                    "config_snapshot": _json.dumps(config_snap, default=str),
                                    "features_snapshot": _json.dumps(features_normalized, default=str),
                                    "last_processed_time": promotion_at,
                                    "ttt_enabled": ttt_enabled,
                                    "ttt_tp_pct": ttt_tp_pct,
                                    "ttt_timeout_minutes": ttt_timeout_minutes,
                                    "barrier_mode": _bmode,
                                    "tp_pct_applied": _tp_eff or None,
                                    "sl_pct_applied": _sl_eff or None,
                                    "atr_pct_at_entry": (
                                        _barrier_atr[0] if _barrier_atr else None
                                    ),
                                    "profile_id": profile_id_str,
                                    "profile_version": profile_version,
                                    "profile_name": profile_name,
                                    "strategy_type": strategy_type,
                                    "rules_snapshot": rules_json,
                                    "watchlist_id": watchlist_id,
                                    "watchlist_name": watchlist_name,
                                    "watchlist_level": watchlist_level,
                                    "source_watchlist_id": source_watchlist_id,
                                    "lineage_confidence": "EXACT" if watchlist_id else None,
                                    "lineage_source": "pipeline_scan" if watchlist_id else None,
                                    "lineage_resolved_at": promotion_at if watchlist_id else None,
                                    "entry_risk_features_json": _json.dumps(
                                        _entry_risk_pending, default=str
                                    ),
                                    "entry_risk_capture_status": "PENDING",
                                },
                            )
                    except IntegrityError as exc:
                        if _is_active_profile_shadow_conflict(exc):
                            logger.info(
                                "[StrategyLab-allow] duplicate active shadow skipped symbol=%s profile=%s",
                                symbol,
                                profile_name,
                            )
                            active_symbols.add(symbol)
                            continue
                        raise
                    row = res.fetchone()
                    if row is not None:
                        created += 1
                        active_symbols.add(symbol)
                        logger.debug(
                            "[StrategyLab-allow] created id=%s symbol=%s profile=%s",
                            row[0], symbol, profile_name,
                        )
        except Exception:
            logger.exception(
                "[StrategyLab-allow] create failed symbol=%s profile=%s",
                symbol, profile_name,
            )

    if created:
        logger.info(
            "[StrategyLab-allow] profile=%s created=%d allow_decisions=%d user=%s",
            profile_name, created, len(allow_decisions), user_id,
        )
    return created


async def create_strategy_lab_rejected_shadows(
    user_id,
    profile_id,
    profile_version: Optional[datetime],
    profile_name: str,
    strategy_type: str,
    rules_snapshot: Optional[Dict[str, Any]],
    block_decisions: List[Dict[str, Any]],
    assets_by_symbol: Dict[str, Dict[str, Any]],
    execution_id: str,
    promotion_at: datetime,
    db: Any,
    watchlist_id: Optional[str] = None,
    watchlist_name: Optional[str] = None,
    watchlist_level: Optional[str] = None,
    source_watchlist_id: Optional[str] = None,
) -> int:
    """Strategy Lab: create profile-attributed BLOCK shadows for counterfactual analysis.

    Same design as create_strategy_lab_shadows but for BLOCK decisions.
    source='L3_LAB' — monitor tracks by status, not source.
    Uses active-symbol preflight plus ON CONFLICT for residual dedup/races.
    Fire-and-forget: logs errors, never raises.
    """
    import json as _json

    if not block_decisions:
        return 0

    from ..database import CeleryAsyncSessionLocal
    from ..models.config_profile import ConfigProfile
    tp_pct = sl_pct = amount_usdt = None
    trailing_policy: Dict[str, Any] = {}
    timeout_candles = ttt_tp_pct = ttt_timeout_minutes = None
    ttt_enabled = False

    try:
        async with CeleryAsyncSessionLocal() as cfg_db:
            se_res = await cfg_db.execute(
                select(ConfigProfile).where(
                    ConfigProfile.user_id == user_id,
                    ConfigProfile.config_type == "spot_engine",
                    ConfigProfile.is_active.is_(True),
                ).limit(1)
            )
            se_row = se_res.scalar_one_or_none()
            if se_row is None:
                raise ValueError("shadow_config_missing: config_type=spot_engine is required")
            _runtime = _shadow_user_config_from_persisted(se_row.config_json)
            tp_pct = _runtime["tp_pct"]
            sl_pct = _runtime["sl_pct"]
            amount_usdt = _runtime["amount_usdt"]
            timeout_candles = _runtime["timeout_candles"]
            ttt_enabled = _runtime["ttt_enabled"]
            ttt_tp_pct = _runtime["ttt_tp_pct"]
            ttt_timeout_minutes = _runtime["ttt_timeout_minutes"]
            trailing_policy = _runtime["trailing"]
    except Exception:
        logger.exception(
            "[StrategyLab-block] persisted config load failed user=%s; fail closed",
            user_id,
        )
        return 0

    # Contrato de barreira — mesma fonte do L3 canônico (ver create_strategy_lab_shadows).
    try:
        barrier_cfg = await _load_lab_barrier_config(user_id)
        if barrier_cfg.get("shadow_only_tp_sl"):
            timeout_candles = 0
            trailing_policy = {**trailing_policy, "enabled": False}
    except Exception:
        return 0
    if barrier_cfg.get("ml_active_barrier_contract_version") == BARRIER_CONTRACT_ATR_DYNAMIC_V2:
        try:
            _require_v2_barrier_config(barrier_cfg, f"L3_LAB:{profile_name}")
        except ValueError as exc:
            logger.error("[StrategyLab-block] %s — nenhum shadow criado", exc)
            return 0

    created = 0
    profile_id_str = str(profile_id) if profile_id is not None else None
    rules_json = _json.dumps(rules_snapshot, default=str) if rules_snapshot else None
    strategy_lab_features = await _load_strategy_lab_features_by_symbol(
        [str(d.get("symbol")) for d in block_decisions if d.get("symbol")]
    )
    barrier_atr_map: Dict[str, tuple[float, datetime]] = {}
    if barrier_cfg.get("ml_active_barrier_contract_version") == BARRIER_CONTRACT_ATR_DYNAMIC_V2:
        try:
            async with CeleryAsyncSessionLocal() as atr_db:
                barrier_atr_map = await _load_point_in_time_atr_map(
                    atr_db,
                    symbols=[str(d.get("symbol")) for d in block_decisions if d.get("symbol")],
                    timeframe=str(barrier_cfg["shadow_atr_timeframe"]),
                    as_of=promotion_at,
                )
        except Exception:
            logger.exception(
                "[StrategyLab-block] point-in-time ATR load failed — "
                "nenhum shadow ATR_DYNAMIC_V2 criado"
            )
            return 0
    active_symbols: set[str] = set()

    if profile_id_str:
        try:
            async with CeleryAsyncSessionLocal() as active_db:
                active_symbols = await _load_active_profile_shadow_symbols(
                    active_db,
                    profile_id_str,
                    SHADOW_SOURCE_L3_LAB,
                )
        except Exception:
            logger.debug(
                "[StrategyLab-block] active shadow preflight load failed profile=%s",
                profile_name,
            )

    for d in block_decisions:
        symbol = d.get("symbol")
        if not symbol:
            continue
        if symbol in active_symbols:
            logger.debug(
                "[StrategyLab-block] active shadow already open symbol=%s profile=%s",
                symbol,
                profile_name,
            )
            continue

        _asset = assets_by_symbol.get(symbol) or d.get("_asset") or {}
        entry_price = None
        if isinstance(_asset, dict):
            _p = _asset.get("current_price") or _asset.get("price")
            if _p is not None:
                try:
                    entry_price = float(_p)
                except (TypeError, ValueError):
                    pass

        _metrics = d.get("metrics") or {}
        _feature_payload = strategy_lab_features.get(symbol) or {}
        features_flat = dict(_feature_payload.get("features") or {})
        feature_metadata = _feature_payload.get("metadata") or {}
        source_snapshot: Mapping[str, Any] = {}
        if not features_flat:
            _snap = _metrics.get("indicators_snapshot") or {}
            features_flat = _flatten_indicator_snapshot_values(_snap)
            source_snapshot = _snap

        _barrier_atr = barrier_atr_map.get(str(symbol))
        if barrier_cfg.get("ml_active_barrier_contract_version") == BARRIER_CONTRACT_ATR_DYNAMIC_V2:
            if _barrier_atr is None:
                logger.info(
                    "[StrategyLab-block] barrier_v2_atr_unavailable symbol=%s "
                    "timeframe=%s — linha NÃO criada",
                    symbol, barrier_cfg.get("shadow_atr_timeframe"),
                )
                continue
            features_flat["atr_percent"] = _barrier_atr[0]

        _resolved = _resolve_lab_barrier(
            features_flat, tp_pct, sl_pct, barrier_cfg,
            symbol=symbol, log_tag="StrategyLab-block",
        )
        if _resolved is None:
            continue
        _bmode, _tp_eff, _sl_eff, _bversion = _resolved

        if entry_price and entry_price > 0 and _tp_eff > 0 and _sl_eff > 0:
            tp_price = entry_price * (1 + _tp_eff / 100.0)
            sl_price = entry_price * (1 - _sl_eff / 100.0)
            initial_status = "RUNNING"
        else:
            tp_price = None
            sl_price = None
            initial_status = "PENDING"

        config_snap = {
            "shadow_only_tp_sl": bool(barrier_cfg.get("shadow_only_tp_sl")),
            "tp_pct": _tp_eff,
            "sl_pct": _sl_eff,
            "timeout_candles": timeout_candles,
            "amount_usdt": amount_usdt,
            "ttt_enabled": ttt_enabled,
            "ttt_tp_pct": ttt_tp_pct,
            "ttt_timeout_minutes": ttt_timeout_minutes,
            "profile_id": profile_id_str,
            "profile_name": profile_name,
            "execution_id": execution_id,
            "l3_decision": "BLOCK",
            "l3_score": d.get("score"),
            "barrier_mode": _bmode,
            "barrier_contract_version": _bversion,
            "barrier_atr_pct_used": _barrier_atr[0] if _barrier_atr else None,
            "barrier_atr_timeframe": barrier_cfg.get("shadow_atr_timeframe"),
            "barrier_atr_source_at": (
                _barrier_atr[1].isoformat() if _barrier_atr else None
            ),
            "trailing": deepcopy(trailing_policy),
        }

        try:
            async with CeleryAsyncSessionLocal() as own_db:
                async with own_db.begin():
                    features_normalized, snapshot_contract = (
                        await _strategy_lab_snapshot_contract(
                            own_db,
                            profile_id=profile_id_str,
                            features=features_flat,
                            source_snapshot=source_snapshot,
                            feature_metadata=feature_metadata,
                            decision_created_at=promotion_at,
                            entry_at=promotion_at,
                            barrier_contract_version=_bversion,
                        )
                    )
                    config_snap["feature_source_times"] = snapshot_contract.get(
                        "feature_source_times_map", {}
                    )
                    from .entry_risk_features import pending_entry_risk_payload
                    _entry_risk_pending = pending_entry_risk_payload(
                        feature_metadata or source_snapshot
                    )
                    try:
                        async with own_db.begin_nested():
                            res = await own_db.execute(
                                _INSERT_STRATEGY_LAB_SQL,
                                {
                                    **snapshot_contract,
                                    "user_id": user_id,
                                    "symbol": symbol,
                                    "strategy": d.get("strategy"),
                                    "direction": d.get("direction", "SPOT"),
                                    "amount_usdt": amount_usdt,
                                    "entry_price": entry_price,
                                    "entry_timestamp": promotion_at,
                                    "tp_price": tp_price,
                                    "sl_price": sl_price,
                                    "tp_pct": _tp_eff or None,
                                    "sl_pct": _sl_eff or None,
                                    "timeout_candles": timeout_candles,
                                    "status": initial_status,
                                    "source": SHADOW_SOURCE_L3_LAB,
                                    "config_snapshot": _json.dumps(config_snap, default=str),
                                    "features_snapshot": _json.dumps(features_normalized, default=str),
                                    "last_processed_time": promotion_at,
                                    "ttt_enabled": ttt_enabled,
                                    "ttt_tp_pct": ttt_tp_pct,
                                    "ttt_timeout_minutes": ttt_timeout_minutes,
                                    "barrier_mode": _bmode,
                                    "tp_pct_applied": _tp_eff or None,
                                    "sl_pct_applied": _sl_eff or None,
                                    "atr_pct_at_entry": (
                                        _barrier_atr[0] if _barrier_atr else None
                                    ),
                                    "profile_id": profile_id_str,
                                    "profile_version": profile_version,
                                    "profile_name": profile_name,
                                    "strategy_type": strategy_type,
                                    "rules_snapshot": rules_json,
                                    "watchlist_id": watchlist_id,
                                    "watchlist_name": watchlist_name,
                                    "watchlist_level": watchlist_level,
                                    "source_watchlist_id": source_watchlist_id,
                                    "lineage_confidence": "EXACT" if watchlist_id else None,
                                    "lineage_source": "pipeline_scan" if watchlist_id else None,
                                    "lineage_resolved_at": promotion_at if watchlist_id else None,
                                    "entry_risk_features_json": _json.dumps(
                                        _entry_risk_pending, default=str
                                    ),
                                    "entry_risk_capture_status": "PENDING",
                                },
                            )
                    except IntegrityError as exc:
                        if _is_active_profile_shadow_conflict(exc):
                            logger.info(
                                "[StrategyLab-block] duplicate active shadow skipped symbol=%s profile=%s",
                                symbol,
                                profile_name,
                            )
                            active_symbols.add(symbol)
                            continue
                        raise
                    row = res.fetchone()
                    if row is not None:
                        created += 1
                        active_symbols.add(symbol)
                        logger.debug(
                            "[StrategyLab-block] created id=%s symbol=%s profile=%s",
                            row[0], symbol, profile_name,
                        )
        except Exception:
            logger.exception(
                "[StrategyLab-block] create failed symbol=%s profile=%s",
                symbol, profile_name,
            )

    if created:
        logger.info(
            "[StrategyLab-block] profile=%s created=%d block_decisions=%d user=%s",
            profile_name, created, len(block_decisions), user_id,
        )
    return created
