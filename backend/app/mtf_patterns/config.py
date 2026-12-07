"""Versioned experimental study parameters, isolated from operational MTF hashes."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.mtf_rules import Timeframe

FAMILIES = (
    "structure",
    "range",
    "channel",
    "flag",
    "pennant",
    "triangle",
    "wedge",
    "double_top",
    "double_bottom",
    "triple_top",
    "triple_bottom",
    "head_shoulders",
    "inverse_head_shoulders",
)
VERSION = "mtf_patterns_v1"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DetectorConfig(Strict):
    families: list[str] = Field(default_factory=lambda: list(FAMILIES))
    tolerance_atr: float = Field(default=0.4, gt=0)
    min_touches: int = Field(default=2, ge=2)
    max_fit_error_atr: float = Field(default=0.5, gt=0)
    flat_slope_atr: float = Field(default=0.03, ge=0)
    parallel_slope_atr: float = Field(default=0.06, ge=0)
    min_impulse_atr: float = Field(default=2, gt=0)
    max_retracement: float = Field(default=0.6, gt=0, lt=1)
    impulse_fraction: float = Field(default=0.35, gt=0, lt=1)
    min_separation_candles: int = Field(default=3, ge=1)
    min_depth_atr: float = Field(default=1, gt=0)
    max_shoulder_asymmetry: float = Field(default=0.6, gt=0, lt=1)
    confirmation_atr: float = Field(default=0.15, ge=0)
    event_window_candles: int = Field(default=12, ge=1, le=1000)
    validity_candles: int = Field(default=24, ge=1, le=1000)
    max_formations: int = Field(default=6, ge=1, le=30)

    @model_validator(mode="after")
    def known(self):
        if not self.families or set(self.families) - set(FAMILIES):
            raise ValueError("UNKNOWN_OR_EMPTY_FAMILIES")
        return self


class WindowConfig(Strict):
    candles: int = Field(default=40, ge=12, le=160)
    lookback_days: int = Field(default=180, ge=1, le=1500)


class SimilarityConfig(Strict):
    neighbors: int = Field(default=20, ge=2, le=200)
    max_distance: float = Field(default=2, gt=0)
    weights: dict[str, float] = Field(
        default_factory=lambda: dict(geometry=1, volume=1, indicators=1, context=1)
    )
    distance_scale: float = Field(default=1, gt=0)
    prior_strength: float = Field(default=10, gt=0)
    baseline_prior_strength: float = Field(default=10, gt=0)

    @model_validator(mode="after")
    def weights_valid(self):
        if (
            set(self.weights) != {"geometry", "volume", "indicators", "context"}
            or any(x < 0 for x in self.weights.values())
            or sum(self.weights.values()) <= 0
        ):
            raise ValueError("INVALID_FEATURE_WEIGHTS")
        return self


class OutcomeConfig(Strict):
    direction: Literal["UP"] = "UP"
    reference: Literal["CLOSED_PRICE"] = "CLOSED_PRICE"
    target_pct: float = Field(gt=0, lt=100)
    stop_pct: float = Field(gt=0, lt=100)
    horizon_candles: int = Field(ge=1, le=500)
    # Optional elapsed-time contract. Existing candle-based studies remain compatible.
    horizon_seconds: int | None = Field(default=None, ge=1)

    def candles_for(self, duration: int) -> int | None:
        if self.horizon_seconds is None:
            return self.horizon_candles
        if duration <= 0 or self.horizon_seconds % duration:
            return None
        count = self.horizon_seconds // duration
        return count if 1 <= count <= 500 else None

    ambiguity_policy: Literal["CONSERVATIVE_NOT_SUCCESS"] = "CONSERVATIVE_NOT_SUCCESS"
    costs_included: Literal[False] = False


class ValidationPolicy(Strict):
    min_folds: int = Field(ge=2, le=10)
    min_train: int = Field(ge=20)
    min_calibration: int = Field(ge=20)
    min_test: int = Field(ge=20)
    min_effective_neighbors: float = Field(ge=2)
    min_class_events: int = Field(ge=2)
    min_coverage: float = Field(gt=0, le=1)
    max_brier: float = Field(gt=0, lt=1)
    max_log_loss: float = Field(gt=0)
    max_calibration_error: float = Field(gt=0, lt=1)
    min_brier_improvement: float = Field(ge=0, lt=1)
    max_incomplete_fraction: float = Field(ge=0, lt=1)
    max_ambiguity_fraction: float = Field(ge=0, lt=1)
    max_standardized_shift: float = Field(gt=0)
    max_model_age_days: int = Field(ge=1)
    confidence_level: float = Field(gt=0, lt=1)
    bootstrap_replicates: int = Field(ge=50, le=5000)
    bootstrap_block_events: int = Field(ge=2)
    calibration_bins: int = Field(ge=2, le=30)
    calibration_regularization: float = Field(gt=0)
    embargo_candles: int = Field(ge=0)
    seed: int = Field(ge=0)

    @model_validator(mode="after")
    def independent_resamples(self):
        if self.bootstrap_block_events >= min(self.min_calibration, self.min_test):
            raise ValueError("BOOTSTRAP_REQUIRES_MULTIPLE_BLOCKS")
        if self.min_class_events * 2 > min(self.min_calibration, self.min_test):
            raise ValueError("CLASS_REQUIREMENT_EXCEEDS_SAMPLE")
        return self


class ProcessingConfig(Strict):
    max_candles: int = Field(default=12000, ge=100, le=100000)
    max_windows: int = Field(default=500, ge=10, le=3000)
    stride_candles: int = Field(default=10, ge=1)
    poll_seconds: int = Field(default=5, ge=2, le=60)
    request_deadline_seconds: int = Field(default=120, ge=10, le=600)
    retention_days: int = Field(default=30, ge=1, le=365)


class HistoryPreparationConfig(Strict):
    page_points: int = Field(default=1000, ge=1, le=1000)
    max_requests: int = Field(default=120, ge=1, le=1000)
    pause_seconds: float = Field(default=1, ge=0.1, le=60)
    timeout_seconds: int = Field(default=30, ge=1, le=120)


class StudyConfig(Strict):
    version: Literal["mtf_patterns_v1"] = VERSION
    enabled: bool = False
    experimental: Literal[True] = True
    exchange: Literal["gate.io"] = "gate.io"
    market: Literal["spot"] = "spot"
    timeframes: dict[Timeframe, WindowConfig] = Field(
        default_factory=lambda: {
            "5m": WindowConfig(),
            "15m": WindowConfig(lookback_days=365),
            "1h": WindowConfig(lookback_days=730),
            "4h": WindowConfig(lookback_days=1095),
        }
    )
    detector: DetectorConfig = Field(default_factory=DetectorConfig)
    similarity: SimilarityConfig = Field(default_factory=SimilarityConfig)
    outcome: OutcomeConfig | None = None
    validation: ValidationPolicy | None = None
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    history_preparation: HistoryPreparationConfig = Field(default_factory=HistoryPreparationConfig)
    operational_effect: Literal[False] = False

    @model_validator(mode="after")
    def bounded(self):
        if not self.timeframes:
            raise ValueError("TIMEFRAME_REQUIRED")
        if any(
            w.candles >= self.processing.max_candles for w in self.timeframes.values()
        ):
            raise ValueError("WINDOW_EXCEEDS_HISTORY_BUDGET")
        return self


class StudyRequest(Strict):
    symbol: str = Field(pattern=r"^[A-Z0-9]+_USDT$", max_length=30)
    watchlist_id: str = Field(min_length=1, max_length=64)
    timeframe: Timeframe
    as_of: int | None = Field(default=None, ge=1)
    kind: Literal["ANALYZE", "CALIBRATE"] = "ANALYZE"
