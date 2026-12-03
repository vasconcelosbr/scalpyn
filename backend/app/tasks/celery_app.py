"""Celery application configuration for Scalpyn.

Queue topology (Task #216, operator spec parts 4-6):

    microstructure      — 5-minute cadence, latency-tolerant pipeline:
                          collect_5m → compute_5m. Bursty by design (one
                          tick every 5 min).
    structural          — Hourly+ cadence, universe maintenance + ops:
                          collect_structural_30m, discover, fetch_market_caps,
                          macro_regime, simulation, symbol_health_audit,
                          robust_alerts, daily_summary, decision_log_enricher,
                          trade_reconciliation, health_checks,
                          shadow_timeout_analyzer, ttt_analyzer, autopilot.
                          Concurrency > 1 is safe here — collect_all and
                          pipeline_scan.scan, the two tasks that actually
                          needed single-concurrency isolation, have their own
                          dedicated queues below (2026-09-21 split: collect_all
                          was being revoked/expired most cycles, starved by
                          ~20 lighter tasks queued behind it and behind
                          pipeline_scan's 169s+ runs, all serialized under one
                          concurrency=1 worker).
    structural_collect  — collect_market_data.collect_all (concurrency=1 to
                          prevent it from lock-contending with ITSELF), plus
                          radar_auto_discover.sync (2026-09-21 follow-up: left
                          on the shared structural queue by the split above,
                          it kept expiring behind that queue's backlog — moved
                          here because it is a short, infrequent (8/h) task
                          that never overlaps collect_all's per-symbol locks).
    structural_scan     — pipeline_scan.scan only, concurrency=1. A single run
                          takes 169s+ (56% of its own 300s cadence) — giving
                          it a dedicated worker means its own slowness no
                          longer throttles every other structural task.
    structural_compute  — Dedicated compute worker for heavy TA + scoring:
                          compute_30m, MTF/Shadow observers, compute_scores,
                          Isolated so a slow indicator pass
                          cannot delay lighter structural ops (pipeline_scan,
                          reconciliation, alerts) and vice-versa.
    indicator_5m        — Dedicated closed-candle 5m indicator publication.
                          Never shares a consumer with slow MTF/Shadow work.
    canonical_ohlcv     — Dedicated state/canonical candle collectors. Never
                          combined with research queues in the same worker.
    research_ohlcv      — Exchange-native 15m/1h collection, historical
                          backfill, retention, and readiness snapshots only.
                          No indicator/score/signal/trading task is routed here.
    execution           — Latency-sensitive trading critical path:
                          evaluate → execute_buy_cycle, plus anti_liq_monitor.
                          Workers for this queue MUST be deployed isolated
                          from microstructure/structural so a slow indicator
                          compute can never starve a force-close decision.

Architectural invariants enforced at lint level
(``backend/tests/test_celery_routing_invariants.py``):

    1. ``get_merged_indicators`` is the only sanctioned read path for
       indicators inside the four decision tasks.
    2. Each consumer asserts ``is_complete()`` before scoring/decision.
    3. No raw ``send_task()`` / ``apply_async()`` inside ``app/tasks/``
       outside ``task_dispatch.py``.
    4. Every registered task name appears in ``task_routes`` below; an
       unrouted task would otherwise silently land on a non-existent
       fallback queue and never run.
    5. Pool universe queries gate on the right column (Task #232):
       ingestion-side modules (collector, indicators, scoring,
       pipeline_scan funnel) filter on ``is_active = true``; execution
       modules (evaluate_signals, execute_buy) additionally require
       ``is_tradable = true``.

Cost guards live in ``task_annotations`` (Celery's documented mechanism
for applying ``time_limit`` / ``soft_time_limit`` / ``rate_limit`` /
``max_retries`` centrally). This is functionally equivalent to setting
the same fields on each ``@task`` decorator but keeps the policy in one
auditable place. Bounded backoff is implemented per-task where retries
are actually used; ``max_retries`` here is the upper bound.
"""

import os

from celery import Celery
from celery.signals import after_setup_logger, after_setup_task_logger, before_task_publish
from celery.schedules import crontab
from kombu import Exchange, Queue

from ..config import settings
from ..logging_config import install_brazil_time_logging

# ── Queue names (single source of truth) ─────────────────────────────────────
QUEUE_MICROSTRUCTURE = "microstructure"
QUEUE_STRUCTURAL = "structural"
QUEUE_STRUCTURAL_COMPUTE = "structural_compute"
QUEUE_INDICATOR_5M = "indicator_5m"
QUEUE_MTF_HISTORY = "mtf_history"
QUEUE_MTF_LIVE = "mtf_live"
QUEUE_MTF_CONTROL = "mtf_control"
QUEUE_EXECUTION = "execution"
QUEUE_AI_ORCHESTRATION = "ai_orchestration"
QUEUE_RESEARCH_OHLCV = "research_ohlcv"
QUEUE_CANONICAL_OHLCV = "canonical_ohlcv"
QUEUE_PUMP_RADAR = "pump_radar"
# 2026-09-21 — structural queue split (P0: collect_all + pipeline_scan.scan
# starving ~20 other structural tasks behind a single concurrency=1 worker;
# collect_all itself was being revoked/expired most cycles). Each gets its
# own dedicated single-concurrency worker so neither can block the other or
# the lighter, high-frequency tasks that stay on QUEUE_STRUCTURAL.
QUEUE_STRUCTURAL_COLLECT = "structural_collect"
QUEUE_STRUCTURAL_SCAN = "structural_scan"
# Pump Monitor 30 s observation cycle — isolated so it never waits behind
# the 5 m indicator chain or the hour-long pump_radar backfills.
QUEUE_PUMP_MONITOR = "pump_monitor"
QUEUE_PUMP_ML = "pump_ml"  # Reserved; no beat schedule or production consumer.
QUEUE_PROFILE_BAYESIAN = "profile_bayesian"
QUEUE_PROFILE_OPTIMIZATION = "profile_optimization"

ALL_QUEUES = (
    QUEUE_MICROSTRUCTURE, QUEUE_STRUCTURAL, QUEUE_STRUCTURAL_COMPUTE, QUEUE_INDICATOR_5M, QUEUE_MTF_HISTORY, QUEUE_MTF_LIVE, QUEUE_MTF_CONTROL,
    QUEUE_EXECUTION, QUEUE_AI_ORCHESTRATION, QUEUE_RESEARCH_OHLCV,
    QUEUE_PUMP_RADAR, QUEUE_STRUCTURAL_COLLECT, QUEUE_STRUCTURAL_SCAN,
    QUEUE_PUMP_MONITOR, QUEUE_PUMP_ML, QUEUE_CANONICAL_OHLCV,
    QUEUE_PROFILE_BAYESIAN, QUEUE_PROFILE_OPTIMIZATION,
)

_ALL_TASK_MODULES = (
        "app.tasks.mtf_history",
        "app.tasks.mtf_live",
        "app.tasks.mtf_live_control",
        "app.tasks.shadow_observation",
        "app.tasks.mtf_chart",
        "app.tasks.collect_market_data",
        "app.tasks.collect_structural_30m",
        "app.tasks.collect_research_ohlcv",
        "app.tasks.collect_mtf_ohlcv",
        "app.tasks.sample_ohlcv_settlement_latency",
        "app.tasks.compute_indicators",
        "app.tasks.compute_mtf_indicators",
        "app.tasks.compute_scores",
        "app.tasks.evaluate_signals",
        "app.tasks.daily_summary",
        "app.tasks.anti_liq_monitor",
        "app.tasks.macro_regime_update",
        "app.tasks.auto_discover_assets",
        "app.tasks.radar_auto_discover",
        "app.tasks.execute_buy",
        "app.tasks.fetch_market_caps",
        "app.tasks.pipeline_scan",
        "app.tasks.ohlcv_backfill",
        "app.tasks.ohlcv_recovery",
        "app.tasks.simulation",
        "app.tasks.robust_alerts",
        "app.tasks.symbol_health_audit",
        "app.tasks.decision_log_enricher",
        "app.tasks.trade_reconciliation",
        "app.tasks.trade_monitor",
        "app.tasks.orphan_tx_watchdog",
        "app.tasks.health_checks",
        "app.tasks.shadow_trade_monitor",
        "app.tasks.shadow_l3_continuation",
        "app.tasks.shadow_timeout_analyzer",
        "app.tasks.ttt_analyzer",
        "app.tasks.autopilot",
        "app.tasks.profile_intelligence_job",
        "app.tasks.shadow_trade_analysis",
        "app.tasks.opportunity_snapshot_evaluator",
        "app.tasks.crypto_ev_score",
        "app.tasks.ml_data_certification",
        "app.tasks.prune_indicator_snapshots",
        "app.tasks.prune_indicators",
        "app.tasks.storage_retention",
        "app.tasks.ai_orchestration",
        "app.tasks.governed_cache_reconciliation",
        "app.tasks.entry_risk_capture",
        "app.tasks.pump_radar",
        "app.tasks.pump_monitor",
        "app.tasks.pump_research",
        "app.tasks.pump_ml",
)


