"""Pure frozen smoke mechanics; observation adapter supplies explicit availability.

Extracted without algorithm changes from the approved smoke. No sockets, database,
exchange client, credentials or order APIs are imported by this module.
"""
from __future__ import annotations
import math, statistics, collections, datetime, types, bisect
import numpy as np
from .canonical import pivots, zones, pattern_conditions, passed
TF = {"1m":60,"5m":300,"15m":900,"1h":3600,"4h":14400,"1d":86400}

def utc(t):return datetime.datetime.fromtimestamp(t,datetime.timezone.utc).isoformat()

def normalize(raw):
 out={}
 for r in raw:
  b={'time':int(r['t']),**{k:float(r[v]) for k,v in [('open','o'),('high','h'),('low','l'),('close','c')]}}
  b['volume']=float(r['v']) if 'v' in r else None
  assert all(math.isfinite(b[k]) and b[k]>0 for k in ['open','high','low','close'])
  assert b['low']<=min(b['open'],b['close'])<=max(b['open'],b['close'])<=b['high']
  if b['time'] in out:assert out[b['time']]==b,'conflicting duplicate'
  out[b['time']]=b
 return [out[t] for t in sorted(out)]

def classify(points):
 h=[p for p in points if p['kind']=='H'];l=[p for p in points if p['kind']=='L']
 if len(h)<2 or len(l)<2:return {'direction':'UNAVAILABLE','classification':'UNAVAILABLE','sufficiency':'INSUFFICIENT'}
 hh=h[-1]['price']>h[-2]['price'];lh=h[-1]['price']<h[-2]['price'];hl=l[-1]['price']>l[-2]['price'];ll=l[-1]['price']<l[-2]['price']
 direction='UP' if hh and hl else 'DOWN' if lh and ll else 'NEUTRAL'
 return {'direction':direction,'classification':'TREND' if direction!='NEUTRAL' else 'MIXED' if hh and ll else 'RANGE','sufficiency':'SUFFICIENT'}

def integrity(bars,points,step):
 broken=None
 for b in bars:
  end=b['time']+step;known=[p for p in points if p['confirmed_at']<=end]
  if broken is not None:
   fresh=[p for p in known if p['time']>=broken]
   if all(sum(p['kind']==k for p in fresh)>=2 for k in ['H','L']):broken=None
  lows=[p for p in known if p['kind']=='L']
  if lows and b['close']<lows[-1]['price'] and broken is None:broken=end
 return {'intact':broken is None,'broken_at':broken}

def config(c):
 cfg=types.SimpleNamespace(**c['canonical_parameters_from_phase0']);cfg.stage=lambda name:c['eligibility'][name+'_timeframe'];return cfg

def frame(rows,tf,d,c,cfg):
 closed=[b for b in rows if b['time']+TF[tf]<=d]
 window=c['canonical_parameters_from_phase0']['candle_limits'][tf]
 bars=closed[-window:];ins=c['canonical_parameters_from_phase0']['atr'][tf]
 if len(bars)<ins['sample_window']:return {'error':'INDICATOR_WARMUP'}
 if any(y['time']-x['time']!=TF[tf] for x,y in zip(bars,bars[1:])):return {'error':'CONTEXT_GAP'}
 if d-bars[-1]['time']-TF[tf]>TF[tf]+c['eligibility']['freshness_tolerance_seconds']:return {'error':'STALE_CONTEXT'}
 n=ins['parameters']['period'];tr=[max(b['high']-b['low'],abs(b['high']-a['close']),abs(b['low']-a['close'])) for a,b in zip(bars,bars[1:])]
 atr=round(statistics.fmean(tr[-n:]),8);points=pivots(bars,tf,cfg)
 assert all(p['confirmed_at']<=d for p in points)
 return {'bars':bars,'atr':atr,'pivots':points,'regime':{**classify(points),**integrity(bars,points,TF[tf])},'available_at_reconstructed':bars[-1]['time']+TF[tf]}

