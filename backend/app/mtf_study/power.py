"""Monte Carlo O'Brien-Fleming spending and stationary-calendar power diagnostics."""
import numpy as np
from scipy.stats import norm


def sequential_boundaries(policy,simulations):
    rng=np.random.default_rng(policy.seed);fractions=np.array(policy.interim_fractions,float)
    if np.any(np.diff(fractions)<=0) or fractions[-1]!=1 or fractions[0]<=0:raise ValueError('ORDERED_INFORMATION_FRACTIONS_REQUIRED')
    z=np.cumsum(rng.normal(size=(simulations,len(fractions)))*np.sqrt(np.diff(np.r_[0,fractions])),axis=1)/np.sqrt(fractions)
    alive=np.ones(simulations,bool);spent=0.;out=[]
    for index,fraction in enumerate(fractions):
        target=float(1-norm.cdf(norm.ppf(1-policy.one_sided_alpha)/np.sqrt(fraction)))
        if fraction<policy.efficacy_min_fraction:out.append({'fraction':float(fraction),'boundary':None,'alpha_spent':0});continue
        increment=max(0,target-spent);conditional=min(1,increment/max(float(alive.mean()),1/simulations))
        boundary=float(np.quantile(z[alive,index],1-conditional,method='higher')) if alive.any() else None
        crossed=alive & (z[:,index]>boundary);alive[crossed]=False;spent=float((~alive).mean())
        out.append({'fraction':float(fraction),'boundary':boundary,'alpha_spent_target':target,'alpha_crossing_simulated':spent})
    return {'looks':out,'simulations':simulations,'seed':policy.seed,'method':'JOINT_GAUSSIAN_ALPHA_SPENDING_MONTE_CARLO','empirical_trading_power':False}


def bootstrap_power(returns,decision_times,policy,simulations):
    if len(returns)<2:return {'status':'UNAVAILABLE','absence_reason':'RETURN_SAMPLE_REQUIRED'}
    # Use actual calendar gaps, not adjacent trades as surrogate equal-time bins.
    values=np.asarray(returns,float);times=np.asarray(decision_times,float);bins=np.floor((times-times.min())/900).astype(int);length=int(bins.max())+1
    if len(set(times//86400))<2:return {'status':'UNAVAILABLE','absence_reason':'MULTIPLE_CALENDAR_CLUSTERS_REQUIRED'}
    sums=np.zeros(length);counts=np.zeros(length);centered=values-values.mean()+policy.planned_effect_pct
    np.add.at(sums,bins,centered);np.add.at(counts,bins,1)
    rng=np.random.default_rng(policy.seed);means=[]
    for _ in range(simulations):
        idx=int(rng.integers(length));total=0.;n=0
        for _ in range(length):
            total+=sums[idx];n+=counts[idx]
            idx=int(rng.integers(length)) if rng.random()<min(1,900/policy.bootstrap_mean_block_seconds) else (idx+1)%length
        if n:means.append(total/n)
    if len(means)<2:return {'status':'UNAVAILABLE','absence_reason':'BOOTSTRAP_REPLICATES_REQUIRED'}
    noise=np.array(means)-np.mean(means);critical=float(np.quantile(noise,1-policy.one_sided_alpha));power=float(np.mean(np.array(means)-critical>policy.tau_pct))
    return {'status':'SIMULATED_AT_OBSERVED_DESIGN','power':power,'simulations':len(means),'observed_n':len(values),
        'hypothetical_mean_pct':policy.planned_effect_pct,'critical_error_pct':critical,
        'planned_n_power_verified':False,'absence_reason':'OBSERVED_DESIGN_IS_NOT_PLANNED_EFFECTIVE_N'}
