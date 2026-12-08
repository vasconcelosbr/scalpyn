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

router=APIRouter(prefix="/api/mtf/study",tags=["Live-profile spot MTF research"])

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
    now=time.time();stale=not row or now-row['decision_time']>cfg.operation_stale_seconds
    return {"signal":signal,"live_reference":reference,"operation":{"state":"DATA_EXPIRED" if stale else "NO_REAL_POSITION",
        "checked_at":now,"last_capture_at":row['decision_time'] if row else None,"real_execution_connected":False},"enabled":cfg.enabled,"operational_authority":False}

@router.get("/report")
async def study_report(response:Response,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    response.headers["Cache-Control"]="private, no-store"
    cfg=await load(db,uid)
    return report(cfg,await repo.funnel(db,uid,cfg.spec_hash()))

@router.post("/replay/{decision_id}")
async def replay(decision_id:str,db=Depends(get_db),uid:UUID=Depends(get_current_user_id)):
    cfg=await load(db,uid)
    try:return await repo.replay(db,uid,decision_id,cfg)
    except ValueError as exc:raise HTTPException(404,str(exc)) from exc
