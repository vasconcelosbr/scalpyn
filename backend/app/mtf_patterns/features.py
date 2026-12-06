"""Bounded feature index from canonical indicator producers and confirmed pivots."""

from bisect import bisect_right
from collections import Counter
import math
import json
import os
from functools import lru_cache
import numpy as np
from app.schemas.mtf_rules import DURATIONS
from app.services.mtf_chart_engine import indicator_history, pivots, trend
from app.services.profile_runtime_config import canonical_hash


def segments_complete(rows, start, end, duration):
    part = rows[start : end + 1]
    return (
        start >= 0
        and bool(part)
        and all(b["time"] - a["time"] == duration for a, b in zip(part, part[1:]))
    )


def clean_series(rows, duration, cutoff):
    eligible = [
        c for c in rows if c.get("is_closed") is True and c["time"] + duration <= cutoff
    ]
    counts = Counter(c["time"] for c in eligible)
    return sorted(
        [
            c
            for c in eligible
            if counts[c["time"]] == 1
            and all(
                math.isfinite(c[k]) for k in ("open", "high", "low", "close", "volume")
            )
            and 0
            < c["low"]
            <= min(c["open"], c["close"])
            <= max(c["open"], c["close"])
            <= c["high"]
            and c["volume"] >= 0
        ],
        key=lambda c: c["time"],
    )


def causal_pivots(data, tf, mtf):
    # A gap breaks continuity; never confirm a pivot using the other side of it.
    groups = []
    for c in data:
        if not groups or c["time"] - groups[-1][-1]["time"] != DURATIONS[tf]:
            groups.append([])
        groups[-1].append(c)
    return [p for group in groups for p in pivots(group, tf, mtf)]


def normalized_indicator(instance, value, close):
    if instance.family in ("ema", "sma", "vwap") or instance.output in (
        "bb_upper",
        "bb_middle",
        "bb_lower",
    ):
        return value / close - 1
    if instance.family == "atr" or instance.output in (
        "macd",
        "macd_signal_line",
        "macd_histogram",
        "macd_histogram_slope",
    ):
        return value / close
    return value


@lru_cache(maxsize=int(os.environ.get("MTF_PATTERNS_FEATURE_CACHE_ENTRIES", "2048")))
def indicator_sample(serialized_rows, serialized_config, family, window):
    rows = json.loads(serialized_rows)
    config = json.loads(serialized_config)
    values = indicator_history(
        rows,
        config,
        {family},
        window=window,
        epoch_seconds=True,
        sample_times={rows[-1]["time"]},
    )
    return {
        key: float(points[-1]["value"])
        for key, points in values.items()
        if points
        and points[-1].get("value") is not None
        and np.isfinite(points[-1]["value"])
    }