def _configured_task_modules() -> tuple[str, ...]:
    """Keep the dedicated AI worker isolated from live-trading task imports."""
    queues = tuple(
        item.strip() for item in os.getenv("WORKER_QUEUES", "").split(",") if item.strip()
    )
    # M5_FRESHNESS_ISOLATION: closed-candle publication must not wait behind
    # long MTF/Shadow evaluations. The consumer must remain dedicated.
    for queue, module in ((QUEUE_MTF_LIVE, "app.tasks.mtf_live"), (QUEUE_MTF_CONTROL, "app.tasks.mtf_live_control")):
        if queue in queues:
            if queues != (queue,):
                raise ValueError(f"{queue} requires a dedicated worker")
            return (module,)
    if QUEUE_MTF_HISTORY in queues:
        if queues != (QUEUE_MTF_HISTORY,):
            raise ValueError("mtf_history requires a dedicated worker")
        return ("app.tasks.mtf_history",)
    if QUEUE_INDICATOR_5M in queues:
        if queues != (QUEUE_INDICATOR_5M,):
            raise ValueError("indicator_5m requires a dedicated worker")
        return ("app.tasks.compute_indicators",)
    if QUEUE_CANONICAL_OHLCV in queues:
        if queues != (QUEUE_CANONICAL_OHLCV,):
            raise ValueError("canonical_ohlcv requires a dedicated worker")
        return ("app.tasks.collect_research_ohlcv",)
    if queues == (QUEUE_AI_ORCHESTRATION,):
        return (
            "app.tasks.ai_orchestration",
            "app.tasks.governed_cache_reconciliation",
        )
    if queues == (QUEUE_RESEARCH_OHLCV,):
        return (
            "app.tasks.collect_research_ohlcv",
            "app.tasks.collect_mtf_ohlcv",
            "app.tasks.sample_ohlcv_settlement_latency",
            "app.tasks.ohlcv_backfill",
            "app.tasks.ohlcv_recovery",
            "app.tasks.pump_research",
        )
    if queues == (QUEUE_PUMP_RADAR,):
        return ("app.tasks.pump_radar",)
    if queues == (QUEUE_PUMP_MONITOR,):
        return ("app.tasks.pump_monitor",)
    if queues == (QUEUE_PUMP_ML,):
        return ("app.tasks.pump_ml",)
    return _ALL_TASK_MODULES


celery_app = Celery(
    "scalpyn_tasks",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=list(_configured_task_modules()),
)

