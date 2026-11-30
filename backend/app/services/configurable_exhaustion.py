"""CONFIGURABLE_ENTRY_EXHAUSTION: pure, versioned per-user aggregation.

The legacy function remains immutable for historical records. New observations
freeze this config and every operand, rather than recalculating old entries.
"""
from copy import deepcopy
from datetime import timedelta
import math
import operator
import numpy as np
import pandas as pd
from .profile_runtime_config import canonical_hash
from .score_catalog import TIMEFRAMES, VALUELESS, validate_rules, catalog

FORMULA = 'configured_entry_exhaustion_v1'
CANDLE_FEATURES = {
    'roc': 'Variação percentual do fechamento em relação ao período anterior.',
    'local_high_distance': 'Distância percentual do fechamento para a maior máxima da janela.',
    'range_ratio': 'Amplitude atual dividida pela média móvel das amplitudes high-low; não é ATR de Wilder.',
    'volume_percentile': 'Fração da janela com volume menor ou igual ao volume atual.',
}
DURATIONS = {'1m':60,'5m':300,'15m':900,'30m':1800,'1h':3600,'4h':14400}


def default_exhaustion(atr_period=14):
    def component(id, name, feature, period, lower, upper, weight):
        return dict(id=id,name=name,enabled=True,weight=weight,mode='continuous',
                    source=dict(kind='candle_feature',indicator=feature,timeframe='5m',period=period,parameters={},max_age_seconds=600),
                    normalization=dict(min=lower,max=upper,invert=False),rules=[],missing_policy='legacy_neutral',fallback_value=50)
    return dict(formula_version=FORMULA, timeframe='5m', minimum_candles=50, rounding_decimals=1,
                components=[component('acceleration_5','Aceleração curta','roc',5,-20,20,.20),
                            component('acceleration_20','Aceleração longa','roc',20,-50,50,.20),
                            component('distance_from_local_high_50','Proximidade da máxima','local_high_distance',50,-20,0,.30),
                            component('candle_expansion_ratio','Expansão do candle','range_ratio',atr_period,0,5,.15),
                            component('volume_percentile_50','Percentil do volume','volume_percentile',50,0,1,.15)],
                classifications=[dict(min=0,max=50,label='BAIXO',color='#34D399'),dict(min=50,max=75,label='MÉDIO',color='#FBBF24'),dict(min=75,max=100,label='ALTO',color='#F87171')])


def _finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def validate_exhaustion(config):
    if not isinstance(config,dict) or config.get('formula_version')!=FORMULA: raise ValueError('EXHAUSTION_FORMULA_INVALID')
    cfg=deepcopy(config)
    if cfg.get('timeframe') not in TIMEFRAMES: raise ValueError('EXHAUSTION_BASE_TIMEFRAME_INVALID')
    for key in ['minimum_candles','rounding_decimals']:
        v=cfg.get(key)
        if not isinstance(v,int) or isinstance(v,bool) or v < (1 if key=='minimum_candles' else 0) or v > (2000 if key=='minimum_candles' else 8): raise ValueError(f'EXHAUSTION_{key.upper()}_INVALID')
    components=cfg.get('components')
    if not isinstance(components,list) or not components or len(components)>100: raise ValueError('EXHAUSTION_COMPONENTS_REQUIRED')
    specs={r['id']:r for r in catalog()['indicators']}; ids=set(); total=0
    for c in components:
        if not isinstance(c,dict) or not isinstance(c.get('id'),str) or not c['id'] or c['id'] in ids: raise ValueError('EXHAUSTION_COMPONENT_ID_INVALID')
        if not isinstance(c.get('name'),str) or not c['name'].strip():raise ValueError('EXHAUSTION_COMPONENT_NAME_REQUIRED')
        ids.add(c['id'])
        if not isinstance(c.get('enabled'),bool) or not _finite(c.get('weight')) or c['weight']<=0: raise ValueError('EXHAUSTION_WEIGHT_INVALID')
        if c['enabled']: total+=c['weight']
        source=c.get('source') or {}
        if not isinstance(source,dict) or not isinstance(source.get('indicator'),str):raise ValueError('EXHAUSTION_SOURCE_INVALID')
        name=source.get('indicator'); kind=source.get('kind')
        if not isinstance(source.get('parameters',{}),dict):raise ValueError('EXHAUSTION_PARAMETERS_INVALID')
        if source.get('timeframe') not in TIMEFRAMES: raise ValueError('EXHAUSTION_TIMEFRAME_INVALID')
        if not _finite(source.get('max_age_seconds')) or source['max_age_seconds']<=0: raise ValueError('EXHAUSTION_MAX_AGE_REQUIRED')
        period=source.get('period')
        if period is not None and (not isinstance(period,int) or isinstance(period,bool) or not 1<=period<=1999): raise ValueError('EXHAUSTION_PERIOD_INVALID')
        if kind=='candle_feature':
            if name not in CANDLE_FEATURES or period is None: raise ValueError('EXHAUSTION_CANDLE_FEATURE_INVALID')
        elif kind=='indicator':
            if name not in specs or not specs[name]['exhaustion_allowed']: raise ValueError('EXHAUSTION_CIRCULAR_OR_UNKNOWN_INDICATOR')
        else: raise ValueError('EXHAUSTION_SOURCE_INVALID')
        if c.get('missing_policy') not in ['unavailable','legacy_neutral']: raise ValueError('EXHAUSTION_MISSING_POLICY_INVALID')
        if c['missing_policy']=='legacy_neutral' and (kind!='candle_feature' or not _finite(c.get('fallback_value')) or not 0<=c['fallback_value']<=100): raise ValueError('EXHAUSTION_FALLBACK_INVALID')
        if c.get('mode')=='continuous':
            n=c.get('normalization') or {}
            if not isinstance(n,dict):raise ValueError('EXHAUSTION_NORMALIZATION_INVALID')
            if not _finite(n.get('min')) or not _finite(n.get('max')) or n['min']>=n['max']: raise ValueError('EXHAUSTION_NORMALIZATION_INVALID')
            if not isinstance(n.get('invert',False),bool):raise ValueError('EXHAUSTION_INVERT_INVALID')
            if kind=='indicator' and specs[name]['kind']!='number': raise ValueError('EXHAUSTION_CONTINUOUS_REQUIRES_NUMBER')
        elif c.get('mode')=='rules':
            if kind!='indicator' or not c.get('rules'): raise ValueError('EXHAUSTION_RULES_REQUIRED')
            validate_rules(c['rules'],exhaustion=True)
            if any(r['indicator']!=name for r in c['rules']): raise ValueError('EXHAUSTION_COMPONENT_RULE_SOURCE_MISMATCH')
        else: raise ValueError('EXHAUSTION_MODE_INVALID')
    if total<=0 or not math.isfinite(total): raise ValueError('EXHAUSTION_ENABLED_COMPONENT_REQUIRED')
    bands=cfg.get('classifications')
    if not isinstance(bands,list) or not bands: raise ValueError('EXHAUSTION_CLASSIFICATIONS_REQUIRED')
    previous=0
    import re
    for band in bands:
        if not isinstance(band,dict):raise ValueError('EXHAUSTION_CLASSIFICATION_RANGE_INVALID')
        if not _finite(band.get('min')) or not _finite(band.get('max')) or band['min']!=previous or band['max']<=band['min'] or band['max']>100 or not band.get('label') or not re.fullmatch(r'#[0-9a-fA-F]{6}',str(band.get('color',''))): raise ValueError('EXHAUSTION_CLASSIFICATION_RANGE_INVALID')
        previous=band['max']
    if previous!=100: raise ValueError('EXHAUSTION_CLASSIFICATION_COVERAGE_INVALID')
    return cfg


