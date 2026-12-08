"""Pre-registered evaluability and planning; never manufactures model evidence."""
from statistics import NormalDist
import math

def planned_n(policy):
    delta=policy.planned_effect_pct-policy.tau_pct
    if delta<=0:raise ValueError("PLANNED_EFFECT_MUST_EXCEED_TAU")
    z=NormalDist().inv_cdf(1-policy.one_sided_alpha)+NormalDist().inv_cdf(policy.power)
    return math.ceil((z*policy.planning_sigma_pct/delta)**2)

def verdict(*,policy,fully_observed,contract_complete,calibrated,effective_n,excluded_fraction,interval,forward,model_frozen_before_test):
    reasons=[]
    for ok,reason in ((fully_observed,"OBSERVED_INPUTS_REQUIRED"),(contract_complete,"COMPLETE_EXECUTION_CONTRACT_REQUIRED"),
        (calibrated,"CALIBRATION_REQUIRED"),(model_frozen_before_test,"MODEL_FREEZE_REQUIRED")):
        if ok is not True:reasons.append(reason)
    if effective_n is None or not math.isfinite(effective_n) or effective_n<policy.forward_effective_n:reasons.append("EFFECTIVE_SAMPLE_REQUIRED")
    if excluded_fraction is None or not math.isfinite(excluded_fraction) or not 0<=excluded_fraction<=policy.max_excluded_fraction:reasons.append("COVERAGE_REQUIRED")
    if interval is None:reasons.append("RETURN_INTERVAL_REQUIRED")
    if reasons:return {"status":"NOT_EVALUABLE","reasons":reasons}
    low,high=interval
    if not all(math.isfinite(v) for v in interval) or low>high:raise ValueError("INVALID_INTERVAL")
    if low>policy.tau_pct:return {"status":"APPROVED" if forward else "PROMISING_PARTIAL","reasons":[]}
    if high<policy.tau_pct:return {"status":"INSUFFICIENT_SIGNAL","reasons":[]}
    return {"status":"INCONCLUSIVE","reasons":[]}

def report(cfg,counts):
    blockers=["VERIFIED_SPOT_FEES_AND_EXECUTION_EVIDENCE_REQUIRED",
              "DEVELOPMENT_MODEL_AND_CALIBRATOR_REQUIRED","LIVE_PROFILE_OBSERVATIONAL_NOT_FIXED_POLICY_TEST"]
    if cfg.policy.development_min_observations is None:blockers.append("DEVELOPMENT_SAMPLE_POLICY_REQUIRED")
    if cfg.policy.day_effect_prior_sigma is None:blockers.append("DAY_EFFECT_PRIOR_REQUIRED")
    return {"population_counts":counts,"data_role":"LIVE_PROFILE_OBSERVATIONAL","status":"NOT_EVALUABLE",
            "reasons":blockers,"probability":None,"mean_net_pct":None,"return_interval":None,
            "effective_n_return":None,"posterior_ess":None,"calibration":None,
            "planned_effective_n_analytic":planned_n(cfg.policy),"planning_is_hypothetical":True,
            "bootstrap_power_verified":False,"final_test_started":False,"operational_authority":False}
