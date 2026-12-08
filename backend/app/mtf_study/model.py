"""Development-only offset logistic model. Explicit cutoffs, day effects and diagnostics.

The posterior sampler is random-walk Metropolis with a Laplace preconditioner.
Reported ESS is Monte Carlo posterior ESS, never an effective trade sample.
"""
import math
import numpy as np
from scipy.optimize import minimize
from scipy.special import expit,logit
from .contracts import digest


def split_development(records,cutoff,cfg):
    eligible=sorted([r for r in records if r['label_resolved_at']<=cutoff and r['label_available_at']<=cutoff and r['decision_time']<=cutoff],key=lambda r:r['decision_time'])
    if not eligible:return [],[],None
    split=int(len(eligible)*cfg.policy.development_train_fraction)
    if split==0 or split==len(eligible):return [],[],None
    boundary=eligible[split]['decision_time'];embargo=cfg.contract['eligibility']['W_seconds']+cfg.contract['eligibility']['H_seconds']+cfg.policy.embargo_additional_seconds
    train=[r for r in eligible[:split] if r['decision_time']+embargo<boundary and r['label_available_at']<boundary]
    validation=[r for r in eligible[split:] if r['decision_time']>=boundary+embargo]
    return train,validation,boundary


def transforms(train):
    return {key:np.quantile([r[key] for r in train],[1/3,2/3]).tolist() for key in ('zone_distance_atr','atr_pct')}


def design(rows,cuts):
    zone=np.searchsorted(cuts['zone_distance_atr'],[r['zone_distance_atr'] for r in rows],side='right')
    atr=np.searchsorted(cuts['atr_pct'],[r['atr_pct'] for r in rows],side='right')
    columns=[np.ones(len(rows)),zone==1,zone==2,atr==1,atr==2]
    if cuts.get('include_trigger'):columns.append([r['trigger_present'] for r in rows])
    return np.column_stack(columns).astype(float)


def diagnostics(chains):
    # Split chains for a conservative between/within convergence diagnostic.
    half=chains.shape[1]//2;x=np.concatenate([chains[:,:half],chains[:,-half:]],axis=0)
    m,n,p=x.shape;within=np.var(x,axis=1,ddof=1).mean(axis=0);between=n*np.var(x.mean(axis=1),axis=0,ddof=1)
    variance=(n-1)/n*within+between/n;rhat=np.sqrt(variance/np.maximum(within,1e-15));ess=[]
    centered=x-x.mean(axis=1,keepdims=True)
    for j in range(p):
        rho=[]
        for lag in range(1,n):
            ac=float((centered[:,:n-lag,j]*centered[:,lag:,j]).mean())
            rho.append(1-(within[j]-ac)/max(variance[j],1e-15))
            if len(rho)%2==0 and sum(rho[-2:])<=0:rho=rho[:-2];break
        ess.append(float(min(m*n,m*n/max(1,1+2*sum(rho)))))
    return {'split_rhat_max':float(rhat.max()),'posterior_ess_min':min(ess),'posterior_ess_by_parameter':ess}


