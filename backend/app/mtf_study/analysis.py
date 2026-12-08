"""Reproducible development report. Live mutable policy is never a fixed-policy test."""
from copy import deepcopy
import math
import time
import numpy as np
from scipy.stats import norm
from sqlalchemy import text
from . import repository as repo
from . import mechanics
from .model import split_development,fit,predict,calibration
from .statistics import report
from .contracts import CATALOG,digest


def sequential_plan(policy,information_fraction,z_statistic):
    """OBF-type alpha spending; diagnostic only, never an automatic approval.

    The nominal spent alpha is not a repeated-look critical boundary. Joint
    crossing calibration is required before any sequential efficacy decision.
    """
    if not 0<information_fraction<=1:return {'status':'UNAVAILABLE'}
    boundary=norm.ppf(1-policy.one_sided_alpha)/math.sqrt(information_fraction)
    spent=float(1-norm.cdf(boundary))
    cp=float(1-norm.cdf((norm.ppf(1-policy.one_sided_alpha)-z_statistic/math.sqrt(information_fraction))/math.sqrt(1-information_fraction))) if information_fraction<1 else float(z_statistic>norm.ppf(1-policy.one_sided_alpha))
    return {'alpha_spent':spent,'conditional_power':cp,'futility':cp<policy.conditional_power_futility,
        'early_efficacy_allowed':information_fraction>=policy.efficacy_min_fraction,'efficacy_boundary':None,
        'status':'PLANNING_ONLY_JOINT_BOUNDARY_CALIBRATION_REQUIRED'}


