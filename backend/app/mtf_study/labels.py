"""Delayed conditional OHLC labels. Outcomes are never inputs to evaluation."""
import math
import time
import httpx
from sqlalchemy import text
from . import mechanics as m
from .collector import get_public,normalize_spot
from .repository import encoded
from copy import deepcopy

def conditional_label(row,last,mark,c,funding):
    c=deepcopy(c)
    costs=row.get('costs_snapshot') or {}
    if costs.get('status')!='AVAILABLE':return {'state':'UNAVAILABLE','absence_reason':'SPOT_RESEARCH_COSTS_UNAVAILABLE'}
    c['execution_hypotheses']['fees']['taker_per_side_pct']=costs['value']['fee_per_side_pct']
    c['execution_hypotheses']['primary_additional_slippage_hypothesis_pct_per_side']=costs['value']['slippage_pct']
    if not row.get("plan") or not row["plan"].get("valid"):
        return {"state":"UNAVAILABLE","absence_reason":"VALID_PLAN_REQUIRED"}
    # Actual observed decision times need not fall on minute boundaries.
    # Use the first minute open at/after decision plus the unchanged delay;
    # explicitly record the extra OHLC granularity delay.
    entry_at=math.ceil((row["decision_time"]+c["execution_hypotheses"]["delay_proxy_seconds"])/60)*60
    if entry_at>row["decision_time"]+c["eligibility"]["W_seconds"]:
        return {"state":"NO_FILL","absence_reason":"ORDER_EXPIRED","opportunity_net_pct":0}
    if entry_at not in last:return {"state":"UNAVAILABLE","absence_reason":"ENTRY_MINUTE_MISSING"}
    plan=m.geometry(last[entry_at]["open"],row["plan"]["stop"],row["atr_trigger"],row["resistance"],c)
    if not plan["valid"]:return {"state":"NO_FILL","absence_reason":"GEOMETRY_RECHECK","opportunity_net_pct":0}
    result=m.settle_event(last,mark,plan["entry"],plan["stop"],plan["target"],entry_at,c["eligibility"]["H_seconds"],c,funding)
    if result.get('net_conditional_pct') is not None:
        slip=costs['value']['slippage_pct']*(1+result['exit_price']/result['entry'])
        result['slippage_hypothesis_pct']=slip
        result['net_conditional_pct']-=slip
        result['net_no_funding_pct']-=slip
    return {**result,"entry_minute_at":entry_at,"granularity_delay_seconds":entry_at-row["decision_time"],
        "scenario":"SPOT_CONDITIONAL_OHLC","validation_complete":False,"counterfactual":not row["populations"]["P3"],
        "limitations":["FEES_UNVERIFIED","LATENCY_SLIPPAGE_FILL_UNOBSERVED","INTRABAR_ORDER_UNKNOWN"]}

async def resolve_pending(db,uid,cfg):
    now=time.time();c=cfg.contract
    horizon=c["eligibility"]["W_seconds"]+c["eligibility"]["H_seconds"]
    rows=(await db.execute(text("""SELECT d.id,d.payload FROM mtf_study_decisions d
        LEFT JOIN mtf_study_labels l ON l.decision_id=d.id AND l.scenario='SPOT_CONDITIONAL_OHLC'
        WHERE d.user_id=:uid AND d.spec_hash=:spec AND d.decision_time+:horizon<:now
        AND d.payload->'populations'->>'P1'='true' AND l.decision_id IS NULL
        AND NOT EXISTS(SELECT 1 FROM mtf_study_labels prior JOIN mtf_study_decisions pd ON pd.id=prior.decision_id
            WHERE pd.user_id=d.user_id AND pd.spec_hash=d.spec_hash AND pd.candle_close_at=d.candle_close_at
            AND pd.payload->'populations'->>'P3'=d.payload->'populations'->>'P3')
        ORDER BY d.decision_time LIMIT 1"""),dict(uid=uid,spec=cfg.spec_hash(),horizon=horizon,now=now))).mappings().all()
    for record in rows:
        row=record["payload"];start=int(row["decision_time"])//60*60;end=start+horizon+120
        try:
            async with httpx.AsyncClient(timeout=15,follow_redirects=False) as client:
                last,_=await get_public(client,"candlesticks",{"currency_pair":c["instrument"]["contract"],"interval":"1m","from":start,"to":end})
            last={b["time"]:b for b in normalize_spot(last)}
            mark=last  # Spot stop reference is LAST, not a fabricated mark series.
            funding=[]  # Funding does not apply to spot.
            result=conditional_label(row,last,mark,c,funding)
            result["source_data"]={"last":list(last.values()),"stop_reference":"last","funding_status":"NOT_APPLICABLE_SPOT"}
            # The null only samples bars ending before the decision. These
            # downloaded candles are reconstructed availability, not observed fills.
            from .spot_null import simulate
            if result.get('state') in ('TP','SL','TIMEOUT','NO_FILL'):
                prior=[];prior_end=int(row['decision_time'])//60*60
                prior_start=prior_end-(c['statistics']['minimum_null_prior_bars']+1)*60
                async with httpx.AsyncClient(timeout=15,follow_redirects=False) as client:
                    for lo in range(prior_start,prior_end,900*60):
                        raw,_=await get_public(client,'candlesticks',{'currency_pair':c['instrument']['contract'],'interval':'1m','from':lo,'to':min(prior_end,lo+900*60)-1})
                        prior.extend(normalize_spot(raw))
                result['null']=simulate(row,prior,cfg)
                result['null_prior_available_at']='RECONSTRUCTED'
            result['e1']={'state':'UNAVAILABLE','absence_reason':'OBSERVED_E1_ORDER_EVENTS_REQUIRED','hypothetical':True}
        except (httpx.HTTPError,ValueError,TypeError,AssertionError,KeyError):
            # Transient failures remain pending. Do not permanently label a network outage.
            continue
        at=time.time();resolved=min(at,row["decision_time"]+horizon)
        await db.execute(text("""INSERT INTO mtf_study_labels(decision_id,scenario,label_resolved_at,label_available_at,payload)
            VALUES(:id,'SPOT_CONDITIONAL_OHLC',:resolved,:available,CAST(:payload AS jsonb)) ON CONFLICT DO NOTHING"""),
            dict(id=record["id"],resolved=resolved,available=at,payload=encoded(result)))
        await db.commit()
