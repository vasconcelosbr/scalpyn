"""Research history and elapsed horizon contracts, using synthetic data only."""
from app.mtf_patterns.config import OutcomeConfig, StudyConfig
import pytest
from app.mtf_patterns.history import merge_history, validate_admission
from app.mtf_patterns.outcomes import outcome


def candle(t, close=100, ingested=1000):
    return dict(time=t,open=100,high=max(101,close),low=99,close=close,volume=1,is_closed=True,ingested_at=ingested)


def test_exact_elapsed_hour_and_unsupported_coarse_period():
    contract=OutcomeConfig(target_pct=2,stop_pct=1,horizon_candles=1,horizon_seconds=3600)
    assert contract.candles_for(900)==4
    assert contract.candles_for(3600)==1
    assert contract.candles_for(14400) is None
    assert contract.candles_for(700) is None
    entry=dict(candles=[candle(0)],end=900)
    result=outcome(entry,[candle(900),candle(1800),candle(2700),candle(3600)],900,contract,4500)
    assert result['end']==4500
    assert outcome(entry,[],14400,contract,99999)['state']=='UNSUPPORTED_HORIZON'


def test_legacy_candle_contract_unchanged():
    contract=OutcomeConfig(target_pct=2,stop_pct=1,horizon_candles=3)
    assert contract.candles_for(14400)==3
    assert StudyConfig().validation is None


def test_history_import_cannot_leak_into_earlier_cutoff_or_override_canonical():
    supplement=[candle(0,100,900),candle(60,100,1100),candle(120,100,900)]
    original=[candle(0,101,800)]
    merged=merge_history(original,supplement,60,1000,0,10)
    assert [r['time'] for r in merged]==[0,120]
    assert merged[0]['close']==101
    assert original[0]['close']==101
    assert merge_history([],supplement,60,800,0,10)==[]
    assert [r['time'] for r in merge_history(original,supplement,60,1200,60,1)]==[120]


def test_invalid_and_duplicate_import_rows_remain_unavailable():
    bad={**candle(60), 'low':-1}
    assert merge_history([],[candle(0),candle(0),bad],60,2000,0,10)==[]


def test_preparation_requires_fresh_api_admission_with_current_study():
    study=StudyConfig(enabled=True)
    admission=dict(study=study.model_dump(),cutoff=1000)
    validate_admission(admission,study,1001)
    for missing_or_old in (None,{**admission,'cutoff':0},{**admission,'cutoff':2000}):
        with pytest.raises(ValueError,match='FRESH_AUTHORIZED'):
            validate_admission(missing_or_old,study,1001)
    study.processing.max_windows+=1
    with pytest.raises(ValueError,match='STUDY_CHANGED'):
        validate_admission(admission,study,1001)
