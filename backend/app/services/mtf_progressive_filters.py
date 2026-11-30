"""MTF_PROGRESSIVE_FILTERS: explicit opt-in, stage-local restrictions, no fake signals."""

STAGE_FIELDS = {
    'armed': {
        'veto_filters.asset_downtrend': 'Veto de baixa do ativo',
        'veto_filters.asset_range': 'Veto de lateralidade do ativo',
        'veto_filters.btc_downtrend': 'Veto de baixa do Bitcoin',
        'veto_filters.spread': 'Limite estratégico de spread',
        'context_audit.require_structure_alignment': 'Direção da estrutura',
        'context_audit.require_zone_alignment': 'Direção da zona',
        'context_audit.require_structure_integrity': 'Integridade da estrutura e zona',
    },
    'trigger': {
        'veto_filters.stop_distance': 'Distância máxima do stop',
        'veto_filters.risk_reward': 'Retorno/risco líquido mínimo',
        'context_audit.require_trigger_lh_break': 'Rompimento do LH operacional',
        'context_audit.require_stop_beyond_trigger_swing': 'Stop além do fundo operacional',
        'context_audit.require_stop_beyond_arming_zone': 'Stop além da zona de suporte',
        'context_audit.require_min_stop_atr': 'Distância mínima do stop em ATR',
        'context_audit.require_min_reference_rr': 'RR bruto mínimo do alvo',
        'context_audit.require_positive_reference_reward_net': 'Retorno líquido positivo do alvo',
    },
}
ARMING_AUDIT = {'audit:structure_alignment', 'audit:zone_alignment',
                'audit:structure_integrity', 'audit:zone_integrity'}


def active(cfg):
    return bool(cfg.progressive_filters and cfg.progressive_filters.enabled)


def snapshot(cfg):
    def stage(name):
        # Leaves from the exact effective trees, including custom arming vetoes.
        root = getattr(cfg.rules, name)
        from ..schemas.mtf_rules import Condition
        def leaves(node):
            if isinstance(node, Condition): return [node]
            return [c for child in node.conditions for c in leaves(child)]
        nodes = leaves(root)
        if name == 'armed':
            nodes += [c for veto in cfg.rules.vetoes for c in leaves(veto)]
        fields = {path: bool(getattr(getattr(cfg, path.split('.')[0]), path.split('.')[1]))
                  for path in STAGE_FIELDS[name]}
        effective = {path: value and (not path.startswith('context_audit.') or cfg.context_audit.enabled)
                     for path, value in fields.items()}
        return {'allow_empty': getattr(cfg.progressive_filters, name+'_allow_empty'),
                'conditions': {c.id: c.enabled for c in nodes}, 'filters': fields,
                'no_strategy_filters': not any(c.enabled for c in nodes) and not any(effective.values())}
    return {'version': 'mtf_progressive_filters_v1', 'enabled': True,
            'armed': stage('armed'), 'trigger': stage('trigger')}


def valid_plan(plan):
    from math import isfinite
    if not plan: return False
    keys = ('entry', 'stop', 'tp1', 'tp2', 'quantity', 'notional_usdt')
    if any(not isinstance(plan.get(k), (int, float)) or not isfinite(plan[k]) or plan[k] <= 0 for k in keys):
        return False
    return plan['stop'] < plan['entry'] < plan['tp1'] <= plan['tp2']


def finalize_metadata(result, cfg):
    if not active(cfg): return
    result.pop('stage_label', None)
    result.pop('stage_pending', None)
    result['progressive_filters'] = snapshot(cfg)
    # Compatibility metadata for the MTF plan only, never Shadow admission.
    result['simulation_ready'] = (result['status'] in ('ARMED', 'TRIGGERED') and valid_plan(result.get('plan'))
                                  and not result.get('trigger_blockers') and not result.get('vetoes'))
    if result['status'] == 'ARMED' and not valid_plan(result.get('plan')):
        result['stage_pending'] = 'Plano MTF pendente'
    elif result['status'] == 'WAIT' and result.get('vetoes'):
        result['stage_pending'] = 'Aguardando dados'
    if result['status'] == 'TRIGGERED' and result['progressive_filters']['trigger']['no_strategy_filters']:
        result['stage_label'] = 'Gatilho sem filtros estratégicos'
    elif result['status'] == 'ARMED' and result['progressive_filters']['armed']['no_strategy_filters']:
        result['stage_label'] = 'Armado sem filtros estratégicos'
