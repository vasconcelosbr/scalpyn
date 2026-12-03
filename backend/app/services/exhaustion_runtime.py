"""Batch source loading for tenant-owned exhaustion; never writes shared indicators."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
import math
import pandas as pd
from sqlalchemy import text
from .configurable_exhaustion import evaluate_exhaustion, validate_exhaustion, DURATIONS
from .profile_runtime_config import canonical_hash
from .l3_authorization_contract_v3 import build_feature_registry


def install_exhaustion(asset, contract, user_id):
    asset=deepcopy(asset)
    asset['_entry_exhaustion']=contract
    asset['entry_exhaustion_score']=contract['score']
    asset.setdefault('indicators',{})['entry_exhaustion_score']=contract['score']
    # Existing profiles declare the aggregate at its configured base timeframe.
    timeframe=contract['config_snapshot']['timeframe']
    times=[c['operand'].get('source_timestamp') for c in contract['components'] if c['operand'].get('source_timestamp')]
    timestamp=min(times) if times else contract['evaluated_at']
    at=datetime.fromisoformat(contract['evaluated_at'].replace('Z','+00:00'))
    source_at=datetime.fromisoformat(timestamp.replace('Z','+00:00'))
    candidate=dict(indicator='entry_exhaustion_score',actual=contract['score'],source='ohlcv',
                   timeframe=timeframe,period=None,parameters={},source_provider='gate.io',
                   provider_policy_id='spot_gate_closed_ohlcv_v1',candle_policy='CLOSED_ONLY',
                   candle_closed=True,source_timestamp=timestamp,computed_at=contract['evaluated_at'],
                   available_at=contract['evaluated_at'],stale=contract['status']!='VALID',request_bound=True,
                   age_seconds=max(0,(at-source_at).total_seconds()),source_age_seconds=max(0,(at-source_at).total_seconds()),
                   producer_version=contract['formula_version'],config_hash=contract['config_hash'],config_user_id=str(user_id))
    asset['_configured_exhaustion_candidate']=candidate
    asset['_block_ohlcv_candidates']=[r for r in asset.get('_block_ohlcv_candidates',[]) if r.get('indicator')!='entry_exhaustion_score']+[candidate]
    asset.setdefault('_indicators_by_tf',{}).setdefault(timeframe,{})['entry_exhaustion_score']=contract['score']
    return asset


async def prepare_user_exhaustion(db, assets, config, user_id, *, evaluated_at=None):
    if not config or not assets:return assets
    markets={('futures' if a.get('is_futures') else 'spot') for a in assets}
    if len(markets)>1:
        result=[]
        for market in sorted(markets):
            result.extend(await prepare_user_exhaustion(db,[a for a in assets if ('futures' if a.get('is_futures') else 'spot')==market],config,user_id,evaluated_at=evaluated_at))
        return result
    market_type=next(iter(markets))
    cfg=validate_exhaustion(config); now=evaluated_at or datetime.now(timezone.utc)
    symbols=sorted({a['symbol'] for a in assets});frames={};candidates={}
    from .indicators_provider import get_timeframe_indicators
    for tf in sorted({c['source']['timeframe'] for c in cfg['components'] if c['enabled']}):
        sources=[c['source'] for c in cfg['components'] if c['enabled'] and c['source']['timeframe']==tf]
        if any(s['kind']=='candle_feature' for s in sources):
            limit=max([cfg['minimum_candles']]+[s['period']+(s['indicator']=='roc') for s in sources if s['kind']=='candle_feature'])
            # EXHAUSTION_CLOSED_WINDOW: unsettled/current candles must not
            # displace the last eligible closed candle before LIMIT. Research
            # inserts default-closed rows before canonical provenance arrives;
            # EXHAUSTION_CANONICAL_WINDOW: those are not eligible observations.
            rows=(await db.execute(text('''SELECT symbols.symbol, c.* FROM unnest(CAST(:symbols AS text[])) symbols(symbol)
                CROSS JOIN LATERAL (SELECT time,open,high,low,close,volume,exchange,is_closed,ingested_at,capture_contract_version
                FROM ohlcv WHERE symbol=symbols.symbol AND market_type=:market_type AND timeframe=:tf AND time<=:cutoff
                AND is_closed IS TRUE AND ingested_at<=:evaluated_at
                AND exchange='gate.io' AND NULLIF(capture_contract_version, '') IS NOT NULL
                ORDER BY time DESC LIMIT :limit) c'''),dict(symbols=symbols,tf=tf,market_type=market_type,cutoff=now-timedelta(seconds=DURATIONS[tf]),evaluated_at=now,limit=limit))).mappings().all()
            for symbol in symbols:
                series=sorted([dict(r) for r in rows if r['symbol']==symbol],key=lambda r:r['time'])
                valid=series and all(r['is_closed'] and r['capture_contract_version'] and r['ingested_at'] and r['ingested_at']<=now and r['exchange']=='gate.io' for r in series)
                valid=valid and all(b['time']-a['time']==timedelta(seconds=DURATIONS[tf]) for a,b in zip(series,series[1:]))
                frames[(symbol,tf)]=pd.DataFrame(series) if valid else pd.DataFrame()
        if any(s['kind']=='indicator' for s in sources):
            # Canonical provider returns exact identities with source metadata.
            loaded=await get_timeframe_indicators(db,symbols,timeframe=tf,market_type=market_type,now=now)
            candidates[tf]=loaded
    prepared=[]
    for original in assets:
        symbol=original['symbol']
        extra=[]
        for tf,loaded in candidates.items():
            item=loaded.get(symbol)
            extra.extend(item.get('candidates',[]) if isinstance(item,dict) else getattr(item,'candidates',[]) if item else [])
        raw=build_feature_registry({**original,'_l3_contract_ohlcv_candidates':extra},evaluated_at=now)
        def resolve(source):
            matches=[r for r in raw if r.get('indicator')==source['indicator'] and (r.get('timeframe')==source['timeframe'] or r.get('source') in {'market_metadata','live_trade_flow','live_order_book','decision_context'})]
            if source.get('period') is not None:matches=[r for r in matches if r.get('period')==source['period']]
            if source.get('parameters'):matches=[r for r in matches if all((r.get('parameters') or {}).get(k)==v for k,v in source['parameters'].items())]
            if source.get('reference_window'):matches=[r for r in matches if r.get('reference_window')==source['reference_window'] or (r.get('parameters') or {}).get('reference_window')==source['reference_window']]
            if not matches:return {'value':None,'reason':'SOURCE_IDENTITY_UNAVAILABLE','source':source}
            row=max(matches,key=lambda r:str(r.get('computed_at') or r.get('source_timestamp') or ''))
            source_time=row.get('source_timestamp')
            if isinstance(source_time,str):
                try:source_time=datetime.fromisoformat(source_time.replace('Z','+00:00'))
                except ValueError:source_time=None
            if source_time and source_time.tzinfo is None:source_time=None
            expired=not source_time or source_time>now or (now-source_time).total_seconds()>source['max_age_seconds']
            missing=expired or row.get('stale') or row.get('fallback_used') or row.get('partial_window') or row.get('candle_closed') is False or row.get('actual') is None
            if isinstance(row.get('actual'),(float,int)) and not math.isfinite(row['actual']):missing=True
            return {'value':None if missing else row.get('actual'),'reason':'STALE_OR_MISSING_SOURCE' if missing else None,
                    'timeframe':row.get('timeframe'),'source_timestamp':source_time.isoformat() if source_time else None,'computed_at':str(row.get('computed_at')) if row.get('computed_at') else None,'period':row.get('period'),'parameters':row.get('parameters'),'source_provider':row.get('source_provider')}
        contract=evaluate_exhaustion(cfg,candles={tf:df for (sym,tf),df in frames.items() if sym==symbol},resolve=resolve,evaluated_at=now)
        contract['user_id']=str(user_id)
        prepared.append(install_exhaustion(original,contract,user_id))
    return prepared
