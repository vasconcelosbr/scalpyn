"""Resolve governed block inputs independently, without cross-timeframe fallback."""
from typing import Any, Mapping, Optional


def pinned_ohlcv_scheduler_group(runtime_policy: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The OHLCV ``scheduler_group`` the L3 v3 resolver pins for this profile.

    Same gate as ``materialize_runtime_profile_contract``: only an enabled,
    allowlisted resolver pins a group; otherwise None (no pin).
    """
    resolver = (runtime_policy or {}).get("l3_v3_provenance_resolver") or {}
    profile_id = (runtime_policy or {}).get("profile_id")
    if not resolver.get("enabled") or profile_id is None:
        return None
    if str(profile_id) not in {str(item) for item in resolver.get("profile_allowlist") or []}:
        return None
    return ((resolver.get("source_policies") or {}).get("ohlcv") or {}).get("scheduler_group")


def in_scheduler_group(candidate: dict, group: Optional[str]) -> bool:
    """Whether an OHLCV candidate survives a pinned ``scheduler_group``.

    The pin picks one of the two scheduled cadences that write the same
    series (compute_5m vs compute_structural_5m). A request-bound series
    (e.g. RSI 6 from closed 1m candles) has a single producer and no rival
    cadence, so the pin does not apply to it.
    """
    if not group or candidate.get("request_bound"):
        return True
    return (candidate.get("scheduler_group") or candidate.get("group")) == group


def block_condition_data(condition: dict, asset: dict, *, scheduler_group: Optional[str] = None) -> dict:
    # Legacy rules keep their existing compatibility path. Editor-authored
    # identities explicitly declare both source and timeframe.
    references = (
        list((condition.get("resolved_operands") or {}).values())
        if condition.get("type") == "comparison" else [condition]
    )
    data = {**(asset.get("indicators") or {}), **asset}
    candidates = list(getattr(asset.get("_merged_indicators"), "candidates", []) or [])
    candidates.extend(asset.get("_block_ohlcv_candidates") or [])
    if asset.get('_configured_exhaustion_candidate'):
        candidates=[c for c in candidates if c.get('indicator')!='entry_exhaustion_score']+[asset['_configured_exhaustion_candidate']]
    diagnostics = []
    for reference in references:
        # PROFILE_BLOCK_LIVE_IDENTITIES: editor-authored rules consume their
        # declared producer, never a similarly named flat/candle fallback.
        indicator = reference.get("indicator") or reference.get("field")
        if ((indicator == "liquidity_score" and reference.get("provider_policy_id") == "spot_decision_context_v1")
                or (indicator == "orderbook_depth_usdt" and reference.get("provider_policy_id") == "observed_order_book_v1")):
            from datetime import datetime, timezone
            from .l3_authorization_contract_v3 import build_feature_registry, _evaluate_reference
            registry = build_feature_registry(asset, evaluated_at=datetime.now(timezone.utc))
            scope = (registry[0].get("market_scope") if registry else None) or asset.get("_l3_market_scope") or {}
            result = _evaluate_reference(reference, registry, scope, required=True)
            evidence = result.get("resolved_feature") or {}
            reason = None if result["status"] == "RESOLVED" else (
                "indicator_stale" if any(code in {"FEATURE_STALE", "FEATURE_TTL_EXPIRED"} for code in result["reason_codes"]) else "indicator_not_available")
            data[indicator] = result["actual"] if reason is None else None
            diagnostics.append({"indicator": indicator, "timeframe": None, "reason": reason,
                                "reason_codes": result["reason_codes"], "value": data[indicator],
                                "observed_value": evidence.get("actual"), "source": reference.get("source"),
                                "source_provider": evidence.get("source_provider"),
                                "provider_policy_id": evidence.get("provider_policy_id"),
                                "source_timestamp": evidence.get("source_timestamp"),
                                "computed_at": evidence.get("computed_at"),
                                "expected_identity": dict(reference)})
            continue
        if reference.get("source") != "ohlcv" or not reference.get("timeframe"):
            continue
        indicator = reference.get("indicator") or reference.get("field")
        if not indicator:
            continue
        timeframe = reference["timeframe"]
        matches = [c for c in candidates if c.get("indicator") == indicator
                   and c.get("timeframe") == timeframe]
        observed = max(matches, key=lambda c: str(c.get("computed_at") or "")) if matches else None
        reason = None if matches else "indicator_not_available"
        for key in ("source_provider", "provider_policy_id", "period"):
            if reference.get(key) is not None:
                filtered = [c for c in matches if c.get(key) == reference[key]]
                if matches and not filtered:
                    reason = "indicator_identity_mismatch"
                matches = filtered
        if indicator == "rvol_strict" and reference.get("parameters") is not None:
            filtered = [c for c in matches if (c.get("parameters") or {}) == reference["parameters"]]
            if matches and not filtered:
                reason = "indicator_identity_mismatch"
            matches = filtered
        group = reference.get("scheduler_group") or scheduler_group
        filtered = [c for c in matches if in_scheduler_group(c, group)]
        if matches and not filtered:
            reason = "indicator_identity_mismatch"
        matches = filtered
        selected = None
        if matches:
            selected = max(matches, key=lambda c: str(c.get("computed_at") or c.get("source_timestamp") or ""))
            value: Any = selected.get("actual")
            max_age = reference.get("max_age_seconds")
            if selected.get("candle_closed") is False:
                reason = "indicator_candle_not_closed"
            elif selected.get("stale") or (max_age is not None and (
                selected.get("age_seconds") is None or selected["age_seconds"] > max_age
                or (selected.get("source_age_seconds") is not None and selected["source_age_seconds"] > max_age)
            )):
                reason = "indicator_stale"
            elif value is None:
                reason = "indicator_not_available"
            if reason:
                value = None
        elif not candidates:
            value = (asset.get("_indicators_by_tf") or {}).get(timeframe, {}).get(indicator)
            if value is not None:
                reason = None
        else:
            value = None
        data[indicator] = value
        evidence = selected or observed or {}
        diagnostics.append({
            "indicator": indicator, "timeframe": timeframe, "reason": reason,
            "value": value, "observed_value": evidence.get("actual"),
            "source_provider": evidence.get("source_provider"),
            "provider_policy_id": evidence.get("provider_policy_id"),
            "period": evidence.get("period"),
            "computed_at": evidence.get("computed_at"),
            "source_timestamp": evidence.get("source_timestamp"),
            "age_seconds": evidence.get("age_seconds"),
            "source_age_seconds": evidence.get("source_age_seconds"),
            "expected_identity": {k: reference.get(k) for k in (
                "source_provider", "provider_policy_id", "period", "max_age_seconds", "candle_policy")},
        })
    data["_block_input_diagnostics"] = diagnostics
    return data


async def prepare_block_candle_inputs(db, assets: list[dict], profile: dict, *, user_id=None) -> list[dict]:
    """Fetch declared block candle series before both rejection and final gates.

    PROFILE_BLOCK_EXACT_TIMEFRAME: independent of legacy flat-map feature flags.
    Copies keep one profile's requested inputs out of shared upstream assets.
    """
    from .indicators_provider import get_timeframe_indicators, get_closed_block_rsi6

    from .profile_book_inputs import prepare_profile_book_inputs
    assets = await prepare_profile_book_inputs(db, assets, profile)
    from .score_price_position import prepare_price_position_score_inputs
    from .price_position import PRICE_POSITION_DISTANCE_KEYS
    assets = await prepare_price_position_score_inputs(db, assets)
    requested_by_timeframe: dict[str, set[str]] = {}
    if profile.get("default_timeframe") == "4h":
        requested_by_timeframe["4h"] = set()
    # PROFILE_ALL_CANDLE_TIMEFRAMES: declared candle identities in every
    # section share the same exact-series loading as block conditions.
    sections = [profile.get(name) or {} for name in ("filters", "signals", "entry_triggers")]
    sections.extend((profile.get("block_rules") or {}).get("blocks") or [])
    for block in sections:
        if block.get("enabled", True) is False:
            continue
        for condition in block.get("conditions") or []:
            references = (list((condition.get("resolved_operands") or {}).values())
                          if condition.get("type") == "comparison" else [condition])
            for reference in references:
                if reference.get("source") == "ohlcv" and reference.get("timeframe"):
                    requested_by_timeframe.setdefault(reference["timeframe"], set()).add(
                        reference.get("indicator") or reference.get("field"))
    timeframes = set(requested_by_timeframe)
    if not timeframes or not assets or db is None:
        return assets
    prepared = [{**a, "_indicators_by_tf": {tf: dict(values) for tf, values in (a.get("_indicators_by_tf") or {}).items()},
                 "_block_ohlcv_candidates": list(a.get("_block_ohlcv_candidates") or []),
                 "_block_candle_timeframes_loaded": list(a.get("_block_candle_timeframes_loaded") or [])}
                for a in assets]
    for timeframe in sorted(timeframes):
        for market_type in ("spot", "futures"):
            pending = [a for a in prepared if timeframe not in a["_block_candle_timeframes_loaded"]
                       and ("futures" if a.get("is_futures") else "spot") == market_type]
            if not pending:
                continue
            # RSI 6 on spot M1 is request-bound: there is no scheduled M1
            # indicator series. Do not scan its empty historical table first.
            direct_rsi = (timeframe == "1m" and market_type == "spot"
                          and requested_by_timeframe[timeframe] == {"rsi_6"})
            exact = {} if direct_rsi else await get_timeframe_indicators(
                db, [a["symbol"] for a in pending], timeframe=timeframe, market_type=market_type,
            )
            missing_rsi = [a["symbol"] for a in pending if not any(
                c.get("indicator") == "rsi_6" for c in getattr(exact.get(a["symbol"]), "candidates", [])
            )] if timeframe == "1m" and market_type == "spot" else []
            rsi_candidates = await get_closed_block_rsi6(db, missing_rsi) if missing_rsi else {}
            h4_candidates = {}
            if timeframe == "4h" and market_type == "spot":
                from .profile_candles_4h import get_closed_profile_4h
                h4_candidates = await get_closed_profile_4h(db, [a["symbol"] for a in pending], user_id=user_id)
            for asset in pending:
                merged = exact.get(asset["symbol"])
                asset["_block_candle_timeframes_loaded"].append(timeframe)
                asset["_indicators_by_tf"].setdefault(timeframe, {})
                if merged is not None:
                    asset["_indicators_by_tf"][timeframe] = merged.as_flat_dict()
                    asset["_block_ohlcv_candidates"].extend(merged.candidates)
                if asset["symbol"] in rsi_candidates:
                    candidate = rsi_candidates[asset["symbol"]]
                    asset["_block_ohlcv_candidates"].append(candidate)
                    asset["_indicators_by_tf"].setdefault(timeframe, {})["rsi_6"] = candidate["actual"]
                if timeframe == "4h" and market_type == "spot":
                    candidates = h4_candidates.get(asset["symbol"], [])
                    asset["_block_ohlcv_candidates"].extend(candidates)
                    asset["_indicators_by_tf"][timeframe] = {c["indicator"]: c["actual"] for c in candidates}
                # Scoring and rejection consumers use this profile's default
                # candle series too, preserving current price and live data.
                from .indicator_classifier import timeframe_semantics
                if profile.get("default_timeframe") == timeframe:
                    indicators = dict(asset.get("indicators") or {})
                    for key in set(indicators) | set(asset["_indicators_by_tf"][timeframe]):
                        if (key != "price" and key not in PRICE_POSITION_DISTANCE_KEYS
                                and not key.startswith(("recent_high_", "recent_low_", "price_change_"))
                                and key != "breakout_distance_pct" and timeframe_semantics(key) == "CANDLE_TIMEFRAME"):
                            value = asset["_indicators_by_tf"][timeframe].get(key)
                            indicators[key] = value
                            asset[key] = value
                    asset["indicators"] = indicators
    from .exhaustion_runtime import install_exhaustion
    return [install_exhaustion(a, a['_entry_exhaustion'], a['_entry_exhaustion']['user_id']) if a.get('_entry_exhaustion') else a for a in prepared]
