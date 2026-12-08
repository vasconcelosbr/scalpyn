"""Observed-decision research inference; no profile freeze or order capability."""
import time
import httpx
from sqlalchemy import text
from .contracts import digest,missing
from .model import predict
from .transforms import apply_features,finite
from . import repository as repo


def fingerprint(row):
    reference=(row.get('score_snapshot') or {}).get('value') or {}
    return digest({key:row.get(key) for key in ('candle_close_at','plan','populations')} |
                  {'features':{k:{'status':v.get('status'),'value':v.get('value')} for k,v in row.get('features',{}).items()}} |
                  {'profile_version':reference.get('config_version'),
                   'costs':(row.get('costs_snapshot') or {}).get('value')})


def model_blocker(row,artifact,cfg):
    if not row.get('populations',{}).get('P2') or not (row.get('plan') or {}).get('valid'):
        return 'ELIGIBLE_P2_AND_VALID_PLAN_REQUIRED'
    if not artifact:return 'PRIOR_DEVELOPMENT_ARTIFACT_REQUIRED'
    report=artifact['value'];model=report.get('model') or {}
    if artifact['available_at_observed']>row['decision_time'] or report['analysis_cutoff']>=row['decision_time']:
        return 'MODEL_NOT_AVAILABLE_AT_DECISION'
    if model.get('status')!='FITTED':return 'MODEL_DIAGNOSTICS_AND_SAMPLE_REQUIRED'
    if (report.get('calibration') or {}).get('status')!='PASS':return 'DEVELOPMENT_CALIBRATION_REQUIRED'
    if model['training_max_available_at']>report['analysis_cutoff']:return 'TRAINING_CUTOFF_VIOLATION'
    version=((row.get('score_snapshot') or {}).get('value') or {}).get('config_version')
    if version not in report.get('inference_profile_versions',[]):return 'CURRENT_PROFILE_VERSION_REQUIRES_DEVELOPMENT'
    if digest((row.get('costs_snapshot') or {}).get('value')) not in report.get('inference_cost_versions',[]):
        return 'CURRENT_COSTS_REQUIRE_DEVELOPMENT'
    return None


def infer(row,artifact,null,cfg):
    reason=model_blocker(row,artifact,cfg)
    if reason:return missing(reason)
    if null.get('status')!='AVAILABLE' or not finite(null.get('p_null_TP_given_fill')) or not 0<null['p_null_TP_given_fill']<1:
        return missing('CURRENT_NONDEGENERATE_NULL_REQUIRED')
    if null.get('prior_max_close_at',float('inf'))>row['decision_time']:return missing('NULL_FUTURE_DATA')
    report=artifact['value'];features=apply_features(row['features'],report.get('feature_transform',{}))
    values={key:features.get(key,{}).get('value') for key in ('zone_distance_atr','atr_pct')}
    if not all(finite(v) for v in values.values()):return missing('MODEL_FEATURES_REQUIRED')
    prediction=predict(report['model'],[{**values,'p_null':null['p_null_TP_given_fill']}],cfg.policy.confidence)
    if not prediction:return missing('MODEL_DIAGNOSTICS_REQUIRED')
    return {'status':'AVAILABLE','value':prediction['mean'][0],'credibility_interval':prediction['credibility_interval'][0],
            'confidence':cfg.policy.confidence,'null_probability':null['p_null_TP_given_fill'],
            'condition':'P(TP | P2, filled, E0, BTC_USDT spot)',
            'calibrated':True,'validation_scope':'DEVELOPMENT_VALIDATION_ONLY',
            'final_forward_validated':False,'operational_authority':False,
            'training_n':report['development']['train_n'],'validation_n':report['development']['validation_n'],
            'effective_n_return':report.get('populations',{}).get('P2',{}).get('return_per_fill',{}).get('N_effective_return'),'posterior_diagnostics':report['model']['diagnostics'],
            'model_available_at':artifact['available_at_observed'],'analysis_cutoff':report['analysis_cutoff']}


def project(signal,sidecar,cfg,now):
    """Do not project an old decision estimate onto changed live inputs."""
    if not sidecar:return {**signal,'probability':missing('DECISION_INFERENCE_PENDING')}
    value=sidecar['value']
    if now-value['decision_time']>cfg.operation_stale_seconds:
        return {**signal,'probability':missing('PREDICTION_EXPIRED')}
    if value['fingerprint']!=fingerprint(signal):
        return {**signal,'probability':missing('LIVE_INPUTS_CHANGED_AWAIT_CAPTURE')}
    return {**signal,'probability':value['probability'],
            'features':{**signal['features'],**value.get('derived_features',{})},
            'research_inference':{k:value.get(k) for k in ('decision_time','decision_run_id','analysis_id','null')}}


async def refresh_prediction(db,uid,cfg):
    row=await repo.current(db,uid,cfg.spec_hash())
    if not row:return
    old=(await db.execute(text("SELECT 1 FROM mtf_study_snapshots WHERE user_id=:uid AND spec_hash=:spec AND source='study_prediction' AND observed_bucket=:bucket"),
                         dict(uid=uid,spec=cfg.spec_hash(),bucket=row['observed_bucket']))).scalar_one_or_none()
    if old:return
    found=(await db.execute(text("SELECT id,payload FROM mtf_study_snapshots WHERE user_id=:uid AND spec_hash=:spec AND source='study_analysis' AND available_at_observed<=:at ORDER BY available_at_observed DESC LIMIT 1"),
                           dict(uid=uid,spec=cfg.spec_hash(),at=row['decision_time']))).mappings().first()
    artifact=found['payload'] if found else None
    reason=model_blocker(row,artifact,cfg);null=missing('ELIGIBLE_DECISION_AND_MODEL_REQUIRED')
    if not reason:
        from .collector import get_public,normalize_spot
        from .spot_null import simulate
        end=int(row['decision_time'])//60*60;start=end-(cfg.contract['statistics']['minimum_null_prior_bars']+1)*60;past=[]
        try:
            async with httpx.AsyncClient(timeout=15,follow_redirects=False) as client:
                for lo in range(start,end,900*60):
                    raw,_=await get_public(client,'candlesticks',{'currency_pair':cfg.contract['instrument']['contract'],'interval':'1m','from':lo,'to':min(end,lo+900*60)-1})
                    past.extend(normalize_spot(raw))
            null=simulate(row,past,cfg)
            null['availability']='RECONSTRUCTED_PAST_CANDLES'
        except (httpx.HTTPError,KeyError,TypeError,ValueError):
            # Retry later; never turn a temporary network failure into a label.
            return
    probability=missing(reason) if reason else infer(row,artifact,null,cfg)
    payload={'status':'AVAILABLE','instrument':cfg.contract['instrument'],'available_at_observed':time.time(),
             'value':{'decision_run_id':row['run_id'],'decision_time':row['decision_time'],'fingerprint':fingerprint(row),
                      'analysis_id':found['id'] if found else None,'probability':probability,'null':null,
                      'derived_features':{'bb_width_percentile':apply_features(row['features'],(artifact or {}).get('value',{}).get('feature_transform',{}))['bb_width_percentile']}}}
    await repo.snapshot(db,uid,cfg,'study_prediction','15m',row['candle_close_at'],payload,observed_bucket=row['observed_bucket'])
    await db.commit()
