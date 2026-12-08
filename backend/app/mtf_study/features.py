"""Closed-candle research features. No score, outcomes or fitted test percentiles."""
import math
import numpy as np
from .contracts import missing


def ema(values, period):
    result=[float(values[0])]
    for value in values[1:]:result.append(result[-1]+2/(period+1)*(value-result[-1]))
    return np.asarray(result)


def candidates(frames, parameters, observed_at):
    if any(tf not in frames or 'error' in frames[tf] for tf in ('15m','1h','4h')):return {}
    bars=frames['15m'].get('bars',[])
    if not bars:return {}
    p=parameters;close=np.array([b['close'] for b in bars]);high=np.array([b['high'] for b in bars]);low=np.array([b['low'] for b in bars]);vol=np.array([b['volume'] for b in bars]);atr=frames['15m']['atr']
    out={}
    def put(key,value):
        out[key]={'status':'AVAILABLE','value':value,'available_at_observed':observed_at,'producer':'closed_spot_features_v1'} if value is not None else missing('INSUFFICIENT_OR_ZERO_DENOMINATOR')
    if not atr or atr<=0:return out
    n=int(p['rsi_period']);d=np.diff(close)
    if len(d)>=n:
        gain=float(np.mean(np.maximum(d[:n],0)));loss=float(np.mean(np.maximum(-d[:n],0)))
        for v in d[n:]:gain=(gain*(n-1)+max(v,0))/n;loss=(loss*(n-1)+max(-v,0))/n
        put('rsi14',100*gain/(gain+loss) if gain+loss else None)
    macd=ema(close,int(p['macd_fast']))-ema(close,int(p['macd_slow']));hist=macd-ema(macd,int(p['macd_signal']))
    put('macd_histogram_pct',float(hist[-1]/close[-1]*100));put('macd_histogram_slope',float((hist[-1]-hist[-2])/close[-1]*100))
    put('ema21_distance_atr',float((close[-1]-ema(close,int(p['ema_period']))[-1])/atr))
    n=int(p['vwap_window']);weights=vol[-n:];typical=(high[-n:]+low[-n:]+close[-n:])/3
    put('vwap_distance_atr',float((close[-1]-np.average(typical,weights=weights))/atr) if weights.sum()>0 else None)
    n=int(p['volume_period']);base=vol[-n-1:-1].mean() if len(vol)>n else 0
    put('volume_ratio',float(vol[-1]/base) if base>0 else None)
    up=np.diff(high);down=-np.diff(low);plus=np.where((up>down)&(up>0),up,0);minus=np.where((down>up)&(down>0),down,0);n=int(p['di_period'])
    total=float(plus[-n:].sum()+minus[-n:].sum());put('di_difference',float((plus[-n:].sum()-minus[-n:].sum())/total) if total else None)
    b=bars[-1];span=b['high']-b['low']
    put('candle_anatomy',{'body':abs(b['close']-b['open'])/span,'lower_wick':(min(b['open'],b['close'])-b['low'])/span,'upper_wick':(b['high']-max(b['open'],b['close']))/span} if span else None)
    for count,key in ((4,'return_1h_atr'),(16,'return_4h_atr')):put(key,float((close[-1]-close[-count-1])/atr) if len(close)>count else None)
    step=float(p['round_number_step']);put('round_number_distance',float(abs(close[-1]-round(close[-1]/step)*step)/atr) if step>0 else None)
    h4=np.array([b['close'] for b in frames['4h']['bars']]);put('ema50_ema200_4h',float((ema(h4,50)[-1]-ema(h4,200)[-1])/frames['4h']['atr']) if len(h4)>=200 and frames['4h']['atr'] else None)
    # Percentiles are fitted on training data, never on the current/test window.
    n=int(p['bb_period']);put('bb_width',float(4*np.std(close[-n:])/np.mean(close[-n:])) if len(close)>=n else None)
    out['bb_width_percentile']=missing('TRAINING_TRANSFORM_REQUIRED')
    return out
