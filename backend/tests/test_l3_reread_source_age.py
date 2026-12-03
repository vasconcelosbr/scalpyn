"""L3_REREAD_SOURCE_AGE_REGRESSION: one stored row is one observation."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from app.tasks.compute_mtf_indicators import _governed_envelopes
from app.utils.indicator_merge import merge_indicator_rows
from app.services.l3_authorization_contract_v3 import build_feature_registry, _evaluate_reference


@pytest.mark.parametrize("timeframe,minutes", [("15m", 15), ("1h", 60)])
@pytest.mark.parametrize("indicator,period,parameters", [
    ("rsi", 14, {}), ("adx", 14, {}), ("di_trend", 14, {}),
    ("rvol_strict", 20, {"baseline": "previous_candles_excluding_current"}),
    ("bb_upper_distance_pct", 20, {"deviation": 2}),
])
def test_reread_source_age_deduplicates_only_identical_observations(timeframe, minutes, indicator, period, parameters):
    opened = datetime(2026, 12, 3, tzinfo=timezone.utc)
    closed = opened + timedelta(minutes=minutes)
    published = closed + timedelta(seconds=198)
    payload = _governed_envelopes({indicator: False if indicator == "di_trend" else 42},
        timeframe=timeframe, source_timestamp=opened, source_provider="gate.io",
        config={"rsi": {"period": 14}, "adx": {"period": 14}, "bollinger": {"period": 20, "deviation": 2}},
        config_identity={}, computed_at=published, capture_contract_version="spot_mtf_closed_ohlcv_v2",
        source_ingested_at=published)
    row = ("structural", published, timeframe, payload)
    merged = merge_indicator_rows([row], now=published + timedelta(seconds=1))
    reread = merge_indicator_rows([row], now=published + timedelta(seconds=2))
    assert merged.candidates[0]["source_age_seconds"] != reread.candidates[0]["source_age_seconds"]
    asset = {"symbol": "ATOM_USDT", "_merged_indicators": merged,
             "_block_ohlcv_candidates": reread.candidates}
    at = published + timedelta(seconds=3)
    scope = {"exchange": "gate_io", "market_type": "spot", "normalized_symbol": "ATOM_USDT"}
    reference = {"indicator": indicator, "source": "ohlcv", "timeframe": timeframe,
                 "period": period, "parameters": parameters, "max_age_seconds": 360,
                 "source_provider": "gate.io", "provider_policy_id": "spot_gate_closed_ohlcv_v1", "candle_policy": "CLOSED_ONLY"}
    def evaluate(asset, when=at):
        registry = build_feature_registry(asset, evaluated_at=when)
        return registry, _evaluate_reference(reference, registry, scope, required=True)

    registry, result = evaluate(asset)
    assert len([c for c in registry if c["indicator"] == indicator]) == 1
    assert result["status"] == "RESOLVED"
    assert "FEATURE_TTL_EXPIRED" in evaluate(asset, closed + timedelta(seconds=361))[1]["reason_codes"]
    # Real conflicts still fail closed: neither equal values nor equal clocks
    # are sufficient to erase another producer or a conflicting observation.
    for changes in ({"actual": 99}, {"scheduler_group": "rival"},
                    {"producer_version": "rival-v1"}, {"available_at": at}):
        rival = deepcopy(asset)
        rival["_block_ohlcv_candidates"][0].update(changes)
        assert "FEATURE_PROVENANCE_AMBIGUOUS" in evaluate(rival)[1]["reason_codes"]
