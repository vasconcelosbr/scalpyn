"""Research policy, separate from analysis_only_v1 and operational profiles."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

VERSION = "mtf_study_v1"
PRODUCER = "mtf_spot_live_profile_v1"
BASE_PATH = Path(__file__).with_name("approved_smoke_contract.json")

def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

def approved_contract():
    baseline=json.loads(BASE_PATH.read_text(encoding="utf-8"))
    value={k:deepcopy(baseline[k]) for k in ("instrument","eligibility","canonical_parameters_from_phase0","execution_hypotheses","regime_contract","zone_contract","statistics","absent_gates")}
    value['instrument'].update(market='spot',price_types=['last'])
    value['execution_hypotheses']['fees']={'source':'ACTIVE_MTF_ANALYSIS_RESEARCH_CONFIG','taker_per_side_pct':None,'account_verified':False}
    value['execution_hypotheses']['SL']='Hypothetical last-price stop for research only; never a spot sell instruction'
    value['execution_hypotheses']['funding']='NOT_APPLICABLE_SPOT'
    value['execution_hypotheses']['scenario']='SPOT_CONDITIONAL_OHLC'
    value['absent_gates']={}
    value.update(authorized_scope="FORWARD_RESEARCH_AND_SHADOW",version=VERSION,
        source_smoke_contract_hash=sha256(BASE_PATH.read_bytes()).hexdigest(),
        isolation={"orders":False,"operational_authority":False,"database_namespace":"mtf_study_*"})
    return value

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

class Policy(Strict):
    tau_pct: float = 0.02
    confidence: float = Field(default=0.90, gt=0, lt=1)
    planned_effect_pct: float = 0.10
    planning_sigma_pct: float = Field(default=0.35, gt=0)
    power: float = Field(default=0.80, gt=0, lt=1)
    one_sided_alpha: float = Field(default=0.05, gt=0, lt=1)
    forward_effective_n: int = Field(default=119, ge=1)
    bootstrap_resamples: int = Field(default=5000, ge=100, le=100000)
    bootstrap_mean_block_seconds: int = Field(default=86400, ge=1)
    seed: int = 20261208
    development_train_fraction: float = Field(default=0.75, gt=0, lt=1)
    embargo_additional_seconds: int = Field(default=3600, ge=0)
    beta_prior_sigma: float = Field(default=0.5, gt=0)
    calibration_slope: tuple[float, float] = (0.8, 1.2)
    calibration_intercept_abs_max: float = Field(default=0.1, ge=0)
    max_excluded_fraction: float = Field(default=0.1, ge=0, lt=1)
    interim_fractions: tuple[float, ...] = (0.25, 0.5, 0.75, 1.0)
    conditional_power_futility: float = Field(default=0.2, gt=0, lt=1)
    efficacy_min_fraction: float = Field(default=0.5, gt=0, le=1)
    # Explicit operator approval in this implementation session, before outcomes.
    development_min_observations: int | None = Field(default=119, ge=1)
    day_effect_prior_sigma: float | None = Field(default=0.5, gt=0)
    confluence_min_coverage: float | None = Field(default=2/3, gt=0, le=1)

class StudyConfig(Strict):
    version: Literal["mtf_study_v1"] = VERSION
    enabled: bool = False
    contract: dict = Field(default_factory=approved_contract)
    policy: Policy = Field(default_factory=Policy)
    profile_mode: Literal["ACTIVE_LIVE"] = "ACTIVE_LIVE"
    score_profile_id: str | None = None
    score_watchlist_id: str | None = None
    capture_interval_seconds: int = Field(default=60, ge=30, le=900)
    operation_stale_seconds: int = Field(default=180, ge=60, le=900)
    mdatahub_auth_header: Literal["X-Radar-API-Key","x-api-key"] = "X-Radar-API-Key"
    # Research-only parameters, persisted by the config API and editable in UI.
    feature_parameters: dict = Field(default_factory=lambda: {
        "rsi_period":14,"ema_period":21,"macd_fast":12,"macd_slow":26,"macd_signal":9,
        "bb_period":20,"bb_rank_window":100,"volume_period":20,"di_period":14,
        "round_number_step":1000,"vwap_window":96})
    context_parameters: dict = Field(default_factory=lambda: {
        "flow_window_minutes":15,"flow_min_coverage":1.0,"sentiment_max_age_seconds":172800,
        "sentiment_refresh_seconds":3600,"mdatahub_path":None,"mdatahub_max_age_seconds":180})
    execution_parameters: dict = Field(default_factory=lambda: {
        "tick_size":None,"maker_fee_pct":None,"cancel_latency_seconds":None,
        "quantity":1.0,"e1_evidence":"OBSERVED_EVENTS_REQUIRED"})
    model_parameters: dict = Field(default_factory=lambda: {
        "chains":4,"warmup":1000,"draws":2000,"proposal_scale":1.0,
        "max_rhat":1.05,"min_posterior_ess":100,"power_simulations":1000})

    @model_validator(mode="after")
    def valid_contract(self):
        base = approved_contract()
        # Configurable later through an explicitly versioned study, never a silent retune.
        for name in ("instrument", "eligibility", "canonical_parameters_from_phase0", "execution_hypotheses", "regime_contract", "zone_contract", "statistics"):
            if self.contract.get(name) != base[name]:
                raise ValueError("STUDY_CONTRACT_CHANGED_REQUIRES_NEW_VERSION:" + name)
        if (self.score_profile_id is None) != (self.score_watchlist_id is None):
            raise ValueError("PROFILE_AND_WATCHLIST_REQUIRED_TOGETHER")
        defaults=type(self).model_fields
        for group in ('feature_parameters','context_parameters','execution_parameters','model_parameters'):
            value=getattr(self,group);baseline=defaults[group].default_factory()
            if set(value)!=set(baseline):raise ValueError('RESEARCH_PARAMETER_KEYS:'+group)
            for key,item in value.items():
                if isinstance(item,(int,float)) and (isinstance(item,bool) or not __import__('math').isfinite(item) or item<0):raise ValueError('INVALID_RESEARCH_PARAMETER:'+key)
        for key,value in self.feature_parameters.items():
            if not isinstance(value,(int,float)) or value<=0 or value>10000:raise ValueError('INVALID_FEATURE_PARAMETER:'+key)
        for key in ('chains','warmup','draws','power_simulations'):
            value=self.model_parameters[key]
            if not isinstance(value,int) or not 2<=value<=10000:raise ValueError('INVALID_SAMPLER_SIZE:'+key)
        if self.model_parameters['chains']>8:raise ValueError('TOO_MANY_CHAINS')
        if not 0<self.context_parameters['flow_min_coverage']<=1:raise ValueError('FLOW_COVERAGE_RANGE')
        if not 1<=self.context_parameters['flow_window_minutes']<=1440:raise ValueError('FLOW_WINDOW_RANGE')
        return self

    def spec_hash(self):
        value = self.model_dump()
        value.pop("enabled")
        return digest({"contracts": value, "producer": PRODUCER, "feature_catalog": CATALOG, "source_hash": source_hash()})

def source_hash():
    root = Path(__file__).parent
    return digest({p.name: sha256(p.read_bytes()).hexdigest() for p in sorted(root.glob("*.py"))})

CATALOG = {
    "core": ["zone_distance_atr", "range_position", "zone_rejection", "zone_touches", "zone_age", "regime", "ext_1d_ema50_atr"],
    "P1_only": ["trigger_present", "trigger_pattern"],
    "volatility_controls": ["atr_pct", "bb_width_percentile", "atr_trigger_to_zone", "utc_hour", "weekday"],
    "development_candidates": ["di_difference", "macd_histogram_pct", "macd_histogram_slope", "rsi14", "ema21_distance_atr", "vwap_distance_atr", "volume_ratio", "candle_anatomy", "return_1h_atr", "return_4h_atr", "round_number_distance", "ema50_ema200_4h"],
    "forward_context": ["capital_flow", "book", "fear_greed", "mdatahub"],
    "excluded": ["profile_score", "absolute_prices", "obv_level", "forming_daily_candle", "model_probability", "plan", "target"],
}

def lineage(cfg, snapshots, seed=None):
    return digest({"spec_hash": cfg.spec_hash(), "manifest": snapshots, "source_hash": source_hash(),
        "commit":os.environ.get("RAILWAY_GIT_COMMIT_SHA") or os.environ.get("GIT_COMMIT_SHA") or "LOCAL_UNRELEASED",
        "seed": cfg.policy.seed if seed is None else seed})

def missing(reason):
    return {"status": "UNAVAILABLE", "value": None, "absence_reason": reason}
