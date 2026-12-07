"""Research orchestration; every heavy operation runs outside HTTP and live MTF workers."""

import asyncio
import time
from sqlalchemy import text
from app.schemas.mtf_chart import MTFChartConfig
from app.schemas.mtf_rules import DURATIONS
from app.services.profile_runtime_config import canonical_hash
from app.services.config_service import config_service
from .config import StudyConfig, VERSION
from .repository import sessions, load_candles, claim, finish, fence, encoded
from .storage import ArtifactStore
from .features import build_index, clean_series
from .detectors import detect, advance
from .outcomes import outcome
from .similarity import fit_scaler, neighbors, historical
from .calibration import train, estimate, monitor


def analyze(raw, source, study, tf, cutoff, artifact=None, prior=None, index=None):
    raw = {key: clean_series(rows, DURATIONS[key], cutoff) for key, rows in raw.items()}
    index = index or build_index(raw, source, study, tf, cutoff)
    duration = DURATIONS[tf]
    for entry in index["entries"]:
        entry["outcome"] = outcome(
            entry,
            raw.get(tf, []),
            duration,
            study.outcome,
            cutoff,
            {DURATIONS[k]: v for k, v in raw.items() if DURATIONS[k] < duration},
        )
    query = index["query"]
    history = [e for e in index["entries"] if query and e["end"] <= query["start"]]
    scaler = fit_scaler(history)
    matches = neighbors(query, history, scaler, study.similarity)
    # Replay only windows within the configured lifecycle, using each window's own ATR.
    # A first page visit can therefore recover a confirmed formation causally.
    discovered = {}
    if query:
        for candidate in index["entries"]:
            if (
                candidate["end"]
                < query["end"] - study.detector.validity_candles * duration
            ):
                continue
            for formation in detect(
                candidate["candles"],
                candidate["pivots"],
                candidate["atr"],
                tf,
                duration,
                study.detector,
                candidate["end"],
            ):
                discovered.setdefault(formation["id"], formation)
    formations = [
        advance(f, raw.get(tf, []), duration, study.detector, cutoff)
        for f in discovered.values()
    ]
    previous = [
        advance(f, raw.get(tf, []), duration, study.detector, cutoff)
        for f in (prior or [])
        if f["known_at"] <= cutoff
    ]
    by_id = {f["id"]: f for f in formations}
    by_id.update({f["id"]: f for f in previous})
    formations = sorted(
        by_id.values(),
        key=lambda f: (
            f["state"] in ("EXPIRED", "INVALIDATED"),
            f["state"] != "CONFIRMED",
            -f["known_at"],
            f["id"],
        ),
    )[: study.detector.max_formations]
    result = dict(
        version=VERSION,
        status="READY" if query and query.get("blocks") else "PARTIAL_COVERAGE",
        reasons=index["issues"],
        formations=formations,
        coverage=index["coverage"],
        data_hash=index["data_hash"],
        similarity=dict(
            status="READY" if matches else "INSUFFICIENT_SAMPLE",
            method="STANDARDIZED_WEIGHTED_EUCLIDEAN",
            raw_n=len(history),
            deduplicated_n=len(matches),
            distance=matches[0]["distance"] if matches else None,
            matches=[
                dict(
                    start=m["entry"]["start"],
                    end=m["entry"]["end"],
                    distance=m["distance"],
                    contributions=m["contributions"],
                    candles=m["entry"]["candles"],
                    outcome=m["entry"].get("outcome"),
                    continuation=[
                        c
                        for c in raw.get(tf, [])
                        if m["entry"]["end"]
                        <= c["time"]
                        < m["entry"].get("outcome", {}).get("end", m["entry"]["end"])
                    ],
                )
                for m in matches
            ],
        ),
        historical_outcomes=historical(matches),
        outcome_contract={**study.outcome.model_dump(), "horizon_candles": study.outcome.candles_for(duration)} if study.outcome else None,
        estimate=estimate(query, artifact, study, cutoff),
        operational_effect=False,
        freshness=dict(
            closed_at=query["end"] if query else None,
            valid_until=(query["end"] + duration) if query else None,
        ),
        indicator_evidence=dict(
            source_config_hash=canonical_hash(source.engine_dump()),
            instances={
                k: i.model_dump()
                for k, i in (source.indicators or {}).items()
                if i.enabled
            },
        ),
        mtf_context=dict(
            timeframes={k: source.stage(k) for k in ("structure", "zone", "trigger")},
            values=(
                query["blocks"]["context"] if query and query.get("blocks") else None
            ),
        ),
    )
    result["monitoring"] = monitor(artifact, index, study, cutoff)
    if result["monitoring"] and result["monitoring"]["status"] == "SUSPENDED":
        result["estimate"].update(
            status="SUSPENDED",
            probability=None,
            uncertainty=None,
            reasons=["RECENT_CALIBRATION_DETERIORATION"],
        )
    if query:
        result["current_window"] = query["candles"]
    if query and cutoff >= query["end"] + duration:
        result["status"] = "STALE"
        result["estimate"].update(
            status="STALE",
            probability=None,
            uncertainty=None,
            reasons=["STALE_CLOSED_CANDLE"],
        )
    if not study.outcome:
        result["estimate"].update(
            status="UNCONFIGURED", reasons=["OUTCOME_CONTRACT_REQUIRED"]
        )
    if study.outcome and study.outcome.candles_for(duration) is None:
        result["estimate"].update(status="UNSUPPORTED_HORIZON", probability=None, uncertainty=None, reasons=["HORIZON_NOT_DIVISIBLE"])
    elif not study.validation:
        result["estimate"]["reasons"].append("VALIDATION_POLICY_REQUIRED")
    if not query or not query.get("blocks"):
        result["reasons"].append("CANONICAL_FEATURES_OR_HISTORY_UNAVAILABLE")
    return index, result


