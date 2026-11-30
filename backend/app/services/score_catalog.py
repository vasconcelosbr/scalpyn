"""SCORE_CAPABILITY_CATALOG: shared editor/import/runtime operator contract."""
import json
import math
from pathlib import Path
from .indicator_calculation_identity import calculation_identities

NUMERIC = ['<=', '>=', '<', '>', '=', '==', '!=', 'between']
VALUELESS = {'is_true', 'is_false', 'ema9>ema50>ema200', 'ema9>ema50', 'ema9<ema50', 'ema50>ema200', 'di+>di-', 'di->di+', '>prev'}
TIMEFRAMES = ['1m', '5m', '15m', '30m', '1h', '4h']
REFERENCE_WINDOWS = ['5m', '15m', '30m', '1h']
DATA = json.loads(Path(__file__).with_name('score_catalog_data.json').read_text(encoding='utf-8'))
DERIVED = {'score', 'alpha_score', 'liquidity_score', 'momentum_score', 'market_structure_score', 'signal_score', 'entry_exhaustion_score'}
METADATA = {'price', 'market_cap', 'change_24h', 'volume_24h'}
FLOW = {'taker_ratio', 'buy_pressure', 'taker_buy_volume', 'taker_sell_volume', 'volume_delta'}
BOOK = {'spread_pct', 'orderbook_depth_usdt', 'orderbook_pressure', 'bid_ask_imbalance'}


