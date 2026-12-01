"""Canonical profile score projection. Reads persisted evaluations; never scores candles.

MTF_CANONICAL_PROFILE_SCORE: online MTF evaluations must supply this contract,
including an unavailable contract. Omitting it is reserved for legacy replays.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math

from .l3_public_authorization import authorization_expiry, utc
from .profile_runtime_config import canonical_hash

VERSION = 'profile_score_v1'
SCORE_FIELDS = {'score', 'alpha_score', 'total_score', 'final_score'}


def mentions_score(value):
    if isinstance(value, list):
        return any(mentions_score(v) for v in value)
    if not isinstance(value, dict):
        return False
    return (any(isinstance(value.get(k), str) and value[k] in SCORE_FIELDS for k in ('field', 'indicator', 'feature'))
            or any(mentions_score(v) for v in value.values()))


def unavailable(reason, **identity):
    return dict(source=VERSION, total=None, raw=None, maximum=None, components={},
                available=False, gate_passed=False, reasons=[reason], **identity)


def project_score(row, *, profile, watchlist, score_config, cfg, now):
    """Preserve the persisted value and boolean group outcomes, including OR groups."""
    from .profile_display_status import classify_profile_snapshot
    identity = dict(profile_id=str(profile.id), profile_name=profile.name,
                    watchlist_id=str(watchlist.id), decision_id=str(row['id']) if row else None,
                    matrix_hash=canonical_hash(score_config), profile_hash=canonical_hash(profile.config))
    if row is None:
        return unavailable('PROFILE_SCORE_PENDING', **identity)
    state = classify_profile_snapshot(row, profile.config or {}, watchlist_id=watchlist.id,
        profile_id=profile.id, profile_version=profile.profile_version, now=now)
    if state['status'] == 'awaiting_data':
        return {**unavailable('PROFILE_SCORE_DATA_PENDING', **identity), 'reasons': state['data_reasons']}
    provenance = row.get('score_provenance') or {}
    if provenance.get('matrix_hash') != identity['matrix_hash']:
        return unavailable('PROFILE_SCORE_MATRIX_CHANGED', **identity)
    if provenance.get('available') is not True:
        return unavailable('PROFILE_SCORE_UNAVAILABLE', **identity)
    value = row.get('score')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return unavailable('PROFILE_SCORE_UNAVAILABLE', **identity)
    evaluated = utc(row.get('evaluated_at'))
    from ..schemas.mtf_rules import DURATIONS
    deadline = evaluated + timedelta(seconds=cfg.stale_tf_multiplier * DURATIONS[cfg.stage('trigger')])
    gates = []
    sections = row.get('sections') or {}
    for name in ('filters', 'signals', 'entry_triggers'):
        authored = (profile.config or {}).get(name) or {}
        conditions = [c for c in authored.get('conditions', []) if c.get('enabled', True)]
        if not mentions_score(conditions):
            continue
        audit = sections.get(name) or {}
        gates.append(dict(section=name, configuration=deepcopy(authored),
                          passed=audit.get('passed') is True, evidence=deepcopy(audit)))
    blocks = {str(b.get('id')): b for b in (sections.get('block_rules') or {}).get('blocks', [])}
    for block in ((profile.config or {}).get('block_rules') or {}).get('blocks', []):
        if block.get('enabled', True) and mentions_score(block):
            audit = blocks.get(str(block.get('id') or block.get('rule_id') or block.get('name'))) or {}
            # A short-circuited block is never proof of a passed score predicate.
            gates.append(dict(section='block_rules', configuration=deepcopy(block),
                              passed=audit.get('matched') is False and not audit.get('contract_reject'),
                              evidence=deepcopy(audit)))
    for condition in state['trace']:
        if condition.get('status') in ('PASS', 'FAIL'):
            expiry = authorization_expiry({'evaluated_at': evaluated, 'feature_evaluations': [condition]})
            if expiry:
                deadline = min(deadline, expiry)
    # Same explicit watchlist minimum as pipeline_scan; absence means no minimum.
    minimum = score_config.get('minimum_score')
    if minimum is None:
        minimum = (watchlist.filters_json or {}).get('min_alpha_score')
    if minimum is not None and float(minimum) > 0:
        gates.append(dict(section='watchlist_minimum', configuration={'minimum_score': minimum},
                          passed=value >= float(minimum)))
    if now >= deadline:
        return unavailable('PROFILE_SCORE_EXPIRED', evaluated_at=evaluated.isoformat(),
                           valid_until=deadline.isoformat(), **identity)
    return dict(source=VERSION, total=value, raw=None, maximum=None,
                components=deepcopy(row.get('score_components') or {}),
                breakdown=deepcopy(provenance.get('breakdown') or {}),
                available=True, gate_passed=all(g['passed'] for g in gates), gates=gates,
                reasons=[] if all(g['passed'] for g in gates) else ['PROFILE_SCORE_GATE_FAILED'],
                evaluated_at=evaluated.isoformat(), valid_until=deadline.isoformat(), **identity)


def current_score(score, now):
    """Revalidate frozen evidence without ever replacing it with a current profile."""
    score = deepcopy(score)
    at = datetime.fromtimestamp(now, timezone.utc) if isinstance(now, (int, float)) else now
    expires, evaluated = utc(score.get('valid_until')), utc(score.get('evaluated_at'))
    if score.get('available') and (not expires or not evaluated or not evaluated <= at < expires):
        score.update(total=None, available=False, gate_passed=False, reasons=['PROFILE_SCORE_EXPIRED'])
    return score


def observation_score_compatible(frozen, current, now):
    """MTF_SCORE_EQUIVALENT_REFRESH: a new row ID alone is not a rule change.

    Keep the original deadline and value. Only an equivalent, currently valid
    evaluation can confirm it; no replacement of expired evidence is allowed.
    """
    if not current_score(frozen, now).get('available') or not current_score(current, now).get('available'):
        return False
    identity = ('source', 'matrix_hash', 'profile_hash', 'profile_id', 'watchlist_id', 'total', 'gate_passed')
    if any(frozen.get(k) != current.get(k) for k in identity):
        return False
    def gates(score):
        return [{k: g.get(k) for k in ('section', 'configuration', 'passed')} for g in score.get('gates', [])]
    return gates(frozen) == gates(current)


async def load_profile_score(db, *, user_id, symbol, profile, cfg, now, watchlist_id=None):
    from sqlalchemy import select
    from ..models.pipeline_watchlist import PipelineWatchlist
    from .profile_display_status import latest_profile_decisions_statement
    from .config_service import config_service
    from .seed_service import DEFAULT_SCORE
    if profile is None:
        return unavailable('PROFILE_SCORE_PROFILE_REQUIRED')
    row = (await db.execute(latest_profile_decisions_statement(
        user_id=user_id, pairs={(profile.id, symbol)}))).mappings().first()
    lineage_id = str((row.get('lineage') or {}).get('watchlist_id')) if row else None
    if watchlist_id and str(watchlist_id) != 'l3-consolidated' and str(watchlist_id) != lineage_id:
        return unavailable('PROFILE_SCORE_WATCHLIST_CHANGED')
    # Ownership is checked independently of untrusted persisted lineage.
    watchlists = (await db.execute(select(PipelineWatchlist).where(
        PipelineWatchlist.user_id == user_id, PipelineWatchlist.profile_id == profile.id))).scalars().all()
    watchlist = next((w for w in watchlists if str(w.id) == lineage_id), None)
    if watchlist is None:
        return unavailable('PROFILE_SCORE_WATCHLIST_REQUIRED')
    config = await config_service.get_config(db, 'score', user_id) or DEFAULT_SCORE
    return project_score(row, profile=profile, watchlist=watchlist, score_config=config, cfg=cfg,
                         now=datetime.now(timezone.utc))


async def enrich_member_scores(db, *, user_id, items, cfg, now, score_config=None):
    """Batch narrow decision projection. No candle fetches or score recalculation."""
    from sqlalchemy import select
    from uuid import UUID
    from ..models.profile import Profile
    from ..models.pipeline_watchlist import PipelineWatchlist
    from .profile_display_status import latest_profile_decisions_statement
    from .config_service import config_service
    from .seed_service import DEFAULT_SCORE
    pairs = {(UUID(str(i['profile_id'])), i['symbol']) for i in items if i.get('profile_id')}
    if not pairs:
        return [{**i, 'profile_score': unavailable('PROFILE_SCORE_PROFILE_REQUIRED')} for i in items]
    profiles = (await db.execute(select(Profile).where(Profile.user_id == user_id,
        Profile.is_active.is_(True), Profile.id.in_({p for p, _ in pairs})))).scalars().all()
    profiles = {str(p.id): p for p in profiles}
    watchlists = (await db.execute(select(PipelineWatchlist).where(
        PipelineWatchlist.user_id == user_id, PipelineWatchlist.profile_id.in_({p for p, _ in pairs})))).scalars().all()
    watchlists = {str(w.id): w for w in watchlists}
    decision_ids = {int(i['decision_id']) for i in items if i.get('decision_id') is not None}
    rows = (await db.execute(latest_profile_decisions_statement(
        user_id=user_id, pairs=pairs, decision_ids=decision_ids))).mappings().all()
    rows = {(str(r['profile_id']), r['symbol'], str(r['id'])): r for r in rows}
    config = score_config if score_config is not None else await config_service.get_config(db, 'score', user_id) or DEFAULT_SCORE
    result = []
    for item in items:
        profile = profiles.get(str(item.get('profile_id')))
        row = rows.get((str(item.get('profile_id')), item['symbol'], str(item.get('decision_id'))))
        lineage_id = str((row.get('lineage') or {}).get('watchlist_id')) if row else None
        watchlist = watchlists.get(lineage_id)
        if profile and watchlist and (not item.get('watchlist_id') or str(item['watchlist_id']) == lineage_id):
            score = project_score(row, profile=profile, watchlist=watchlist, score_config=config, cfg=cfg, now=now)
        else:
            score = unavailable('PROFILE_SCORE_PENDING')
        result.append({**item, 'profile_score': score})
    return result