async def process(request_id):
    engine, Session = sessions()
    job = None
    try:
        async with Session() as db:
            job = await claim(db, request_id)
        if not job:
            return
        study = StudyConfig.model_validate(job["study"])
        source = MTFChartConfig.model_validate(job["source_config"])
        tf = job["timeframe"]
        cutoff = job["cutoff"]
        if not study.enabled:
            async with Session() as db:
                await finish(db, job, "CANCELLED", error="STUDY_DISABLED")
                await db.commit()
            return
        store = ArtifactStore()
        study_hash = canonical_hash(study.model_dump())
        source_hash = canonical_hash(source.engine_dump())
        artifact = None
        model_id = None
        prior = []
        cached_index = None
        async with Session() as db:
            row = (
                (
                    await db.execute(
                        text(
                            """SELECT id,artifact_key FROM mtf_pattern_models WHERE user_id=:uid AND symbol=:symbol
                AND timeframe=:tf AND study_hash=:study AND source_hash=:source AND cutoff<:cutoff
                ORDER BY cutoff DESC LIMIT 1"""
                        ),
                        dict(
                            uid=job["user_id"],
                            symbol=job["symbol"],
                            tf=tf,
                            study=study_hash,
                            source=source_hash,
                            cutoff=cutoff,
                        ),
                    )
                )
                .mappings()
                .first()
            )
            raw = await load_candles(
                db,
                job["symbol"],
                list(
                    dict.fromkeys(
                        [tf]
                        + [source.stage(k) for k in ("structure", "zone", "trigger")]
                        + [k for k in study.timeframes if DURATIONS[k] < DURATIONS[tf]]
                    )
                ),
                study,
                cutoff,
                uid=job["user_id"],
            )
            previous = (
                (
                    await db.execute(
                        text(
                            """SELECT DISTINCT ON (e.formation_id) e.payload FROM mtf_pattern_events e
                JOIN mtf_pattern_snapshots s ON s.id=e.snapshot_id
                WHERE s.user_id=:uid AND s.symbol=:symbol AND s.timeframe=:tf
                AND s.study_hash=:study AND s.source_hash=:source AND e.cutoff<:cutoff AND e.cutoff>=:start
                ORDER BY e.formation_id,e.cutoff DESC"""
                        ),
                        dict(
                            uid=job["user_id"],
                            symbol=job["symbol"],
                            tf=tf,
                            study=study_hash,
                            source=source_hash,
                            cutoff=cutoff,
                            start=cutoff
                            - (
                                study.timeframes[tf].candles
                                + study.detector.validity_candles
                            )
                            * DURATIONS[tf],
                        ),
                    )
                )
                .scalars()
                .all()
            )
            prior = list(previous)
            dataset_identity = canonical_hash(
                [VERSION, study_hash, source_hash, tf, cutoff // DURATIONS[tf], raw]
            )
            cached = (
                await db.execute(
                    text(
                        "SELECT artifact_key FROM mtf_pattern_datasets WHERE manifest->>'identity'=:identity ORDER BY created_at DESC LIMIT 1"
                    ),
                    dict(identity=dataset_identity),
                )
            ).scalar()
        if cached:
            frozen = await asyncio.to_thread(store.get, cached)
            cached_index = frozen["index"]

        if row:
            artifact = await asyncio.to_thread(store.get, row["artifact_key"])
            model_id = str(row["id"])
        start = time.monotonic()
        index, result = await asyncio.to_thread(
            analyze, raw, source, study, tf, cutoff, artifact, prior, cached_index
        )
        dataset_key = await asyncio.to_thread(
            store.put,
            dict(
                raw=raw,
                index=index,
                study=study.model_dump(),
                source=source.model_dump(),
                cutoff=cutoff,
                timeframe=tf,
            ),
        )
        identity = dict(
            symbol=job["symbol"],
            exchange=study.exchange,
            market=study.market,
            timeframe=tf,
            as_of=cutoff,
            closed_at=result["freshness"]["closed_at"],
        )
        result.update(
            identity=identity,
            study_hash=study_hash,
            source_hash=source_hash,
            snapshot_id=str(job["id"]),
            versions=dict(
                detector=VERSION,
                features=VERSION,
                similarity=VERSION,
                outcome=VERSION,
                calibration=VERSION,
            ),
            timings=dict(compute_seconds=time.monotonic() - start),
        )
        result["estimate"]["calibration_id"] = model_id
        model = None
        if job["kind"] == "CALIBRATE":
            model = await asyncio.to_thread(train, index, study, DURATIONS[tf], cutoff)
        payload = model if model is not None else result
        key = await asyncio.to_thread(store.put, payload)
        async with Session() as db:
            if not await fence(db, job):
                return
            latest = await config_service.get_config(
                db, "mtf_pattern_analysis", job["user_id"]
            )
            if (
                not latest
                or canonical_hash(StudyConfig.model_validate(latest).model_dump())
                != study_hash
            ):
                await finish(db, job, "CANCELLED", error="STUDY_CHANGED")
                await db.commit()
                return
            from app.services.mtf_chart_service import load_config

            latest_source = await load_config(db, job["user_id"])
            if canonical_hash(latest_source.engine_dump()) != source_hash:
                await finish(db, job, "CANCELLED", error="SOURCE_CONFIG_CHANGED")
                await db.commit()
                return
            await db.execute(
                text(
                    """INSERT INTO mtf_pattern_datasets(hash,manifest,artifact_key) VALUES(:hash,CAST(:manifest AS jsonb),:key) ON CONFLICT DO NOTHING"""
                ),
                dict(
                    hash=dataset_key,
                    manifest=encoded(
                        dict(
                            identity=dataset_identity,
                            coverage=index["coverage"],
                            data_hash=index["data_hash"],
                            source_hash=source_hash,
                            study_hash=study_hash,
                        )
                    ),
                    key=dataset_key,
                ),
            )
            common = dict(
                id=job["id"],
                uid=job["user_id"],
                symbol=job["symbol"],
                tf=tf,
                study=study_hash,
                source=source_hash,
                cutoff=cutoff,
                dataset=dataset_key,
                key=key,
            )
            if model is not None:
                report = {
                    k: v
                    for k, v in model.items()
                    if k not in ("training", "scaler", "bootstrap_coefficients")
                }
                await db.execute(
                    text(
                        """INSERT INTO mtf_pattern_models(id,user_id,symbol,timeframe,study_hash,source_hash,cutoff,dataset_hash,artifact_key,status,report)
                    VALUES(:id,:uid,:symbol,:tf,:study,:source,:cutoff,:dataset,:key,:status,CAST(:report AS jsonb)) ON CONFLICT DO NOTHING"""
                    ),
                    {**common, "status": model["status"], "report": encoded(report)},
                )
                summary = dict(
                    status=model["status"],
                    report=report,
                    model_id=str(job["id"]),
                    operational_effect=False,
                )
            else:
                summary = {
                    k: v
                    for k, v in result.items()
                    if k not in ("current_window", "similarity")
                }
                summary["similarity"] = {
                    k: v for k, v in result["similarity"].items() if k != "matches"
                }
                await db.execute(
                    text(
                        """INSERT INTO mtf_pattern_snapshots(id,user_id,symbol,timeframe,study_hash,source_hash,cutoff,dataset_hash,artifact_key,summary)
                    VALUES(:id,:uid,:symbol,:tf,:study,:source,:cutoff,:dataset,:key,CAST(:summary AS jsonb)) ON CONFLICT DO NOTHING"""
                    ),
                    {**common, "summary": encoded(summary)},
                )
                for formation in result["formations"]:
                    await db.execute(
                        text(
                            """INSERT INTO mtf_pattern_events(user_id,symbol,formation_id,cutoff,state,payload,snapshot_id)
                        VALUES(:uid,:symbol,:formation,:cutoff,:state,CAST(:payload AS jsonb),:id) ON CONFLICT DO NOTHING"""
                        ),
                        {
                            **common,
                            "formation": formation["id"],
                            "state": formation["state"],
                            "payload": encoded(formation),
                        },
                    )
            await finish(db, job, "COMPLETE", result=summary)
            await db.commit()
    except Exception as exc:
        if job:
            async with Session() as db:
                await finish(db, job, "UNAVAILABLE", error=type(exc).__name__)
                await db.commit()
        import logging

        logging.getLogger(__name__).exception(
            "MTF pattern research failed request=%s", request_id
        )
        raise
    finally:
        await engine.dispose()
