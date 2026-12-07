"""Price study, not a fill or net-profit simulation."""

from bisect import bisect_left
import math


def refine(candle, duration, target, stop, finer):
    for step, rows in sorted((finer or {}).items()):
        if step >= duration or duration % step:
            continue
        times = [c["time"] for c in rows]
        start = bisect_left(times, candle["time"])
        part = rows[start : start + duration // step]
        if len(part) != duration // step or any(
            c["time"] != candle["time"] + i * step or not c.get("is_closed")
            for i, c in enumerate(part)
        ):
            continue
        aggregate = [
            part[0]["open"],
            max(c["high"] for c in part),
            min(c["low"] for c in part),
            part[-1]["close"],
        ]
        if not all(
            math.isclose(a, candle[k], rel_tol=1e-9, abs_tol=0)
            for a, k in zip(aggregate, ("open", "high", "low", "close"))
        ):
            continue
        for c in part:
            state = barrier(c, target, stop)
            if state != "TIMEOUT":
                return state, step, c["time"] + step
    return "AMBIGUOUS", duration, candle["time"] + duration


def barrier(c, target, stop):
    if c["open"] >= target:
        return "TARGET_FIRST"
    if c["open"] <= stop:
        return "STOP_FIRST"
    if c["high"] >= target and c["low"] <= stop:
        return "AMBIGUOUS"
    if c["high"] >= target:
        return "TARGET_FIRST"
    if c["low"] <= stop:
        return "STOP_FIRST"
    return "TIMEOUT"


def outcome(entry, candles, duration, contract, cutoff, finer=None):
    if contract is None:
        return dict(state="UNCONFIGURED", success=None)
    horizon = contract.candles_for(duration)
    if horizon is None:
        return dict(state="UNSUPPORTED_HORIZON", success=None)
    reference = entry["candles"][-1]["close"]
    target = reference * (1 + contract.target_pct / 100)
    stop = reference * (1 - contract.stop_pct / 100)
    starts = [c["time"] for c in candles]
    start = bisect_left(starts, entry["end"])
    future = candles[start : start + horizon]
    end = entry["end"] + horizon * duration
    base = dict(
        reference=reference,
        target=target,
        stop=stop,
        end=end,
        reference_at=entry["end"],
        costs_included=False,
        ambiguity_policy=contract.ambiguity_policy,
    )
    if (
        end > cutoff
        or len(future) != horizon
        or any(
            c["time"] != entry["end"] + j * duration or not c.get("is_closed")
            for j, c in enumerate(future)
        )
    ):
        return dict(base, state="INCOMPLETE", success=None)
    state = "TIMEOUT"
    hit_at = None
    granularity = duration
    for c in future:
        state = barrier(c, target, stop)
        if state == "AMBIGUOUS":
            state, granularity, hit_at = refine(c, duration, target, stop, finer)
        if state != "TIMEOUT":
            if hit_at is None:
                hit_at = c["time"] + duration
            break
    return dict(
        base,
        state=state,
        success=int(state == "TARGET_FIRST"),
        resolved_at=hit_at,
        resolution_seconds=granularity,
        return_pct=(future[-1]["close"] / reference - 1) * 100,
        mfe_pct=(max(c["high"] for c in future) / reference - 1) * 100,
        mae_pct=(min(c["low"] for c in future) / reference - 1) * 100,
    )
