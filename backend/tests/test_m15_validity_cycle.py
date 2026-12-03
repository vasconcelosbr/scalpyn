"""Configured M15 validity covers a complete candle cycle and still fails closed."""
from datetime import timedelta

import pytest

from app.services.configurable_exhaustion import default_exhaustion, evaluate_exhaustion
from test_configurable_exhaustion import candles, NOW


@pytest.mark.parametrize('age,valid', [(0, True), (420, True), (600, True),
    (900, True), (1125, True), (1199, True), (1201, False), (1800, False)])
def test_full_m15_cycle_and_missing_next_publication(age, valid):
    frame = candles()
    frame['time'] = [NOW-timedelta(minutes=15*(len(frame)-i)) for i in range(len(frame))]
    cfg = default_exhaustion()
    cfg['timeframe'] = '15m'
    for component in cfg['components']:
        component['source'].update(timeframe='15m', max_age_seconds=1200)
    result = evaluate_exhaustion(cfg, candles={'15m': frame}, resolve=lambda _: None,
                                evaluated_at=NOW+timedelta(seconds=age))
    assert (result['score'] is not None) is valid
    if not valid:
        assert result['status'] != 'VALID'
        assert any('STALE_SOURCE' in str(c) for c in result['components'])
    else:
        assert result['status'] == 'VALID'
        assert result['components'][0]['operand']['source_timestamp_semantics'] == 'CANDLE_CLOSE_TIME'


def test_short_inner_validity_cannot_be_hidden_by_outer_rule():
    frame = candles()
    frame['time'] = [NOW-timedelta(minutes=15*(len(frame)-i)) for i in range(len(frame))]
    cfg = default_exhaustion(); cfg['timeframe'] = '15m'
    for component in cfg['components']:
        component['source'].update(timeframe='15m', max_age_seconds=600)
    result = evaluate_exhaustion(cfg, candles={'15m': frame}, resolve=lambda _: None,
                                evaluated_at=NOW+timedelta(seconds=900))
    assert result['score'] is None
