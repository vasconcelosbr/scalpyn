"""Past-only stationary OHLC spot null using the exact conditional E0 labeler."""
import math
import numpy as np
from .labels import conditional_label


def simulate(row,past,cfg):
    c=cfg.contract;s=c['statistics'];d=row['decision_time']
    bars=sorted((b for b in past if b['time']+60<=d),key=lambda b:b['time'])
    pairs=[(a,b) for a,b in zip(bars,bars[1:]) if b['time']-a['time']==60]
    if len(pairs)<s['minimum_null_prior_bars']:return {'status':'UNAVAILABLE','absence_reason':'NULL_PRIOR_WARMUP'}
    vectors=np.array([[math.log(b[k]/a['close']) for k in ('open','high','low','close')] for a,b in pairs]);vectors-=vectors[:,3].mean()
    rng=np.random.default_rng(cfg.policy.seed+int(d));results=[];n=int(s['null_paths_per_opportunity']);start=int(d)//60*60
    length=math.ceil((c['eligibility']['W_seconds']+c['eligibility']['H_seconds'])/60)+3
    for _ in range(n):
        idx=int(rng.integers(len(pairs)));price=row['reference_price'];path={}
        for offset in range(length):
            values=price*np.exp(vectors[idx]);t=start+offset*60
            path[t]=dict(zip(('open','high','low','close'),map(float,values)));price=values[3]
            contiguous=idx+1<len(pairs) and pairs[idx+1][1]['time']-pairs[idx][1]['time']==60
            idx=idx+1 if contiguous and rng.random()>=1/s['null_mean_block_bars'] else int(rng.integers(len(pairs)))
        results.append(conditional_label(row,path,path,c,[]))
    usable=[r for r in results if r['state'] in ('TP','SL','TIMEOUT','NO_FILL')];filled=[r for r in usable if r['state']!='NO_FILL']
    if len(usable)!=n:return {'status':'UNAVAILABLE','absence_reason':'NULL_PATH_UNRESOLVED','paths':n,'resolved':len(usable)}
    return {'status':'AVAILABLE','scenario':'SPOT_CONDITIONAL_OHLC','paths':n,'prior_max_close_at':bars[-1]['time']+60,
        'p_null_fill':len(filled)/n,'p_null_TP_given_fill':sum(r['state']=='TP' for r in filled)/len(filled) if filled else None,
        'p_null_SL_given_fill':sum(r['state']=='SL' for r in filled)/len(filled) if filled else None,
        'p_null_TO_given_fill':sum(r['state']=='TIMEOUT' for r in filled)/len(filled) if filled else None,
        'mean_net_pct_given_fill':float(np.mean([r['net_conditional_pct'] for r in filled])) if filled else None,
        'mean_net_pct_per_opportunity':sum(r.get('net_conditional_pct',0) for r in usable)/n,
        'funding_status':'NOT_APPLICABLE_SPOT','validation_complete':False}
