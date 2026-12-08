"""Authenticated live-profile spot study. GETs do not enqueue work."""
import time
from uuid import UUID
from fastapi import APIRouter,Depends,HTTPException,Response
from app.database import get_db
from app.api.config import get_current_user_id
from app.services.config_service import config_service
from app.mtf_study.contracts import StudyConfig,CATALOG
from app.mtf_study import repository as repo
from app.mtf_study.statistics import report
from app.mtf_study.profile import active_reference,research_costs
from app.mtf_study.evaluation import evaluate
from sqlalchemy import text
from pydantic import BaseModel,Field

router=APIRouter(prefix="/api/mtf/study",tags=["Live-profile spot MTF research"])

class EventReplay(BaseModel):
    decision:dict
    events:list[dict]=Field(max_length=10000)
    parameters:dict

@router.post('/execution-replay')
async def execution_replay(payload:EventReplay,uid:UUID=Depends(get_current_user_id)):
    from app.mtf_study.execution import replay_e1
    try:
        result=replay_e1(payload.decision,payload.events,**payload.parameters)
        return {**result,'evidence_origin':'CALLER_SUPPLIED_NOT_INDEPENDENTLY_VERIFIED','operational_authority':False}
    except (KeyError,TypeError,ValueError,OverflowError) as exc:
        raise HTTPException(422,'INVALID_RESEARCH_EVENT_CONTRACT') from exc

async def load(db,uid):
    return StudyConfig.model_validate(await config_service.get_config(db,"mtf_study_v1",uid) or {})

@router.get("/bootstrap")
async def bootstrap(response:Response,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    response.headers["Cache-Control"]="private, no-store"
    cfg=await load(db,uid)
    return {"config":cfg.model_dump(),"spec_hash":cfg.spec_hash(),"catalog":CATALOG,"operational_authority":False}

@router.put("/config")
async def configure(cfg:StudyConfig,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    # Research namespace only; the trading profile is never updated.
    await repo.register(db,uid,cfg)
    result=await config_service.update_config(db,"mtf_study_v1",uid,cfg.model_dump(),uid,
        change_description="Spot MTF research with active profile; no operational authority")
    await db.commit()
    return {"config":result,"spec_hash":cfg.spec_hash(),"operational_authority":False}

@router.get("/current")
async def current(response:Response,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    response.headers["Cache-Control"]="private, no-store"
    cfg=await load(db,uid);row=await repo.current(db,uid,cfg.spec_hash())
    reference=await active_reference(db,uid,cfg)
    signal=row
    if row:
        stored=(await db.execute(text("SELECT id,payload FROM mtf_study_snapshots WHERE user_id=:uid AND id=ANY(:ids)"),dict(uid=uid,ids=list(row['manifest'].values())))).mappings().all()
        byid={r['id']:r['payload'] for r in stored}
        snaps={k:byid[v] for k,v in row['manifest'].items()}
        snaps['score']=reference
        snaps['costs']=await research_costs(db,uid,cfg.contract['instrument'])
        signal=evaluate(cfg,snaps,time.time(),row['candle_close_at'],occupied=not row['gates']['unoccupied'])
        signal.update(is_live_projection=True,last_persisted_run_id=row['run_id'],last_capture_at=row['decision_time'])
        from app.mtf_study.inference import project
        sidecar=(await db.execute(text("SELECT payload FROM mtf_study_snapshots WHERE user_id=:uid AND spec_hash=:spec AND source='study_prediction' AND observed_bucket=:bucket"),
                                  dict(uid=uid,spec=cfg.spec_hash(),bucket=row['observed_bucket']))).scalar_one_or_none()
        signal=project(signal,sidecar,cfg,time.time())
    now=time.time();stale=not row or now-row['decision_time']>cfg.operation_stale_seconds
    return {"signal":signal,"live_reference":reference,"operation":{"state":"DATA_EXPIRED" if stale else "NO_REAL_POSITION",
        "checked_at":now,"last_capture_at":row['decision_time'] if row else None,"real_execution_connected":False},"enabled":cfg.enabled,"operational_authority":False}

@router.get("/report")
async def study_report(response:Response,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    response.headers["Cache-Control"]="private, no-store"
    cfg=await load(db,uid)
    counts=await repo.funnel(db,uid,cfg.spec_hash())
    artifact=(await db.execute(text("SELECT payload FROM mtf_study_snapshots WHERE user_id=:uid AND spec_hash=:spec AND source='study_analysis' ORDER BY available_at_observed DESC LIMIT 1"),dict(uid=uid,spec=cfg.spec_hash()))).scalar_one_or_none()
    value=artifact['value'] if artifact else report(cfg,counts)
    if value.get('model'):value['model']={k:v for k,v in value['model'].items() if k!='beta_draws'}
    if value.get('feature_transform'):value['feature_transform']={k:v for k,v in value['feature_transform'].items() if k!='bb_width_sorted'}
    return {**value, 'population_counts':counts}

@router.get('/history')
async def history(response:Response,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    response.headers['Cache-Control']='private, no-store'
    cfg=await load(db,uid)
    rows=(await db.execute(text("SELECT id,decision_time,payload->>'status' AS status,payload->>'run_id' AS run_id FROM mtf_study_decisions WHERE user_id=:uid AND spec_hash=:spec ORDER BY decision_time DESC LIMIT 50"),dict(uid=uid,spec=cfg.spec_hash()))).mappings().all()
    return {'rows':[dict(r) for r in rows],'operational_authority':False}

@router.post("/replay/{decision_id}")
async def replay(decision_id:str,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    cfg=await load(db,uid)
    try:return await repo.replay(db,uid,decision_id,cfg)
    except ValueError as exc:raise HTTPException(404,str(exc)) from exc
