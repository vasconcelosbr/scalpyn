"""Reproducible local synthetic workload; never a market probability validation."""

import argparse
import json
import math
from pathlib import Path
import time
from app.schemas.mtf_chart import MTFChartConfig, experimental_preset
from app.schemas.mtf_rules import DURATIONS
from app.services.mtf_config_contract import complete_config
from app.services.mtf_chart_v3 import calculate_frames
from app.services.mtf_chart_engine import evaluate, iso
from app.services.profile_runtime_config import canonical_hash
from app.mtf_patterns.config import StudyConfig, OutcomeConfig
from app.mtf_patterns.features import indicator_sample
from app.mtf_patterns.service import analyze


def run(rows, windows, output):
    cfg = MTFChartConfig.model_validate(
        complete_config(
            experimental_preset(),
            {
                "atr": {"enabled": True, "period": 14},
                "ema": {"enabled": True, "periods": [9, 21]},
            },
        )
    )
    study = StudyConfig(
        enabled=True, outcome=OutcomeConfig(target_pct=1, stop_pct=1, horizon_candles=4)
    )
    study.processing.max_windows = windows
    now = int(time.time())
    cutoff = now // 300 * 300
    raw = {}
    for tf in cfg.candle_limits:
        d = DURATIONS[tf]
        end = cutoff // d * d
        raw[tf] = [
            dict(
                time=end - (rows - i) * d,
                open=100 + 4 * math.sin(i / 4) + i * 0.01,
                high=100.3 + 4 * math.sin(i / 4) + i * 0.01,
                low=99.7 + 4 * math.sin(i / 4) + i * 0.01,
                close=100 + 4 * math.sin(i / 4) + i * 0.01,
                volume=10 + math.sin(i),
                is_closed=True,
            )
            for i in range(rows)
        ]
    frames, series, errors = calculate_frames(raw, cfg, cutoff)

    def official():
        return evaluate("BTC_USDT", frames, cfg, cutoff, 0.01, "UP", rule_series=series)

    before = official()
    before["unavailable_profile_indicators"] = []
    before["observed_at_utc"] = iso(now)
    samples = {}
    for mode in ("cold", "warm"):
        if mode == "cold":
            indicator_sample.cache_clear()
        start = time.perf_counter()
        index, result = analyze(raw, cfg, study, "5m", now)
        samples[mode] = time.perf_counter() - start
    start = time.perf_counter()
    analyze(raw, cfg, study, "5m", now, index=index)
    samples["persisted_index_reuse"] = time.perf_counter() - start
    start = time.perf_counter()
    for _ in range(100):
        after = official()
        after["unavailable_profile_indicators"] = []
        after["observed_at_utc"] = iso(now)
    samples["official_100_evaluations"] = time.perf_counter() - start
    assert before == after
    report = dict(
        provenance="SYNTHETIC_LOCAL_BENCHMARK_NOT_PRODUCTION",
        rows_per_tf=rows,
        max_windows=windows,
        timings_seconds=samples,
        cache=indicator_sample.cache_info()._asdict(),
        coverage=index["coverage"],
        official_unchanged=before == after,
        official_hash=canonical_hash(before),
        indicator_errors=errors,
    )
    result.update(
        snapshot_id="fixture",
        identity=dict(symbol="BTC_USDT", timeframe="5m", as_of=now, closed_at=cutoff),
        study_hash=canonical_hash(study.model_dump()),
        source_hash=canonical_hash(cfg.engine_dump()),
    )
    config = cfg.model_dump()
    config["live_processing"]["progressive_ui"] = False
    # UI fixtures are local-only, while their analysis is produced by the real pure pipeline.
    fixture = dict(
        bootstrap=dict(
            config=config,
            preset=config,
            watchlists=[
                dict(id="l3-consolidated", name="Teste local · dados sintéticos")
            ],
            profiles=[],
            preferences=dict(last_timeframe="5m"),
        ),
        chart=dict(
            symbol="BTC_USDT",
            frames={
                tf: {
                    **frame,
                    "candles": [
                        {**c, "closed": c.get("is_closed") is True}
                        for c in frame["candles"]
                    ],
                }
                for tf, frame in frames.items()
            },
            analysis=before,
            as_of=iso(now),
            profile=None,
            price_format=dict(precision=4, min_move=0.0001),
            cursor=None,
            transport="full",
        ),
        study_bootstrap=dict(
            config=study.model_dump(),
            preset=StudyConfig().model_dump(),
            schema=StudyConfig.model_json_schema(),
            capabilities=dict(ready=True, reason=None),
        ),
        snapshot=result,
    )
    Path(output).write_text(json.dumps(report, indent=2))
    Path(output + ".fixture.json").write_text(json.dumps(fixture))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=1200)
    parser.add_argument("--windows", type=int, default=100)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    run(args.rows, args.windows, args.output)
