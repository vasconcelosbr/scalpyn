"""Registered one-at-a-time candidate diagnostics; never retunes the live gate."""
import numpy as np
from scipy.optimize import minimize
from scipy.special import expit,logit
from .contracts import CATALOG
from .model import calibration


def numeric_feature(row,name):
    value=row['decision'].get('features',{}).get(name,{}).get('value')
    return float(value) if isinstance(value,(int,float)) and not isinstance(value,bool) and np.isfinite(value) else None


def candidates(train,validation,policy):
    results=[]
    for name in CATALOG['development_candidates']:
        a=[r for r in train if numeric_feature(r,name) is not None];b=[r for r in validation if numeric_feature(r,name) is not None]
        item={'name':name,'family':name,'training_n':len(a),'validation_n':len(b),'selection':'NONE_AUTOMATIC','method':'REGULARIZED_OFFSET_LOGISTIC_DIAGNOSTIC'}
        if policy.development_min_observations is None or min(len(a),len(b))<policy.development_min_observations or len({r['target'] for r in a})<2:
            results.append({**item,'status':'UNAVAILABLE','absence_reason':'CANDIDATE_SAMPLE_REQUIRED'});continue
        mean=float(np.mean([numeric_feature(r,name) for r in a]));scale=float(np.std([numeric_feature(r,name) for r in a]))
        if scale==0:results.append({**item,'status':'UNAVAILABLE','absence_reason':'CONSTANT_FEATURE'});continue
        x=np.array([(numeric_feature(r,name)-mean)/scale for r in a]);y=np.array([r['target'] for r in a]);offset=logit([r['p_null'] for r in a])
        def objective(beta):eta=offset+beta[0]*x;return np.sum(np.logaddexp(0,eta)-y*eta)+.5*(beta[0]/policy.beta_prior_sigma)**2
        fitted=minimize(objective,[0.]);coefficient=float(fitted.x[0]);pred=expit(logit([r['p_null'] for r in b])+coefficient*np.array([(numeric_feature(r,name)-mean)/scale for r in b]))
        results.append({**item,'status':'TESTED_DEVELOPMENT_ONLY' if fitted.success else 'OPTIMIZATION_FAILED','coefficient':coefficient,
            'training_transform':{'mean':mean,'scale':scale},'calibration':calibration([r['target'] for r in b],pred,[r['p_null'] for r in b],policy),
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