# ── Task → queue routing (invariant #4) ──────────────────────────────────────
# Every periodic + chained task name is listed explicitly. Adding a new task
# without adding it here causes the lint test
# ``test_every_registered_task_is_routed`` to fail.
TASK_ROUTES = {
    "app.tasks.mtf_live.evaluate": {"queue": QUEUE_MTF_LIVE},
    "app.tasks.mtf_live_control.tick": {"queue": QUEUE_MTF_CONTROL},
    "app.tasks.mtf_history.dispatch": {"queue": QUEUE_MTF_HISTORY},
    "app.tasks.mtf_history.capture": {"queue": QUEUE_MTF_HISTORY},
    "app.tasks.mtf_history.maintenance": {"queue": QUEUE_MTF_HISTORY},
    "app.tasks.shadow_observation.capture": {"queue": QUEUE_STRUCTURAL},
    "app.tasks.shadow_observation.dispatch": {"queue": QUEUE_STRUCTURAL},
    # 5m collection and calculation use separate workers to avoid queue starvation.
    "app.tasks.collect_market_data.collect_5m":  {"queue": QUEUE_MICROSTRUCTURE},
    "app.tasks.compute_indicators.compute_5m":   {"queue": QUEUE_INDICATOR_5M},

    # Structural (hourly+ cadence, heavier work)
    # 2026-09-21 — moved off QUEUE_STRUCTURAL to its own single-concurrency
    # worker. concurrency=1 here exists only to prevent collect_all lock
    # contention with ITSELF; sharing that slot with ~20 other structural
    # tasks was starving both collect_all (it was being revoked/expired most
    # cycles) and everything queued behind it. See QUEUE_STRUCTURAL_COLLECT.
    "app.tasks.collect_market_data.collect_all":         {"queue": QUEUE_STRUCTURAL_COLLECT},
    # Task #262 — structural 30m pipeline collector (stays structural so the
    # collect beat is never starved by a slow compute run on compute worker).
    "app.tasks.collect_structural_30m.run":              {"queue": QUEUE_STRUCTURAL},
    # Exchange-native 15m/1h capture belongs to the isolated research collector.
    # The structural queue is also responsible for long-running pipeline scans
    # and cannot provide candle-close latency guarantees.
    "app.tasks.collect_mtf_ohlcv.collect_15m":           {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.collect_mtf_ohlcv.collect_1h":            {"queue": QUEUE_RESEARCH_OHLCV},

    # Heavy TA + scoring → dedicated structural_compute worker so a slow
    # indicator pass cannot delay lighter structural ops (pipeline_scan,
    # reconciliation, alerts) and vice-versa.
    "app.tasks.compute_indicators.compute_30m":          {"queue": QUEUE_STRUCTURAL_COMPUTE},
    # Structural-on-5m: chain-driven after collect_5m. Dedicated compute
    # worker isolates it from the lighter structural queue.
    "app.tasks.compute_indicators.compute_structural_5m": {"queue": QUEUE_INDICATOR_5M},
    # compute (1h) — deprecated stub. Invariant #4 requires a route for
    # every registered task. Remove after post-stabilisation clean-up.
    "app.tasks.compute_indicators.compute":              {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.compute_mtf_indicators.compute_15m":      {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.compute_mtf_indicators.compute_1h":       {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.mtf_chart.observe":                       {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.mtf_chart.advance_replays":                {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.compute_scores.score":                    {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.crypto_ev_score.compute":                 {"queue": QUEUE_STRUCTURAL},
    # pipeline_scan.scan: structural per operator spec (cadence-locked
    # safety-net, must not compete with the bursty 5m chain).
    # 2026-09-21 — moved off the shared QUEUE_STRUCTURAL to its own worker:
    # a single run takes 169s+ (56% of its own 300s cadence), which was
    # single-handedly starving the ~20 other, much lighter structural tasks
    # queued behind it under concurrency=1. See QUEUE_STRUCTURAL_SCAN.
    "app.tasks.pipeline_scan.scan":                      {"queue": QUEUE_STRUCTURAL_SCAN},
    "app.tasks.pipeline_scan.refresh_due":               {"queue": QUEUE_STRUCTURAL_SCAN},
    "app.tasks.auto_discover_assets.discover":           {"queue": QUEUE_STRUCTURAL},
    # radar_auto_discover.sync: 60s cadence (2026-09-23, up from 10min to
    # match the minute-signals endpoint), 90/h rate-limited. Moved off
    # QUEUE_STRUCTURAL by the 2026-09-21 split — every run there was being
    # received-then-discarded as expired (same "backlog guard vs. queue
    # depth" failure mode collect_all had). On structural_collect instead:
    # a single short HTTP fetch + a few upserts, never overlaps meaningfully
    # with collect_all's 1.2s/60s cadence, and does not touch collect_all's
    # per-symbol locks — so it does not reintroduce the contention that
    # justified giving structural_collect single-tenant status.
    "app.tasks.radar_auto_discover.sync":                {"queue": QUEUE_STRUCTURAL_COLLECT},
    "app.tasks.radar_auto_discover.purge_audit":         {"queue": QUEUE_STRUCTURAL_COLLECT},
    "app.tasks.fetch_market_caps.fetch_market_caps":     {"queue": QUEUE_STRUCTURAL},
    "app.tasks.macro_regime_update.update":              {"queue": QUEUE_STRUCTURAL},
    "app.tasks.symbol_health_audit.monitor_only":        {"queue": QUEUE_STRUCTURAL},
    "app.tasks.symbol_health_audit.run_repair":          {"queue": QUEUE_STRUCTURAL},
    "app.tasks.simulation.run_simulation_batch":         {"queue": QUEUE_STRUCTURAL},
    "app.tasks.simulation.run_trade_simulation":         {"queue": QUEUE_STRUCTURAL},
    "app.tasks.simulation.get_simulation_stats":         {"queue": QUEUE_STRUCTURAL},
    "app.tasks.robust_alerts.evaluate":                  {"queue": QUEUE_STRUCTURAL},
    "app.tasks.daily_summary.send":                      {"queue": QUEUE_STRUCTURAL},
    # Research/state OHLCV is physically isolated from decision workers.
    "app.tasks.collect_research_ohlcv.collect_1m_shadow": {"queue": QUEUE_CANONICAL_OHLCV},
    "app.tasks.collect_research_ohlcv.collect_5m_shadow": {"queue": QUEUE_CANONICAL_OHLCV},
    "app.tasks.collect_research_ohlcv.collect_30m_shadow": {"queue": QUEUE_CANONICAL_OHLCV},
    "app.tasks.collect_research_ohlcv.collect_15m":      {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.collect_research_ohlcv.collect_1h":       {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.collect_research_ohlcv.capture_state_comparison": {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.collect_research_ohlcv.enforce_retention": {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.collect_research_ohlcv.capture_readiness": {"queue": QUEUE_RESEARCH_OHLCV},
    # R1.B: Gate settlement-latency sampler, same isolation as the state
    # dual run above -- writes only ohlcv_settlement_latency_samples.
    "app.tasks.sample_ohlcv_settlement_latency.sample_settlement_latency": {"queue": QUEUE_RESEARCH_OHLCV},
    # Historical backfill shares only the research queue; status remains a
    # lightweight structural read.
    "app.tasks.ohlcv_backfill.backfill":                 {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.ohlcv_backfill.backfill_research":        {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.ohlcv_backfill.get_status":               {"queue": QUEUE_STRUCTURAL},
    "app.tasks.ohlcv_recovery.recover": {"queue": QUEUE_RESEARCH_OHLCV},
    # Pump Radar has an isolated, non-trading queue and writes only its own
    # additive research tables.
    "app.tasks.pump_radar.inventory":                    {"queue": QUEUE_PUMP_RADAR},
    "app.tasks.pump_radar.backfill_asset":               {"queue": QUEUE_PUMP_RADAR},
    "app.tasks.pump_radar.detect_asset":                 {"queue": QUEUE_PUMP_RADAR},
    "app.tasks.pump_radar.associate_asset":              {"queue": QUEUE_PUMP_RADAR},
    "app.tasks.pump_radar.snapshots":                    {"queue": QUEUE_PUMP_RADAR},
    "app.tasks.pump_radar.build_controls":               {"queue": QUEUE_PUMP_RADAR},
    "app.tasks.pump_radar.statistics":                   {"queue": QUEUE_PUMP_RADAR},
    "app.tasks.pump_radar.reap_stale_assets":            {"queue": QUEUE_PUMP_RADAR},
    # Pump Monitor — observation only, own queue/worker.
    "app.tasks.pump_monitor.cycle":                      {"queue": QUEUE_PUMP_MONITOR},
    "app.tasks.pump_monitor.purge":                      {"queue": QUEUE_PUMP_MONITOR},
    "app.tasks.pump_monitor.refresh_listing_contracts":  {"queue": QUEUE_PUMP_MONITOR},
    "app.tasks.pump_monitor.train_ml_daily":             {"queue": QUEUE_PUMP_MONITOR},
    "app.tasks.pump_ml.train_challenger":                {"queue": QUEUE_PUMP_ML},
    # Research dataset labels and partitions: research worker, never the monitor worker.
    "app.tasks.pump_research.label":                     {"queue": QUEUE_RESEARCH_OHLCV},
    "app.tasks.pump_research.maintain":                  {"queue": QUEUE_RESEARCH_OHLCV},

    # Decision Log Enricher (Module 1)
    "app.tasks.decision_log_enricher.enrich":            {"queue": QUEUE_STRUCTURAL},

    # Trade Reconciliation (Module 2)
    "app.tasks.trade_reconciliation.reconcile":          {"queue": QUEUE_STRUCTURAL},

    # Trade Monitor (Module 3)
    "app.tasks.trade_monitor.monitor":                   {"queue": QUEUE_EXECUTION},

    # Orphan Transaction Watchdog (Task #256) — short, infrequent sweep.
    # Lives on the execution queue because the structural worker is the
    # one that historically holds the orphan TX (collect_all/compute), so
    # we want a different worker process tearing it down.
    "app.tasks.orphan_tx_watchdog.kill_orphans":         {"queue": QUEUE_EXECUTION},

    # Pipeline coverage health check — beat-driven sweep (idempotent).
    # Lives on the structural queue because the auto-recovery dispatch it
    # emits targets the structural pipeline.
    "app.tasks.health_checks.check_structural_coverage": {"queue": QUEUE_STRUCTURAL},

    # Execution (latency-sensitive, must run on isolated workers)
    "app.tasks.evaluate_signals.evaluate":          {"queue": QUEUE_EXECUTION},
    "app.tasks.execute_buy.execute_buy_cycle":      {"queue": QUEUE_EXECUTION},
    "app.tasks.anti_liq_monitor.monitor":           {"queue": QUEUE_EXECUTION},

    # Shadow Portfolio Fase 3 — beat-driven monitor de shadow trades.
    # Vive na execution queue: latência baixa preserva o objetivo de
    # acompanhar as oportunidades barradas perto do contexto financeiro
    # Shadow labels are analytical/OHLCV work; isolate them on structural_compute
    # so neither live execution nor pipeline scans can starve label closure.
    "app.tasks.shadow_trade_monitor.run":           {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.shadow_l3_continuation.run":          {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.shadow_trade_monitor.run_batch_sweep": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.entry_risk_capture.reconcile":       {"queue": QUEUE_STRUCTURAL_COMPUTE},

    # Shadow Timeout Analyzer (Fase Quant) — análise passiva pós-timeout.
    # Structural queue: carga moderada (OHLCV lookup por trade × batch),
    # cadência horária, sem latência crítica.
    "app.tasks.shadow_timeout_analyzer.analyze":    {"queue": QUEUE_STRUCTURAL},

    # TTT Analyzer (migration 065) — post-analysis de labels TTT.
    # Structural queue: OHLCV window queries × batch, sem latência crítica.
    "app.tasks.ttt_analyzer.analyze":               {"queue": QUEUE_STRUCTURAL},

    # Auto-Pilot Engine — autonomous profile mutation, every 6h.
    # Structural queue: calls Claude API + DB reads, moderate load.
    "app.tasks.autopilot.run":                      {"queue": QUEUE_STRUCTURAL},

    # Profile Intelligence Engine — indicator lift, rule mining, suggestions.
    # Keep heavy full-cohort analysis off the latency-sensitive structural queue.
    "app.tasks.profile_intelligence_job.run":       {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.profile_intelligence_job.run_for_user": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.profile_intelligence_job.run_cycle_for_user": {"queue": QUEUE_STRUCTURAL},
    "app.tasks.profile_intelligence_job.monitor":        {"queue": QUEUE_STRUCTURAL},
    "app.tasks.profile_intelligence_job.feedback_loop": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.profile_intelligence_job.train_ml_challengers_for_user": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.shadow_trade_analysis.run": {"queue": QUEUE_STRUCTURAL_COMPUTE},

    # Opportunity Snapshot Evaluator — populates future_outcome on snapshots.
    # Structural queue: DB-only work (ohlcv table + shadow_trades join), no latency req.
    "app.tasks.opportunity_snapshot_evaluator.evaluate": {"queue": QUEUE_STRUCTURAL},

    # Fase 1 Bloco D — certificação de integridade do dataset ML a cada 2h.
    # Compute queue: isolada dos workers de captura (micro/structural/execution);
    # falha do job nunca afeta a captura. Read-only + INSERT em
    # ml_data_certification_runs.
    "app.tasks.ml_data_certification.run": {"queue": QUEUE_STRUCTURAL_COMPUTE},

    # Auditoria 2026-07-26 — indicator_snapshots nunca teve retenção e causou
    # crash de disco do Postgres (100% cheio). Compute queue: isolada da
    # captura; falha aqui nunca afeta scan/persist_snapshot. DELETE em lotes
    # apenas em indicator_snapshots.
    "app.tasks.prune_indicator_snapshots.run": {"queue": QUEUE_STRUCTURAL_COMPUTE},

    # Auditoria 2026-09-18 — indicators (13GB, 41% do banco) também nunca
    # teve retenção, mesmo padrão de falha do indicator_snapshots acima.
    # Compute queue: isolada da captura; falha aqui nunca afeta scan.
    "app.tasks.prune_indicators.run": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.storage_retention.run": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    "app.tasks.ai_orchestration.start_graph_run": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.ai_orchestration.dispatch_queued_graph_runs": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.ai_orchestration.resume_graph_run": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.ai_orchestration.recover_stale_graph_runs": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.ai_orchestration.cancel_graph_run": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.ai_orchestration.dispatch_shadow_resume_events": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.ai_orchestration.reset_monthly_ai_token_usage": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.governed_cache_reconciliation.reconcile": {"queue": QUEUE_AI_ORCHESTRATION},
    "app.tasks.governed_cache_reconciliation.dispatch_pending": {"queue": QUEUE_AI_ORCHESTRATION},
}

# Static queue declarations so beat / dispatch never rely on an "implicit"
# default queue. There is no ``celery`` fallback queue.
#
# The ``__no_default__`` sentinel queue is declared here so kombu's
# ``_create_task_sender`` can resolve ``task_default_queue`` at producer
# construction time (Celery >= 5.6 raises KeyError on every send_task /
# beat tick otherwise — see Task #220). No worker is configured to
# consume from it (workers run with explicit ``--queues=micro,struct,exec``).
# Concretely this means: an unrouted task no longer raises ``NoRoute`` at
# dispatch — instead it accumulates on ``__no_default__`` and surfaces in
# ``/api/system/celery-status`` (visible backlog, no consumer). This
# preserves the loud-failure intent of invariant #4 via observability
# rather than dispatch-time exceptions.
_NO_DEFAULT_QUEUE_NAME = "__no_default__"
TASK_QUEUES = tuple(
    Queue(name, Exchange(name), routing_key=name)
    for name in (*ALL_QUEUES, _NO_DEFAULT_QUEUE_NAME)
)


@before_task_publish.connect
def reject_unrouted_task_publish(
    sender=None, exchange=None, routing_key=None, **_kwargs
):
    """Fail closed if routing resolves to the non-consumed sentinel queue."""
    if exchange == _NO_DEFAULT_QUEUE_NAME or routing_key == _NO_DEFAULT_QUEUE_NAME:
        raise RuntimeError(f"CELERY_TASK_ROUTE_REQUIRED: {sender or 'unknown'}")


@after_setup_logger.connect
@after_setup_task_logger.connect
def _use_brazil_time_in_logs(**_kwargs) -> None:
    """Display-only: log lines print America/Sao_Paulo wall-clock time.
    Does not touch conf.timezone/enable_utc — task scheduling/ETA stays UTC."""
    install_brazil_time_logging()

# ── Per-task cost guards (invariant: no unbounded work) ──────────────────────
# Microstructure: short, predictable, must fit inside the 5-min tick.
# Structural: longer (full universe TA), bounded under 10 min.
# Execution: very short (signal eval / order placement only).
# ``max_retries`` is the upper bound; tasks that should never retry
# (e.g. anti_liq force-close) override locally.
_MICRO_GUARDS = {
    # 2026-05-08 — bumped from 180/150 to 480/420 after collect_5m and
    # compute_5m started timing out silently once the active pool grew to
    # 95 symbols. Combined with ``acks_late=False`` (gotcha #245) the
    # SoftTimeLimitExceeded was killing the task without re-queue, and beat
    # only re-fires every 300 s — result: ohlcv 5m froze for 24h while
    # collect_all (structural, 540s budget) kept persisting 1h candles
    # normally. Kept under structural's 540s ceiling. Pile-up from a slow
    # cycle is bounded by ``acks_late=False`` (orphan tasks are not redelivered).
    "time_limit": 480,
    "soft_time_limit": 420,
    "rate_limit": "12/m",
    "max_retries": 3,
}
_STRUCTURAL_GUARDS = {
    "time_limit": 600,
    "soft_time_limit": 540,
    "rate_limit": "2/m",
    "max_retries": 3,
}
_EXECUTION_GUARDS = {
    "time_limit": 120,
    "soft_time_limit": 100,
    "rate_limit": "4/m",
    "max_retries": 3,
}
_RESEARCH_OHLCV_GUARDS = {
    "time_limit": 900,
    "soft_time_limit": 840,
    "rate_limit": "8/h",
    "max_retries": 1,
}

# Task #245 — opt-out from the global ``task_acks_late=True`` for tasks that
# are (a) driven by beat on a fixed cadence and (b) idempotent across runs.
# With acks_late=True + task_reject_on_worker_lost=True, hitting ``time_limit``
# (SIGKILL) causes the broker to RE-DELIVER the task — outside the
# ``max_retries`` budget (which only counts explicit ``task.retry()`` calls).
# That's how the structural / microstructure queues built up 1k+ msg backlogs
# in May-2026: a single contended UPSERT past asyncpg's ``command_timeout``
# poisoned the outer transaction, the task raised, the broker requeued it,
# next worker picked it up, hit the same contention, repeat forever.
#
# Setting acks_late=False here means: the task is acknowledged on RECEIPT,
# not on completion. If the worker crashes mid-execution the task is lost
# — but beat re-schedules within seconds (collect_5m: 5 min, collect_all:
# 60 s, compute_*: chained or beat-driven) so a missed cycle is recoverable
# by the next tick. Critical-path execution tasks (evaluate_signals,
# execute_buy_cycle) keep the global acks_late=True — losing a buy decision
# without retry is unacceptable.
_NO_REQUEUE_ON_WORKER_LOSS = {"acks_late": False}

TASK_ANNOTATIONS = {
    "app.tasks.storage_retention.run": {
        "time_limit": 180, "soft_time_limit": 150, "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    # Microstructure (Task #245: idempotent + beat-driven → opt-out of acks_late)
    "app.tasks.collect_market_data.collect_5m":  {**_MICRO_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.compute_indicators.compute_5m":   {**_MICRO_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},

    # Structural — collectors + ops (Task #245: idempotent + beat-driven → opt-out of acks_late)
    "app.tasks.collect_market_data.collect_all":         {**_STRUCTURAL_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},
    # Task #262 — structural 30m pipeline collector. rate_limit="4/h" allows up
    # to 4 runs/hour (beat fires 2/h); headroom prevents a mid-deploy kill from
    # blocking the next slot for 30 min.
    "app.tasks.collect_structural_30m.run":              {**_STRUCTURAL_GUARDS, "rate_limit": "4/h", **_NO_REQUEUE_ON_WORKER_LOSS},

    # Structural compute (structural_compute queue) — heavy TA + scoring.
    # Same time budgets as structural; isolated worker prevents cross-queue starvation.
    "app.tasks.compute_indicators.compute_30m":          {**_STRUCTURAL_GUARDS, "rate_limit": "4/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    # Structural-on-5m: idempotente + chain-driven a cada 5min → opt-out acks_late.
    # rate_limit "12/m" alinhado com cadência do collect_5m (1 disparo / 5min,
    # ad-hoc dispatch fica com folga).
    "app.tasks.compute_indicators.compute_structural_5m": {**_STRUCTURAL_GUARDS, "rate_limit": "12/m", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.compute_indicators.compute":              {**_STRUCTURAL_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},
    # MTF_CANDLE_PUBLICATION_CHAIN: Beat owns cadence; a rate bucket holds
    # the shared research worker prefetch slot across later candle closes.
    "app.tasks.collect_mtf_ohlcv.collect_15m":           {**_STRUCTURAL_GUARDS, "rate_limit": None, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_mtf_ohlcv.collect_1h":            {**_STRUCTURAL_GUARDS, "rate_limit": None, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.compute_mtf_indicators.compute_15m":      {**_STRUCTURAL_GUARDS, "rate_limit": "4/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.compute_mtf_indicators.compute_1h":       {**_STRUCTURAL_GUARDS, "rate_limit": "2/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.mtf_chart.observe":                      {**_STRUCTURAL_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.compute_scores.score":                    {**_STRUCTURAL_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},
    # pipeline_scan.scan: structural cadence (5-min safety-net scan,
    # but heavier than the 5m TA chain — uses structural cost guards).
    "app.tasks.pipeline_scan.scan":                      {**_STRUCTURAL_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pipeline_scan.refresh_due":               {**_STRUCTURAL_GUARDS, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.auto_discover_assets.discover":           {**_STRUCTURAL_GUARDS, "rate_limit": "90/h"},
    "app.tasks.radar_auto_discover.sync":                {**_STRUCTURAL_GUARDS, "rate_limit": "90/h"},
    "app.tasks.fetch_market_caps.fetch_market_caps":     {**_STRUCTURAL_GUARDS, "rate_limit": "4/h"},
    "app.tasks.macro_regime_update.update":              {**_STRUCTURAL_GUARDS, "rate_limit": "4/h"},
    "app.tasks.symbol_health_audit.monitor_only":        {**_STRUCTURAL_GUARDS, "rate_limit": "12/h"},
    "app.tasks.symbol_health_audit.run_repair":          {**_STRUCTURAL_GUARDS, "rate_limit": "6/h"},
    "app.tasks.simulation.run_simulation_batch":         {**_STRUCTURAL_GUARDS, "rate_limit": "6/h"},
    "app.tasks.simulation.run_trade_simulation":         {**_STRUCTURAL_GUARDS, "rate_limit": "60/m"},
    "app.tasks.simulation.get_simulation_stats":         {"time_limit": 60, "soft_time_limit": 50, "rate_limit": "6/m", "max_retries": 3},
    "app.tasks.robust_alerts.evaluate":                  {"time_limit": 60, "soft_time_limit": 50, "rate_limit": "1/m", "max_retries": 3},
    "app.tasks.daily_summary.send":                      {**_STRUCTURAL_GUARDS, "rate_limit": "1/h"},
    "app.tasks.ohlcv_backfill.backfill":                 {"time_limit": 1800, "soft_time_limit": 1700, "rate_limit": "2/h", "max_retries": 3},
    "app.tasks.ohlcv_backfill.backfill_research":        {"time_limit": 3600, "soft_time_limit": 3500, "rate_limit": "1/h", "max_retries": 0},
    "app.tasks.ohlcv_backfill.get_status":               {"time_limit": 60, "soft_time_limit": 50, "rate_limit": "6/m", "max_retries": 3},
    # Durable manifest is resumed explicitly after a crash; never redelivery loops.
    # Inherit infrastructure time limits, but pace through the persisted DB budget.
    "app.tasks.ohlcv_recovery.recover": {**_RESEARCH_OHLCV_GUARDS, "rate_limit": None, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.collect_1m_shadow": {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "180/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.shadow_l3_continuation.run": {"time_limit": 120, "soft_time_limit": 100, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.collect_5m_shadow": {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "90/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.collect_30m_shadow": {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "45/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.collect_15m":      {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "8/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.collect_1h":       {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "2/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.capture_state_comparison": {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "18/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.enforce_retention": {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "1/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.collect_research_ohlcv.capture_readiness": {**_RESEARCH_OHLCV_GUARDS, "rate_limit": "8/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.sample_ohlcv_settlement_latency.sample_settlement_latency": {**_RESEARCH_OHLCV_GUARDS, "time_limit": 60, "soft_time_limit": 45, "rate_limit": "400/h", **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_radar.inventory": {"time_limit": 300, "soft_time_limit": 270, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_radar.backfill_asset": {"time_limit": 3600, "soft_time_limit": 3540, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_radar.detect_asset": {"time_limit": 900, "soft_time_limit": 840, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_radar.associate_asset": {"time_limit": 900, "soft_time_limit": 840, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    # 900s (2026-09-12 default) is not enough for an asset with an unusually
    # high event/shadow-link count -- run 6d8211cc's BEAT_USDT snapshots task
    # never surfaced a timeout error, consistent with Celery's own hard
    # time_limit SIGKILL-ing the worker process before the except block in
    # _snapshots() can run (acks_late=False means it's never requeued
    # either). Doubled as a defensive mitigation; _reap_stale_assets is the
    # actual backstop regardless of which timeout a future heavy asset hits.
    "app.tasks.pump_radar.snapshots": {"time_limit": 1800, "soft_time_limit": 1740, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_radar.build_controls": {"time_limit": 900, "soft_time_limit": 840, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_radar.statistics": {"time_limit": 600, "soft_time_limit": 540, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_radar.reap_stale_assets": {"time_limit": 120, "soft_time_limit": 90, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_monitor.cycle": {"time_limit": 60, "soft_time_limit": 50, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_monitor.purge": {"time_limit": 300, "soft_time_limit": 270, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_monitor.refresh_listing_contracts": {"time_limit": 30, "soft_time_limit": 25, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_monitor.train_ml_daily": {"time_limit": 900, "soft_time_limit": 870, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_ml.train_challenger": {"time_limit": 30, "soft_time_limit": 20, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_research.label": {"time_limit": 1800, "soft_time_limit": 1740, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},
    "app.tasks.pump_research.maintain": {"time_limit": 300, "soft_time_limit": 270, "max_retries": 0, **_NO_REQUEUE_ON_WORKER_LOSS},

    # Decision Log Enricher (Module 1)
    "app.tasks.decision_log_enricher.enrich":            {**_STRUCTURAL_GUARDS, "rate_limit": "6/m"},

    # Trade Reconciliation (Module 2) — runs every 60 s, bounded under 2 min
    "app.tasks.trade_reconciliation.reconcile":          {**_STRUCTURAL_GUARDS, "rate_limit": "6/m"},

    # Trade Monitor (Module 3) — runs every 10 s, must be fast; never retry
    # (duplicate close attempts would re-close already-closed trades).
    "app.tasks.trade_monitor.monitor":                   {**_EXECUTION_GUARDS, "max_retries": 0},

    # Orphan TX Watchdog (Task #256) — beat-driven idempotent sweep, opt-out
    # of acks_late so a SIGKILL mid-scan never re-queues. Scans are cheap
    # but the kill statement can wait on Cloud SQL roundtrip; cap at 60s.
    # Pipeline coverage health check — idempotent + beat-driven, opt-out
    # of acks_late so a SIGKILL mid-scan never re-queues. Beat re-fires
    # at the configured interval (default 30 min); auto-recovery dispatch
    # is itself deduped via task_dispatch.
    "app.tasks.health_checks.check_structural_coverage": {
        **_STRUCTURAL_GUARDS,
        "rate_limit": "4/h",
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },

    "app.tasks.orphan_tx_watchdog.kill_orphans": {
        "time_limit": 60,
        "soft_time_limit": 50,
        "rate_limit": "1/m",
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },

    # Execution
    "app.tasks.evaluate_signals.evaluate":          {**_EXECUTION_GUARDS, "rate_limit": "2/m"},
    "app.tasks.execute_buy.execute_buy_cycle":      {**_EXECUTION_GUARDS, "rate_limit": "2/m"},
    # anti_liq force-close: never retry — duplicate close attempts are dangerous.
    "app.tasks.anti_liq_monitor.monitor":           {**_EXECUTION_GUARDS, "max_retries": 0},

    # Shadow Portfolio monitor (Fase 3) — bounded analytical/OHLCV work on
    # structural_compute; never competes with live trading or pipeline scans.
    "app.tasks.shadow_trade_monitor.run":           {
        **_EXECUTION_GUARDS,
        "time_limit": 300,
        "soft_time_limit": 270,
        # MTF_OBSERVER_NO_RATE_BUCKET_STARVATION: beat owns this cadence.
        # A delayed monitor can occupy the sole prefetch slot in Celery's
        # rate bucket while the pool is idle, expiring MTF tasks behind it.
        # Keep bounded execution/expiry and the configured beat interval.
        "rate_limit": None,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    # Bloco A.3 — hourly sweep for shadow_monitor_mode='BATCH' Shadows.
    # Larger batch (up to SHADOW_BATCH_SWEEP_SIZE, default 500) than the
    # CONTINUOUS loop above, but only once/hour -- never competes with it
    # for the tight 5-min cadence.
    "app.tasks.shadow_trade_monitor.run_batch_sweep": {
        **_EXECUTION_GUARDS,
        "time_limit": 900,
        "soft_time_limit": 840,
        "rate_limit": "2/h",
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.entry_risk_capture.reconcile":       {
        **_STRUCTURAL_GUARDS,
        "rate_limit": "12/h",
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },

    # Shadow Timeout Analyzer (Fase Quant) — idempotente + beat-driven →
    # opt-out de acks_late. Cadência horária; cada run processa até
    # SHADOW_ANALYZER_BATCH_SIZE=100 trades. Budget maior que o monitor
    # de execução (OHLCV window queries × 24h de candles).
    "app.tasks.shadow_timeout_analyzer.analyze":    {
        **_STRUCTURAL_GUARDS,
        "rate_limit": "4/h",
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },

    # TTT Analyzer (migration 065) — idempotente + beat-driven → opt-out acks_late.
    # Budget maior que timeout_analyzer (OHLCV scan mais longo pela janela 3h).
    "app.tasks.ttt_analyzer.analyze": {
        **_STRUCTURAL_GUARDS,
        "rate_limit": "4/h",
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },

    # Auto-Pilot Engine — calls Claude API per profile, max 6/day.
    # time_limit raised to 1800s (30min) for worst-case N profiles × Claude latency.
    # acks_late=False: beat re-fires every 6h; a missed cycle is recovered next tick.
    "app.tasks.autopilot.run": {
        "time_limit": 1800,
        "soft_time_limit": 1700,
        "rate_limit": "4/h",
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },

    # Profile Intelligence Engine — heavy analysis pipeline (indicator lift +
    # counterfactual mining + dynamic combinations). time_limit=3600s (1h)
    # for worst-case full cohort. Beat re-fires every 6h; acks_late=False.
    "app.tasks.profile_intelligence_job.run": {
        "time_limit": 3600,
        "soft_time_limit": 3540,
        "rate_limit": "4/h",
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    # User-triggered PI run: same budget as beat-driven run. acks_late=False
    # prevents the 18-task duplicate accumulation caused by worker restarts.
    "app.tasks.profile_intelligence_job.run_for_user": {
        "queue": QUEUE_STRUCTURAL_COMPUTE,
        "time_limit": 3600,
        "soft_time_limit": 3540,
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    # Dedicated ML training task: runs on structural_compute (idle worker) so
    # it never competes with pipeline scans on the structural queue.
    "app.tasks.profile_intelligence_job.train_ml_challengers_for_user": {
        "time_limit": 1800,
        "soft_time_limit": 1740,
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.shadow_trade_analysis.run": {
        "time_limit": 1800,
        "soft_time_limit": 1740,
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    # Auditoria 2026-07-26 — retenção de indicator_snapshots. Budget generoso
    # (300s) só importa na primeira execução (pode ter backlog); runs
    # subsequentes ficam bem abaixo disso (incremento horário << backlog inicial).
    "app.tasks.prune_indicator_snapshots.run": {
        "time_limit": 300,
        "soft_time_limit": 270,
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    # Auditoria 2026-09-18 — retenção de indicators. Mesmo budget generoso:
    # nada é apagado até a linha mais antiga (hoje ~85 dias) passar de 90
    # dias, e depois disso o volume por execução é só o incremento diário.
    "app.tasks.prune_indicators.run": {
        "time_limit": 300,
        "soft_time_limit": 270,
        "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.ai_orchestration.start_graph_run": {
        "time_limit": 900, "soft_time_limit": 840, "rate_limit": "12/m", "max_retries": 0,
    },
    "app.tasks.ai_orchestration.dispatch_queued_graph_runs": {
        "time_limit": 120, "soft_time_limit": 100, "rate_limit": "12/m", "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.ai_orchestration.resume_graph_run": {
        "time_limit": 900, "soft_time_limit": 840, "rate_limit": "12/m", "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.ai_orchestration.recover_stale_graph_runs": {
        "time_limit": 120, "soft_time_limit": 100, "rate_limit": "2/m", "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.ai_orchestration.cancel_graph_run": {
        "time_limit": 120, "soft_time_limit": 100, "rate_limit": "12/m", "max_retries": 0,
    },
    "app.tasks.ai_orchestration.dispatch_shadow_resume_events": {
        "time_limit": 120, "soft_time_limit": 100, "rate_limit": "2/m", "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.ai_orchestration.reset_monthly_ai_token_usage": {
        "time_limit": 60, "soft_time_limit": 50, "rate_limit": "1/m", "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
    "app.tasks.governed_cache_reconciliation.reconcile": {
        "time_limit": 60, "soft_time_limit": 50, "rate_limit": "30/m", "max_retries": 3,
    },
    "app.tasks.governed_cache_reconciliation.dispatch_pending": {
        "time_limit": 60, "soft_time_limit": 50, "rate_limit": "4/m", "max_retries": 0,
        **_NO_REQUEUE_ON_WORKER_LOSS,
    },
}

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,

    # ── Result storage: disabled globally to prevent Redis OOM ───────────
    # Tasks write their output directly to the DB; no caller needs results.
    task_ignore_result=True,

    # ── Redis connection resilience ──────────────────────────────────────
    broker_pool_limit=2,
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=10,
    broker_connection_retry=True,
    broker_transport_options={
        "max_connections": 4,
        "socket_connect_timeout": 5,
        "socket_timeout": 10,
        "retry_on_timeout": True,
    },
    result_backend_transport_options={
        "max_connections": 2,
    },

    # ── Task execution guards ────────────────────────────────────────────
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_max_tasks_per_child=100,
    result_expires=60,

    # ── Queue topology (no fallback queue — invariant #4) ────────────────
    # Operator spec part 4: an unrouted task MUST fail loudly, not silently
    # land on a consumed queue. Celery >= 5.6 requires the default queue to
    # exist while constructing every producer, even when a task has an
    # explicit route. The declared sentinel has no consumer, and the
    # before_task_publish guard above rejects any task that resolves to it.
    task_queues=TASK_QUEUES,
    task_routes=TASK_ROUTES,
    task_annotations=TASK_ANNOTATIONS,
    task_default_queue="__no_default__",
    task_default_exchange="__no_default__",
    task_default_routing_key="__no_default__",
    task_create_missing_queues=False,
)

# Periodic task schedule
celery_app.conf.beat_schedule = {
    "shadow_observation_delivery": {
        "task": "app.tasks.shadow_observation.dispatch",
        "schedule": float(os.getenv("SHADOW_OBSERVATION_DISPATCH_SECONDS", "30")),
        "options": {"queue": QUEUE_STRUCTURAL, "expires": 60},
    },
    "mtf_replay_progress": {
        "task": "app.tasks.mtf_chart.advance_replays",
        "schedule": 60.0,
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE, "expires": 180},
    },
    "mtf_live_control": {
        "task": "app.tasks.mtf_live_control.tick",
        "schedule": 1.0,
        # MTF_CONTROL_DELIVERY_GRACE: use the shared bounded backlog expiry.
        # Expiry equal to cadence silently revokes fresh control ticks under
        # transport/scheduling jitter and strands durable evaluation requests.
        "options": {"queue": QUEUE_MTF_CONTROL},
    },
    "mtf_history_after_close": {
        "task": "app.tasks.mtf_history.dispatch",
        "schedule": crontab(minute="*"),
        "options": {"queue": QUEUE_MTF_HISTORY, "expires": 240},
    },
    "mtf_history_maintenance": {
        "task": "app.tasks.mtf_history.maintenance",
        "schedule": 60.0,
        "options": {"queue": QUEUE_MTF_HISTORY, "expires": 180},
    },
    "mtf_chart_after_close": {
        "task": "app.tasks.mtf_chart.observe",
        "schedule": crontab(minute="*/5"),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE, "expires": 240},
    },
    "storage_retention": {
        "task": "app.tasks.storage_retention.run",
        "schedule": 60.0,
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE, "expires": 55},
    },
    # Collect market data every 60 seconds
    "collect_market_data_every_minute": {
        "task": "app.tasks.collect_market_data.collect_all",
        "schedule": 60.0,
    },
    # Daily summary at 20:00 UTC
    "daily_summary": {
        "task": "app.tasks.daily_summary.send",
        "schedule": crontab(hour=20, minute=0),
    },
    # Anti-liquidation monitor every 2 minutes (was 30s — too frequent)
    "anti_liq_monitor": {
        "task": "app.tasks.anti_liq_monitor.monitor",
        "schedule": 120.0,
    },
    # Macro regime update every 30 minutes
    "macro_regime_update": {
        "task": "app.tasks.macro_regime_update.update",
        "schedule": 1800.0,
    },
    # Auto-discover assets every 60 seconds
    "auto_discover_assets_60s": {
        "task": "app.tasks.auto_discover_assets.discover",
        "schedule": 60.0,
    },
    # Market Catalyst Radar sync every 60 seconds (pools with radar_enabled) —
    # 2026-09-23: bumped from 10min to match the new minute-signals endpoint's
    # own per-minute granularity.
    "radar_auto_discover_60s": {
        "task": "app.tasks.radar_auto_discover.sync",
        "schedule": 60.0,
    },
    "radar_feed_audit_retention": {
        "task": "app.tasks.radar_auto_discover.purge_audit",
        "schedule": 60.0,
    },
    # Pump Monitor observation cycle (D2: 30 s). Expiry comes from the
    # backlog guard below; the cycle is idempotent, so a late run is harmless.
    "pump_monitor_cycle": {
        "task": "app.tasks.pump_monitor.cycle",
        "schedule": float(os.environ.get("PUMP_MONITOR_INTERVAL_S", 30)),
    },
    "pump_monitor_retention": {
        "task": "app.tasks.pump_monitor.purge",
        "schedule": 3600.0,
    },
    "pump_listing_contract_refresh": {
        "task":"app.tasks.pump_monitor.refresh_listing_contracts",
        "schedule":21600.0,
    },
    # Pump ML daily directional challenger (05:40 UTC, before the legacy 06:00
    # Railway cron, which then records daily_already_recorded). One run per day.
    "pump_ml_daily_training": {
        "task": "app.tasks.pump_monitor.train_ml_daily",
        "schedule": crontab(hour=5, minute=40),
    },
    # Candle-history family (2026-10-07): own lock/ledger family and runtime budget.
    "pump_ml_candle_daily_training": {
        "task": "app.tasks.pump_monitor.train_ml_daily",
        "schedule": crontab(hour=6, minute=10),
        "kwargs": {"family": "candle"},
    },
    # Research dataset: hourly offline labels (only rows older than t + H_max + settle)
    # and partition upkeep (create days ahead, drop beyond retention).
    "pump_research_label": {
        "task": "app.tasks.pump_research.label",
        "schedule": 3600.0,
    },
    "pump_research_maintain": {
        "task": "app.tasks.pump_research.maintain",
        "schedule": 3600.0,
    },
    # Buy execution cycle every 60 seconds
    "execute_buy_cycle": {
        "task": "app.tasks.execute_buy.execute_buy_cycle",
        "schedule": 60.0,
    },
    # Fetch market caps every 30 minutes
    "fetch_market_caps": {
        "task": "app.tasks.fetch_market_caps.fetch_market_caps",
        "schedule": 1800.0,
    },
    # 5m pipeline: collect 5m candles -> compute 5m indicators
    "collect_5m_data_every_5min": {
        "task": "app.tasks.collect_market_data.collect_5m",
        "schedule": 300.0,
    },
    # Infrastructure heartbeat only: saved scanner.scan_interval_seconds
    # decides whether work is due. Shared serial queue; expired ticks drop.
    "pipeline_profile_refresh": {
        "task": "app.tasks.pipeline_scan.refresh_due",
        "schedule": 30.0,
        "options": {"expires": 30.0},
    },
    # Pipeline scan safety-net every 5 minutes
    "pipeline_scan": {
        "task": "app.tasks.pipeline_scan.scan",
        "schedule": 300.0,
    },
    # Run simulation batch every 10 minutes
    "run_simulation_batch_every_10min": {
        "task": "app.tasks.simulation.run_simulation_batch",
        "schedule": crontab(minute="*/10"),
        "kwargs": {
            "limit": 200,
            "skip_existing": True,
        },
    },
    # Robust-indicator alert evaluator every 90 seconds.
    "robust_indicator_alerts": {
        "task": "app.tasks.robust_alerts.evaluate",
        "schedule": 90.0,
    },
    # Symbol ingestion audit (Task #194) every 5 minutes — strictly
    # monitor-only. Active remediation is exposed only via the admin
    # endpoint, the CLI, or the on-demand ``run_repair`` task.
    "symbol_health_audit_monitor_only": {
        "task": "app.tasks.symbol_health_audit.monitor_only",
        "schedule": 300.0,
    },
    # Decision Log Enricher: run every 5 minutes to pick up new ALLOW decisions.
    "decision_log_enricher": {
        "task": "app.tasks.decision_log_enricher.enrich",
        "schedule": 300.0,
    },
    # Trade Reconciliation: run every 60 seconds to detect real Gate fills.
    "trade_reconciliation": {
        "task": "app.tasks.trade_reconciliation.reconcile",
        "schedule": 60.0,
    },
    # Trade Monitor: run every 10 seconds to close TP / SL / timeout trades.
    "trade_monitor": {
        "task": "app.tasks.trade_monitor.monitor",
        "schedule": 10.0,
    },
    # Orphan TX Watchdog (Task #256): every 5 min, kills xact_age > 15min.
    "orphan_tx_watchdog_every_5min": {
        "task": "app.tasks.orphan_tx_watchdog.kill_orphans",
        "schedule": 300.0,
    },
    # Pump Radar stale-asset reaper: every 10 min, fails any run-asset with
    # no progress for over STALE_ASSET_TIMEOUT_MINUTES so a single lost/
    # crashed task (worker SIGKILL, OOM, redeploy) can't leave the whole run
    # stuck RUNNING forever (see app/tasks/pump_radar.py::_reap_stale_assets).
    "pump_radar_reap_stale_assets_every_10min": {
        "task": "app.tasks.pump_radar.reap_stale_assets",
        "schedule": 600.0,
    },
    # Task #262 — Structural 30m collector. Dispara exatamente no
    # fechamento da candle 30m (UTC 00:00, 00:30, …, 23:30) — sem drift
    # de sleep(). Chain: collect_structural_30m → compute_30m → score → evaluate.
    # compute_30m NÃO tem entrada beat — é sempre via chain (invariante:
    # beat só agenda collectors).
    "collect_structural_30m_candle_close": {
        "task": "app.tasks.collect_structural_30m.run",
        "schedule": crontab(minute="0,30"),
    },
    # State/canonical collectors follow the active capture contract. Keep their
    # beat routes consistent with TASK_ROUTES and the dedicated consumer.
    "collect_state_1m_every_30s": {
        "task": "app.tasks.collect_research_ohlcv.collect_1m_shadow",
        "schedule": 30.0,
        "options": {"queue": QUEUE_CANONICAL_OHLCV},
    },
    "collect_state_5m_every_60s": {
        "task": "app.tasks.collect_research_ohlcv.collect_5m_shadow",
        # UTC minute boundary, independent of beat startup time. The DB capture
        # contract still decides when a CLOSED candle is eligible for ingestion.
        "schedule": crontab(minute="*"),
        # Preserve the former interval schedule's backlog expiry (3 polls).
        "options": {"queue": QUEUE_CANONICAL_OHLCV, "expires": 180.0},
    },
    "collect_state_30m_every_120s": {
        "task": "app.tasks.collect_research_ohlcv.collect_30m_shadow",
        "schedule": 120.0,
        "options": {"queue": QUEUE_CANONICAL_OHLCV},
    },
    "capture_state_ohlcv_comparison_every_5min": {
        "task": "app.tasks.collect_research_ohlcv.capture_state_comparison",
        "schedule": 300.0,
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    # R1.B: settlement-latency sampler. 10s tick matches the tightest delay
    # bucket (10s); due_settlement_latency_targets() self-selects which of
    # the 5 buckets (10/30/60/120/300s) is due each tick, per symbol/tf.
    "sample_ohlcv_settlement_latency_every_10s": {
        "task": "app.tasks.sample_ohlcv_settlement_latency.sample_settlement_latency",
        "schedule": 10.0,
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    # Research-only native Gate candles. The delay after each UTC boundary
    # lets Gate mark the just-finished window closed. No compute/score/signal
    # task is chained from either collector.
    "collect_research_15m_after_close": {
        "task": "app.tasks.collect_research_ohlcv.collect_15m",
        "schedule": crontab(minute="2,17,32,47"),
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    "collect_research_1h_after_close": {
        "task": "app.tasks.collect_research_ohlcv.collect_1h",
        "schedule": crontab(minute=4),
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    # Canonical Spot MTF chain: collect closed candles, commit, then enqueue
    # the exact-timeframe producer. No 30m data may substitute for 15m.
    "collect_mtf_15m_after_close": {
        "task": "app.tasks.collect_mtf_ohlcv.collect_15m",
        "schedule": crontab(minute="3,18,33,48"),
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    "collect_mtf_1h_after_close": {
        "task": "app.tasks.collect_mtf_ohlcv.collect_1h",
        "schedule": crontab(minute=5),
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    "capture_research_ohlcv_readiness": {
        "task": "app.tasks.collect_research_ohlcv.capture_readiness",
        "schedule": crontab(minute="7,22,37,52"),
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    "enforce_research_ohlcv_retention": {
        "task": "app.tasks.collect_research_ohlcv.enforce_retention",
        "schedule": crontab(hour=4, minute=15),
        "options": {"queue": QUEUE_RESEARCH_OHLCV},
    },
    # Structural coverage health-check — detects per-symbol indicator
    # gaps that the pool-wide ``ingestion_stale`` probe cannot see (root
    # cause of the 2026-05-03 ZEC_USDT outage). Auto-recovers by
    # re-enqueuing the universe-wide collectors. Interval comes from
    # ``STRUCTURAL_COVERAGE_CHECK_INTERVAL_S`` (default 1800 s = 30 min).
    "structural_coverage_health_check": {
        "task": "app.tasks.health_checks.check_structural_coverage",
        "schedule": float(os.environ.get("STRUCTURAL_COVERAGE_CHECK_INTERVAL_S", 1800)),
    },
    # Shadow Portfolio monitor (Fase 3) — avança shadow_trades
    # PENDING/RUNNING candle-a-candle até TP/SL/timeout. Beat default
    # 5 min (override via SHADOW_MONITOR_INTERVAL_S env).
    # options.queue torna o roteamento explícito — sem isso o beat pode
    # cair no task_default_queue="__no_default__" em vez de aplicar
    # TASK_ROUTES, fazendo a task nunca chegar a nenhum worker.
    "shadow_trade_monitor": {
        "task": "app.tasks.shadow_trade_monitor.run",
        "schedule": float(os.environ.get("SHADOW_MONITOR_INTERVAL_S", 300)),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },
    "shadow_l3_continuation": {
        "task": "app.tasks.shadow_l3_continuation.run",
        "schedule": 60.0,
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },
    # Bloco A.3 (2026-09-03) — hourly sweep for shadow_monitor_mode='BATCH'
    # Shadows (research sources by default). Independent of the CONTINUOUS
    # cadence above; only Shadows explicitly frozen under BATCH are picked
    # up here.
    "shadow_trade_batch_sweep": {
        "task": "app.tasks.shadow_trade_monitor.run_batch_sweep",
        "schedule": float(os.environ.get("SHADOW_BATCH_SWEEP_INTERVAL_S", 3600)),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },
    "entry_risk_capture_reconcile": {
        "task": "app.tasks.entry_risk_capture.reconcile",
        "schedule": 300.0,
        "kwargs": {"limit": 100},
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },
    # Shadow Timeout Analyzer (Fase Quant) — análise passiva pós-timeout.
    # Beat default 1h (override via SHADOW_ANALYZER_INTERVAL_S env).
    # Structural queue: sem latência crítica, OHLCV window queries.
    "shadow_timeout_analyzer": {
        "task": "app.tasks.shadow_timeout_analyzer.analyze",
        "schedule": float(os.environ.get("SHADOW_ANALYZER_INTERVAL_S", 3600)),
        "options": {"queue": QUEUE_STRUCTURAL},
    },

    # TTT Analyzer (migration 065) — post-analysis de labels FAST_WIN/TIMEOUT.
    # Beat default 1h (override via TTT_ANALYZER_INTERVAL_S env).
    # Structural queue: OHLCV window queries × batch.
    "ttt_analyzer": {
        "task": "app.tasks.ttt_analyzer.analyze",
        "schedule": float(os.environ.get("TTT_ANALYZER_INTERVAL_S", 3600)),
        "options": {"queue": QUEUE_STRUCTURAL},
    },
    "crypto_ev_score": {
        "task": "app.tasks.crypto_ev_score.compute",
        "schedule": float(os.environ.get("CRYPTO_EV_INTERVAL_S", 900)),
        "options": {"queue": QUEUE_STRUCTURAL},
    },

    # Auto-Pilot Engine — executa ciclo de mutação autônoma a cada 6h.
    # Itera todos os profiles com auto_pilot_enabled=True.
    # Override via AUTOPILOT_INTERVAL_S env (default 6h = 21600s).
    "autopilot_engine": {
        "task": "app.tasks.autopilot.run",
        "schedule": float(os.environ.get("AUTOPILOT_INTERVAL_S", 21600)),
        "options": {"queue": QUEUE_STRUCTURAL},
    },

    # Profile Intelligence Engine + Auto-Pilot Spot.
    # Beat default 24h (override via PROFILE_INTELLIGENCE_INTERVAL_S env).
    # Full analysis runs on the dedicated compute queue.
    "profile_intelligence_engine": {
        "task": "app.tasks.profile_intelligence_job.run",
        "schedule": float(os.environ.get("PROFILE_INTELLIGENCE_INTERVAL_S", 86400)),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },
    "profile_intelligence_autopilot_monitor": {
        "task": "app.tasks.profile_intelligence_job.monitor",
        "schedule": float(os.environ.get("PROFILE_INTELLIGENCE_MONITOR_INTERVAL_S", 300)),
        "options": {"queue": QUEUE_STRUCTURAL},
    },
    # Live Engine 24x7: fast heartbeat every 5 min, medium/AI gated internally.
    # Uses structural_compute queue: structural is perpetually occupied (concurrency=1).
    "profile_intelligence_live": {
        "task": "app.tasks.profile_intelligence_job.feedback_loop",
        "schedule": float(os.environ.get("PI_LIVE_FAST_INTERVAL_S", 300)),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },

    # Opportunity Snapshot Evaluator — populates future_outcome / future_pnl_pct
    # on opportunity_snapshots. Beat default 30 min (override via OPP_EVAL_INTERVAL_S).
    # Structural queue: reads ohlcv table + shadow_trades, no latency requirement.
    "opportunity_snapshot_evaluator": {
        "task": "app.tasks.opportunity_snapshot_evaluator.evaluate",
        "schedule": float(os.environ.get("OPP_EVAL_INTERVAL_S", 1800)),
        "options": {"queue": QUEUE_STRUCTURAL},
    },

    # Fase 1 Bloco D — certificação de integridade do dataset ML.
    # Contrato: a cada 2h (0 */2 * * *), janela sobreposta de 26h.
    "ml_data_certification": {
        "task": "app.tasks.ml_data_certification.run",
        "schedule": crontab(minute=0, hour="*/2"),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },

    # Auditoria 2026-07-26 — indicator_snapshots nunca teve retenção; causou
    # o disco do Postgres encher 100% e crashar. A cada hora (0 * * * *),
    # apaga em lotes o que passou de INDICATOR_SNAPSHOTS_RETENTION_HOURS
    # (default 48h — o único consumidor, robust_alerts, só olha ~90s/5min).
    "prune_indicator_snapshots": {
        "task": "app.tasks.prune_indicator_snapshots.run",
        "schedule": crontab(minute=0),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },
    # Auditoria 2026-09-18 — indicators (13GB, 41% do banco) nunca teve
    # retenção; mesmo padrão de risco que já causou o crash de disco de
    # 2026-07-26 via indicator_snapshots. A cada hora (0 * * * *), apaga em
    # lotes o que passou de INDICATORS_RETENTION_DAYS (default 90 — nada é
    # apagado até a linha mais antiga, hoje com ~85 dias, ultrapassar isso).
    "prune_indicators": {
        "task": "app.tasks.prune_indicators.run",
        "schedule": crontab(minute=15),
        "options": {"queue": QUEUE_STRUCTURAL_COMPUTE},
    },
    "ai_orchestration_recover_stale_runs": {
        "task": "app.tasks.ai_orchestration.recover_stale_graph_runs",
        "schedule": 60.0,
        "options": {"queue": QUEUE_AI_ORCHESTRATION},
    },
    "ai_orchestration_dispatch_queued_runs": {
        "task": "app.tasks.ai_orchestration.dispatch_queued_graph_runs",
        "schedule": float(os.getenv("AI_ORCHESTRATION_DISPATCH_SECONDS", "15")),
        "options": {"queue": QUEUE_AI_ORCHESTRATION},
    },
    "ai_orchestration_shadow_resume_events": {
        "task": "app.tasks.ai_orchestration.dispatch_shadow_resume_events",
        "schedule": 60.0,
        "options": {"queue": QUEUE_AI_ORCHESTRATION},
    },
    "governed_cache_reconciliation_dispatch": {
        "task": "app.tasks.governed_cache_reconciliation.dispatch_pending",
        "schedule": 30.0,
        "options": {"queue": QUEUE_AI_ORCHESTRATION},
    },
    # tokens_used_month never resets on its own (2026-08-16 audit: a key
    # created 2026-06-09 had accumulated past its "monthly" cap with no
    # calendar reset, permanently blocking every AI analysis feature with
    # MONTHLY_AI_BUDGET_EXHAUSTED). 00:05 UTC on the 1st keeps it monthly.
    "ai_provider_key_monthly_reset": {
        "task": "app.tasks.ai_orchestration.reset_monthly_ai_token_usage",
        "schedule": crontab(minute=5, hour=0, day_of_month=1),
        "options": {"queue": QUEUE_AI_ORCHESTRATION},
    },
}

# ── Backlog guard (2026-07-16) — expires em tasks periódicas idempotentes ─────
# Uma relíquia de 143k(structural)+88k(execution) mensagens (~227MB Redis) foi
# observada: tasks agendadas de alta frequência acumulam no broker quando um
# worker fica fora por horas (beat continua enfileirando enquanto o worker está
# down). ``expires`` faz a mensagem ser descartada se não consumida a tempo,
# limitando o backlog. Só schedules NUMÉRICOS (alta freq) — crontab/chains ficam
# de fora. Em operação normal a fila fica em ~0-2, então expires nunca dispara;
# ele só corta backlog real (mensagem parada > 3× o intervalo). setdefault não
# sobrescreve um expires já definido manualmente.
for _sched_name, _sched_entry in celery_app.conf.beat_schedule.items():
    _sched_interval = _sched_entry.get("schedule")
    if isinstance(_sched_interval, (int, float)) and not isinstance(_sched_interval, bool):
        _sched_opts = _sched_entry.setdefault("options", {})
        _sched_opts.setdefault("expires", max(float(_sched_interval) * 3.0, 60.0))

# ── Wire dedup-release signal (Task #216 invariant #3) ───────────────────────
# Must happen at module import so any worker process that imports
# ``app.tasks.celery_app`` registers the postrun handler exactly once.
from . import task_dispatch as _task_dispatch  # noqa: E402

_task_dispatch.install_signal_handlers()

from . import ohlcv_task_telemetry as _ohlcv_task_telemetry  # noqa: E402,F401
from . import mtf_task_telemetry as _mtf_task_telemetry  # noqa: E402,F401
