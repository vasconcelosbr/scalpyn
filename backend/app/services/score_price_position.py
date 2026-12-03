"""Keep the score's fixed price-position series separate from profile candles."""
from datetime import datetime, timezone
import math

from .price_position import PRICE_POSITION_DISTANCE_KEYS, PRICE_POSITION_TIMEFRAME
from .profile_runtime_config import canonical_hash
from ..utils.indicator_merge import MICROSTRUCTURE_STALE_SECONDS


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def select_price_position(candidate, *, now, market_type, row_market_type=None):
    """Validate the newest observation; never resurrect an older valid value."""
    metadata = {"timeframe": PRICE_POSITION_TIMEFRAME, "scheduler_group": "microstructure"}
    if candidate is None:
        return None, {**metadata, "unavailable_reason": "SOURCE_NOT_AVAILABLE"}
    envelope = dict(candidate.get("envelope") or {})
    metadata.update({key: envelope.get(key) for key in (
        "source_timestamp", "computed_at", "source_provider", "producer_version",
        "sample_count", "period", "parameters", "base_close", "reference_value",
    ) if key in envelope})
    expected_hash = envelope.pop("envelope_hash", None)
    # SCORE_EXACT_ROW_PROVENANCE: the on-demand scheduler stores identity
    # in the indexed row columns, while compute_5m also embeds it in JSON.
    # Only the exact-series provider may supply the row's market identity.
    # Verify the original envelope before resolving missing row metadata.
    if (not expected_hash or expected_hash != canonical_hash(envelope)
            or envelope.get("timeframe", candidate.get("timeframe")) != PRICE_POSITION_TIMEFRAME
            or envelope.get("market_type", row_market_type) != market_type
            or envelope.get("scheduler_group", candidate.get("group")) != "microstructure"
            or envelope.get("candle_closed") is not True):
        return None, {**metadata, "unavailable_reason": "SOURCE_IDENTITY_INVALID"}
    if "computed_at" not in envelope:
        row_computed_at = _utc(candidate.get("computed_at"))
        metadata["computed_at"] = row_computed_at.isoformat() if row_computed_at else None
        metadata["identity_source"] = "exact_series_row"
    source_at = _utc(envelope.get("source_timestamp"))
    available_at = _utc(envelope.get("available_at") or envelope.get("computed_at")
                        or candidate.get("available_at"))
    if source_at is None or available_at is None or source_at > now or available_at > now:
        return None, {**metadata, "unavailable_reason": "SOURCE_TIME_INVALID"}
    if candidate.get("stale") or (now - source_at).total_seconds() > MICROSTRUCTURE_STALE_SECONDS:
        return None, {**metadata, "unavailable_reason": "SOURCE_STALE"}
    value = envelope.get("value")
    if (envelope.get("status") not in {"VALID", "DEGRADED"}
            or isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value)):
        return None, {**metadata, "unavailable_reason": "SOURCE_VALUE_UNAVAILABLE"}
    return value, metadata


async def prepare_price_position_score_inputs(db, assets):
    # SCORE_FIXED_PRICE_POSITION: an M15/H1 profile must not erase M5 distances
    # or replace them with similarly named values from another candle series.
    if db is None or not assets:
        return assets
    from .indicators_provider import get_timeframe_indicators

    prepared = []
    pending = {"spot": [], "futures": []}
    for asset in assets:
        wanted = PRICE_POSITION_DISTANCE_KEYS.intersection(asset.get("indicators") or {})
        if not wanted:
            prepared.append(asset)
            continue
        copy = {**asset, "indicators": dict(asset.get("indicators") or {}),
                "_score_indicator_metadata": dict(asset.get("_score_indicator_metadata") or {})}
        prepared.append(copy)
        market_type = "futures" if asset.get("is_futures") else "spot"
        pending[market_type].append((copy, wanted))
    now = datetime.now(timezone.utc)
    for market_type, items in pending.items():
        if not items:
            continue
        sources = await get_timeframe_indicators(
            db, sorted({a["symbol"] for a, _ in items}), timeframe=PRICE_POSITION_TIMEFRAME,
            market_type=market_type, groups=["microstructure"], now=now,
        )
        for asset, wanted in items:
            candidates = getattr(sources.get(asset["symbol"]), "candidates", [])
            for key in wanted:
                matches = [c for c in candidates if c.get("indicator") == key
                           and c.get("timeframe") == PRICE_POSITION_TIMEFRAME
                           and (c.get("scheduler_group") or c.get("group")) == "microstructure"]
                latest = max(matches, key=lambda c: _utc(c.get("computed_at")) or datetime.min.replace(tzinfo=timezone.utc)) if matches else None
                value, metadata = select_price_position(
                    latest, now=now, market_type=market_type, row_market_type=market_type,
                )
                asset["indicators"][key] = asset[key] = value
                asset["_score_indicator_metadata"][key] = metadata
    return prepared
