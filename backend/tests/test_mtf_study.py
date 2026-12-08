import ast
import json
from pathlib import Path
from unittest.mock import patch
import pytest
from app.mtf_study.contracts import StudyConfig,approved_contract,lineage
from app.mtf_study.evaluation import available,evaluate
from app.mtf_study.statistics import verdict,planned_n,report
from app.mtf_study import mechanics
from copy import deepcopy

def test_current_score_and_profile_version_can_change_within_same_candle():
    cfg=StudyConfig(score_watchlist_id='watchlist',score_profile_id='initial-profile')
    inst=cfg.contract['instrument']
    def snap(value):return {'status':'AVAILABLE','instrument':inst,'available_at_observed':100,'value':value}
    snaps={tf:snap([]) for tf in ['1d','4h','1h','15m']}
    snaps['spread']=snap(.01)
    snaps['costs']=snap({'fee_per_side_pct':.01,'slippage_pct':0})
    snaps['score']=snap({'profile_id':'initial-profile','watchlist_id':'watchlist','total':70,'gate_passed':True,'valid_until':200,'config_version':'one'})
    technical={'gates':{'regime':True,'zone':True,'trigger':True,'anchor':True,'resistance_exists':True,'stop_positive':True,'stop_geometry':True,'positive_risk':True,'net_rr':True,'resistance_space':True},'plan':{'valid':True}}
    with patch('app.mtf_study.evaluation.m.frame',return_value={}),patch('app.mtf_study.evaluation.m.evaluate',side_effect=lambda *a:deepcopy(technical)),patch('app.mtf_study.evaluation.features',return_value={}):
        a=evaluate(cfg,snaps,110,0)
        snaps['score']['value'].update(total=40,gate_passed=False,config_version='two',profile_id='replacement-profile')
        b=evaluate(cfg,snaps,120,0)
        snaps['score']['value'].update(total=70,gate_passed=True,valid_until=1000)
        stale=evaluate(cfg,snaps,100+cfg.operation_stale_seconds+1,0)
    assert a['populations']['P3'] is True
    assert b['status']=='SCORE_BLOCKED'
    assert b['populations']['P3'] is False
    assert b['score_snapshot']['value']['profile_id']=='replacement-profile'
    assert stale['status']=='DATA_UNAVAILABLE'
    assert stale['populations']['P3'] is False
    assert 'SPREAD_UNAVAILABLE' in stale['absence_reasons']

def test_spot_normalization_keeps_base_volume_and_rejects_open_candle():
    from app.mtf_study.collector import normalize_spot
    assert normalize_spot([['0','10000','100','101','99','100','100','true']])[0]['volume']==100
    assert normalize_spot([['0','10000','100','101','99','100','100','false']])==[]
    with pytest.raises(ValueError,match='BASE_VOLUME_REQUIRED'):
        normalize_spot([['0','10000','100','101','99','100']])

def test_approved_thresholds_preserved():
    cfg=StudyConfig()
    assert cfg.contract==approved_contract()
    cfg.contract["eligibility"]["min_net_rr"]=0
    with pytest.raises(ValueError,match="STUDY_CONTRACT_CHANGED"):
        StudyConfig.model_validate(cfg.model_dump())

def test_run_identity_includes_instrument_source_and_manifest():
    cfg=StudyConfig()
    assert lineage(cfg,{"a":"one"})==lineage(cfg,{"a":"one"})
    assert lineage(cfg,{"a":"one"})!=lineage(cfg,{"a":"two"})
    other=cfg.model_copy(deep=True);other.enabled=True
    assert cfg.spec_hash()==other.spec_hash()

def test_no_future_or_perpetual_snapshot_is_available():
    inst=StudyConfig().contract["instrument"]
    snap={"status":"AVAILABLE","available_at_observed":101,"instrument":inst}
    assert not available(snap,100,inst)
    snap["available_at_observed"]=100
    assert available(snap,100,inst)
    snap["instrument"]={**inst,"market":"futures"}
    assert not available(snap,100,inst)

def test_absent_inputs_never_become_probability_or_eligibility():
    row=evaluate(StudyConfig(),{},1000,900)
    assert row["status"]=="DATA_UNAVAILABLE"
    assert row["full_P3_eligible"] is None
    assert row["probability"]["value"] is None
    assert row["operational_authority"] is False
    assert not row["populations"]["P3"]
    assert "profile_score" not in row["features"]