def fit(rows,cfg,*,include_trigger=False):
    p=cfg.policy;settings=cfg.model_parameters
    if p.day_effect_prior_sigma is None:return {'status':'UNAVAILABLE','absence_reason':'DAY_EFFECT_PRIOR_REQUIRED'}
    if not rows or len({r['target'] for r in rows})<2:return {'status':'UNAVAILABLE','absence_reason':'BOTH_OUTCOMES_REQUIRED'}
    cuts=transforms(rows);cuts['include_trigger']=include_trigger
    x=design(rows,cuts);days=sorted({int(r['decision_time']//86400) for r in rows});idx=np.array([days.index(int(r['decision_time']//86400)) for r in rows]);y=np.array([r['target'] for r in rows]);offset=logit([r['p_null'] for r in rows]);k=x.shape[1];dim=k+len(days)
    if not np.isfinite(offset).all():return {'status':'UNAVAILABLE','absence_reason':'NONDEGENERATE_NULL_REQUIRED'}
    scales=np.r_[np.repeat(p.beta_prior_sigma,k),np.repeat(p.day_effect_prior_sigma,len(days))]
    def objective(theta):
        eta=offset+x@theta[:k]+theta[k:][idx]
        return float(np.sum(np.logaddexp(0,eta)-y*eta)+.5*np.sum((theta/scales)**2))
    mode=minimize(objective,np.zeros(dim),method='BFGS')
    if not mode.success and np.linalg.norm(mode.jac)>1e-3:return {'status':'UNAVAILABLE','absence_reason':'MODEL_OPTIMIZATION_FAILED'}
    covariance=np.asarray(mode.hess_inv);proposal=np.linalg.cholesky(covariance+np.eye(dim)*1e-10)*settings['proposal_scale']*2.38/math.sqrt(dim)
    rng=np.random.default_rng(p.seed);chains=[];accept=[]
    for _ in range(int(settings['chains'])):
        theta=mode.x+rng.normal(size=dim)*scales*.1;energy=objective(theta);samples=[];accepted=0
        for step in range(int(settings['warmup']+settings['draws'])):
            candidate=theta+proposal@rng.normal(size=dim);next_energy=objective(candidate)
            if math.log(rng.random())<energy-next_energy:theta=candidate;energy=next_energy;accepted+=1
            if step>=settings['warmup']:samples.append(theta.copy())
        chains.append(samples);accept.append(accepted/(settings['warmup']+settings['draws']))
    chains=np.array(chains);diag=diagnostics(chains);ok=diag['split_rhat_max']<=settings['max_rhat'] and diag['posterior_ess_min']>=settings['min_posterior_ess']
    beta=chains[:,:,:k].reshape(-1,k)
    return {'status':'FITTED' if ok else 'DIAGNOSTICS_FAILED','cuts':cuts,'beta_draws':beta.tolist(),'diagnostics':diag,
            'acceptance_by_chain':accept,'day_prior_sigma':p.day_effect_prior_sigma,'days':days,'training_n':len(rows),
            'training_max_available_at':max(r['label_available_at'] for r in rows),'training_ids':[r['id'] for r in rows],
            'parameter_interval_credibility':np.quantile(beta,[(1-p.confidence)/2,(1+p.confidence)/2],axis=0).tolist(),
            'posterior_method':'PRECONDITIONED_METROPOLIS_FIXED_GAUSSIAN_DAY_PRIOR','operational_authority':False}


def predict(model,rows,confidence):
    if model['status']!='FITTED':return None
    x=design(rows,model['cuts']);beta=np.array(model['beta_draws']);base=logit([r['p_null'] for r in rows])[:,None]+x@beta.T
    # Integrate a previously unseen day's random effect without using its outcomes.
    nodes,weights=np.polynomial.hermite.hermgauss(20);prob=np.zeros_like(base)
    for node,weight in zip(nodes,weights):prob+=weight*expit(base+math.sqrt(2)*model['day_prior_sigma']*node)/math.sqrt(math.pi)
    return {'mean':prob.mean(axis=1).tolist(),'credibility_interval':np.quantile(prob,[(1-confidence)/2,(1+confidence)/2],axis=1).T.tolist()}


def calibration(y,probability,null_probability,policy):
    y=np.asarray(y);p=np.asarray(probability);q=np.asarray(null_probability)
    if len(y)<2 or len(set(y))<2 or np.any((p<=0)|(p>=1)):return {'status':'UNAVAILABLE','absence_reason':'CALIBRATION_OUTCOMES_REQUIRED'}
    z=logit(p)
    def loss(v):eta=v[0]+v[1]*z;return np.sum(np.logaddexp(0,eta)-y*eta)
    fitted=minimize(loss,[0.,1.],method='BFGS');intercept,slope=map(float,fitted.x)
    brier=float(np.mean((p-y)**2));null_brier=float(np.mean((q-y)**2));skill=1-brier/null_brier if null_brier>0 else None
    valid=bool(fitted.success and policy.calibration_slope[0]<=slope<=policy.calibration_slope[1] and abs(intercept)<=policy.calibration_intercept_abs_max and skill is not None and skill>0)
    return {'status':'PASS' if valid else 'FAIL','n':len(y),'slope':slope,'intercept':intercept,'brier':brier,'null_brier':null_brier,'brier_skill':skill,
            'calibrator':{'intercept':intercept,'slope':slope},'scope':'DEVELOPMENT_VALIDATION_ONLY'}