def build_index(raw, mtf, study, tf, cutoff):
    original_counts = {
        key: sum(
            c.get("is_closed") is True and c["time"] + DURATIONS[key] <= cutoff
            for c in value
        )
        for key, value in raw.items()
    }
    raw = {
        key: clean_series(value, DURATIONS[key], cutoff) for key, value in raw.items()
    }
    duration = DURATIONS[tf]
    window = study.timeframes[tf].candles
    rows = [
        c
        for c in raw.get(tf, [])
        if c["time"] + duration <= cutoff and c.get("is_closed") is True
    ]
    contexts = list(
        dict.fromkeys(mtf.stage(k) for k in ("structure", "zone", "trigger"))
    )
    required = list(dict.fromkeys([tf] + contexts))
    series = {}
    points = {}
    issues = []
    query_index = len(rows) - 1
    indices = list(range(window - 1, len(rows), study.processing.stride_candles))
    if query_index >= window - 1 and query_index not in indices:
        indices.append(query_index)
    indices = indices[-study.processing.max_windows :]
    cutoffs = [rows[i]["time"] + duration for i in indices]
    for frame_tf in required:
        data = [
            c
            for c in raw.get(frame_tf, [])
            if c["time"] + DURATIONS[frame_tf] <= cutoff and c.get("is_closed") is True
        ]
        raw[frame_tf] = data
        points[frame_tf] = causal_pivots(data, frame_tf, mtf) if data else []
        if not mtf.indicators or not mtf.frame_atr or frame_tf not in mtf.frame_atr:
            issues.append("CANONICAL_INDICATOR_CONFIG_REQUIRED:" + frame_tf)
            continue
        times = [c["time"] + DURATIONS[frame_tf] for c in data]
        positions = {bisect_right(times, c) - 1 for c in cutoffs}
        positions.discard(-1)
        series[frame_tf] = {}
        for key, instance in sorted(mtf.indicators.items()):
            if not instance.enabled or instance.timeframe != frame_tf:
                continue
            requested = {
                data[i]["time"]
                for i in positions
                if i + 1 >= instance.sample_window
                and segments_complete(
                    data, i + 1 - instance.sample_window, i, DURATIONS[frame_tf]
                )
            }
            if not requested:
                series[frame_tf][key] = {}
                continue
            config = {instance.family: {"enabled": True, **instance.parameters}}
            if instance.family == "rsi":
                config["rsi"]["periods"] = [instance.parameters["period"]]
            values = {}
            for i in sorted(positions):
                if data[i]["time"] not in requested:
                    continue
                window_rows = [
                    {
                        k: c[k]
                        for k in ("time", "open", "high", "low", "close", "volume")
                    }
                    for c in data[i + 1 - instance.sample_window : i + 1]
                ]
                sample = indicator_sample(
                    json.dumps(window_rows, sort_keys=True),
                    json.dumps(config, sort_keys=True),
                    instance.family,
                    instance.sample_window,
                )
                if instance.output in sample:
                    values[data[i]["time"]] = sample[instance.output]
            series[frame_tf][key] = values
    entries = []
    skipped = 0
    for i in indices:
        end = rows[i]["time"] + duration
        part = rows[i - window + 1 : i + 1]
        if not segments_complete(rows, i - window + 1, i, duration):
            skipped += 1
            continue
        atr_key = (mtf.frame_atr or {}).get(tf)
        atr = series.get(tf, {}).get(atr_key, {}).get(rows[i]["time"])
        known = [
            p
            for p in points.get(tf, [])
            if p["confirmed_at"] <= end and p["time"] >= part[0]["time"]
        ]
        item = dict(
            start=part[0]["time"],
            end=end,
            index=i,
            atr=atr,
            pivots=known,
            candles=part,
            blocks=None,
        )
        if not atr or atr <= 0:
            entries.append(item)
            continue
        ref = part[0]["close"]
        avg_volume = np.mean([c["volume"] for c in part])
        if avg_volume <= 0:
            entries.append(item)
            continue
        geometry = (
            np.array(
                [
                    [(c[k] - ref) / atr for k in ("open", "high", "low", "close")]
                    for c in part
                ]
            )
            .ravel()
            .tolist()
        )
        volume = [c["volume"] / avg_volume for c in part]
        indicators = []
        context = []
        missing = False
        for frame_tf in required:
            data = raw.get(frame_tf, [])
            pos = bisect_right([c["time"] + DURATIONS[frame_tf] for c in data], end) - 1
            if pos < 0:
                missing = True
                break
            c = data[pos]
            if (
                end - (c["time"] + DURATIONS[frame_tf])
                >= DURATIONS[frame_tf] * mtf.stale_tf_multiplier
            ):
                missing = True
                break
            vals = []
            for key, instance in sorted(mtf.indicators.items()):
                if not instance.enabled or instance.timeframe != frame_tf:
                    continue
                value = series.get(frame_tf, {}).get(key, {}).get(c["time"])
                if value is None:
                    missing = True
                    break
                value = normalized_indicator(instance, value, c["close"])
                vals.append(value)
            if missing:
                break
            if frame_tf == tf:
                indicators = vals
            if frame_tf in contexts:
                segment_start = pos
                while (
                    segment_start > 0
                    and data[segment_start]["time"] - data[segment_start - 1]["time"]
                    == DURATIONS[frame_tf]
                ):
                    segment_start -= 1
                ps = [
                    p
                    for p in points[frame_tf]
                    if p["confirmed_at"] <= end
                    and p["time"]
                    >= data[max(segment_start, pos + 1 - mtf.candle_limits[frame_tf])][
                        "time"
                    ]
                ]
                if (
                    sum(p["kind"] == "H" for p in ps) < 2
                    or sum(p["kind"] == "L" for p in ps) < 2
                ):
                    missing = True
                    break
                context.append({"UP": 1, "DOWN": -1, "RANGE": 0}[trend(ps)])
        if not missing and indicators:
            item["blocks"] = dict(
                geometry=geometry, volume=volume, indicators=indicators, context=context
            )
        entries.append(item)
    return dict(
        entries=entries,
        query=next((x for x in reversed(entries) if x["index"] == query_index), None),
        coverage={
            "requested_start": cutoff - study.timeframes[tf].lookback_days * 86400,
            "first_candle": rows[0]["time"] if rows else None,
            "last_closed_at": rows[-1]["time"] + duration if rows else None,
            "first_window_at": entries[0]["start"] if entries else None,
            "last_window_at": entries[-1]["end"] if entries else None,
            "frames": {
                key: {
                    "rows": len(value),
                    "rejected_rows": original_counts.get(key, 0) - len(value),
                    "first": value[0]["time"] if value else None,
                    "last_closed_at": (
                        value[-1]["time"] + DURATIONS[key] if value else None
                    ),
                    "gaps": sum(
                        b["time"] - a["time"] != DURATIONS[key]
                        for a, b in zip(value, value[1:])
                    ),
                }
                for key, value in raw.items()
            },
            "rows": len(rows),
            "windows": len(entries),
            "gap_windows": skipped,
            "usable_windows": sum(x["blocks"] is not None for x in entries),
            "bounded": len(rows) >= study.processing.max_candles,
            "provenance": "RETROSPECTIVE_CLOSED_OHLCV",
        },
        issues=issues,
        data_hash=canonical_hash(raw),
    )