def geometry(entry,stop,atr,resistance,c):
 e=c['eligibility'];fee=c['execution_hypotheses']['fees']['taker_per_side_pct'];target=entry*(1+e['target_pct']/100)
 distance=(entry-stop)/entry*100;minimum=max(e['min_stop_pct'],e['min_stop_trigger_atr']*atr/entry*100)
 cost=fee+c['execution_hypotheses']['primary_additional_slippage_hypothesis_pct_per_side'] if fee is not None else None
 reward=e['target_pct']-cost*(1+target/entry) if cost is not None else None
 risk=distance+cost*(1+stop/entry) if cost is not None else None
 rr=reward/risk if risk is not None and risk>0 else None
 checks={'stop_positive':stop>0,'stop_geometry':minimum<=distance<=e['max_stop_pct'],'positive_risk':risk is not None and risk>0,'net_rr':rr is not None and rr>=e['min_net_rr'],'resistance_space':resistance>=entry*(1+(e['target_pct']+e['resistance_buffer_pct'])/100)}
 return {'entry':entry,'stop':stop,'target':target,'distance_pct':distance,'min_distance_pct':minimum,'net_rr':rr,'checks':checks,'valid':all(checks.values())}

def evaluate(d,frames,c,cfg):
 row={'decision_time':d,'decision_time_utc':utc(d),'absent_gates':c['absent_gates'],'full_P3_eligible':None,'data_role':'DEVELOPMENT','gates':{}}
 if any('error' in f for f in frames.values()):row.update(status='DATA_UNAVAILABLE',errors={tf:f['error'] for tf,f in frames.items() if 'error' in f});return row
 row['feature_available_at_reconstructed']={tf:f['available_at_reconstructed'] for tf,f in frames.items()}
 assert max(row['feature_available_at_reconstructed'].values())<=d
 regimes={tf:frames[tf]['regime'] for tf in c['eligibility']['regime_timeframes']};row['regimes']=regimes
 row['gates']['regime']=all(r['sufficiency']=='SUFFICIENT' and r['intact'] and r['direction'] in ['UP','NEUTRAL'] and r['classification']!='MIXED' for r in regimes.values())
 trigger=frames['15m'];last=trigger['bars'][-1];ref=last['close'];zoneframe=frames['1h']
 detected=pattern_conditions(last,trigger['bars'][-2],trigger['atr'],cfg)
 names=[name for name in cfg.trigger_patterns if passed(detected[name])];row['trigger_patterns']=names;row['gates']['trigger']=bool(names)
 candidates=zones(zoneframe['pivots'],zoneframe['atr'],cfg,ref)
 supports=[z for z in candidates if z['type']=='SUPPORT' and z['low']<=ref]
 for z in supports:z['distance_atr']=max(z['low']-ref,ref-z['high'],0)/zoneframe['atr']
 support=min(supports,key=lambda z:(z['distance_atr'],-z['available_at'])) if supports else None
 resistance=min((z['low'] for z in candidates if z['type']=='RESISTANCE' and z['low']>ref),default=None)
 row.update(reference_price=ref,support=support,resistance=resistance,atr_trigger=trigger['atr'],zones=candidates)
 row['gates']['zone']=bool(support and support['distance_atr']<=c['eligibility']['zone_distance_atr_max'])
 anchors=[p for p in zoneframe['pivots'] if support and p['kind']=='L' and support['low']<=p['price']<=support['high'] and p['price']<ref]
 anchor=max(anchors,key=lambda p:p['time']) if anchors else None;row['anchor']=anchor
 row['gates']['anchor']=anchor is not None;row['gates']['resistance_exists']=resistance is not None
 if anchor and resistance:
  stop=anchor['price']-c['eligibility']['stop_buffer_trigger_atr']*trigger['atr']
  row['plan']=geometry(ref,stop,trigger['atr'],resistance,c)
  row['gates'].update(row['plan']['checks'])
 else:row['gates']['plan']=False
 row['partial_eligible']=all(row['gates'].values());row['status']='PARTIAL_ELIGIBLE' if row['partial_eligible'] else 'FILTERED'
 return row

