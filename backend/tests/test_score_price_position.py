"""SCORE_FIXED_PRICE_POSITION_REGRESSION: valid M5 distances survive M15/H1."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.block_condition_timeframe import prepare_block_candle_inputs, block_condition_data
from app.services.price_position import PRICE_POSITION_DISTANCE_KEYS
from app.services.robust_indicators import envelope_indicators, calculate_score_with_confidence
from app.services.score_price_position import prepare_price_position_score_inputs, select_price_position
from app.utils.indicator_merge import envelop_results, merge_indicator_rows, MICROSTRUCTURE_STALE_SECONDS


NOW = datetime.now(timezone.utc)
VALUES = {"ema200_distance_pct": 11.7143, "ema50_distance_pct": 0.2833,
          "bb_middle_distance_pct": -4.346}
RULES = [
    dict(id="ema200", indicator="ema200_distance_pct", operator=">", value=0, points=3),
    dict(id="ema50", indicator="ema50_distance_pct", operator="between", min=-0.5, max=1, points=6),
    dict(id="bb", indicator="bb_middle_distance_pct", operator="between", min=-1, max=0.2, points=4),
]


def source(values=None, *, source_at=None, computed_at=None, **overrides):
    computed_at = computed_at or NOW - timedelta(seconds=10)
    metadata = {"timeframe": "5m", "market_type": "spot", "scheduler_group": "microstructure",
                "candle_closed": True, "candle_policy": "CLOSED_ONLY", "source_provider": "gate.io",
                "source_timestamp": (source_at or NOW - timedelta(seconds=60)).isoformat(),
                "computed_at": computed_at.isoformat(), "available_at": computed_at.isoformat(),
                "sample_count": 288, **overrides}
    payload = envelop_results(VALUES if values is None else values, envelope_metadata=metadata)
    return merge_indicator_rows([("microstructure", computed_at, "5m", payload)], now=NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe", ["5m", "15m", "1h"])
async def test_profile_cannot_erase_fixed_distances_and_score_freezes_source(monkeypatch, timeframe):
    from app.services import indicators_provider
    values = {**{k: 0.2 for k in PRICE_POSITION_DISTANCE_KEYS}, **VALUES}
    m5 = source(values)
    exact = SimpleNamespace(candidates=[], as_flat_dict=lambda: {"rsi": 55, "bb_upper_distance_pct": 999})
    async def fetch(db, symbols, *, timeframe, **kwargs):
        return {"ALGO_USDT": m5 if kwargs.get("groups") == ["microstructure"] else exact}
    monkeypatch.setattr(indicators_provider, "get_timeframe_indicators", AsyncMock(side_effect=fetch))
    asset = {"symbol": "ALGO_USDT", "price": 100, "indicators": {**values, "rsi": 99, "price": 100,
             "recent_low_15m_distance_pct": 0.3, "taker_ratio": 0.6}}
    before = deepcopy(asset)
    profile = {"default_timeframe": timeframe, "filters": {"conditions": [
        {"field": "rsi", "source": "ohlcv", "timeframe": timeframe, "operator": ">", "value": 0}]}}
    prepared = (await prepare_block_candle_inputs(object(), [asset], profile))[0]
    assert asset == before
    assert {k:prepared["indicators"][k] for k in values} == values
    assert prepared["indicators"]["rsi"] == 55
    assert prepared["indicators"]["recent_low_15m_distance_pct"] == 0.3
    assert prepared["indicators"]["taker_ratio"] == 0.6
    assert prepared["price"] == 100
    envs = envelope_indicators("ALGO_USDT", prepared["indicators"],
                              indicator_metadata=prepared["_score_indicator_metadata"])
    score = calculate_score_with_confidence(envs, RULES)
    assert [r["status"] for r in score.calculation["rules"]] == ["MATCHED", "MATCHED", "NOT_MATCHED"]
    assert score.calculation["earned_points"] == 9
    assert score.calculation["possible_points"] == 13
    operand = score.calculation["rules"][0]["operands"]["ema200_distance_pct"]
    assert operand["extras"]["timeframe"] == "5m"
    assert operand["extras"]["source_timestamp"] == (NOW - timedelta(seconds=60)).isoformat()


@pytest.mark.parametrize("bad,reason", [
    ({"candle_closed": False}, "SOURCE_IDENTITY_INVALID"),
    ({"timeframe": "15m"}, "SOURCE_IDENTITY_INVALID"),
    ({"market_type": "futures"}, "SOURCE_IDENTITY_INVALID"),
    ({"source_at": NOW - timedelta(seconds=MICROSTRUCTURE_STALE_SECONDS + 1)}, "SOURCE_STALE"),
    ({"source_at": NOW + timedelta(seconds=1)}, "SOURCE_TIME_INVALID"),
    ({"values": {"ema200_distance_pct": None}}, "SOURCE_VALUE_UNAVAILABLE"),
])
def test_unavailable_sources_are_not_promoted(bad, reason):
    candidate = source(**bad).candidates[0]
    value, meta = select_price_position(candidate, now=NOW, market_type="spot")
    assert value is None and meta["unavailable_reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("absent", [False, True])
async def test_newest_null_or_missing_source_never_resurrects_old_values(monkeypatch, absent):
    from app.services import indicators_provider
    old = source()
    latest = source({"ema200_distance_pct": None}, computed_at=NOW)
    latest.candidates.extend(old.candidates)
    monkeypatch.setattr(indicators_provider, "get_timeframe_indicators", AsyncMock(
        return_value={} if absent else {"ALGO_USDT": latest}))
    asset = {"symbol": "ALGO_USDT", "indicators": {"ema200_distance_pct": 999}}
    result = (await prepare_price_position_score_inputs(object(), [asset]))[0]
    assert result["indicators"]["ema200_distance_pct"] is None
    assert asset["indicators"]["ema200_distance_pct"] == 999


@pytest.mark.asyncio
async def test_declared_condition_keeps_its_own_timeframe(monkeypatch):
    from app.services import indicators_provider
    m5 = source({"bb_upper_distance_pct": 0.2})
    candidate = {"indicator": "bb_upper_distance_pct", "timeframe": "15m", "actual": -2,
                 "candle_closed": True, "stale": False, "computed_at": NOW.isoformat()}
    exact = SimpleNamespace(candidates=[candidate], as_flat_dict=lambda: {"bb_upper_distance_pct": -2})
    async def fetch(*args, **kwargs):
        return {"ALGO_USDT": m5 if kwargs.get("groups") else exact}
    monkeypatch.setattr(indicators_provider, "get_timeframe_indicators", AsyncMock(side_effect=fetch))
    condition = {"indicator": "bb_upper_distance_pct", "source": "ohlcv", "timeframe": "15m"}
    profile = {"default_timeframe": "15m", "block_rules": {"blocks": [{"conditions": [condition]}]}}
    prepared = (await prepare_block_candle_inputs(object(), [{"symbol":"ALGO_USDT",
                "indicators":{"bb_upper_distance_pct":99}}], profile))[0]
    assert prepared["indicators"]["bb_upper_distance_pct"] == 0.2
    assert block_condition_data(condition, prepared)["bb_upper_distance_pct"] == -2


@pytest.mark.asyncio
async def test_pipeline_persists_source_metadata():
    from app.tasks.pipeline_scan import _apply_robust_authoritative_scoring, _decision_metrics
    asset = {"symbol":"ALGO_USDT", "indicators":VALUES,
             "_score_indicator_metadata":{"ema200_distance_pct":{"timeframe":"5m", "source_timestamp":NOW.isoformat()}}}
    await _apply_robust_authoritative_scoring([asset], score_config={"scoring_rules":RULES},
                                            is_futures=False, emit_metrics=False)
    operand = _decision_metrics(asset,{})["score_provenance"]["calculation"]["rules"][0]["operands"]["ema200_distance_pct"]
    assert operand["extras"]["source_timestamp"] == NOW.isoformat()


@pytest.mark.asyncio
async def test_on_demand_envelope_uses_exact_row_identity_without_losing_value(monkeypatch):
    from app.services import indicators_provider
    from app.services.profile_runtime_config import canonical_hash
    # Production on-demand rows retain candle identity and a valid envelope
    # hash, but keep market/group/availability in the relational row only.
    payload = source().candidates[0]["envelope"].copy()
    for key in ("envelope_hash", "market_type", "scheduler_group", "computed_at", "available_at"):
        payload.pop(key, None)
    payload["envelope_hash"] = canonical_hash(payload)
    rows = merge_indicator_rows([("microstructure", NOW, "5m", {"ema200_distance_pct": payload})], now=NOW)
    monkeypatch.setattr(indicators_provider, "get_timeframe_indicators", AsyncMock(return_value={"ALGO_USDT": rows}))
    asset = {"symbol": "ALGO_USDT", "indicators": {"ema200_distance_pct": None}}
    result = (await prepare_price_position_score_inputs(object(), [asset]))[0]
    assert result["indicators"]["ema200_distance_pct"] == payload["value"]
    metadata = result["_score_indicator_metadata"]["ema200_distance_pct"]
    assert metadata["identity_source"] == "exact_series_row"
    assert metadata["computed_at"] == NOW.isoformat()
    assert "unavailable_reason" not in metadata
    # An unscoped candidate cannot supply missing market identity itself.
    assert select_price_position(rows.candidates[0], now=NOW, market_type="spot")[0] is None
    # Row identity never overrides contradictory, signed envelope identity.
    payload["market_type"] = "futures"
    payload.pop("envelope_hash")
    payload["envelope_hash"] = canonical_hash(payload)
    rows.candidates[0]["envelope"] = payload
    assert select_price_position(rows.candidates[0], now=NOW, market_type="spot", row_market_type="spot")[0] is None
