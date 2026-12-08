"""Registered one-at-a-time candidate diagnostics; never retunes the live gate."""
import numpy as np
from scipy.optimize import minimize
from scipy.special import expit,logit
from .contracts import CATALOG
from .model import calibration


def numeric_feature(row,name):
    value=row['decision'].get('features',{}).get(name,{}).get('value')
    return float(value) if isinstance(value,(int,float)) and not isinstance(value,bool) and np.isfinite(value) else None


def candidate_vector(row,name):
    if name!='candle_anatomy':
        value=numeric_feature(row,name)
        return None if value is None else [value]
    value=row['decision'].get('features',{}).get(name,{}).get('value')
    if not isinstance(value,dict):return None
    values=[value.get(k) for k in ('body','lower_wick','upper_wick')]
    if any(not isinstance(v,(int,float)) or isinstance(v,bool) or not np.isfinite(v) or not 0<=v<=1 for v in values):return None
    if not np.isclose(sum(values),1):return None
    return values


def candidates(train,validation,policy):
    results=[]
    for name in CATALOG['development_candidates']:
        a=[r for r in train if candidate_vector(r,name) is not None];b=[r for r in validation if candidate_vector(r,name) is not None]
        item={'name':name,'family':'macd' if name.startswith('macd_') else name,'training_n':len(a),'validation_n':len(b),'selection':'NONE_AUTOMATIC','method':'REGULARIZED_OFFSET_LOGISTIC_DIAGNOSTIC'}
        if policy.development_min_observations is None or min(len(a),len(b))<policy.development_min_observations or len({r['target'] for r in a})<2:
            results.append({**item,'status':'UNAVAILABLE','absence_reason':'CANDIDATE_SAMPLE_REQUIRED'});continue
        values=np.array([candidate_vector(r,name) for r in a]);mean=values.mean(axis=0);scale=values.std(axis=0);active=scale>0
        if not active.any():results.append({**item,'status':'UNAVAILABLE','absence_reason':'CONSTANT_FEATURE'});continue
        x=(values[:,active]-mean[active])/scale[active];y=np.array([r['target'] for r in a]);offset=logit([r['p_null'] for r in a])
        def objective(beta):eta=offset+x@beta;return np.sum(np.logaddexp(0,eta)-y*eta)+.5*np.sum((beta/policy.beta_prior_sigma)**2)
        fitted=minimize(objective,np.zeros(int(active.sum())))
        validation_x=(np.array([candidate_vector(r,name) for r in b])[:,active]-mean[active])/scale[active]
        pred=expit(logit([r['p_null'] for r in b])+validation_x@fitted.x)
        results.append({**item,'status':'TESTED_DEVELOPMENT_ONLY' if fitted.success else 'OPTIMIZATION_FAILED','coefficients':fitted.x.tolist(),
            'components':['body','lower_wick','upper_wick'] if name=='candle_anatomy' else [name],
            'training_transform':{'mean':mean.tolist(),'scale':scale.tolist(),'active':active.tolist()},'calibration':calibration([r['target'] for r in b],pred,[r['p_null'] for r in b],policy),
            'sign_inverted_automatically':False,'posterior_ess':None,'significance':'EXPLORATORY_NO_PROMOTION'})
    return results


def confluence_calibrator(train,validation,policy):
    def read(r):return r['decision'].get('confluence',{}).get('value')
    a=[r for r in train if read(r) is not None];b=[r for r in validation if read(r) is not None]
    if policy.development_min_observations is None or min(len(a),len(b))<policy.development_min_observations or len({r['target'] for r in a})<2:
        return {'status':'UNAVAILABLE','absence_reason':'CONFLUENCE_CALIBRATION_SAMPLE_REQUIRED'}
    x=np.array([(read(r)-50)/50 for r in a]);y=np.array([r['target'] for r in a])
    def loss(v):eta=v[0]+v[1]*x;return np.sum(np.logaddexp(0,eta)-y*eta)+.5*np.sum((v/policy.beta_prior_sigma)**2)
    fitted=minimize(loss,np.zeros(2));intercept,slope=map(float,fitted.x);p=expit(intercept+slope*np.array([(read(r)-50)/50 for r in b]))
    return {'status':'FITTED_DEVELOPMENT_ONLY' if fitted.success else 'OPTIMIZATION_FAILED','training_n':len(a),'validation_n':len(b),
        'intercept':intercept,'slope':slope,'sign_contrary_to_hypothesis':slope<0,'sign_inverted_automatically':False,
        'calibration':calibration([r['target'] for r in b],p,[r['p_null'] for r in b],policy)}
