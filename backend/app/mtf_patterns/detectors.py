"""Causal, deterministic multi-candle formations and their closed-candle events."""

import math
import numpy as np
from app.services.profile_runtime_config import canonical_hash
from app.services.mtf_chart_engine import trend
from .config import VERSION


def _fit(points, origin, duration, atr):
    if len(points) < 2:
        return None
    x = np.array([(p["time"] - origin) / duration for p in points])
    y = np.array([p["price"] for p in points])
    if np.ptp(x) == 0:
        return None
    slope, intercept = np.polyfit(x, y, 1)
    return dict(
        slope=float(slope),
        intercept=float(intercept),
        error=float(np.sqrt(np.mean((y - (slope * x + intercept)) ** 2)) / atr),
        touches=len(points),
    )


def _price(line, time, origin, duration):
    return line["intercept"] + line["slope"] * (time - origin) / duration


def detect(candles, points, atr, timeframe, duration, cfg, cutoff):
    if not candles or not atr or not math.isfinite(atr) or atr <= 0:
        return []
    candles = [c for c in candles if c["time"] + duration <= cutoff]
    if not candles:
        return []
    origin = candles[0]["time"]
    end = candles[-1]["time"]
    points = [p for p in points if p["time"] >= origin and p["confirmed_at"] <= cutoff]
    hi = [p for p in points if p["kind"] == "H"]
    lo = [p for p in points if p["kind"] == "L"]
    result = []

    def emit(family, direction, anchors, upper, lower, evidence, *, structural=False):
        if family not in cfg.families or not anchors:
            return
        # ATR, fit quality and window selection are only available at this window close.
        # Earlier recognition is reconstructed by replaying earlier canonical windows.
        known = max(end + duration, max(p["confirmed_at"] for p in anchors))
        if known > cutoff:
            return
        ident = canonical_hash(
            [
                VERSION,
                family,
                timeframe,
                [(p["time"], p["kind"]) for p in anchors],
                cfg.model_dump(),
            ]
        )
        formation = dict(
            id=ident,
            family=family,
            direction=direction,
            confirmed_direction=direction if structural else None,
            timeframe=timeframe,
            detector_version=VERSION,
            config_hash=canonical_hash(cfg.model_dump()),
            start_at=min(p["time"] for p in anchors),
            end_at=origin,
            known_at=known,
            confirmed_at=known if structural else None,
            state="CONFIRMED" if structural else "FORMING",
            valid_until=known + cfg.validity_candles * duration,
            pivots=anchors,
            conditions=evidence,
            missing_conditions=[] if structural else ["CLOSED_BREAKOUT"],
            events=[],
            frozen=dict(
                upper=upper, lower=lower, origin=origin, atr=atr, structural=structural
            ),
            evaluated_until=known,
        )
        result.append(advance(formation, candles, duration, cfg, cutoff))

    upper = _fit(hi, origin, duration, atr)
    lower = _fit(lo, origin, duration, atr)
    if (
        upper
        and lower
        and min(upper["touches"], lower["touches"]) >= cfg.min_touches
        and max(upper["error"], lower["error"]) <= cfg.max_fit_error_atr
    ):
        slopes = [upper["slope"] / atr, lower["slope"] / atr]
        a, b = slopes
        positive_width = all(
            _price(upper, t, origin, duration) > _price(lower, t, origin, duration)
            for t in [origin, end]
        )
        if positive_width:
            evidence = {
                "upper_error_atr": upper["error"],
                "lower_error_atr": lower["error"],
                "upper_slope_atr": a,
                "lower_slope_atr": b,
                "touches": [len(hi), len(lo)],
            }
            direction = trend(points)
            if len(hi) >= 2 and len(lo) >= 2:
                emit(
                    "structure",
                    direction,
                    points,
                    upper,
                    lower,
                    evidence,
                    structural=True,
                )
            if max(abs(a), abs(b)) <= cfg.flat_slope_atr:
                emit("range", "NEUTRAL", points, upper, lower, evidence)
            elif abs(a - b) <= cfg.parallel_slope_atr:
                emit(
                    "channel",
                    "UP" if a + b > 0 else "DOWN",
                    points,
                    upper,
                    lower,
                    evidence,
                )
            elif a < b:
                if (
                    abs(a) <= cfg.flat_slope_atr
                    or abs(b) <= cfg.flat_slope_atr
                    or a < 0 < b
                ):
                    emit(
                        "triangle",
                        (
                            "UP"
                            if abs(a) <= cfg.flat_slope_atr
                            else "DOWN" if abs(b) <= cfg.flat_slope_atr else "NEUTRAL"
                        ),
                        points,
                        upper,
                        lower,
                        evidence,
                    )
                elif a * b > 0:
                    emit(
                        "wedge",
                        "DOWN" if a > 0 else "UP",
                        points,
                        upper,
                        lower,
                        evidence,
                    )
    split = min(len(candles) - 1, max(1, int(len(candles) * cfg.impulse_fraction)))
    impulse = (candles[split]["close"] - candles[0]["close"]) / atr
    after = [p for p in points if p["time"] >= candles[split]["time"]]
    fh = [p for p in after if p["kind"] == "H"]
    fl = [p for p in after if p["kind"] == "L"]
    fu = _fit(fh, origin, duration, atr)
    fd = _fit(fl, origin, duration, atr)
    if (
        abs(impulse) >= cfg.min_impulse_atr
        and fu
        and fd
        and min(len(fh), len(fl)) >= cfg.min_touches
        and max(fu["error"], fd["error"]) <= cfg.max_fit_error_atr
    ):
        direction = "UP" if impulse > 0 else "DOWN"
        segment = candles[split:]
        retracement = (
            (candles[split]["close"] - min(c["low"] for c in segment))
            if impulse > 0
            else (max(c["high"] for c in segment) - candles[split]["close"])
        ) / (abs(impulse) * atr)
        a, b = fu["slope"] / atr, fd["slope"] / atr
        if 0 <= retracement <= cfg.max_retracement and all(
            _price(fu, t, origin, duration) > _price(fd, t, origin, duration)
            for t in [candles[split]["time"], end]
        ):
            evidence = dict(
                impulse_atr=impulse,
                retracement=retracement,
                upper_error_atr=fu["error"],
                lower_error_atr=fd["error"],
            )
            if abs(a - b) <= cfg.parallel_slope_atr and (
                (a + b) <= cfg.flat_slope_atr
                if impulse > 0
                else (a + b) >= -cfg.flat_slope_atr
            ):
                emit("flag", direction, after, fu, fd, evidence)
            if a < 0 < b:
                emit("pennant", direction, after, fu, fd, evidence)
    for side, extrema, opposites in [("top", hi, lo), ("bottom", lo, hi)]:
        for count in (2, 3):
            ps = extrema[-count:]
            if len(ps) != count or any(
                (r["time"] - l["time"]) / duration < cfg.min_separation_candles
                for l, r in zip(ps, ps[1:])
            ):
                continue
            between = [
                [p for p in opposites if l["time"] < p["time"] < r["time"]]
                for l, r in zip(ps, ps[1:])
            ]
            if not all(between):
                continue
            neck = [
                (
                    min(group, key=lambda p: p["price"])
                    if side == "top"
                    else max(group, key=lambda p: p["price"])
                )
                for group in between
            ]
            nprice = sum(p["price"] for p in neck) / len(neck)
            prices = [p["price"] for p in ps]
            depth = (
                min(prices) - nprice if side == "top" else nprice - max(prices)
            ) / atr
            if depth < cfg.min_depth_atr:
                continue
            flat = dict(slope=0, intercept=sum(prices) / len(prices))
            nl = _fit(neck, origin, duration, atr) or dict(slope=0, intercept=nprice)
            bounds = (flat, nl) if side == "top" else (nl, flat)
            if max(prices) - min(prices) <= cfg.tolerance_atr * atr:
                emit(
                    ("double_" if count == 2 else "triple_") + side,
                    "DOWN" if side == "top" else "UP",
                    ps + neck,
                    *bounds,
                    dict(
                        depth_atr=depth,
                        extrema_spread_atr=(max(prices) - min(prices)) / atr,
                    )
                )
            if count == 3:
                head = (
                    (prices[1] - max(prices[0], prices[2])) / atr
                    if side == "top"
                    else (min(prices[0], prices[2]) - prices[1]) / atr
                )
                left = ps[1]["time"] - ps[0]["time"]
                right = ps[2]["time"] - ps[1]["time"]
                if (
                    head >= cfg.min_depth_atr
                    and abs(prices[0] - prices[2]) <= cfg.tolerance_atr * atr
                    and abs(left - right) / max(left, right)
                    <= cfg.max_shoulder_asymmetry
                ):
                    emit(
                        "head_shoulders" if side == "top" else "inverse_head_shoulders",
                        "DOWN" if side == "top" else "UP",
                        ps + neck,
                        *bounds,
                        dict(
                            head_depth_atr=head,
                            shoulder_error_atr=abs(prices[0] - prices[2]) / atr,
                        )
                    )
    return sorted(
        result,
        key=lambda r: (r["state"] != "CONFIRMED", -r["known_at"], r["family"], r["id"]),
    )[: cfg.max_formations]