def test_historical_partial_never_approved():
    p=StudyConfig().policy
    args=dict(policy=p,fully_observed=True,contract_complete=True,calibrated=True,
        effective_n=p.forward_effective_n,excluded_fraction=0,interval=(.03,.2),forward=False,model_frozen_before_test=True)
    assert verdict(**args)["status"]=="PROMISING_PARTIAL"
    args["forward"]=True
    assert verdict(**args)["status"]=="APPROVED"
    args["fully_observed"]=False
    assert verdict(**args)["status"]=="NOT_EVALUABLE"

@pytest.mark.parametrize("ci,expected",[((-.1,.01),"INSUFFICIENT_SIGNAL"),((.02,.03),"INCONCLUSIVE"),((.01,.02),"INCONCLUSIVE")])
def test_mutually_exclusive_verdict_boundaries(ci,expected):
    p=StudyConfig().policy
    assert verdict(policy=p,fully_observed=True,contract_complete=True,calibrated=True,effective_n=p.forward_effective_n,
        excluded_fraction=0,interval=ci,forward=True,model_frozen_before_test=True)["status"]==expected

def test_planning_is_not_empirical_power():
    cfg=StudyConfig();r=report(cfg,{"p3":0})
    assert planned_n(cfg.policy)==119
    assert r["bootstrap_power_verified"] is False
    assert r["mean_net_pct"] is None
    assert r["final_test_started"] is False

@pytest.mark.parametrize("n,excluded",[(float('nan'),0),(119,float('nan')),(119,-.1)])
def test_invalid_evidence_fails_closed(n,excluded):
    p=StudyConfig().policy
    assert verdict(policy=p,fully_observed=True,contract_complete=True,calibrated=True,effective_n=n,
        excluded_fraction=excluded,interval=(.03,.2),forward=True,model_frozen_before_test=True)["status"]=="NOT_EVALUABLE"

def test_label_after_actual_decision_and_window_expiry():
    from app.mtf_study.labels import conditional_label
    c=StudyConfig().contract
    row={"decision_time":1.5,"plan":{"valid":True,"stop":99.8},"atr_trigger":.1,"resistance":101,"populations":{"P3":True},"costs_snapshot":{"status":"AVAILABLE","value":{"fee_per_side_pct":.01,"slippage_pct":0}}}
    bars={t:{"open":100,"high":100,"low":100,"close":100} for t in range(120,3780,60)}
    result=conditional_label(row,bars,bars,c,[])
    assert result["entry_minute_at"]==120
    assert result["state"]=="TIMEOUT"
    assert result["validation_complete"] is False

def test_shadow_has_no_order_dependencies():
    root=Path(__file__).parents[1]/"app/mtf_study"
    for p in root.glob("*.py"):
        tree=ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node,(ast.Import,ast.ImportFrom)):
                names=[a.name for a in node.names]+[getattr(node,"module","") or ""]
                assert not any(bad in name for name in names for bad in ("exchange_adapter","futures_scanner","pipeline_scan","celery_app","gate_adapter")),p
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute):
                assert node.func.attr not in {"place_order","place_futures_order","create_order","send_task"},p

def test_public_reader_rejects_order_paths():
    import asyncio
    from app.mtf_study.collector import get_public
    with pytest.raises(ValueError,match="PUBLIC_RESEARCH_PATH"):
        asyncio.run(get_public(None,"orders",{}))

def test_spot_stop_is_last_price_and_conservative_ambiguity():
    cfg=StudyConfig().contract
    cfg['execution_hypotheses']['fees']['taker_per_side_pct']=.01
    last={0:{"open":100,"high":101,"low":99.3,"close":100},60:{"open":100,"high":100,"low":100,"close":100}}
    result=mechanics.settle_event(last,last,100,99.5,100.3,0,60,cfg)
    assert result["state"]=="SL"
    assert result["exit_price"]==99.3
    assert result["ambiguous"] is True

def test_missing_label_data_not_zero_return():
    result=mechanics.settle_event({}, {},100,99.5,100.3,0,60,StudyConfig().contract)
    assert result["state"]=="UNAVAILABLE"
    assert "net_conditional_pct" not in result
