"""Synthetic research fixtures: never evidence of predictive ability on market data."""

from copy import deepcopy
from types import SimpleNamespace
import math
import pytest
from pydantic import ValidationError
from app.mtf_patterns.config import (
    StudyConfig,
    DetectorConfig,
    OutcomeConfig,
    SimilarityConfig,
    ValidationPolicy,
)
from app.mtf_patterns.detectors import detect, advance
from app.mtf_patterns.features import build_index, clean_series, normalized_indicator
from app.mtf_patterns.outcomes import outcome
from app.mtf_patterns.similarity import fit_scaler, neighbors, historical
from app.mtf_patterns.calibration import train, estimate
from app.mtf_patterns.storage import ArtifactStore
from app.mtf_patterns.service import analyze
from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
from app.services.mtf_config_contract import complete_config
from app.services.profile_runtime_config import canonical_hash


def candle(t, c=100, h=None, l=None, o=None):
    return dict(
        time=t,
        open=c if o is None else o,
        high=c + 0.2 if h is None else h,
        low=c - 0.2 if l is None else l,
        close=c,
        volume=10,
        is_closed=True,
    )


def point(t, p, kind):
    return dict(time=t, price=p, kind=kind, confirmed_at=t + 2, label=kind)


def source():
    return MTFChartConfig.model_validate(
        complete_config(
            experimental_preset(),
            {
                "atr": {"enabled": True, "period": 14},
                "ema": {"enabled": True, "periods": [9, 21]},
            },
        )
    )


def policy():
    return ValidationPolicy(
        min_folds=2,
        min_train=20,
        min_calibration=20,
        min_test=20,
        min_effective_neighbors=2,
        min_class_events=2,
        min_coverage=1,
        max_brier=0.3,
        max_log_loss=1,
        max_calibration_error=0.3,
        min_brier_improvement=0,
        max_incomplete_fraction=0.2,
        max_ambiguity_fraction=0.2,
        max_standardized_shift=5,
        max_model_age_days=10,
        confidence_level=0.9,
        bootstrap_replicates=50,
        bootstrap_block_events=2,
        calibration_bins=4,
        calibration_regularization=100,
        embargo_candles=0,
        seed=1,
    )


def test_config_isolated_and_strict():
    cfg = source()
    before = canonical_hash(cfg.engine_dump())
    study = StudyConfig()
    study.detector.tolerance_atr = 2
    assert canonical_hash(cfg.engine_dump()) == before and not study.enabled
    for bad in (
        {"operational_effect": True},
        {"exchange": "binance"},
        {"outcome": {"target_pct": 1, "stop_pct": 0, "horizon_candles": 1}},
        {
            "similarity": {
                "weights": {
                    "geometry": float("nan"),
                    "volume": 1,
                    "indicators": 1,
                    "context": 1,
                }
            }
        },
    ):
        with pytest.raises(ValidationError):
            StudyConfig.model_validate(bad)


@pytest.mark.parametrize(
    "family,highs,lows",
    [
        ("range", [104, 104, 104], [100, 100, 100]),
        ("channel", [104, 105, 106], [100, 101, 102]),
        ("triangle", [106, 105.5, 105], [100, 100.5, 101]),
        ("wedge", [106, 106.5, 107], [100, 102, 104]),
        ("double_top", [104, 104], [100]),
        ("triple_top", [104, 104, 104], [100, 100]),
        ("head_shoulders", [104, 107, 104], [100, 100]),
        ("double_bottom", [104], [100, 100]),
        ("triple_bottom", [104, 104], [100, 100, 100]),
        ("inverse_head_shoulders", [104, 104], [100, 97, 100]),
    ],
)
def test_positive_families_and_future_cutoff(family, highs, lows):
    # Bottom families start with L then H; upper/lower fitting retains their own clocks.
    bottom = "bottom" in family or family == "inverse_head_shoulders"
    ps = [
        point(3 + 6 * i + (3 if bottom else 0), p, "H") for i, p in enumerate(highs)
    ] + [point(3 + 6 * i + (0 if bottom else 3), p, "L") for i, p in enumerate(lows)]
    ps.sort(key=lambda p: p["time"])
    rows = [candle(t, 102, 103, 101) for t in range(24)]
    cfg = DetectorConfig(families=[family], max_fit_error_atr=1)
    result = detect(rows, ps, 1, "5m", 1, cfg, 24)
    assert len(result) == 1 and result[0]["family"] == family
    assert result == detect(
        rows + [candle(25, 200)], ps + [point(25, 200, "H")], 1, "5m", 1, cfg, 24
    )
    assert not detect(rows, [], 1, "5m", 1, cfg, 24)


