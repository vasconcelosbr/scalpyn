"""Project the exact persisted score evidence; never rescore on a read."""
from copy import deepcopy
import math


def project_score_breakdown(decision):
    if not decision:
        return {"status": "NOT_RECORDED", "calculation": None}
    provenance = decision.get("score_provenance") or {}
    calculation = provenance.get("calculation")
    base = {
        "decision_id": str(decision["id"]),
        "evaluated_at": decision.get("evaluated_at"),
        "matrix_hash": provenance.get("matrix_hash"),
        "recorded_score": decision.get("score"),
    }
    if not isinstance(calculation, dict) or calculation.get("version") != "deterministic_rule_points_v1":
        return {**base, "status": "NOT_RECORDED", "calculation": None}
    total, recorded = calculation.get("total"), decision.get("score")
    matches = (all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                   for v in (total, recorded)) and math.isclose(total, recorded, abs_tol=1e-9))
    return {**base, "status": "COMPLETE" if matches else "TOTAL_DIFFERS",
            "calculation": deepcopy(calculation)}
