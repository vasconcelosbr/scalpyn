"""Exact bounded neighbor search. Future outcomes are never ranking features."""

import math
from collections import Counter
import numpy as np


def fit_scaler(entries):
    valid = [e for e in entries if e.get("blocks")]
    if not valid:
        return None
    result = {}
    for block in valid[0]["blocks"]:
        x = np.array([e["blocks"][block] for e in valid], dtype=float)
        if not np.isfinite(x).all():
            raise ValueError("NON_FINITE_FEATURE")
        scale = np.std(x, axis=0)
        scale[scale == 0] = 1
        result[block] = dict(mean=np.mean(x, axis=0).tolist(), scale=scale.tolist())
    return result


def distance(a, b, scaler, config):
    contributions = {}
    for key, weight in config.weights.items():
        if not weight:
            continue
        delta = (
            np.asarray(a["blocks"][key]) - np.asarray(b["blocks"][key])
        ) / np.asarray(scaler[key]["scale"])
        contributions[key] = float(np.mean(delta**2))
    total = math.sqrt(
        sum(contributions[k] * config.weights[k] for k in contributions)
        / sum(config.weights.values())
    )
    return total, contributions


def neighbors(query, entries, scaler, config, *, labeled=False):
    if not query or not query.get("blocks") or not scaler:
        return []
    ranked = []
    for entry in entries:
        # Matching and label horizon must both precede the query window.
        occupied_end = entry.get("outcome", {}).get("end", entry["end"])
        if not entry.get("blocks") or occupied_end > query["start"]:
            continue
        if labeled and entry.get("outcome", {}).get("success") is None:
            continue
        value, parts = distance(query, entry, scaler, config)
        if value <= config.max_distance:
            ranked.append((value, entry["start"], entry, parts))
    selected = []
    for value, _, entry, parts in sorted(ranked, key=lambda x: (x[0], x[1])):
        occupied_end = entry.get("outcome", {}).get("end", entry["end"])
        if any(
            entry["start"] < m["occupied_end"] and m["start"] < occupied_end
            for m in selected
        ):
            continue
        selected.append(
            dict(
                entry=entry,
                start=entry["start"],
                occupied_end=occupied_end,
                distance=value,
                contributions=parts,
                weight=math.exp(-value / config.distance_scale),
            )
        )
        if len(selected) >= config.neighbors:
            break
    return selected


def historical(matches):
    outcomes = [
        m for m in matches if m["entry"].get("outcome", {}).get("success") is not None
    ]
    weights = [m["weight"] for m in outcomes]
    denominator = sum(weights)
    counts = Counter(
        m["entry"].get("outcome", {}).get("state", "UNCONFIGURED") for m in matches
    )
    numerator = sum(m["weight"] * m["entry"]["outcome"]["success"] for m in outcomes)
    return dict(
        numerator=sum(m["entry"]["outcome"]["success"] for m in outcomes),
        denominator=len(outcomes),
        class_counts=dict(counts),
        frequency=(
            (sum(m["entry"]["outcome"]["success"] for m in outcomes) / len(outcomes))
            if outcomes
            else None
        ),
        weighted_frequency=numerator / denominator if denominator else None,
        effective_n=denominator**2 / sum(w * w for w in weights) if weights else 0,
        weighting="EXPONENTIAL_DISTANCE",
        ambiguity_policy="CONSERVATIVE_NOT_SUCCESS",
        optimistic_ambiguity_frequency=(
            (
                sum(m["entry"]["outcome"]["success"] for m in outcomes)
                + counts.get("AMBIGUOUS", 0)
            )
            / len(outcomes)
            if outcomes
            else None
        ),
    )


def predict(query, entries, scaler, config):
    candidates = [
        e
        for e in entries
        if e.get("blocks")
        and e.get("outcome", {}).get("success") is not None
        and e["outcome"]["end"] <= query["start"]
    ]
    # Baseline is also event-deduplicated in chronological order.
    independent = []
    for e in sorted(candidates, key=lambda x: x["start"]):
        if not independent or e["start"] >= independent[-1]["outcome"]["end"]:
            independent.append(e)
    if not independent:
        return None, 0, 0
    base = sum(e["outcome"]["success"] for e in independent) / len(independent)
    selected = neighbors(query, candidates, scaler, config, labeled=True)
    stats = historical(selected)
    if not selected:
        return None, base, 0
    mass = sum(m["weight"] for m in selected)
    raw = (
        sum(m["weight"] * m["entry"]["outcome"]["success"] for m in selected)
        + config.prior_strength * base
    ) / (mass + config.prior_strength)
    return raw, base, stats["effective_n"]