@pytest.mark.parametrize(
    "family,upper,lower",
    [
        ("flag", [110, 109.8, 109.6], [108, 107.8, 107.6]),
        ("pennant", [111, 110.5, 110], [107, 107.5, 108]),
    ],
)
def test_impulse_families(family, upper, lower):
    rows = [
        candle(
            t,
            100 + t if t < 10 else 109,
            110 if t >= 10 else None,
            108 if t >= 10 else None,
        )
        for t in range(30)
    ]
    ps = [point(12 + 6 * i, p, "H") for i, p in enumerate(upper)] + [
        point(15 + 6 * i, p, "L") for i, p in enumerate(lower)
    ]
    assert any(
        f["family"] == family
        for f in detect(
            rows,
            sorted(ps, key=lambda p: p["time"]),
            1,
            "5m",
            1,
            DetectorConfig(families=[family], max_retracement=0.8),
            30,
        )
    )


def test_frozen_lifecycle_breakout_retest_failure_and_gap():
    cfg = DetectorConfig(families=["range"])
    ps = [
        point(2, 104, "H"),
        point(5, 100, "L"),
        point(8, 104, "H"),
        point(11, 100, "L"),
    ]
    rows = [candle(t, 102) for t in range(14)]
    initial = detect(rows, ps, 1, "5m", 1, cfg, 14)[0]
    original = deepcopy(initial)
    future = rows + [candle(14, 105), candle(15, 104.2, 104.5, 103.8), candle(16, 102)]
    result = advance(initial, future, 1, cfg, 17)
    assert (
        initial == original
        and result["id"] == initial["id"]
        and result["state"] == "INVALIDATED"
    )
    assert [e["kind"] for e in result["events"]] == [
        "BREAKOUT",
        "RETEST",
        "FALSE_BREAKOUT",
    ]
    assert [e["at"] for e in result["events"]] == sorted(
        e["at"] for e in result["events"]
    )
    gap = advance(initial, [candle(15, 105)], 1, cfg, 16)
    assert gap["coverage"] == "GAP" and not gap["events"]
    assert advance(initial, rows, 1, cfg, 100)["state"] == "EXPIRED"


@pytest.mark.parametrize(
    "future,state",
    [
        ([candle(1, 101, 102, 100, 100)], "TARGET_FIRST"),
        ([candle(1, 99, 100, 98, 100)], "STOP_FIRST"),
        ([candle(1, 100, 102, 98, 100)], "AMBIGUOUS"),
        ([candle(1, 100)], "TIMEOUT"),
        ([candle(2, 100)], "INCOMPLETE"),
        ([dict(candle(1, 100), is_closed=False)], "INCOMPLETE"),
        ([candle(1, 102, 103, 98, 102)], "TARGET_FIRST"),
    ],
)
def test_outcomes(future, state):
    entry = {"end": 1, "candles": [candle(0)]}
    cfg = OutcomeConfig(target_pct=1, stop_pct=1, horizon_candles=1)
    result = outcome(entry, future, 1, cfg, 2)
    assert result["state"] == state
    assert result["success"] == (
        None if state == "INCOMPLETE" else int(state == "TARGET_FIRST")
    )
    assert outcome(entry, future, 1, cfg, 1)["state"] == "INCOMPLETE"


def entry(start, value, success=1):
    return dict(
        start=start,
        end=start + 2,
        blocks={b: [value] for b in ("geometry", "volume", "indicators", "context")},
        outcome=dict(
            end=start + 3,
            success=success,
            state="TARGET_FIRST" if success else "STOP_FIRST",
        ),
    )


def test_ranking_causality_outcomes_and_deduplication():
    history = [entry(0, 0), entry(1, 0.1), entry(4, 1), entry(8, 2), entry(20, 0)]
    query = entry(20, 0)
    cfg = SimilarityConfig(max_distance=10)
    scale = fit_scaler(history[:-1])
    original = neighbors(query, history, scale, cfg)
    changed = deepcopy(history)
    for row in changed:
        row["outcome"]["success"] = 1 - row["outcome"]["success"]
    assert [m["start"] for m in original] == [
        m["start"] for m in neighbors(query, changed, scale, cfg)
    ]
    assert [m["start"] for m in original] == [0, 4, 8]
    assert all(m["occupied_end"] <= query["start"] for m in original)
    assert historical(original)["denominator"] == 3


