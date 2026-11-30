"""Metadata and read-only draft evaluation for the MTF visual editor."""
from ..schemas.mtf_rules import CATALOG, CONTEXT_FIELDS, Operand, operand_kind


def editor_catalog():
    labels = dict(period='Período', periods='Períodos', fast='Período rápido',
                  slow='Período lento', signal='Período do sinal', k='Período K',
                  d='Período D', smooth='Suavização', lookback='Janela de referência',
                  deviation='Desvio', af_start='Aceleração inicial',
                  af_increment='Incremento da aceleração', af_max='Aceleração máxima')
    # Same parameter domain as IndicatorInstance.valid; no strategy defaults.
    floats = {'deviation', 'af_start', 'af_increment', 'af_max'}
    contexts = {
        key: {'kind': operand_kind(Operand(ref=key)), 'label': key}
        for key in sorted(CONTEXT_FIELDS)
    }
    for key in ('structure.trend', 'btc.trend'):
        contexts[key]['options'] = ['UP', 'DOWN', 'RANGE']
    for key, label in {'structure.trend': 'Direção da estrutura',
                       'structure.force': 'Força da estrutura', 'zone.near': 'Próximo ao suporte',
                       'zone.rejection': 'Rejeição na zona', 'zone.distance_atr': 'Distância da zona em ATR',
                       'trigger.present': 'Padrão de gatilho presente', 'trigger.pattern': 'Padrão de gatilho',
                       'volume.ratio': 'Volume relativo', 'btc.trend': 'Direção do Bitcoin',
                       'market.spread_pct': 'Spread (%)'}.items():
        contexts[key]['label'] = label
    return {'contexts': contexts, 'parameters': {
        family: {name: {'label': labels[name],
                        'type': 'integer_list' if name == 'periods' else 'number' if name in floats else 'integer',
                        'exclusiveMinimum': 0,
                        'unit': 'candles' if name not in floats else 'razão'}
                 for name in spec['parameters']} for family, spec in CATALOG.items()}}


async def evaluate_draft(db, uid, cfg, symbol, watchlist_id):
    """MTF_VISUAL_DRAFT_READ_ONLY: reuse engine, never publish or persist a signal."""
    from fastapi import HTTPException
    from . import mtf_chart_service as service
    allowed = {w['id'] for w in await service.watchlist_options(db, uid)}
    if watchlist_id not in allowed or cfg.default_watchlist not in allowed or not set(cfg.monitored_watchlists) <= allowed:
        raise HTTPException(422, 'WATCHLIST_NOT_OWNED_OR_NOT_SPOT')
    member = next((m for m in await service.display_members(db, uid, watchlist_id)
                   if m['symbol'] == symbol), None)
    if member is None:
        raise HTTPException(404, 'ASSET_NO_LONGER_IN_WATCHLIST')
    data = await service.chart_data(db, uid, symbol, member.get('profile_id'), cfg,
                                    include_display=False,
                                    watchlist_id=member.get('watchlist_id') or watchlist_id)
    return {'analysis': data['analysis'], 'as_of': data['as_of'],
            'draft': True, 'persisted': False, 'execution_authority': False}
