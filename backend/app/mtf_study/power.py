"""Monte Carlo O'Brien-Fleming spending and stationary-calendar power diagnostics."""
import numpy as np
import math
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


def planned_bootstrap_power(returns,decision_times,observed_effective_n,policy,simulations):
    """Resample the planned calendar horizon, preserving empty bins and clustering.

    Power is a design simulation under the declared alternative, never evidence
    of realized advantage. The achieved effective N is checked independently.
    """
    if policy.development_min_observations is None or len(returns)<policy.development_min_observations:
        return {'status':'UNAVAILABLE','absence_reason':'PLANNED_POWER_DEVELOPMENT_SAMPLE_REQUIRED','planned_n_power_verified':False}
    if observed_effective_n is None or not np.isfinite(observed_effective_n) or observed_effective_n<=0:
        return {'status':'UNAVAILABLE','absence_reason':'OBSERVED_EFFECTIVE_N_REQUIRED','planned_n_power_verified':False}
    values=np.asarray(returns,float);times=np.asarray(decision_times,float)
    if len(set(times//86400))<2:
        return {'status':'UNAVAILABLE','absence_reason':'MULTIPLE_CALENDAR_CLUSTERS_REQUIRED','planned_n_power_verified':False}
    bins=np.floor((times-times.min())/900).astype(int);length=int(bins.max())+1
    target_bins=max(1,math.ceil(length*policy.forward_effective_n/observed_effective_n))
    sums=np.zeros(length);counts=np.zeros(length)
    np.add.at(sums,bins,values-values.mean()+policy.planned_effect_pct);np.add.at(counts,bins,1)
    prefix=np.r_[0,np.cumsum(sums)];count_prefix=np.r_[0,np.cumsum(counts)]
    rng=np.random.default_rng(policy.seed);means=[];sample_sizes=[]
    def segment(prefix,start,size):
        cycles,remainder=divmod(size,length);end=start+remainder
        return cycles*prefix[-1]+(prefix[end]-prefix[start] if end<=length else prefix[-1]-prefix[start]+prefix[end-length])
    for _ in range(simulations):
        left=target_bins;total=0.;n=0
        while left:
            size=min(left,int(rng.geometric(min(1,900/policy.bootstrap_mean_block_seconds))))
            start=int(rng.integers(length));total+=segment(prefix,start,size);n+=segment(count_prefix,start,size);left-=size
        if n:means.append(total/n);sample_sizes.append(n)
    if len(means)<2:
        return {'status':'UNAVAILABLE','absence_reason':'PLANNED_REPLICATES_REQUIRED','planned_n_power_verified':False}
    means=np.array(means);variance=float(np.var(means,ddof=1));iid=float(np.var(values,ddof=1))
    achieved=iid/variance if variance>0 else None
    noise=means-means.mean();critical=float(np.quantile(noise,1-policy.one_sided_alpha))
    success=int(np.sum(means-critical>policy.tau_pct));n=len(means);power=success/n
    z=float(norm.ppf((1+policy.confidence)/2));denom=1+z*z/n
    center=(power+z*z/(2*n))/denom;half=z*math.sqrt(power*(1-power)/n+z*z/(4*n*n))/denom
    verified=bool(achieved is not None and achieved>=policy.forward_effective_n and center-half>=policy.power)
    return {'status':'PLANNED_CALENDAR_DESIGN_SIMULATED','method':'STATIONARY_CALENDAR_RATIO',
            'target_effective_n':policy.forward_effective_n,'observed_effective_n':observed_effective_n,
            'observed_calendar_bins':length,'planned_calendar_bins':target_bins,
            'horizon_formula':'ceil(observed_calendar_bins * target_effective_n / observed_effective_n)',
            'achieved_effective_n_estimate':achieved,'achieved_n_formula':'var_individual_returns / var_planned_bootstrap_means',
            'var_individual_returns':iid,'var_planned_bootstrap_means':variance,
            'mean_simulated_fills':float(np.mean(sample_sizes)),'valid_replicates':n,'empty_replicates':simulations-n,
            'successes':success,'power':power,'power_monte_carlo_interval':[center-half,center+half],
            'hypothetical_mean_pct':policy.planned_effect_pct,'critical_error_pct':critical,
            'planned_n_power_verified':verified,'final_forward_validated':False,'operational_authority':False,
            'limitations':['ASSUMES_DEVELOPMENT_DEPENDENCE_PERSISTS','MONTE_CARLO_INTERVAL_NOT_MODEL_UNCERTAINTY','MUTABLE_PROFILE_OBSERVATIONAL']}