def advance(formation, candles, duration, cfg, cutoff):
    """Advance frozen boundaries, never refit an existing occurrence with future pivots."""
    from copy import deepcopy

    f = deepcopy(formation)
    bounds = f["frozen"]
    origin = bounds["origin"]
    atr = bounds["atr"]
    upper, lower = bounds["upper"], bounds["lower"]
    events = f["events"]
    eligible = [
        c
        for c in candles
        if c.get("is_closed", True)
        and c["time"] >= f["evaluated_until"]
        and c["time"] + duration <= cutoff
    ]
    f["coverage"] = "COMPLETE"
    for c in eligible:
        if f["state"] in ("INVALIDATED", "EXPIRED"):
            break
        if c["time"] >= f["valid_until"]:
            break
        # Unknown intervening bars must not silently confirm or invalidate a formation.
        if c["time"] != f["evaluated_until"]:
            f["coverage"] = "GAP"
            break
        up = _price(upper, c["time"], origin, duration)
        down = _price(lower, c["time"], origin, duration)
        closed = c["time"] + duration
        f["evaluated_until"] = closed
        f["end_at"] = c["time"]
        if up < down:
            f["state"] = "EXPIRED"
            break
        direction = f["confirmed_direction"]
        confirmed = f["confirmed_at"]
        if bounds["structural"]:
            invalid = (
                direction == "UP" and c["close"] < down - cfg.confirmation_atr * atr
            ) or (direction == "DOWN" and c["close"] > up + cfg.confirmation_atr * atr)
            if invalid:
                f["state"] = "INVALIDATED"
                events.append(dict(kind="INVALIDATION", at=closed, price=c["close"]))
                break
            boundary = down if direction == "UP" else up
            if (
                direction in ("UP", "DOWN")
                and abs(c["close"] - boundary) <= cfg.tolerance_atr * atr
                and not any(e["kind"] == "PULLBACK" for e in events)
            ):
                events.append(
                    dict(
                        kind="PULLBACK",
                        at=closed,
                        price=c["close"],
                        reference="STRUCTURAL_BOUNDARY",
                    )
                )
        elif confirmed is None:
            side = (
                "UP"
                if c["close"] > up + cfg.confirmation_atr * atr
                else "DOWN" if c["close"] < down - cfg.confirmation_atr * atr else None
            )
            if side:
                directional = f["family"] in (
                    "flag",
                    "pennant",
                    "wedge",
                    "double_top",
                    "double_bottom",
                    "triple_top",
                    "triple_bottom",
                    "head_shoulders",
                    "inverse_head_shoulders",
                    "triangle",
                ) and f["direction"] in ("UP", "DOWN")
                if directional and side != f["direction"]:
                    f["state"] = "INVALIDATED"
                    events.append(
                        dict(
                            kind="OPPOSITE_BREAKOUT",
                            at=closed,
                            price=c["close"],
                            direction=side,
                        )
                    )
                    break
                f.update(
                    confirmed_at=closed,
                    confirmed_direction=side,
                    state="CONFIRMED",
                    missing_conditions=[],
                )
                events.append(
                    dict(kind="BREAKOUT", at=closed, price=c["close"], direction=side)
                )
        else:
            age = (closed - confirmed) / duration
            boundary = up if direction == "UP" else down
            inside = (
                c["close"] < boundary - cfg.confirmation_atr * atr
                if direction == "UP"
                else c["close"] > boundary + cfg.confirmation_atr * atr
            )
            opposite = (
                c["close"] < down - cfg.confirmation_atr * atr
                if direction == "UP"
                else c["close"] > up + cfg.confirmation_atr * atr
            )
            if opposite or (inside and age <= cfg.event_window_candles):
                f["state"] = "INVALIDATED"
                events.append(
                    dict(
                        kind=(
                            "FALSE_BREAKOUT"
                            if age <= cfg.event_window_candles
                            else "INVALIDATION"
                        ),
                        at=closed,
                        price=c["close"],
                    )
                )
                break
            touched = (
                c["low"] <= boundary + cfg.tolerance_atr * atr
                and c["high"] >= boundary - cfg.tolerance_atr * atr
            )
            recovered = (
                c["close"] >= boundary if direction == "UP" else c["close"] <= boundary
            )
            if (
                touched
                and recovered
                and age <= cfg.event_window_candles
                and not any(e["kind"] == "RETEST" for e in events)
            ):
                events.append(
                    dict(
                        kind="RETEST",
                        at=closed,
                        price=c["close"],
                        reference="FORMATION_BOUNDARY",
                    )
                )
    if f["state"] != "INVALIDATED" and cutoff >= f["valid_until"]:
        f["state"] = "EXPIRED"
    end = min(
        max(
            (c["time"] for c in candles if c["time"] + duration <= cutoff),
            default=origin,
        ),
        f["valid_until"] - duration,
    )
    f["geometry"] = {
        "lines": [
            {
                "role": role,
                "points": [
                    {"time": t, "price": _price(line, t, origin, duration)}
                    for t in [origin, max(origin, end)]
                ],
            }
            for role, line in [("upper", upper), ("lower", lower)]
        ]
    }
    return f
