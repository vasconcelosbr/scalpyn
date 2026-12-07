"""Bounded, explicit research-only history preparation. Never writes operational OHLCV.

Run on the isolated research service: python -m app.mtf_patterns.history
  --user UUID --symbol BTC_USDT --timeframe 1h --copy-strategy-outcome
Gate range semantics: https://www.gate.com/docs/developers/apiv4/en/spot/
"""
import argparse
import asyncio
import json
import time
from uuid import UUID

import httpx
from sqlalchemy import text
from app.schemas.mtf_rules import DURATIONS
from app.services.config_service import config_service
from app.services.mtf_chart_service import load_config, watchlist_options, display_members
from app.services.profile_runtime_config import canonical_hash
from app.utils.gate_market_data import parse_gate_spot_candle
from .config import StudyConfig, OutcomeConfig
from .features import clean_series
from .repository import sessions, encoded
from .storage import ArtifactStore

CONTRACT = "gate_pattern_research_history_v1"


def merge_history(canonical, supplement, duration, cutoff, start, limit):
    # Canonical capture wins conflicts. A later import cannot change an earlier as-of.
    eligible = [c for c in supplement if c.get("ingested_at", float("inf")) <= cutoff and c["time"] >= start]
    merged = {c["time"]: c for c in clean_series(eligible, duration, cutoff)}
    merged.update({c["time"]: c for c in canonical})
    return sorted(merged.values(), key=lambda c: c["time"])[-limit:]


async def history_manifests(db, uid, symbol, cutoff):
    rows = await db.execute(text("""SELECT DISTINCT ON (manifest->>'timeframe') manifest,artifact_key
        FROM mtf_pattern_datasets WHERE manifest->>'kind'=:kind AND manifest->>'user_id'=:uid
        AND manifest->>'symbol'=:symbol AND created_at<=to_timestamp(:cutoff)
        ORDER BY manifest->>'timeframe',created_at DESC"""),
        dict(kind=CONTRACT,uid=str(uid),symbol=symbol,cutoff=cutoff))
    return [dict(r) for r in rows.mappings()]


async def prepare(uid, symbol, tf, copy_outcome=False):
    engine, Session = sessions()
    started = time.monotonic()
    try:
        async with Session() as db:
            # Keep an explicit owner and authorized membership even for the operator CLI.
            choices = await watchlist_options(db, uid)
            allowed = False
            for choice in choices:
                if any(m["symbol"] == symbol for m in await display_members(db, uid, choice["id"])):
                    allowed = True
                    break
            if not allowed:
                raise ValueError("SYMBOL_NOT_IN_AUTHORIZED_WATCHLIST")
            study = StudyConfig.model_validate(await config_service.get_config(db, "mtf_pattern_analysis", uid))
            source = await load_config(db, uid)
            if tf not in study.timeframes:
                raise ValueError("STUDY_TIMEFRAME_NOT_CONFIGURED")
            if copy_outcome:
                sizing = source.stop_sizing
                if not sizing or not sizing.enabled or 3600 % DURATIONS[tf]:
                    raise ValueError("STRATEGY_SIZING_OR_EXACT_HOUR_REQUIRED")
                study.outcome = OutcomeConfig(target_pct=sizing.target_pct,stop_pct=sizing.target_pct/sizing.gross_rr,
                    horizon_candles=3600//DURATIONS[tf],horizon_seconds=3600)
                await config_service.update_config(db,"mtf_pattern_analysis",uid,study.model_dump(),uid,
                    change_description="Freeze strategy sizing into independent one-hour observational study")
                await db.commit()
            frozen = canonical_hash(study.model_dump())
        store = ArtifactStore()
        cutoff = int(time.time())
        config = study.history_preparation
        frames = list(dict.fromkeys([tf]+[source.stage(k) for k in ("structure","zone","trigger")]
            +[k for k in study.timeframes if DURATIONS[k]<DURATIONS[tf]]))
        requests = 0
        async with httpx.AsyncClient(timeout=config.timeout_seconds) as client:
            for frame in frames:
                step = DURATIONS[frame]
                days = study.timeframes.get(frame, study.timeframes[tf]).lookback_days
                last = cutoff//step*step-step
                start = max((cutoff-days*86400)//step*step, last-(study.processing.max_candles-1)*step)
                rows = []
                cursor = start
                while cursor <= last:
                    if requests >= config.max_requests:
                        raise ValueError("HISTORY_REQUEST_BUDGET_EXCEEDED")
                    end = min(last,cursor+(config.page_points-1)*step)
                    response = await client.get("https://api.gateio.ws/api/v4/spot/candlesticks",
                        params=dict(currency_pair=symbol,interval=frame,**{"from":cursor,"to":end}))
                    requests += 1
                    response.raise_for_status()  # Stop on quota/errors; no retry storm.
                    observed = time.time()
                    payload = response.json()
                    if not isinstance(payload,list):
                        raise ValueError("INVALID_GATE_HISTORY")
                    for item in payload:
                        parsed = parse_gate_spot_candle(item)
                        opened = int(parsed["time"].timestamp())
                        if parsed["is_closed"] is True and cursor<=opened<=end and opened+step<=cutoff:
                            rows.append(dict(time=opened,**{k:parsed[k] for k in ("open","high","low","close","volume","is_closed")},
                                ingested_at=observed,capture_contract_version=CONTRACT))
                    cursor = end+step
                    await asyncio.sleep(config.pause_seconds)
                cleaned = clean_series(rows,step,cutoff)
                manifest = dict(kind=CONTRACT,user_id=str(uid),symbol=symbol,timeframe=frame,exchange=study.exchange,
                    market=study.market,study_hash=frozen,source_hash=canonical_hash(source.engine_dump()),
                    requested_start=start,requested_end=last,received=len(rows),accepted=len(cleaned),
                    expected=(last-start)//step+1,gaps=(last-start)//step+1-len(cleaned),
                    first=cleaned[0]["time"] if cleaned else None,last=cleaned[-1]["time"] if cleaned else None,
                    ingested_at=time.time(),status="COMPLETE" if len(cleaned)==(last-start)//step+1 else "PARTIAL_COVERAGE",
                    elapsed_seconds=time.monotonic()-started,requests=requests,operational_effect=False)
                key = await asyncio.to_thread(store.put,dict(manifest=manifest,candles=cleaned))
                async with Session() as db:
                    latest = StudyConfig.model_validate(await config_service.get_config(db,"mtf_pattern_analysis",uid))
                    if canonical_hash(latest.model_dump()) != frozen:
                        raise ValueError("STUDY_CHANGED")
                    await db.execute(text("""INSERT INTO mtf_pattern_datasets(hash,manifest,artifact_key)
                        VALUES(:hash,CAST(:manifest AS jsonb),:key) ON CONFLICT DO NOTHING"""),
                        dict(hash=key,manifest=encoded(manifest),key=key))
                    await db.commit()
                print(json.dumps(manifest),flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user",type=UUID,required=True)
    parser.add_argument("--symbol",required=True)
    parser.add_argument("--timeframe",choices=list(DURATIONS),required=True)
    parser.add_argument("--copy-strategy-outcome",action="store_true")
    args=parser.parse_args()
    asyncio.run(prepare(args.user,args.symbol,args.timeframe,args.copy_strategy_outcome))