def settle_event(last,mark,entry,stop,target,fill_at,horizon,c,funding=()):
 end=fill_at+horizon;fee=c['execution_hypotheses']['fees']['taker_per_side_pct'];ambiguous=False
 if fee is None:return {'state':'UNAVAILABLE','reason':'RESEARCH_COSTS_REQUIRED'}
 for t in range(fill_at,end,60):
  if t not in last or t not in mark:return {'state':'UNAVAILABLE','reason':'LABEL_GAP'}
  l,m=last[t],mark[t];sl=m['low']<=stop;tp=l['high']>=target
  if sl or tp:
   ambiguous=sl and tp;state='SL' if sl else 'TP';exit_price=l['low'] if sl else max(target,l['open']);best=max(target,l['open']) if ambiguous else l['high'] if sl else exit_price;exit_at=t+60;break
 else:
  if end not in last:return {'state':'UNAVAILABLE','reason':'HORIZON_RIGHT_CENSORED'}
  exit_at=end;exit_price=best=last[end]['open'];state='TIMEOUT'
 funding_pct=0.;events=[]
 for f in funding:
  if fill_at<=f['t']<exit_at:
   mt=f['t']//60*60
   if mt not in mark:return {'state':'UNAVAILABLE','reason':'FUNDING_MARK_MISSING'}
   # Intrabar exit time is unknown. Charge adverse funding, not favorable funding,
   # when event falls inside the exit bar. Earlier events are unambiguous.
   rate=float(f['r']);uncertain=state!='TIMEOUT' and f['t']>=exit_at-60
   impact=rate*mark[mt]['open']/entry*100 if not uncertain or rate>0 else 0.
   funding_pct+=impact;events.append({'t':f['t'],'rate':rate,'mark_open':mark[mt]['open'],'cost_pct':impact,'exit_timing_ambiguous':uncertain})
 gross=(exit_price/entry-1)*100;fees=fee*(1+exit_price/entry)
 return {'state':state,'entry_at':fill_at,'exit_at':exit_at,'entry':entry,'exit_price':exit_price,'target':target,'stop':stop,'ambiguous':ambiguous,'gross_pct':gross,'fees_pct':fees,'funding_pct':funding_pct,'funding_events':events,'net_conditional_pct':gross-fees-funding_pct,'net_no_funding_pct':gross-fees,'best_price_diagnostic_pct':(best/entry-1)*100-fee*(1+best/entry)-funding_pct,'exit_bar_time_uncertain':state!='TIMEOUT'}

def execute(row,last,mark,c,horizon,funding=()):
 fill=row['decision_time']+c['execution_hypotheses']['delay_proxy_seconds']
 if fill>row['decision_time']+c['eligibility']['W_seconds']:return {'state':'NO_FILL','reason':'ORDER_EXPIRED'}
 if fill not in last:return {'state':'UNAVAILABLE','reason':'ENTRY_BAR_MISSING'}
 plan=geometry(last[fill]['open'],row['plan']['stop'],row['atr_trigger'],row['resistance'],c)
 if not plan['valid']:return {'state':'NO_FILL','reason':'GEOMETRY_RECHECK','fill_recheck':plan}
 return settle_event(last,mark,plan['entry'],plan['stop'],plan['target'],fill,horizon,c,funding)

