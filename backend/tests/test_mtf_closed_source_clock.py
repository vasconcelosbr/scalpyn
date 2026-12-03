"""MTF_CLOSED_CLOCK_REGRESSION: closed-candle inputs must be usable on publication."""

from datetime import datetime, timedelta, timezone

import pytest

from app.services.l3_authorization_contract_v3 import (
    _evaluate_reference,
    _registry_candidate,
)
from app.tasks.compute_mtf_indicators import _governed_envelopes
from app.utils.indicator_merge import merge_indicator_rows


@pytest.mark.parametrize("timeframe,minutes", [("15m", 15), ("1h", 60)])
@pytest.mark.parametrize("indicator,period,parameters", [
    ("adx", 14, {}),
    ("rsi", 14, {}),
    ("di_trend", 14, {}),
    ("rvol_strict", 20, {"baseline": "previous_candles_excluding_current"}),
    ("entry_exhaustion_score", None, {}),
    ("bb_upper_distance_pct", 20, {"deviation": 2}),
])
def test_closed_mtf_publication_resolves_saved_identity_and_ttl(timeframe, minutes, indicator, period, parameters):
    opened = datetime(2026, 12, 3, tzinfo=timezone.utc)
    closed = opened + timedelta(minutes=minutes)
    published = closed + timedelta(seconds=197)
    config = {"rsi": {"enabled": True, "period": 14, "periods": [6, 12, 24]},
              "adx": {"enabled": True, "period": 14},
              "bollinger": {"enabled": True, "period": 20, "deviation": 2}}
    reference = {"indicator": indicator, "source": "ohlcv", "timeframe": timeframe,
                 "period": period, "parameters": parameters, "max_age_seconds": 360,
                 "source_provider": "gate.io", "provider_policy_id": "spot_gate_closed_ohlcv_v1",
                 "candle_policy": "CLOSED_ONLY"}
    payload = _governed_envelopes({indicator: False if indicator == "di_trend" else 42},
        timeframe=timeframe, source_timestamp=opened, source_provider="gate.io", config=config,
        config_identity={}, computed_at=published, capture_contract_version="spot_mtf_closed_ohlcv_v2",
        source_ingested_at=published)
    scope = {"exchange": "gate_io", "market_type": "spot", "normalized_symbol": "ATOM_USDT"}
    # Exercise the persisted-row reader and the strict L3 consumer together.
    def evaluate(at, row_time=published):
        merged = merge_indicator_rows([("structural", row_time, timeframe, payload)], now=at)
        candidate = _registry_candidate(merged.candidates[0], market_scope=scope, evaluated_at=at)
        return _evaluate_reference(reference, [candidate], scope, required=True)

    result = evaluate(published)
    assert result["status"] == "RESOLVED", result["reason_codes"]
    assert result["resolved_feature"]["age_seconds"] == 197
    envelope = payload[indicator]
    assert envelope["source_timestamp"] == closed.isoformat()
    assert envelope["candle_close_time"] == closed.isoformat()
    assert envelope["source_timestamp_semantics"] == "CANDLE_CLOSE_TIME"
    assert envelope["source_open_timestamp"] == opened.isoformat()
    assert envelope["candle_open_time"] == opened.isoformat()
    assert evaluate(closed + timedelta(seconds=360))["status"] == "RESOLVED"
    expired = evaluate(closed + timedelta(seconds=361))
    assert "FEATURE_TTL_EXPIRED" in expired["reason_codes"]
    # Recomputing an old candle must not reset its source clock.
    later = closed + timedelta(seconds=400)
    envelope["computed_at"] = envelope["available_at"] = later.isoformat()
    assert "FEATURE_TTL_EXPIRED" in evaluate(later, row_time=later)["reason_codes"]
    if period is not None:
        reference["period"] = period + 1
        assert evaluate(later, row_time=later)["reason_codes"] == ["PERIOD_MISMATCH"]
