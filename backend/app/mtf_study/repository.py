"""Append-only study storage; SQL never accesses order/trade tables."""
import json
import os
from sqlalchemy import text
from .contracts import PRODUCER, digest, source_hash, lineage

def encoded(v):return json.dumps(v,allow_nan=False)

async def register(db,uid,cfg):
    await db.execute(text("""INSERT INTO mtf_study_versions(user_id,spec_hash,config,source_hash)
        VALUES(:uid,:spec,CAST(:config AS jsonb),:source) ON CONFLICT DO NOTHING"""),
        dict(uid=uid,spec=cfg.spec_hash(),config=encoded(cfg.model_dump()),source=source_hash()))

async def snapshot(db,uid,cfg,source,tf,close,payload,price_type="last",observed_bucket=None):
    i=cfg.contract["instrument"]
    identity=dict(user_id=str(uid),spec_hash=cfg.spec_hash(),exchange=i["exchange"],market=i["market"],
        contract=i["contract"],settle=i["settle"],price_type=price_type,timeframe=tf,
        candle_close_at=close,observed_bucket=observed_bucket if observed_bucket is not None else close,source=source,producer_version=PRODUCER)
    key=digest(identity)
    await db.execute(text("""INSERT INTO mtf_study_snapshots(id,user_id,spec_hash,exchange,market,contract,settle,
        price_type,timeframe,candle_close_at,observed_bucket,source,producer_version,available_at_observed,payload)
        VALUES(:id,:user_id,:spec_hash,:exchange,:market,:contract,:settle,:price_type,:timeframe,:candle_close_at,:observed_bucket,
        :source,:producer_version,:at,CAST(:payload AS jsonb)) ON CONFLICT DO NOTHING"""),
        dict(**identity,id=key,at=payload["available_at_observed"],payload=encoded(payload)))
    row=(await db.execute(text("SELECT payload FROM mtf_study_snapshots WHERE id=:id"),dict(id=key))).scalar_one()
    return key,row

async def save_decision(db,uid,cfg,row,manifest):
    run=lineage(cfg,manifest)
    key=digest([str(uid),cfg.spec_hash(),cfg.contract["instrument"]["contract"],row["observed_bucket"]])
    row={**row,"spec_hash":cfg.spec_hash(),"run_id":run,"manifest":manifest,
        "commit":os.environ.get("RAILWAY_GIT_COMMIT_SHA") or os.environ.get("GIT_COMMIT_SHA") or "LOCAL_UNRELEASED"}
    await db.execute(text("""INSERT INTO mtf_study_decisions(id,user_id,spec_hash,run_id,contract,candle_close_at,observed_bucket,decision_time,payload)
        VALUES(:id,:uid,:spec,:run,:contract,:close,:bucket,:at,CAST(:payload AS jsonb)) ON CONFLICT DO NOTHING"""),
        dict(id=key,uid=uid,spec=cfg.spec_hash(),run=run,contract=cfg.contract["instrument"]["contract"],close=row["candle_close_at"],bucket=row["observed_bucket"],at=row["decision_time"],payload=encoded(row)))
    return key

async def current(db,uid,spec):
    return (await db.execute(text("SELECT payload FROM mtf_study_decisions WHERE user_id=:uid AND spec_hash=:spec ORDER BY decision_time DESC LIMIT 1"),dict(uid=uid,spec=spec))).scalar_one_or_none()

async def funnel(db,uid,spec):
    row=(await db.execute(text("""SELECT count(*) AS decisions,
        count(DISTINCT candle_close_at) FILTER(WHERE payload->'populations'->>'P1'='true') AS p1,
        count(DISTINCT candle_close_at) FILTER(WHERE payload->'populations'->>'P2'='true') AS p2,
        count(DISTINCT candle_close_at) FILTER(WHERE payload->'populations'->>'P3'='true') AS p3,
        count(DISTINCT floor(decision_time/86400)) AS calendar_clusters,
        min(decision_time) AS first_decision,max(decision_time) AS last_decision
        FROM mtf_study_decisions WHERE user_id=:uid AND spec_hash=:spec"""),dict(uid=uid,spec=spec))).mappings().one()
    return dict(row)

async def replay(db,uid,decision_id,cfg):
    from .evaluation import evaluate
    row=(await db.execute(text("SELECT payload FROM mtf_study_decisions WHERE id=:id AND user_id=:uid AND spec_hash=:spec"),dict(id=decision_id,uid=uid,spec=cfg.spec_hash()))).scalar_one_or_none()
    if row is None:raise ValueError("DECISION_NOT_FOUND_FOR_CURRENT_SPEC")
    snaps={}
    for name,ident in row["manifest"].items():
        snaps[name]=(await db.execute(text("SELECT payload FROM mtf_study_snapshots WHERE id=:id AND user_id=:uid"),dict(id=ident,uid=uid))).scalar_one()
    actual=evaluate(cfg,snaps,row["decision_time"],row["candle_close_at"],occupied=not row["gates"]["unoccupied"])
    actual["observed_bucket"]=row["observed_bucket"]
    expected={k:v for k,v in row.items() if k not in ("spec_hash","run_id","manifest","commit")}
    return dict(run_id=row["run_id"],identical=actual==expected,operational_authority=False)

async def cached_candles(db,uid,cfg,tf,close):
    row=(await db.execute(text("SELECT id,payload FROM mtf_study_snapshots WHERE user_id=:uid AND spec_hash=:spec AND source='gate_candles' AND timeframe=:tf AND candle_close_at=:close AND payload->>'status'='AVAILABLE' ORDER BY available_at_observed LIMIT 1"),dict(uid=uid,spec=cfg.spec_hash(),tf=tf,close=close))).mappings().first()
    return (row['id'],row['payload']) if row else None
