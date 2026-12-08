"""Causal candidate adapter and population separation; never authorizes orders."""
import math
from copy import deepcopy
from . import mechanics as m
from .contracts import missing, digest, CATALOG

def available(snapshot, decision_time, instrument):
    if not snapshot or snapshot.get("status") != "AVAILABLE":
        return False
    at = snapshot.get("available_at_observed")
    return (isinstance(at, (int, float)) and math.isfinite(at) and at <= decision_time
            and snapshot.get("instrument") == instrument)

def evaluate(cfg, snapshots, decision_time, candle_close_at, *, occupied=False):
    c = deepcopy(cfg.contract)
    instrument = c["instrument"]
    frames, reasons = {}, []
    costs=snapshots.get("costs")
    if available(costs,decision_time,instrument):
        cv=costs["value"]
        c["execution_hypotheses"]["fees"]["taker_per_side_pct"]=cv["fee_per_side_pct"]
        c["execution_hypotheses"]["primary_additional_slippage_hypothesis_pct_per_side"]=cv["slippage_pct"]
    else:
        reasons.append("SPOT_RESEARCH_COSTS_UNAVAILABLE")
    canonical = m.config(c)
    for tf in c["canonical_parameters_from_phase0"]["atr"]:
        snap = snapshots.get(tf)
        if not available(snap, decision_time, instrument):
            reasons.append("CANDLES_UNAVAILABLE:" + tf)
            continue
        frames[tf] = m.frame(snap["value"], tf, candle_close_at, c, canonical)
        if "error" in frames[tf]:
            reasons.append(frames[tf]["error"] + ":" + tf)
    technical = m.evaluate(candle_close_at, frames, c, canonical) if len(frames)==len(c["canonical_parameters_from_phase0"]["atr"]) and all("error" not in f for f in frames.values()) else {"gates": {}, "status": "DATA_UNAVAILABLE"}
    # Audit the actual observation; subsequent polls read the live profile again.
    technical["candle_close_at"] = candle_close_at
    technical["decision_time"] = decision_time
    technical["decision_time_utc"] = m.utc(decision_time)
    technical["data_role"] = "LIVE_PROFILE_OBSERVATIONAL"
    technical["costs_snapshot"]=costs
    technical["available_at_observed"] = {k: s.get("available_at_observed") for k, s in snapshots.items()}
    spread, score = snapshots.get("spread"), snapshots.get("score")
    spread_ok = available(spread, decision_time, instrument)
    score_ok = available(score, decision_time, instrument)
    if spread_ok:
        spread_ok = (isinstance(spread.get("value"), (int,float)) and math.isfinite(spread["value"]) and spread["value"] >= 0
                     and decision_time-spread['available_at_observed'] <= cfg.operation_stale_seconds)
    if score_ok:
        val=score.get("value") or {}
        score_ok = (bool(val.get("profile_id")) and val.get("watchlist_id") == cfg.score_watchlist_id
                    and val.get("valid_until", 0) > decision_time
                    and isinstance(val.get("total"), (int,float)) and math.isfinite(val["total"])
                    and isinstance(val.get("gate_passed"), bool) and bool(val.get("config_version")))
    if not spread_ok: reasons.append("SPREAD_UNAVAILABLE")
    if not score_ok: reasons.append("ACTIVE_PROFILE_SCORE_UNAVAILABLE")
    gates = technical["gates"]
    # P1's resistance condition is independent of the stop anchor and plan.
    ref=technical.get("reference_price");resistance=technical.get("resistance")
    if ref and resistance:
        gates["resistance_space"] = resistance >= ref*(1+(c["eligibility"]["target_pct"]+c["eligibility"]["resistance_buffer_pct"])/100)
    gates["spread"] = spread["value"] <= c["eligibility"]["spread_max_pct"] if spread_ok else None
    gates["score"] = score["value"]["gate_passed"] if score_ok else None
    gates["unoccupied"] = not occupied
    p1 = all(gates.get(k) is True for k in ("regime", "zone", "resistance_space"))
    p2 = p1 and gates.get("trigger") is True
    p3 = p2 and not reasons and all(v is True for v in gates.values())
    if reasons or gates["spread"] is False:
        state, first = "DATA_UNAVAILABLE", "dados"
    elif gates.get("regime") is not True:
        state, first = "REGIME_BLOCKED", "regime"
    elif gates["score"] is False:
        state, first = "SCORE_BLOCKED", "score"
    elif not gates.get("zone") or not gates.get("resistance_space"):
        state, first = "WAIT_ZONE", "zona"
    elif not gates.get("trigger"):
        state, first = "WAIT_TRIGGER", "gatilho"
    elif not technical.get("plan", {}).get("valid", False):
        state, first = "INVALID_PLAN", "plano"
    elif occupied:
        state, first = "OCCUPIED", "operacao"
    else:
        state, first = "ELIGIBLE_SIMULATED", "chance"
    technical.update(populations={"P1": p1, "P2": p2, "P3": p3},
        full_P3_eligible=p3 if not reasons else None, status=state,
        first_blocker=first, absence_reasons=reasons, score_snapshot=score,
        operational_authority=False, scenario="SPOT_CONDITIONAL_OHLC",
        probability=missing("MODEL_AND_CALIBRATOR_NOT_VALIDATED"))
    technical["features"] = features(frames, technical, candle_close_at)
    from .features import candidates
    observed=max((s.get('available_at_observed',decision_time) for s in snapshots.values()),default=decision_time)
    technical['features'].update(candidates(frames,cfg.feature_parameters,observed))
    for name in ('capital_flow','fear_greed','mdatahub'):
        snap=snapshots.get(name)
        if available(snap,decision_time,instrument):technical['features'][name]=snap
    if spread_ok:technical['features']['book']={**spread,'value':spread.get('book')}
    if technical.get('support') and frames.get('15m',{}).get('bars'):
        bar=frames['15m']['bars'][-1];z=technical['support']
        technical['features']['zone_rejection']={'status':'AVAILABLE','value':bar['low']<=z['high'] and bar['close']>z['high'] and bar['close']>bar['open'],'available_at_observed':observed}
    technical['chart']={'timeframe':'15m','bars':frames.get('15m',{}).get('bars',[]),
        'pivots':frames.get('15m',{}).get('pivots',[]),'zones':technical.get('zones',[]),'forming_candle_included':False,
        'indicator_parameters':cfg.feature_parameters}
    technical["confluence"] = confluence(technical, cfg)
    return technical