def candle_operand(df, source):
    n=source['period']; feature=source['indicator']
    if len(df)<n+(1 if feature=='roc' else 0): return None
    close=pd.to_numeric(df.close,errors='coerce'); high=pd.to_numeric(df.high,errors='coerce');low=pd.to_numeric(df.low,errors='coerce')
    latest=float(close.iloc[-1])
    if not math.isfinite(latest) or latest<=0: return None
    if feature=='roc':
        base=float(close.iloc[-n-1]); return (latest-base)/base*100 if math.isfinite(base) and base>0 else None
    if feature=='local_high_distance':
        base=float(high.iloc[-n:].max());return (latest-base)/base*100 if math.isfinite(base) and base>0 else None
    if feature=='range_ratio':
        ranges=(high-low).clip(lower=0);base=float(ranges.iloc[-n:].mean());return float(ranges.iloc[-1])/base if math.isfinite(base) and base>0 else None
    volume=pd.to_numeric(df.get('volume',df.get('base_volume',pd.Series(np.zeros(len(df))))),errors='coerce').fillna(0.0)
    value=float(volume.iloc[-1]);return float(np.mean(volume.iloc[-n:].values<=value)) if math.isfinite(value) else None


def evaluate_exhaustion(config, *, candles, resolve, evaluated_at):
    """resolve(source) -> operand(value, timestamps, unavailable reason); no I/O."""
    cfg=validate_exhaustion(config);results=[]; reasons=[]
    numeric_ids={x['id'] for x in catalog()['indicators'] if x['kind']=='number'}
    for c in cfg['components']:
        if not c['enabled']: continue
        source=c['source']; frame=candles.get(source['timeframe'],pd.DataFrame())
        if source['kind']=='candle_feature':
            required=max(cfg['minimum_candles'],source['period']+(source['indicator']=='roc'))
            if len(frame)<required:
                operand={'value':None,'reason':'INSUFFICIENT_CANDLES'}
            else:
                closed_at=pd.Timestamp(frame.iloc[-1]['time']).to_pydatetime()+timedelta(seconds=DURATIONS[source['timeframe']])
                stale=(evaluated_at-closed_at).total_seconds()>source['max_age_seconds']
                bad_close=not math.isfinite(float(frame.iloc[-1]['close'])) or float(frame.iloc[-1]['close'])<=0
                operand={'value':None if stale or bad_close else candle_operand(frame,source),'source_timestamp':closed_at.isoformat(), 'source_timestamp_semantics':'CANDLE_CLOSE_TIME', 'candle_open_at':pd.Timestamp(frame.iloc[-1]['time']).isoformat(), 'candle_close_at':closed_at.isoformat(), 'timeframe':source['timeframe']}
                if operand['value'] is None:operand['reason']='STALE_SOURCE' if stale else 'INVALID_CURRENT_CLOSE' if bad_close else 'INVALID_COMPONENT'
        else:
            effective=source
            if c['mode']=='rules' and source['indicator']=='ema_trend':
                first_op=c['rules'][0]['operator']
                effective={**source,'indicator':{'ema9>ema50':'ema9_gt_ema50','ema50>ema200':'ema50_gt_ema200','ema9>ema50>ema200':'ema_full_alignment','ema9<ema50':'ema9_gt_ema50'}.get(first_op,'ema_trend'),'period':None,'parameters':{}}
            if c['mode']=='rules' and source['indicator']=='breakout_distance_pct':
                effective={**source,'reference_window':c['rules'][0].get('reference_window')}
            operand=resolve(effective)
        raw=operand.get('value'); normalized=None; fallback=False;rule_results=[]
        if raw is None:
            if c['missing_policy']=='legacy_neutral' and operand.get('reason')=='INVALID_COMPONENT':normalized=c['fallback_value'];fallback=True
            else: reasons.append(f"{c['id']}:{operand.get('reason','MISSING_COMPONENT')}")
        elif c['mode']=='continuous':
            n=c['normalization'];normalized=max(0,min(1,(float(raw)-n['min'])/(n['max']-n['min'])))*100
            if n.get('invert'):normalized=100-normalized
        else:
            points=0; missing=False
            for r in c['rules']:
                target=r.get('value');other=None;op=r['operator']; rule_raw=raw
                if source['indicator']=='breakout_distance_pct':
                    left=resolve({**source,'reference_window':r['reference_window']})
                    rule_raw=left.get('value')
                    if rule_raw is None:missing=True
                if isinstance(target,str) and target in numeric_ids:
                    other=resolve({**source,'indicator':target,'period':None,'parameters':{}});target=other.get('value')
                    if target is None:missing=True
                if op in ('di+>di-','di->di+'):
                    a=resolve({**source,'indicator':'di_plus'}); b=resolve({**source,'indicator':'di_minus'});other={'di_plus':a,'di_minus':b}
                    if a.get('value') is None or b.get('value') is None:missing=True; matched=False
                    else:matched=a['value']>b['value'] if op=='di+>di-' else b['value']>a['value']
                elif op.startswith('ema') and ('>' in op or '<' in op):
                    field={'ema9>ema50':'ema9_gt_ema50','ema9<ema50':'ema9_gt_ema50','ema50>ema200':'ema50_gt_ema200','ema9>ema50>ema200':'ema_full_alignment'}[op]
                    other=resolve({**source,'indicator':field,'period':None,'parameters':{}})
                    if other.get('value') is None:missing=True
                    matched=other.get('value') is (False if op=='ema9<ema50' else True)
                else:matched=compare(rule_raw,op,target,r)
                if matched: points+=r['points']
                rule_results.append({'rule':r,'matched':matched,'right_operand':other,'points':r['points'] if matched else 0})
            if missing:reasons.append(f"{c['id']}:MISSING_COMPARISON_OPERAND")
            else:normalized=max(0,min(100,points))
        results.append({'id':c['id'],'name':c['name'],'source':source,'operand':operand,'raw_value':raw,'normalized_value':normalized,'weight':c['weight'],'fallback_used':fallback,'rules':rule_results})
    total=sum(c['weight'] for c in results)
    for c in results:c['contribution']=None if c['normalized_value'] is None else c['normalized_value']*c['weight']/total
    score=None if reasons else round(sum(c['contribution'] for c in results),cfg['rounding_decimals'])
    band=next((b for b in cfg['classifications'] if score is not None and b['min']<=score and (score<b['max'] or score==b['max']==100)),None)
    return {'formula_version':FORMULA,'config_hash':canonical_hash(cfg),'config_snapshot':cfg,'evaluated_at':evaluated_at.isoformat(),'score':score,'status':'UNAVAILABLE' if reasons else 'VALID','reason_codes':reasons,'components':results,'classification':band}


def compare(actual,op,target,rule):
    if actual is None:return False
    if op=='is_true':return bool(actual)
    if op=='is_false':return not bool(actual)
    if op.startswith('ema') and '>' in op:return bool(actual)
    if op=='between':return rule['min']<=actual<=rule['max']
    if op in ('>prev','>prev+'):return actual>(0 if op=='>prev' else target)
    fn={'<':operator.lt,'<=':operator.le,'>':operator.gt,'>=':operator.ge,'=':operator.eq,'==':operator.eq,'!=':operator.ne}.get(op)
    try:
        if isinstance(actual,(float,int)) and isinstance(target,str):target=float(target)
        return bool(fn(actual,target)) if fn else False
    except (TypeError,ValueError):return False