def bootstrap(trades,start,end,c):
 if not trades:return {'N':0,'mean_pct':None,'ci90_pct':None,'absence_reason':'NO_EXECUTED_PARTIAL_CANDIDATE','significance':'NOT_EVALUABLE'}
 vals=np.array([t['net_conditional_pct'] for t in trades]);n=len(vals);step=900
 bins=max(1,math.ceil((end-start)/step));counts=np.zeros(bins);sums=np.zeros(bins)
 for t in trades:i=int(min(bins-1,(t['decision_time']-start)//step));counts[i]+=1;sums[i]+=t['net_conditional_pct']
 rng=np.random.default_rng(c['statistics']['seed']);B=c['statistics']['resamples'];idx=rng.integers(bins,size=B);ss=np.zeros(B);nn=np.zeros(B);restart=step/c['statistics']['mean_block_seconds']
 for _ in range(bins):
  ss+=sums[idx];nn+=counts[idx];idx=np.where(rng.random(B)<restart,rng.integers(bins,size=B),(idx+1)%bins)
 means=ss[nn>0]/nn[nn>0];ci=np.quantile(means,[.05,.95]).tolist() if len(means)>1 else None
 iid=float(np.var(vals,ddof=1)/n) if n>1 else None;varboot=float(np.var(means,ddof=1)) if len(means)>1 else None
 ess=n*iid/varboot if iid is not None and varboot and varboot>0 else None
 return {'N':n,'n_day_clusters':len({t['decision_time']//86400 for t in trades}),'mean_pct':float(vals.mean()),'ci90_pct':ci,'bootstrap':'stationary_calendar_ratio','bootstrap_valid_replicates':len(means),'bootstrap_empty_replicates':int(B-len(means)),'var_iid_mean':iid,'var_bootstrap_mean':varboot,'N_effective_return':ess,'significance':'DESCRIPTIVE_SMALL_DEVELOPMENT_SAMPLE' if n<c['statistics']['minimum_sample_report'] else 'DEVELOPMENT_ONLY_NO_APPROVAL'}

def null_for(row,last,mark,c):
 """Joint past-only stationary OHLC null, zero centered log last drift."""
 d=row['decision_time'];times=sorted(t for t in last if t+60<=d and t in mark and t-60 in last)
 if len(times)<c['statistics']['minimum_null_prior_bars']:return {'state':'UNAVAILABLE','reason':'NULL_PRIOR_WARMUP'}
 vectors=[]
 for t in times:
  prev=last[t-60]['close'];vectors.append([math.log(last[t][k]/prev) for k in ['open','high','low','close']]+[math.log(mark[t][k]/last[t][k]) for k in ['open','high','low','close']])
 a=np.array(vectors);drift=float(a[:,3].mean());a[:,:4]-=drift
 rng=np.random.default_rng(c['statistics']['seed']+d);results=[];B=c['statistics']['null_paths_per_opportunity'];h=c['eligibility']['H_seconds']
 for _ in range(B):
  ll={};mm={};idx=int(rng.integers(len(a)));prev=row['reference_price']
  for offset in range(h//60+2):
   v=a[idx];l={k:prev*math.exp(v[i]) for i,k in enumerate(['open','high','low','close'])};m={k:l[k]*math.exp(v[i+4]) for i,k in enumerate(['open','high','low','close'])};t=d+offset*60
   ll[t]=l;mm[t]=m;prev=l['close'];idx=int(rng.integers(len(a))) if rng.random()<1/c['statistics']['null_mean_block_bars'] or idx+1>=len(a) or times[idx+1]-times[idx]!=60 else idx+1
  results.append(execute(row,ll,mm,c,h))
 filled=[r for r in results if r['state'] in ['SL','TP','TIMEOUT']]
 return {'state':'AVAILABLE_CONDITIONAL_NO_FUNDING','N_paths':B,'prior_bars':len(times),'prior_max_close_at':max(times)+60,'p_null_fill':len(filled)/B,'p_null_TP_given_fill':sum(r['state']=='TP' for r in filled)/len(filled) if filled else None,'p_null_SL_given_fill':sum(r['state']=='SL' for r in filled)/len(filled) if filled else None,'p_null_TO_given_fill':sum(r['state']=='TIMEOUT' for r in filled)/len(filled) if filled else None,'mean_no_funding_pct_given_fill':statistics.fmean(r['net_no_funding_pct'] for r in filled) if filled else None,'mean_no_funding_pct_per_opportunity':sum(r['net_no_funding_pct'] for r in filled)/B,'funding_inclusive_null':None,'funding_absence_reason':'NO_PRE_REGISTERED_CAUSAL_FUNDING_PROCESS'}
