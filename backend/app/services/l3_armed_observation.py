"""L3_ARMED_OBSERVATION_V1: shared read-only projection for UI and external consumers."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select, text

from ..models.config_profile import ConfigProfile
from ..models.profile import Profile
from .l3_profile_consolidation import load_l3_profile_consolidation
from .mtf_chart_service import ENGINE_VERSION, TF_SECONDS, load_config
from .profile_runtime_config import canonical_hash
from .mtf_indicator_config import effective_indicators


def timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError('MISSING_SOURCE_TIME')
    return value.astimezone(timezone.utc)


def reading(item, row, *, now, cfg, profile_hashes, indicator_identity):
    result = dict(status=None, observed_status=None, data_state='pending', reason_codes=[],
                  observation_id=None, observed_at=None, candle_close_at=None, valid_until=None,
                  profile_id=item['profile_id'], source='mtf_history_observations')
    reasons = result['reason_codes']
    if row is None:
        reasons.append('EVALUATION_UNAVAILABLE')
        return result
    analysis = row['analysis'] or {}
    from .mtf_profile_score import VERSION as SCORE_VERSION
    score, current = analysis.get('score') or {}, item.get('profile_score') or {}
    if score.get('source') != SCORE_VERSION:
        reasons.append('LEGACY_SCORE_EVALUATION')
    elif not current.get('available'):
        reasons.append('PROFILE_SCORE_UNAVAILABLE')
    elif any(score.get(k) != current.get(k) for k in ('decision_id', 'matrix_hash', 'profile_hash', 'watchlist_id')):
        reasons.append('PROFILE_SCORE_EVALUATION_CHANGED')
    result.update(observation_id=str(row['id']), observed_status=row['status'],
                  observed_at=row['observed_at'].isoformat(),
                  candle_close_at=analysis.get('candle_close_at_utc'))
    if row['profile_id'] != item['profile_id'] or analysis.get('profile_id') != item['profile_id']:
        reasons.append('REFERENCE_PROFILE_CHANGED')
    if not profile_hashes.get(item['profile_id']) or analysis.get('profile_hash') != profile_hashes[item['profile_id']]:
        reasons.append('PROFILE_CHANGED')
    if cfg is None:
        reasons.append('CONFIG_UNAVAILABLE')
    else:
        if not cfg.enabled:
            reasons.append('MTF_DISABLED')
        if analysis.get('config_hash') != canonical_hash(cfg.engine_dump()):
            reasons.append('CONFIG_CHANGED')
        try:
            observed = timestamp(row['observed_at'])
            closed = timestamp(analysis.get('candle_close_at_utc'))
            expires = min(observed, closed) + timedelta(seconds=cfg.stale_tf_multiplier * TF_SECONDS[cfg.stage('trigger')])
            result['valid_until'] = expires.isoformat()
            if observed > now or closed > now:
                reasons.append('INVALID_SOURCE_TIME')
            elif now >= expires:
                reasons.append('EVALUATION_STALE')
                result['data_state'] = 'stale'
        except (ValueError, TypeError):
            reasons.append('MISSING_SOURCE_TIME')
    if not indicator_identity or analysis.get('indicator_identity') != indicator_identity:
        reasons.append('INDICATOR_CONFIG_CHANGED')
    if analysis.get('engine_version') != (cfg.schema_version if cfg else ENGINE_VERSION):
        reasons.append('ENGINE_CHANGED')
    if row['quality'] != 'current':
        reasons.append('EVALUATION_DATA_PENDING')
    if row['status'] not in ('WAIT', 'ARMED', 'TRIGGERED', 'NO_TRADE') or analysis.get('status') != row['status']:
        reasons.append('INVALID_MTF_STATUS')
    if not reasons:
        result.update(status=row['status'], data_state='current')
    if cfg is not None:
        from copy import deepcopy
        from .mtf_risk_audit import publication
        contract = publication(deepcopy(analysis), cfg, now.timestamp())['signal_contract']
        if reasons:
            contract['eligible'] = False
        result['signal_contract'] = contract
        result['risk_audit'] = analysis.get('risk_audit')
        if analysis.get('progressive_filters', {}).get('enabled'):
            # Compatibility: readiness of the MTF plan/publication, not permission
            # for Shadow, which admits both current ARMED and TRIGGERED stages.
            result.update(progressive_filters=analysis['progressive_filters'],
                          stage_label=analysis.get('stage_label'), stage_pending=analysis.get('stage_pending'),
                          trigger_blockers=analysis.get('trigger_blockers', []),
                          simulation_ready=bool(not reasons and analysis.get('simulation_ready') and contract['eligible']))
    return result


async def load_l3_armed_display(db, *, user_id, include_analysis=False):
    # Enrich outside the base loader: history capture itself calls that loader.
    result = await load_l3_profile_consolidation(db, user_id=user_id)
    now = timestamp(result['as_of'])
    items = result['items']
    if not items:
        return {**result, 'armed_items': [], 'armed_count': 0, 'triggered_items': [], 'triggered_count': 0,
                'signal_items': [], 'signal_count': 0, **({'analyses': {}} if include_analysis else {})}
    try:
        cfg = await load_config(db, user_id)
    except ValueError:
        cfg = None
    if cfg is not None:
        from .mtf_profile_score import enrich_member_scores
        items = await enrich_member_scores(db, user_id=user_id, items=items, cfg=cfg, now=now)
    profiles = (await db.execute(select(Profile.id, Profile.config).where(
        Profile.user_id == user_id, Profile.is_active.is_(True),
        Profile.id.in_([UUID(p) for p in {i['profile_id'] for i in items}])))).all()
    profile_hashes = {str(p.id): canonical_hash(p.config) for p in profiles}
    configs = (await db.execute(select(ConfigProfile.id, ConfigProfile.config_json).where(
        ConfigProfile.user_id == user_id, ConfigProfile.config_type == 'indicators',
        ConfigProfile.pool_id.is_(None), ConfigProfile.is_active.is_(True)))).all()
    identity = None
    if len(configs) == 1 and configs[0].config_json:
        identity = dict(config_profile_id=str(configs[0].id), config_user_id=str(user_id),
                        config_hash=canonical_hash(configs[0].config_json))
        if cfg is not None:
            _, identity = effective_indicators(configs[0].config_json, identity, cfg)
    if cfg is not None and cfg.schema_version == 'mtf_chart_v3':
        from .mtf_indicator_config import mtf_indicator_identity
        identity = mtf_indicator_identity(cfg, user_id)
    # Select latest first, then validate. Never resurrect an older ARMED reading.
    # MTF_LATEST_IDS_FIRST: do not extract/sort historical JSON before deduplication.
    rows = (await db.execute(text('''WITH latest AS MATERIALIZED (
        SELECT DISTINCT ON (symbol) id,symbol
        FROM mtf_history_observations
        WHERE user_id=:uid AND watchlist_id='l3-consolidated'
          AND symbol=ANY(CAST(:symbols AS text[])) AND observed_at<=:now
        ORDER BY symbol,observed_at DESC,id DESC
    ) SELECT o.id,o.symbol,o.profile_id,o.observed_at,o.status,o.quality,
        o.payload->'analysis' AS analysis
        FROM latest l JOIN mtf_history_observations o ON o.id=l.id
        ORDER BY o.symbol'''),
        {'uid':user_id, 'symbols':[i['symbol'] for i in items], 'now':now})).mappings().all()
    latest = {r['symbol']: r for r in rows}
    enriched = [{**item, 'mtf':reading(item, latest.get(item['symbol']), now=now, cfg=cfg,
                 profile_hashes=profile_hashes, indicator_identity=identity)} for item in items]
    armed = [i for i in enriched if i['mtf']['status'] == 'ARMED']
    triggered = [i for i in enriched if i['mtf']['status'] == 'TRIGGERED']
    signals = [i for i in enriched if i['mtf']['status'] in ('ARMED', 'TRIGGERED')]
    # The chart consumes the same validated observation as Aprovados. Invalid
    # readings remain data-pending and must never revive an older ARMED payload.
    analyses = {i['symbol']: latest[i['symbol']]['analysis'] for i in enriched
                if i['mtf']['data_state'] == 'current'} if include_analysis else {}
    for item in enriched:
        if item['symbol'] in analyses:
            analyses[item['symbol']] = {**analyses[item['symbol']], 'signal_contract': item['mtf'].get('signal_contract')}
    return {**result, 'items':enriched, 'armed_items':armed, 'armed_count':len(armed),
            'triggered_items':triggered, 'triggered_count':len(triggered), 'signal_items':signals, 'signal_count':len(signals),
            **({'analyses': analyses} if include_analysis else {})}


async def load_l3_armed_assets(db, *, user_id):
    display = await load_l3_armed_display(db, user_id=user_id)
    # L3_MTF_SIGNAL_OBSERVATION_V3: real stage after latest-reading validation.
    armed = display['signal_items']
    return dict(id='l3-consolidated', name='L3 Consolidado', level='L3', virtual=True,
                read_only=True, semantic='MTF_ARMED_OR_TRIGGERED_PROFILE_REFERENCE',
                observation_contract='L3_MTF_SIGNAL_OBSERVATION_V3',
                executable=False, execution_authority=False,
                consumer_policy='Observation only. ARMED/TRIGGERED is not order authorization. Real orders remain blocked.',
                items=[{**i, 'profile_status':i['status'], 'status':i['mtf']['status']} for i in armed],
                total=len(armed), as_of=display['as_of'])