def summarize(records,cfg,counts,cutoff):
    result=report(cfg,counts);resolved=[r for r in records if r['label_resolved_at']<=cutoff and r['label_available_at']<=cutoff]
    result.update(analysis_cutoff=cutoff,scenario='SPOT_CONDITIONAL_OHLC',scope='DEVELOPMENT_OBSERVATIONAL',
        populations={},model={'status':'UNAVAILABLE','absence_reason':'DEVELOPMENT_SAMPLE_REQUIRED'},
        candidates_tested=[],candidate_catalog=CATALOG['development_candidates'],
        e1={'status':'UNAVAILABLE','absence_reason':'OBSERVED_E1_ORDER_EVENTS_REQUIRED'})
    from .power import sequential_boundaries,bootstrap_power,planned_bootstrap_power
    result['sequential_design']=sequential_boundaries(cfg.policy,cfg.model_parameters['power_simulations'])
    c=deepcopy(cfg.contract);c['statistics'].update(resamples=cfg.policy.bootstrap_resamples,seed=cfg.policy.seed,mean_block_seconds=cfg.policy.bootstrap_mean_block_seconds)
    for pop in ('P1','P2','P3'):
        rows=[r for r in resolved if r['decision']['populations'][pop]]
        # First eligible observation of a candle, so repeated live scores never
        # inflate the sample. P3 is selected before deduplication.
        unique={}
        for r in sorted(rows,key=lambda r:r['decision_time']):unique.setdefault(r['decision']['candle_close_at'],r)
        rows=list(unique.values());filled=[r for r in rows if r['label']['state'] in ('TP','SL','TIMEOUT')];values=[dict(r['label'],decision_time=r['decision_time']) for r in filled]
        start=min((r['decision_time'] for r in rows),default=cutoff);end=max((r['decision_time'] for r in rows),default=cutoff)+900
        stats=mechanics.bootstrap(values,start,end,c)
        known=[r for r in rows if r['label']['state'] in ('TP','SL','TIMEOUT','NO_FILL')]
        result['populations'][pop]={'n_opportunities':len(rows),'n_filled':len(filled),'n_unavailable':len(rows)-len(known),
            'n_timeout':sum(r['label']['state']=='TIMEOUT' for r in filled),'return_per_fill':stats,
            'mean_net_per_opportunity_pct':sum(r['label'].get('net_conditional_pct',0) for r in known)/len(known) if known else None,
            'excluded_fraction':(len(rows)-len(known))/len(rows) if rows else None}
        if pop=='P3':
            returns=[r['label']['net_conditional_pct'] for r in filled];times=[r['decision_time'] for r in filled]
            result['power_simulation']=bootstrap_power(returns,times,cfg.policy,cfg.model_parameters['power_simulations'])
            result['planned_power_simulation']=planned_bootstrap_power(returns,times,stats.get('N_effective_return'),cfg.policy,cfg.model_parameters['power_simulations'])
            result['bootstrap_power_verified']=result['planned_power_simulation']['planned_n_power_verified']
    training=[]
    for r in resolved:
        row=r['decision'];label=r['label'];null=label.get('null',{});features=row.get('features',{})
        if not row['populations']['P1'] or label['state'] not in ('TP','SL','TIMEOUT') or null.get('status')!='AVAILABLE':continue
        pnull=null.get('p_null_TP_given_fill');zone=features.get('zone_distance_atr',{}).get('value');atr=features.get('atr_pct',{}).get('value')
        if pnull is None or not 0<pnull<1 or zone is None or atr is None:continue
        training.append({**r,'p_null':pnull,'target':int(label['state']=='TP'),'zone_distance_atr':zone,'atr_pct':atr,'trigger_present':int(row['populations']['P2'])})
    training=list({r['decision']['candle_close_at']:r for r in reversed(training)}.values())
    p1train,p1val,_=split_development(training,cutoff,cfg)
    result['trigger_effect_P1']={'status':'UNAVAILABLE','absence_reason':'P1_BOTH_TRIGGER_GROUPS_AND_SAMPLE_REQUIRED','causal_claim':False}
    minimum=cfg.policy.development_min_observations
    if minimum is not None and min(len(p1train),len(p1val))>=minimum and len({r['trigger_present'] for r in p1train})==2:
        effect=fit(p1train,cfg,include_trigger=True);effect.pop('beta_draws',None)
        result['trigger_effect_P1']={**effect,'population':'P1','trigger_coefficient_index':5,'causal_claim':False,'scope':'CONDITIONAL_ASSOCIATION_ONLY'}
    train,validation,boundary=split_development([r for r in training if r['decision']['populations']['P2']],cutoff,cfg)
    from .transforms import fit_features,apply_records
    result['feature_transform']=fit_features(train,cfg.policy.development_min_observations)
    train=apply_records(train,result['feature_transform']);validation=apply_records(validation,result['feature_transform'])
    from .development import candidates,confluence_calibrator
    result['candidate_diagnostics']=candidates(train,validation,cfg.policy)
    result['confluence_calibrator']=confluence_calibrator(train,validation,cfg.policy)
    result['development']={'train_n':len(train),'validation_n':len(validation),'boundary':boundary,'final_forward_n':0,
        'profile_versions':sorted({((r['decision'].get('score_snapshot') or {}).get('value') or {}).get('config_version','unknown') for r in resolved})}
    result['inference_profile_versions']=sorted({((r['decision'].get('score_snapshot') or {}).get('value') or {}).get('config_version','unknown') for r in train+validation})
    result['inference_cost_versions']=sorted({digest(r['decision'].get('costs_snapshot',{}).get('value')) for r in train+validation})
    minimum=cfg.policy.development_min_observations
    if minimum is not None and len(train)>=minimum and len(validation)>=minimum:
        model=fit(train,cfg);result['model']=model;result['candidates_tested'].append({'name':'offset_zone_atr_day_v1','training_ids':model.get('training_ids',[]),'status':model['status']})
        prediction=predict(model,validation,cfg.policy.confidence)
        if prediction:
            result['calibration']=calibration([r['target'] for r in validation],prediction['mean'],[r['p_null'] for r in validation],cfg.policy)
        # Draws stay in the persisted artifact; the HTTP report strips them.
    # This stream continuously follows live profile edits. No retrospective
    # label, development fit or test fixture may promote it to APPROVED.
    return result


async def refresh_report(db,uid,cfg):
    now=time.time();bucket=int(now)//3600*3600
    old=(await db.execute(text("SELECT 1 FROM mtf_study_snapshots WHERE user_id=:uid AND spec_hash=:spec AND source='study_analysis' AND observed_bucket=:bucket LIMIT 1"),dict(uid=uid,spec=cfg.spec_hash(),bucket=bucket))).scalar_one_or_none()
    if old:return
    records=(await db.execute(text("SELECT d.id,d.decision_time,d.payload AS decision,l.label_resolved_at,l.label_available_at,l.payload AS label FROM mtf_study_labels l JOIN mtf_study_decisions d ON d.id=l.decision_id WHERE d.user_id=:uid AND d.spec_hash=:spec AND l.scenario='SPOT_CONDITIONAL_OHLC' AND l.label_available_at<=:cutoff ORDER BY d.decision_time"),dict(uid=uid,spec=cfg.spec_hash(),cutoff=now))).mappings().all()
    value=summarize(records,cfg,await repo.funnel(db,uid,cfg.spec_hash()),now)
    payload={'instrument':cfg.contract['instrument'],'status':'AVAILABLE','value':value,'available_at_observed':time.time(),'absence_reason':None}
    await repo.snapshot(db,uid,cfg,'study_analysis','1h',bucket,payload,observed_bucket=bucket)
    await db.commit()
