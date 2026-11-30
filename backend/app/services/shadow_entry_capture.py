"""Frozen diagnostic evidence for new consolidated Shadows, never order authority."""
from copy import deepcopy

from .l3_public_authorization import utc
from .profile_display_status import classify_profile_snapshot
from .profile_runtime_config import canonical_hash

VERSION = "shadow_entry_capture_v1"


class EntryCapturePending(ValueError):
    def __init__(self, *reasons):
        self.reasons = tuple(reasons)
        super().__init__("SHADOW_ENTRY_DATA_PENDING:" + ",".join(reasons))


def validate_reference(reference, *, user_id, symbol, item, profile, now):
    if reference is None or (reference.user_id != user_id or reference.symbol != symbol
            or str(reference.profile_id) != str(profile.id)
            or str(reference.id) != str(item.get("decision_id"))):
        raise EntryCapturePending("REFERENCE_DECISION_UNAVAILABLE")
    metrics = reference.metrics or {}
    contract = metrics.get("l3_authorization_contract_v3") or {}
    execution = (metrics.get("l3_gate_v2") or {}).get("execution_contract") or {}
    state = classify_profile_snapshot({
        "lineage": contract.get("lineage"), "evaluated_at": contract.get("evaluated_at"),
        "sections": contract.get("sections"),
        "profile_hash": (contract.get("profile_execution_contract") or {}).get("profile_projection_hash"),
    }, profile.config or {}, watchlist_id=item["watchlist_id"], profile_id=profile.id,
        profile_version=profile.profile_version, now=now)
    if state["status"] != "approved":
        raise EntryCapturePending(*(state["data_reasons"] or ["REFERENCE_NOT_APPROVED"]))
    if execution.get("status") != "MATCH" or not execution.get("profile_version_id"):
        raise EntryCapturePending("PROFILE_CONTRACT_UNAVAILABLE")
    created = utc(reference.created_at)
    if created is None or created > now:
        raise EntryCapturePending("REFERENCE_TIME_INVALID")
    snapshot = metrics.get("indicators_snapshot")
    if not isinstance(snapshot, dict) or not snapshot:
        raise EntryCapturePending("ENTRY_INDICATORS_EMPTY")
    return deepcopy(metrics)


def validate_indicator_evidence(snapshot, projected, *, decision_at, now):
    """Use persisted validity/provenance; do not invent a TTL or source timestamp."""
    reasons = []
    for name, reading in snapshot.items():
        if not isinstance(reading, dict):
            continue
        envelope = reading.get("envelope") or {}
        used = projected.get(name) is not None
        if used and (reading.get("stale") is True or envelope.get("status") not in (None, "VALID")):
            reasons.append(f"INDICATOR_INVALID:{name}")
        for source in (reading, envelope):
            for key in ("ts", "available_at", "computed_at", "source_timestamp"):
                value = source.get(key)
                if value is not None:
                    stamp = utc(value)
                    if stamp is None or stamp > decision_at or stamp > now:
                        reasons.append(f"INDICATOR_TIME_INVALID:{name}:{key}")
            expiry = utc(source.get("valid_until"))
            if used and expiry is not None and now >= expiry:
                reasons.append(f"INDICATOR_EXPIRED:{name}")
    if reasons:
        raise EntryCapturePending(*sorted(set(reasons)))


def freeze_entry_capture(decision, *, observation_id, entry_at, captured_at):
    snapshot = deepcopy(decision.metrics["indicators_snapshot"])
    return dict(version=VERSION, status="CAPTURED", source="decisions_log.indicators_snapshot",
        reference_decision_id=decision.metrics["shadow_reference_decision_id"],
        observation_id=str(observation_id), decision_at=decision.created_at.isoformat(),
        entry_at=entry_at.isoformat(), captured_at=captured_at.isoformat(),
        indicators=snapshot, indicators_hash=canonical_hash(snapshot),
        execution_authority=False)


def detail_entry_capture(row):
    capture = (row.config_snapshot or {}).get("entry_capture")
    if isinstance(capture, dict) and capture.get("version") == VERSION:
        return deepcopy(capture)
    if row.source == "L3_CONSOLIDATED" and not row.features_snapshot:
        return dict(status="NOT_CAPTURED", reason="Dados de entrada não capturados.")
    return None
