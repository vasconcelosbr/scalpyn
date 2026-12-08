"""Read the active watchlist/profile and its canonical current score; never lock it."""
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID
import time
from sqlalchemy import text
from app.services.mtf_profile_score import project_score
from app.services.profile_display_status import latest_profile_decisions_statement
from .contracts import digest

async def active_reference(db, uid, cfg):
    at=time.time()
    identity=cfg.contract["instrument"]
    result={"status":"UNAVAILABLE","value":None,"instrument":identity,
            "available_at_observed":at,"absence_reason":"ACTIVE_PROFILE_REQUIRED"}
    if not cfg.score_watchlist_id:return result
    row=(await db.execute(text("""SELECT w.id AS watchlist_id,w.name AS watchlist_name,w.market_mode,w.level,w.filters_json,
        p.id AS profile_id,p.name AS profile_name,p.config,p.profile_version,p.is_active
        FROM pipeline_watchlists w JOIN profiles p ON p.id=w.profile_id
        WHERE w.id=:wid AND w.user_id=:uid AND p.user_id=:uid"""),
        dict(wid=UUID(cfg.score_watchlist_id),uid=uid))).mappings().first()
    if not row or not row["is_active"] or row["level"]!="L3":return result
    if row["market_mode"]!=identity["market"]:
        return {**result,"absence_reason":"PROFILE_INSTRUMENT_MISMATCH"}
    score_config=(await db.execute(text("""SELECT config_json FROM config_profiles WHERE user_id=:uid
        AND config_type='score' AND pool_id IS NULL AND is_active IS TRUE ORDER BY updated_at DESC LIMIT 1"""),dict(uid=uid))).scalar_one_or_none()
    if score_config is None:return {**result,"absence_reason":"SCORE_CONFIGURATION_REQUIRED"}
    decision=(await db.execute(latest_profile_decisions_statement(user_id=uid,
        pairs={(row["profile_id"],identity["contract"])}))).mappings().first()
    profile=SimpleNamespace(id=row["profile_id"],name=row["profile_name"],config=row["config"],profile_version=row["profile_version"])
    watchlist=SimpleNamespace(id=row["watchlist_id"],filters_json=row["filters_json"])
    chart=SimpleNamespace(stage=lambda _:cfg.contract["eligibility"]["trigger_timeframe"],stale_tf_multiplier=cfg.contract["eligibility"]["freshness_tf_multiplier"])
    score=project_score(decision,profile=profile,watchlist=watchlist,score_config=score_config,cfg=chart,now=datetime.now(timezone.utc))
    version=digest({"profile":row["config"],"score":score_config,"watchlist":row["filters_json"]})
    value={**score,"profile_id":str(row["profile_id"]),"watchlist_id":str(row["watchlist_id"]),
        "profile_name":row["profile_name"],"watchlist_name":row["watchlist_name"],"market":row["market_mode"],
        "config_version":version,"profile_config":row["config"],"score_config":score_config,
        "mode":"ACTIVE_LIVE","configuration_locked":False,"score_locked":False}
    if value.get("valid_until"):
        value["valid_until"]=datetime.fromisoformat(value["valid_until"]).timestamp()
    return {**result,"status":"AVAILABLE" if score["available"] else "UNAVAILABLE","value":value,
        "available_at_observed":time.time(),"absence_reason":None if score["available"] else ";".join(score.get("reasons",[]))}

async def research_costs(db,uid,instrument):
    row=(await db.execute(text("""SELECT config_json FROM config_profiles WHERE user_id=:uid
        AND config_type='mtf_analysis' AND pool_id IS NULL AND is_active IS TRUE ORDER BY updated_at DESC LIMIT 1"""),dict(uid=uid))).scalar_one_or_none()
    value={"fee_per_side_pct":(row or {}).get("fee_per_side_pct"),"slippage_pct":(row or {}).get("slippage_pct"),
        "source":"mtf_analysis","account_fee_verified":False}
    import math
    valid=all(isinstance(value[k],(float,int)) and not isinstance(value[k],bool) and math.isfinite(value[k]) and value[k]>=0 for k in ("fee_per_side_pct","slippage_pct"))
    return {"status":"AVAILABLE" if valid else "UNAVAILABLE","value":value,"instrument":instrument,
        "available_at_observed":time.time(),"absence_reason":None if valid else "SPOT_RESEARCH_COSTS_REQUIRED"}