def test_canonical_normalization_and_clean_ohlcv():
    instance = SimpleNamespace(family="bb", output="bb_width")
    assert normalized_indicator(instance, 2, 100) == 2
    instance.output = "bb_middle"
    assert normalized_indicator(instance, 110, 100) == pytest.approx(0.1)
    rows = [
        candle(0),
        candle(1),
        candle(1),
        candle(2, h=float("nan")),
        candle(3),
        dict(candle(4), is_closed=False),
    ]
    assert [r["time"] for r in clean_series(rows, 1, 5)] == [0, 3]


def test_artifact_checksums_and_bounds(tmp_path, monkeypatch):
    monkeypatch.delenv("MTF_PATTERNS_BUCKET", raising=False)
    monkeypatch.setenv("MTF_PATTERNS_LOCAL_ARTIFACT_DIR", str(tmp_path))
    store = ArtifactStore()
    key = store.put({"a": [1, 2]})
    assert store.get(key) == {"a": [1, 2]}
    assert store.put({"a": [1, 2]}) == key
    with pytest.raises(ValueError):
        store.get("../private")
    (tmp_path / (key + ".json.gz")).write_bytes(b"bad")
    with pytest.raises((ValueError, OSError)):
        store.get(key)


def test_calibration_requires_approved_frozen_policy_and_enough_events():
    study = StudyConfig(
        outcome=OutcomeConfig(target_pct=1, stop_pct=1, horizon_candles=1)
    )
    assert train({"entries": []}, study, 1, 100)["status"] == "UNCALIBRATED"
    study.validation = policy()
    index = {
        "entries": [entry(i * 3, i % 2, i % 2) for i in range(30)],
        "data_hash": "fixture",
    }
    assert train(index, study, 1, 100)["status"] == "INSUFFICIENT_SAMPLE"
    assert estimate(entry(100, 1), None, study, 100)["probability"] is None


def test_calibration_walk_forward_separation_and_reproducibility():
    study = StudyConfig(
        outcome=OutcomeConfig(target_pct=1, stop_pct=1, horizon_candles=1),
        validation=policy(),
        similarity=SimilarityConfig(neighbors=10, max_distance=0.5, prior_strength=0.1),
    )
    # Perfectly separable synthetic events exercise the gate, not a claim about real price data.
    index = {
        "entries": [entry(i * 4, i % 2, i % 2) for i in range(100)],
        "data_hash": "synthetic",
    }
    for row in index["entries"]:
        row["blocks"]["context"] = [0]
    model = train(index, study, 1, 500)
    assert model["status"] == "APPROVED", model
    assert model == train(index, study, 1, 500)
    for fold in model["folds"]:
        assert (
            fold["train_end"]
            <= fold["calibration_start"]
            < fold["calibration_end"]
            <= fold["test_start"]
            < fold["test_end"]
        )
    query = entry(600, 1)
    query["blocks"]["context"] = [0]
    assert estimate(query, model, study, 600)["probability"] > 0.5
    assert estimate(entry(100, 1), model, study, 600)["probability"] is None
    assert (
        estimate(entry(600, 100), model, study, 600)["status"] == "OUT_OF_DISTRIBUTION"
    )
    study.outcome.target_pct = 2
    assert estimate(entry(600, 1), model, study, 600)["reasons"] == ["STUDY_CHANGED"]


def test_real_canonical_producer_causal_and_does_not_modify_operational_inputs():
    cfg = source()
    study = StudyConfig()
    raw = {}
    from app.schemas.mtf_rules import DURATIONS

    cutoff = 600 * 14400
    for tf in cfg.candle_limits:
        d = DURATIONS[tf]
        raw[tf] = [
            candle(cutoff - (600 - i) * d, 100 + 4 * math.sin(i / 4) + i * 0.01)
            for i in range(600)
        ]
    before = deepcopy(raw)
    hash_before = canonical_hash(cfg.engine_dump())
    index, result = analyze(raw, cfg, study, "5m", cutoff)
    assert index["query"] is not None and index["query"]["blocks"] is not None
    assert (
        result["estimate"]["probability"] is None
        and result["operational_effect"] is False
    )
    assert raw == before and canonical_hash(cfg.engine_dump()) == hash_before
    future = deepcopy(raw)
    for tf in raw:
        future[tf].append(candle(cutoff, 1000))
    assert build_index(future, cfg, study, "5m", cutoff) == build_index(
        raw, cfg, study, "5m", cutoff
    )