def features(frames, row, cutoff):
    out={name:missing("NOT_OBSERVED_OR_NOT_FITTED") for family,names in CATALOG.items() if family!="excluded" for name in names}
    def put(name,value):out[name]={"status":"AVAILABLE","value":value,"available_at_reconstructed":cutoff}
    if row.get("support"):
        z=row["support"];put("zone_distance_atr",z["distance_atr"]);put("zone_touches",z["touches"]);put("zone_age",cutoff-z["available_at"])
        resistance=row.get("resistance");ref=row["reference_price"]
        if resistance and resistance>z["low"]:put("range_position",(ref-z["low"])/(resistance-z["low"]))
    if row.get("regimes"):put("regime",row["regimes"])
    if "trigger_patterns" in row:
        put("trigger_present",bool(row["trigger_patterns"]));put("trigger_pattern",row["trigger_patterns"])
    if frames and all("error" not in f for f in frames.values()):
        tr=frames["15m"];zone=frames["1h"];day=frames["1d"]
        put("atr_pct",tr["atr"]/tr["bars"][-1]["close"]*100)
        if zone["atr"]:put("atr_trigger_to_zone",tr["atr"]/zone["atr"])
        ema=day["bars"][0]["close"]
        for b in day["bars"][1:]:ema+=2/(50+1)*(b["close"]-ema)
        if day["atr"]:put("ext_1d_ema50_atr",(day["bars"][-1]["close"]-ema)/day["atr"])
    dt=m.datetime.datetime.fromtimestamp(cutoff,m.datetime.timezone.utc)
    put("utc_hour",dt.hour);put("weekday",dt.weekday())
    return out

def confluence(row,cfg):
    # Coverage policy was not specified in the source plan. Fail closed until
    # it is explicitly registered, instead of choosing a post-outcome threshold.
    if cfg.policy.confluence_min_coverage is None:return missing("CONFLUENCE_COVERAGE_POLICY_REQUIRED")
    values=[];feat=row["features"];position=feat.get("range_position",{}).get("value")
    if position is not None:values.append(1 if position<=1/3 else -1 if position>=2/3 else 0)
    regimes=row.get("regimes",{})
    if regimes:values.append(sum({"UP":1,"NEUTRAL":0,"DOWN":-1}.get(v["direction"],0) for v in regimes.values())/len(regimes))
    rejection=feat.get('zone_rejection',{}).get('value')
    if isinstance(rejection,bool):values.append(1 if rejection else 0)
    coverage=len(values)/3
    if not values or coverage<cfg.policy.confluence_min_coverage:return {**missing("CONFLUENCE_COVERAGE"),"coverage":coverage}
    return {"status":"AVAILABLE","value":50+50*sum(values)/len(values),"coverage":coverage,"is_probability":False,"calibrated":False}