def catalog(indicator_config=None):
    identities = calculation_identities(indicator_config or {}, {x['id']: 0 for x in DATA}) if indicator_config else {}
    indicators = []
    for item in DATA:
        row = dict(item); name = row['id']; kind = row['kind']
        operators = list(NUMERIC) if kind == 'number' else ['=', '==', '!=']
        if kind == 'boolean': operators += ['is_true', 'is_false']
        if name == 'ema_trend': operators = ['ema9>ema50>ema200', 'ema9>ema50', 'ema9<ema50', 'ema50>ema200']
        if name == 'di_trend': operators += ['di+>di-', 'di->di+']
        if name == 'adx_acceleration': operators += ['>prev+', '>prev']
        source = 'market_metadata' if name in METADATA else 'live_trade_flow' if name in FLOW else 'live_order_book' if name in BOOK else 'derived_score' if name in DERIVED else 'futures_funding' if name == 'funding_rate' else 'ohlcv'
        unit = 'percent' if name.endswith(('_pct', '_percent')) or name == 'change_24h' else 'quote_currency' if name == 'price' or name.startswith('ema') and name[3:].isdigit() or name in {'atr','vwap','macd','macd_signal','macd_histogram'} else 'USD' if name == 'market_cap' else 'USDT' if name == 'orderbook_depth_usdt' else 'source_native'
        row.update(operators=operators, source=source, unit=unit,
                   value_domain={'min':0,'max':100} if name in {'rsi','stoch_k','stoch_d','adx','di_plus','di_minus'} or name in DERIVED else {'min':0,'max':1} if name in {'taker_ratio','buy_pressure'} else None,
                   availability='Depende de uma amostra válida da fonte; suporte ao timeframe não garante coleta atual.',
                   description=f"{row['label']}: valor da fonte {source}; identidade e atualidade da amostra devem corresponder à regra.",
                   calculation=identities.get(name, {}),
                   timeframe_mode='candle' if source=='ohlcv' else 'snapshot',
                   timeframes=TIMEFRAMES if source=='ohlcv' else [],
                   value_options=['bullish','bearish'] if name=='psar_trend' else ['positive','negative'] if name=='macd_signal' else [],
                   reference_windows=REFERENCE_WINDOWS if name=='breakout_distance_pct' else [],
                   scoring_allowed=True, exhaustion_allowed=name not in DERIVED,
                   restriction='Não utilizar como entrada da exaustão: score derivado pode criar dependência circular.' if name in DERIVED else None,
                   value_modes=['constant','indicator'] if kind=='number' else ['constant'],
                   parameter_policy='Identidade do produtor; alterar período somente quando a fonte disponibilizar a mesma configuração.')
        family = 'rsi' if name.startswith('rsi') else 'adx' if name.startswith(('adx','di_')) else 'macd' if name.startswith('macd') else 'bollinger' if name.startswith('bb_') else 'parabolic_sar' if name.startswith('psar') else 'atr' if name.startswith('atr') else 'ema' if name.startswith('ema') else 'stochastic' if name.startswith('stoch') else name
        # PROFILE_BLOCK_PRODUCER_IDENTITIES: metadata from the actual producer,
        # not a synthetic source or an automatic strategy freshness threshold.
        if name == 'liquidity_score':
            row['profile_identity'] = {'source':'decision_context', 'source_provider':'robust_score',
                                       'provider_policy_id':'spot_decision_context_v1'}
        elif name == 'orderbook_depth_usdt':
            row['profile_identity'] = {'source':'live_order_book', 'source_provider':'gate',
                                       'provider_policy_id':'observed_order_book_v1', 'snapshot':True}
        elif name == 'rvol_strict':
            row['profile_identity'] = {'source':'ohlcv', **identities.get(name, {})}
        row['producer_config'] = (indicator_config or {}).get(family)
        row['description'] = description(name, row['description'])
        if kind in ('boolean','string'):row['unit']='boolean' if kind=='boolean' else 'enum'
        if name in {'macd_signal_line','bb_upper','bb_middle','bb_lower','psar','psar_ep'}:row['unit']='quote_currency'
        indicators.append(row)
    return {'schema_version':'score_capabilities_v1', 'kind':'scoring_catalog', 'indicators':indicators,
            'categories':['liquidity','market_structure','momentum','signal'],
            'operators': {op: {'value_mode':'none' if op in VALUELESS else 'range' if op=='between' else 'value',
                               'fields':[] if op in VALUELESS else ['min','max'] if op=='between' else ['value']}
                          for op in dict.fromkeys(op for r in indicators for op in r['operators'])},
            'examples':[
                {'id':'example_price_ema','indicator':'price','operator':'>','value':'ema50','points':0,'category':'market_structure'},
                {'id':'example_boolean','indicator':'di_trend','operator':'is_true','value':True,'points':0,'category':'market_structure'}],
            'import_schema':{'required_rule_fields':['id','indicator','operator','points','category'],'range_fields':['min','max'],'value_type':'number | string | boolean; string pode referenciar indicador numérico','extra_fields':['reference_window'],'scoring_semantics':'Os IDs são associados aos profiles; os pontos e pesos seguem o motor de score existente.'},
            'import_template':{'scoring_rules':[]},
            'instructions':'Exemplos não são recomendações. Preencha import_template.scoring_rules e importe somente esse objeto. Export JSON contém sua configuração; este arquivo descreve capacidades.'}


