"""Observed, unconditional research context. Missing producers never become zeros."""
import math
import os
import re
import time
from datetime import datetime,timezone,timedelta
import httpx
from sqlalchemy import text
from .contracts import digest

def wrap(instrument,value,at,reason=None,source=None):
    return {'instrument':instrument,'value':value,'status':'UNAVAILABLE' if reason else 'AVAILABLE',
            'absence_reason':reason,'available_at_observed':at,'source':source}

def validate_mdatahub(payload,instrument,cutoff,now,max_age):
    """Reject selected signals, pagination, mismatched instruments and future data."""
    if not isinstance(payload,dict):raise ValueError('CONTEXT_OBJECT_REQUIRED')
    meta=payload.get('meta',{})
    if not isinstance(meta,dict):raise ValueError('CONTEXT_METADATA_REQUIRED')
    if meta.get('selection')!='UNCONDITIONAL' or meta.get('universe')!=[instrument['contract']] or meta.get('has_more') is not False:
        raise ValueError('UNCONDITIONAL_FIXED_UNIVERSE_REQUIRED')
    rows=payload.get('data',[])
    if not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],dict):raise ValueError('ONE_INSTRUMENT_SNAPSHOT_REQUIRED')
    row=rows[0]
    if row.get('instrument')!=instrument or row.get('timeframe') not in ('5m','15m','1h'):raise ValueError('INSTRUMENT_OR_TIMEFRAME_MISMATCH')
    if not row.get('producer_version') or not row.get('config_version'):raise ValueError('PRODUCER_LINEAGE_REQUIRED')
    captured=row.get('captured_at');close=row.get('candle_close_at')
    if any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) for v in (captured,close)) or not close<=cutoff or close>captured or not 0<=now-captured<=max_age:raise ValueError('STALE_OR_FUTURE_CONTEXT')
    groups=row.get('groups',{})
    if not isinstance(groups,dict) or set(groups)!={f'G{x}' for x in range(7)}:raise ValueError('G0_G6_REQUIRED')
    for name,group in groups.items():
        if not isinstance(group,dict) or group.get('status') not in ('AVAILABLE','UNAVAILABLE','NOT_APPLICABLE'):raise ValueError('EXPLICIT_GROUP_AVAILABILITY_REQUIRED')
        if group['status']=='AVAILABLE' and group.get('value') is None:raise ValueError('GROUP_VALUE_REQUIRED')
        if group['status']!='AVAILABLE' and not group.get('absence_reason'):raise ValueError('ABSENCE_REASON_REQUIRED')
    return row

async def collect_context(db,uid,cfg,close,client):
    i=cfg.contract['instrument'];p=cfg.context_parameters;result={};now=time.time()
    # Existing Scalpyn aggregated flow is context for its recorded universe,
    # not a claim about all exchange capital or BTC-specific taker execution.
    try:
        async with db.begin_nested():
            cutoff=datetime.fromtimestamp(close,timezone.utc);minutes=int(p['flow_window_minutes'])
            rows=(await db.execute(text('SELECT minute,buy_usdt,sell_usdt,symbols,complete_symbols,computed_at FROM pump_capital_flow_1m WHERE user_id=:uid AND minute>=:lo AND minute<:hi AND computed_at<=:now ORDER BY minute'),dict(uid=uid,lo=cutoff-timedelta(minutes=minutes),hi=cutoff,now=datetime.now(timezone.utc)))).mappings().all()
        from app.services.mtf_pump_flow import summarize
        value=summarize(rows,minutes,cutoff,datetime.now(timezone.utc),float(p['flow_min_coverage']),capital=True)
        result['capital_flow']=wrap(i,value,time.time(),None if value['state']=='available' else value['reason'],'SCALPYN_PUMP_UNIVERSE')
    except Exception:
        result['capital_flow']=wrap(i,None,time.time(),'SCALPYN_FLOW_SOURCE_UNAVAILABLE','SCALPYN_PUMP_UNIVERSE')
    # Reuse persisted observations within refresh window; do not relabel them as new.
    cached=(await db.execute(text("SELECT payload FROM mtf_study_snapshots WHERE user_id=:uid AND spec_hash=:spec AND source='fear_greed' AND payload->>'status'='AVAILABLE' ORDER BY available_at_observed DESC LIMIT 1"),dict(uid=uid,spec=cfg.spec_hash()))).scalar_one_or_none()
    if cached and 0<=now-cached['available_at_observed']<p['sentiment_refresh_seconds']:
        result['fear_greed']=cached
    else:
        try:
            response=await client.get('https://api.alternative.me/fng/',params={'limit':1});response.raise_for_status();raw=response.json()['data'][0]
            value=float(raw['value']);published=float(raw['timestamp']);at=time.time()
            if not math.isfinite(value) or not 0<=value<=100 or not 0<=at-published<=p['sentiment_max_age_seconds']:raise ValueError('SENTIMENT_STALE_OR_INVALID')
            result['fear_greed']=wrap(i,{'value':value,'classification':raw['value_classification'],'published_at':published},at,source='Alternative.me')
        except (httpx.HTTPError,KeyError,IndexError,TypeError,ValueError):result['fear_greed']=wrap(i,None,time.time(),'SENTIMENT_UNAVAILABLE','Alternative.me')
    path=p.get('mdatahub_path')
    if path:
        try:
            # Fixed host and path-only config prevent arbitrary-network requests.
            if not isinstance(path,str) or not re.fullmatch(r'/api/[A-Za-z0-9/_-]+',path):raise ValueError('INVALID_MDATAHUB_PATH')
            # Dedicated read-only context secret; never an exchange credential.
            key=os.environ.get('MDH_STUDY_API_KEY')
            headers={cfg.mdatahub_auth_header:key} if key else {}
            response=await client.get('https://mdatahub.scalpyn.com'+path,params={'market':'spot','symbol':i['contract'],'timeframe':'15m'},headers=headers);response.raise_for_status();at=time.time()
            value=validate_mdatahub(response.json(),i,close,at,p['mdatahub_max_age_seconds'])
            result['mdatahub']=wrap(i,value,at,source='mdatahub')
        except httpx.HTTPStatusError as exc:
            reason='MDATAHUB_AUTH_REQUIRED' if exc.response.status_code in (401,403) else 'MDATAHUB_HTTP_UNAVAILABLE'
            result['mdatahub']=wrap(i,None,time.time(),reason,'mdatahub')
        except (httpx.HTTPError,KeyError,TypeError,ValueError):result['mdatahub']=wrap(i,None,time.time(),'UNCONDITIONAL_MDATAHUB_CONTRACT_NOT_SATISFIED','mdatahub')
    else:result['mdatahub']=wrap(i,None,time.time(),'UNCONDITIONAL_MDATAHUB_ENDPOINT_NOT_CONFIGURED','mdatahub')
    return result
