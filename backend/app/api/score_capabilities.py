"""Read-only capability and same-sample preview endpoints."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from .config import get_current_user_id
from ..database import get_db
from ..services.config_service import config_service
from ..services.score_catalog import catalog, validate_rules
from ..services.configurable_exhaustion import default_exhaustion, validate_exhaustion, CANDLE_FEATURES

router=APIRouter(prefix='/api/config/score',tags=['Configuration'])


@router.get('/catalog')
async def score_catalog(db=Depends(get_db),user_id=Depends(get_current_user_id)):
    from ..services.canonical_indicator_config import load_canonical_indicator_config
    indicators, identity=await load_canonical_indicator_config(db)
    result=catalog(indicators)
    result['producer_identity']=identity
    score=await config_service.get_config(db,'score',user_id)
    result['legacy_rules']=[]
    for rule in score.get('scoring_rules',[]):
        try:validate_rules([rule])
        except ValueError as exc:result['legacy_rules'].append({'rule':rule,'reason':str(exc)})
    result['entry_exhaustion_default']=default_exhaustion((indicators.get('atr') or {}).get('period',14))
    result['candle_features']=CANDLE_FEATURES
    return result


@router.post('/exhaustion/preview')
async def exhaustion_preview(payload:dict,db=Depends(get_db),user_id=Depends(get_current_user_id)):
    from sqlalchemy import text
    await db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
    from ..models.backoffice import DecisionLog
    from ..services.exhaustion_runtime import prepare_user_exhaustion
    from ..services.indicators_provider import get_merged_indicators
    try: draft=validate_exhaustion(payload.get('config'))
    except ValueError as e: raise HTTPException(422,str(e)) from e
    # User-owned recent evaluation supplies context; no execution or persistence.
    query=select(DecisionLog).where(DecisionLog.user_id==user_id)
    if payload.get('symbol'):query=query.where(DecisionLog.symbol==payload['symbol'])
    decision=(await db.execute(query.order_by(DecisionLog.created_at.desc()).limit(1))).scalar_one_or_none()
    if not decision:raise HTTPException(404,'Nenhuma avaliação disponível para prévia')
    from datetime import datetime,timezone
    merged=await get_merged_indicators(db,[decision.symbol])
    asset={'symbol':decision.symbol,'_merged_indicators':merged.get(decision.symbol),'indicators':{}}
    metrics=decision.metrics or {}
    for field in ('price','market_cap','volume_24h','change_24h'):
        asset[field]=metrics.get(field)
    asset['_price_source_at']=(metrics.get('price_envelope') or {}).get('source_at')
    score=await config_service.get_config(db,'score',user_id)
    from ..services.canonical_indicator_config import load_canonical_indicator_config
    indicators,_=await load_canonical_indicator_config(db)
    saved=score.get('entry_exhaustion') or default_exhaustion((indicators.get('atr') or {}).get('period',14))
    at=datetime.now(timezone.utc)
    before=await prepare_user_exhaustion(db,[asset],saved,user_id,evaluated_at=at)
    after=await prepare_user_exhaustion(db,[asset],draft,user_id,evaluated_at=at)
    return {'symbol':decision.symbol,'evaluated_at':at.isoformat(),'saved':before[0]['_entry_exhaustion'],'draft':after[0]['_entry_exhaustion'],'read_only':True}