def description(name, fallback):
    specific = {
        'price':'Preço do ativo na amostra de mercado.',
        'market_cap':'Capitalização de mercado reportada pela fonte de metadados.',
        'volume_24h':'Volume negociado na janela de mercado de 24 horas.',
        'change_24h':'Variação percentual do preço na janela de mercado de 24 horas.',
        'macd_signal':'Estado textual: positive quando MACD supera a linha de sinal; negative caso contrário. Para comparar linhas numéricas use macd_signal_line.',
        'macd':'Diferença entre as médias exponenciais rápida e lenta configuradas.',
        'macd_signal_line':'Média exponencial da linha MACD no período de sinal configurado.',
        'macd_histogram':'Linha MACD menos sua linha de sinal.',
        'rsi':'Índice de força relativa calculado a partir dos ganhos e perdas dos fechamentos.',
        'adx':'Intensidade da tendência obtida dos movimentos direcionais; não define a direção sozinho.',
        'di_trend':'Booleano da comparação DI+ > DI-, usando o mesmo período e candle.',
        'atr':'Amplitude verdadeira média com o período configurado no produtor.',
        'atr_pct':'ATR dividido pelo fechamento, em porcentagem.',
        'atr_percent':'Alias de atr_pct; não representa evidência independente.',
        'bb_width':'Largura das bandas dividida pela banda central.',
        'psar_trend':'Direção do Parabolic SAR: bullish ou bearish.',
        'volume_spike':'Volume atual dividido pela média da janela, incluindo o candle atual.',
        'rvol_strict':'Volume atual dividido pela média dos candles anteriores, excluindo o atual.',
        'vwap':'Preço médio ponderado pelo volume com reinício diário UTC.',
        'taker_ratio':'Volume comprador agressor dividido pelo volume agressor total. Exige fluxo real; candles não substituem esta fonte.',
        'buy_pressure':'Alias de taker_ratio; não representa evidência independente.',
        'volume_delta':'Diferença entre volumes agressores de compra e venda; exige fluxo real.',
        'spread_pct':'Spread entre melhor compra e venda, expresso em porcentagem.',
        'breakout_distance_pct':'Distância percentual para a máxima da janela de referência escolhida.',
    }
    if name in specific:return specific[name]
    if name.startswith('ema') and name[3:].isdigit():return f'Média móvel exponencial dos fechamentos, período {name[3:]} candles.'
    if name.endswith('_distance_pct'):return 'Distância percentual do fechamento em relação ao nível indicado pelo nome; conserva a janela e a identidade da fonte.'
    return fallback


def rule_identity(rule):
    return {k:v for k,v in rule.items() if v is not None}


def validate_rules(rules, *, exhaustion=False, existing_rules=()):
    if not isinstance(rules, list): raise ValueError('scoring_rules must be an array')
    specs = {r['id']:r for r in catalog()['indicators']}
    for index, rule in enumerate(rules):
        path = f'rules[{index}]'
        if not isinstance(rule, dict): raise ValueError(f'{path}: object required')
        # Preserve existing strategy semantics. Only unchanged historical rules
        # may bypass a newer catalogue constraint; edits use the current contract.
        if not exhaustion and any(rule_identity(rule)==rule_identity(old) for old in existing_rules):continue
        if not isinstance(rule.get('indicator'),str):raise ValueError(f'{path}: indicator required')
        spec = specs.get(rule.get('indicator'))
        if not spec or (exhaustion and not spec['exhaustion_allowed']): raise ValueError(f'{path}: unsupported or circular indicator')
        operator = rule.get('operator')
        if operator not in spec['operators']: raise ValueError(f'{path}.operator incompatible')
        if not isinstance(rule.get('points'), (int,float)) or isinstance(rule['points'],bool) or not math.isfinite(rule['points']): raise ValueError(f'{path}.points must be finite')
        if operator == 'between':
            if any(not isinstance(rule.get(k),(int,float)) or isinstance(rule[k],bool) or not math.isfinite(rule[k]) for k in ['min','max']) or rule['min']>rule['max']: raise ValueError(f'{path}: invalid range')
        elif operator not in VALUELESS:
            value=rule.get('value')
            if spec['kind']=='number':
                ref=specs.get(value) if isinstance(value,str) else None
                if ref:
                    if ref['kind']!='number' or exhaustion and not ref['exhaustion_allowed']: raise ValueError(f'{path}.value incompatible indicator')
                else:
                    try: valid=not isinstance(value,bool) and math.isfinite(float(value))
                    except (TypeError,ValueError): valid=False
                    if not valid: raise ValueError(f'{path}.value must be a number or numeric indicator')
            if spec['kind']=='boolean' and not isinstance(value,bool): raise ValueError(f'{path}.value must be boolean')
            if spec['value_options'] and value not in spec['value_options']: raise ValueError(f'{path}.value invalid option')
        if spec['reference_windows'] and rule.get('reference_window') not in REFERENCE_WINDOWS: raise ValueError(f'{path}.reference_window required')
    return rules
