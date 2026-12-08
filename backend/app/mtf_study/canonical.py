from __future__ import annotations

from operator import eq, ne, ge, gt, le, lt

OPERATORS = {"=":eq,"!=":ne,">=":ge,">":gt,"<=":le,"<":lt}

TF_SECONDS={"1d":86400,"4h":14400,"1h":3600,"15m":900}

def pivots(candles: list[dict], timeframe: str, cfg: MTFChartConfig) -> list[dict]:
    result = []
    prior = {}
    for i in range(cfg.pivot_left, len(candles) - cfg.pivot_right):
        c = candles[i]
        neighbours = candles[i-cfg.pivot_left:i] + candles[i+1:i+cfg.pivot_right+1]
        for key, kind in (("high", "H"), ("low", "L")):
            confirmed = all(c[key] > n[key] for n in neighbours) if kind == "H" else all(c[key] < n[key] for n in neighbours)
            if not confirmed:
                continue
            label = kind if kind not in prior else ("H" if c[key] > prior[kind] else "L") + kind
            result.append({"time": c["time"], "price": c[key], "kind": kind, "label": label,
                           "confirmed_at": candles[i+cfg.pivot_right]["time"] + TF_SECONDS[timeframe]})
            prior[kind] = c[key]
    return result

def trend(points: list[dict]) -> str:
    highs = [p for p in points if p["kind"] == "H"]
    lows = [p for p in points if p["kind"] == "L"]
    if len(highs) < 2 or len(lows) < 2:
        return "RANGE"
    if highs[-1]["price"] > highs[-2]["price"] and lows[-1]["price"] > lows[-2]["price"]:
        return "UP"
    if highs[-1]["price"] < highs[-2]["price"] and lows[-1]["price"] < lows[-2]["price"]:
        return "DOWN"
    return "RANGE"

def zones(points: list[dict], atr: float, cfg: MTFChartConfig, reference: float | None = None) -> list[dict]:
    result = []
    for kind, zone_type in (("H", "RESISTANCE"), ("L", "SUPPORT")):
        clusters: list[list[dict]] = []
        for point in sorted((p for p in points if p["kind"] == kind), key=lambda p: p["price"]):
            if not clusters or point["price"] - clusters[-1][0]["price"] > cfg.zone_atr_mult * atr:
                clusters.append([point])
            else:
                clusters[-1].append(point)
        for group in clusters:
            if (cfg.schema_version == 'mtf_chart_v2' or cfg.zone_algorithm == 'mtf_chart_v2') or len(group) >= cfg.zone_min_touches:
                center = sum(p["price"] for p in group) / len(group)
                result.append({"type": zone_type, "low": center-cfg.zone_atr_mult*atr/2,
                               "high": center+cfg.zone_atr_mult*atr/2, "touches": len(group),
                               "available_at": max(p["confirmed_at"] for p in group),
                               **({"origins": [zone_type], "pivot_times": sorted({p['time'] for p in group})}
                                  if (cfg.schema_version == 'mtf_chart_v2' or cfg.zone_algorithm == 'mtf_chart_v2') else {})})
    if (cfg.schema_version == 'mtf_chart_v2' or cfg.zone_algorithm == 'mtf_chart_v2') and reference is not None:
        merged = []
        for zone in sorted(result, key=lambda z: z['low']):
            if merged and zone['low'] - merged[-1]['high'] <= cfg.zone_atr_mult * atr:
                prior = merged[-1]
                prior['high'] = max(prior['high'], zone['high'])
                prior['available_at'] = max(prior['available_at'], zone['available_at'])
                prior['origins'] = sorted(set(prior['origins'] + zone['origins']))
                prior['pivot_times'] = sorted(set(prior['pivot_times'] + zone['pivot_times']))
                prior['touches'] = len(prior['pivot_times'])
            else:
                merged.append(dict(zone))
        for zone in merged:
            zone['touches'] = len(zone['pivot_times'])
            zone['type'] = 'SUPPORT' if zone['high'] < reference else 'RESISTANCE' if zone['low'] > reference else 'TEST'
            zone['reference_price'] = reference
        return [zone for zone in merged if zone['touches'] >= cfg.zone_min_touches]
    return result

