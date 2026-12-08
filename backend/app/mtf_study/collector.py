"""Spot public reads plus the current M15 L3 reference. No order capability."""
import time
import math
import httpx
from sqlalchemy import text
from . import mechanics as m
from .evaluation import evaluate
from . import repository as repo
from .profile import active_reference,research_costs

GATE="https://api.gateio.ws/api/v4/spot"
PUBLIC_PATHS=frozenset({"candlesticks","order_book"})

async def get_public(client,path,params):
    if path not in PUBLIC_PATHS:raise ValueError("PUBLIC_RESEARCH_PATH_REQUIRED")
    response=await client.get(GATE+"/"+path,params=params)
    response.raise_for_status()
    return response.json(),time.time()

def normalize_spot(raw):
    rows=[]
    for r in raw:
        if len(r)<7:raise ValueError("BASE_VOLUME_REQUIRED")
        b={"time":int(r[0]),"volume":float(r[6]),"open":float(r[5]),"high":float(r[3]),"low":float(r[4]),"close":float(r[2])}
        if len(r)>7 and str(r[7]).lower() in ("false","0"):continue
        if not all(math.isfinite(b[k]) for k in b):raise ValueError("INVALID_BAR")
        if not 0<b['low']<=min(b['open'],b['close'])<=max(b['open'],b['close'])<=b['high'] or b['volume']<0:raise ValueError("INVALID_BAR")
        rows.append(b)
    bytime={b['time']:b for b in rows}
    if len(bytime)!=len(rows):raise ValueError("DUPLICATE_BAR")
    return [bytime[t] for t in sorted(bytime)]

def envelope(instrument,value,at,reason=None):
    return {"instrument":instrument,"status":"UNAVAILABLE" if reason else "AVAILABLE","value":value,
            "available_at_observed":at,"absence_reason":reason}

async def capture(db,uid,cfg):
    """Re-read the active profile each poll; historical evidence is append-only."""
    i=cfg.contract["instrument"];step=m.TF[cfg.contract["eligibility"]["trigger_timeframe"]]
    started=time.time();close=int(started)//step*step
    bucket=int(started)//cfg.capture_interval_seconds*cfg.capture_interval_seconds
    await repo.register(db,uid,cfg)
    locked=(await db.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),dict(key=str(uid)+cfg.spec_hash()))).scalar_one()
    if not locked:return {"status":"BUSY"}
    old=await repo.current(db,uid,cfg.spec_hash())
    if old and old.get("observed_bucket",0)>=bucket:return {"status":"ALREADY_CAPTURED","run_id":old["run_id"]}
    snaps={};manifest={}
    async with httpx.AsyncClient(timeout=15,follow_redirects=False) as client:
        for tf in cfg.contract["canonical_parameters_from_phase0"]["atr"]:
            source_close=close//m.TF[tf]*m.TF[tf]
            cached=await repo.cached_candles(db,uid,cfg,tf,source_close)
            if cached:
                manifest[tf],snaps[tf]=cached
                continue
            try:
                raw,at=await get_public(client,"candlesticks",{"currency_pair":i["contract"],"interval":tf,"limit":cfg.contract["canonical_parameters_from_phase0"]["candle_limits"][tf]+1})
                bars=[b for b in normalize_spot(raw) if b["time"]+m.TF[tf]<=close]
                payload=envelope(i,bars,at)
            except (httpx.HTTPError,ValueError,TypeError,AssertionError,KeyError,IndexError):
                payload=envelope(i,None,time.time(),"PUBLIC_CANDLES_UNAVAILABLE")
            key,snaps[tf]=await repo.snapshot(db,uid,cfg,"gate_candles",tf,source_close,payload,observed_bucket=bucket)
            manifest[tf]=key
        try:
            book,at=await get_public(client,"order_book",{"currency_pair":i["contract"],"limit":1,"with_id":"true"})
            ask=float(book["asks"][0][0]);bid=float(book["bids"][0][0])
            if not 0<bid<=ask:raise ValueError("INVALID_BOOK")
            spread=envelope(i,(ask-bid)/((ask+bid)/2)*100,at)
            spread["book"]={"bid":bid,"ask":ask,"source_time":book.get("current"),"id":book.get("id")}
        except (httpx.HTTPError,ValueError,TypeError,IndexError,KeyError):
            spread=envelope(i,None,time.time(),"PUBLIC_BOOK_UNAVAILABLE")
        manifest["spread"],snaps["spread"]=await repo.snapshot(db,uid,cfg,"gate_book","15m",close,spread,observed_bucket=bucket)
    for name,payload in (("score",await active_reference(db,uid,cfg)),("costs",await research_costs(db,uid,i))):
        manifest[name],snaps[name]=await repo.snapshot(db,uid,cfg,name,"15m",close,payload,observed_bucket=bucket)
    for name,reason in (("capital_flow","OBSERVED_FLOW_PRODUCER_REQUIRED"),("fear_greed","OBSERVED_SENTIMENT_PRODUCER_REQUIRED"),("mdatahub","UNCONDITIONAL_MDATAHUB_CONTRACT_REQUIRED")):
        payload=envelope(i,None,time.time(),reason)
        manifest[name],snaps[name]=await repo.snapshot(db,uid,cfg,name,"15m",close,payload,observed_bucket=bucket)
    at=time.time()
    busy=(await db.execute(text("""SELECT EXISTS(SELECT 1 FROM mtf_study_decisions d
        WHERE user_id=:uid AND spec_hash=:spec AND payload->'populations'->>'P3'='true'
        AND decision_time+:window>:at)"""),dict(uid=uid,spec=cfg.spec_hash(),at=at,window=cfg.contract["eligibility"]["W_seconds"]+cfg.contract["eligibility"]["H_seconds"]))).scalar_one()
    row=evaluate(cfg,snaps,at,close,occupied=busy)
    row["observed_bucket"]=bucket
    ident=await repo.save_decision(db,uid,cfg,row,manifest)
    await db.commit()
    return {"status":"CAPTURED","id":ident,"signal":row["status"]}