def test_ambiguity_resolved_only_with_complete_consistent_lower_timeframe():
    cfg = OutcomeConfig(target_pct=1, stop_pct=1, horizon_candles=1)
    current = {"end": 2, "candles": [candle(0)]}
    parent = [candle(2, 100, 102, 98, 100)]
    finer = [candle(2, 101, 102, 100, 100), candle(3, 100, 101, 98, 101)]
    assert outcome(current, parent, 2, cfg, 4)["state"] == "AMBIGUOUS"
    resolved = outcome(current, parent, 2, cfg, 4, {1: finer})
    assert resolved["state"] == "TARGET_FIRST" and resolved["resolution_seconds"] == 1
    assert outcome(current, parent, 2, cfg, 4, {1: finer[:1]})["state"] == "AMBIGUOUS"
    finer[-1]["close"] = 99
    assert outcome(current, parent, 2, cfg, 4, {1: finer})["state"] == "AMBIGUOUS"


def test_research_has_no_differential_effect_on_official_engine():
    from test_mtf_chart_engine import setup_frames
    from app.services.mtf_chart_engine import evaluate

    cfg = source()
    frames = setup_frames()
    before = deepcopy(frames)
    # Study parameters are deliberately incompatible with trading intent, and remain irrelevant.
    study = StudyConfig(
        enabled=True,
        outcome=OutcomeConfig(target_pct=50, stop_pct=50, horizon_candles=1),
    )
    result_before = evaluate("TEST_USDT", frames, cfg, 28800, 0.01, "UP")
    analyze({}, cfg, study, "5m", 28800)
    result_after = evaluate("TEST_USDT", frames, cfg, 28800, 0.01, "UP")
    assert result_after == result_before and frames == before


def test_dedicated_broker_cannot_share_operational_instance(monkeypatch):
    from app.mtf_patterns.runtime import broker_isolated

    for name in (
        "REDIS_URL",
        "CELERY_BROKER_URL",
        "MTF_LIVE_BROKER_URL",
        "MTF_CONTROL_BROKER_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://live:6379/0")
    monkeypatch.setenv("MTF_PATTERNS_BROKER_URL", "redis://live:6379/15")
    assert not broker_isolated()  # a different Redis database is not resource isolation
    monkeypatch.setenv("MTF_PATTERNS_BROKER_URL", "redis://research:6379/0")
    assert broker_isolated()


def test_directional_formation_does_not_confirm_opposite_breakout():
    cfg = DetectorConfig(families=["double_top"])
    rows = [candle(t, 102) for t in range(12)]
    ps = [point(2, 104, "H"), point(5, 100, "L"), point(8, 104, "H")]
    f = detect(rows, ps, 1, "5m", 1, cfg, 12)[0]
    assert f["known_at"] == 12
    opposite = advance(f, rows + [candle(12, 106)], 1, cfg, 13)
    assert opposite["state"] == "INVALIDATED" and opposite["confirmed_at"] is None
    assert opposite["events"][0]["kind"] == "OPPOSITE_BREAKOUT"


def test_terminal_formation_not_resurrected_by_research_snapshot():
    cfg = source()
    study = StudyConfig(detector=DetectorConfig(families=["range"]))
    rows = [candle(i * 300, 102) for i in range(14)]
    ps = [
        point(2 * 300, 104, "H"),
        point(5 * 300, 100, "L"),
        point(8 * 300, 104, "H"),
        point(11 * 300, 100, "L"),
    ]
    first = detect(rows, ps, 1, "5m", 300, study.detector, 4200)[0]
    first.update(
        state="INVALIDATED", events=[dict(kind="FALSE_BREAKOUT", at=4200, price=102)]
    )
    q = dict(start=0, end=4200, index=13, atr=1, pivots=ps, candles=rows, blocks=None)
    index = dict(entries=[q], query=q, coverage={}, issues=[], data_hash="fixture")
    _, result = analyze(
        {"5m": rows}, cfg, study, "5m", 4200, prior=[first], index=index
    )
    assert result["formations"][0]["id"] == first["id"]
    assert result["formations"][0]["state"] == "INVALIDATED"


def test_bootstrap_policy_rejects_degenerate_resampling():
    invalid = policy().model_dump()
    invalid["bootstrap_block_events"] = invalid["min_calibration"]
    with pytest.raises(ValidationError, match="BOOTSTRAP_REQUIRES_MULTIPLE_BLOCKS"):
        ValidationPolicy.model_validate(invalid)