def check(key, label, actual, operator, expected, *, unit='', role='required',
          timeframe=None, enabled=True, waiting=None, note=None):
    state = ('DISABLED' if not enabled else 'WAITING' if waiting else
             'UNAVAILABLE' if actual is None or expected is None else
             'PASS' if OPERATORS[operator](actual, expected) else 'FAIL')
    gap = None
    if state == 'FAIL' and operator in ('>=', '>', '<=', '<'):
        if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
            gap = max(0, expected-actual if operator in ('>=', '>') else actual-expected)
    return dict(id=key, label=label, actual=actual, operator=operator, expected=expected,
                unit=unit, role=role, timeframe=timeframe, state=state, gap=gap,
                note=waiting or note)

def pattern_conditions(c, previous, atr, cfg):
    """Single source for pattern recognition and explanations, including boundaries.

    Use the original products/comparisons rather than ratio rewrites to retain
    floating-point boundary behavior. Zero bodies are valid pin candidates.
    """
    amplitude = c['high']-c['low']
    body = abs(c['close']-c['open'])
    upper = c['high']-max(c['open'], c['close'])
    lower = min(c['open'], c['close'])-c['low']
    def p(key, label, value, op, target, note=None):
        return check(key, label, value, op, target, unit='price', timeframe=cfg.stage('trigger'), note=note)
    common = [p('atr', 'ATR disponível', atr, '>', 0),
              p('range', 'Amplitude positiva', amplitude, '>', 0),
              p('min_range', 'Amplitude mínima do candle', amplitude, '>=', cfg.min_range_atr*atr if atr else None,
                f'Amplitude exigida = ATR × {cfg.min_range_atr}.')]
    rules = {
        'DOJI': [p('body', 'Corpo máximo', body, '<=', amplitude*cfg.doji_body_pct)],
        'PIN_BULL': [
            p('wick_body', 'Pavio inferior em relação ao corpo', lower, '>=', cfg.pin_wick_ratio*body,
              f'Pavio exigido = corpo × {cfg.pin_wick_ratio}.'),
            p('wick_range', 'Pavio inferior em relação à amplitude', lower, '>=', cfg.pin_wick_pct*amplitude,
              f'Pavio exigido = amplitude × {cfg.pin_wick_pct}.'),
            p('close', 'Fechamento próximo da máxima', c['close'], '>=', c['high']-amplitude*cfg.pin_close_fraction)],
        'PIN_BEAR': [p('wick_body', 'Pavio superior / corpo', upper, '>=', cfg.pin_wick_ratio*body),
                     p('wick_range', 'Pavio superior / amplitude', upper, '>=', cfg.pin_wick_pct*amplitude),
                     p('close', 'Fechamento próximo da mínima', c['close'], '<=', c['low']+amplitude*cfg.pin_close_fraction)],
    }
    for name, op in [('MARUBOZU_BULL', '>'), ('MARUBOZU_BEAR', '<=')]:
        rules[name] = [p('direction', 'Fechamento em relação à abertura', c['close'], op, c['open']),
                       p('wicks', 'Soma máxima dos pavios', upper+lower, '<=', cfg.marubozu_wick_pct*amplitude,
                         f'Limite dos pavios = amplitude × {cfg.marubozu_wick_pct}.')]
    low, high = (c['low'], c['high']) if cfg.engulf_include_wicks else sorted([c['open'], c['close']])
    plow, phigh = ((previous['low'], previous['high']) if cfg.engulf_include_wicks else
                  sorted([previous['open'], previous['close']])) if previous else (None, None)
    for name, op, prev_op in [('ENGULF_BULL', '>', '<'), ('ENGULF_BEAR', '<', '>')]:
        rules[name] = [p('direction', 'Direção do candle atual', c['close'], op, c['open']),
                       p('previous_direction', 'Direção oposta do candle anterior',
                         previous['close'] if previous else None, prev_op, previous['open'] if previous else None),
                       p('engulf_low', 'Engolfo: limite inferior', low, '<=', plow),
                       p('engulf_high', 'Engolfo: limite superior', high, '>=', phigh)]
    rules['INSIDE_BAR'] = [p('low', 'Mínima acima da anterior', c['low'], '>', previous['low'] if previous else None),
                           p('high', 'Máxima abaixo da anterior', c['high'], '<', previous['high'] if previous else None)]
    rules['HARAMI'] = [p('body_low', 'Base do corpo acima da anterior', min(c['open'], c['close']), '>', min(previous['open'], previous['close']) if previous else None),
                       p('body_high', 'Topo do corpo abaixo do anterior', max(c['open'], c['close']), '<', max(previous['open'], previous['close']) if previous else None)]
    return {name: common+conditions for name, conditions in rules.items()}

def passed(conditions):
    return all(c['state'] == 'PASS' for c in conditions)
