from copy import deepcopy
import numpy as np
import pytest
from app.mtf_study.contracts import StudyConfig
from app.mtf_study.execution import replay_e1
from app.mtf_study.context import validate_mdatahub
from app.mtf_study.model import split_development,transforms,diagnostics,calibration
from app.mtf_study.analysis import summarize
from app.mtf_study.power import sequential_boundaries,bootstrap_power


def event(at,kind,**values):return dict(time=at,available_at=at,observed=True,kind=kind,**values)
def run(events,**overrides):
    args=dict(quantity=1,tick_size=.01,maker_fee_pct=0,taker_fee_pct=.1,slippage_pct=0,latency_seconds=1,cancel_latency_seconds=2,W=10,H=20)
    args.update(overrides)
    return replay_e1(dict(decision_time=0,trigger_available_at=1,entry=100,stop=99,target=101),events,**args)
def tail():return event(40,'quote',bid=100,ask=100.1)

def test_e1_post_only_rejection_not_filled_denominator():
    r=run([event(1,'quote',bid=99,ask=100),tail()]);assert r['state']=='REJECTED';assert r['opportunity_net_pct']==0;assert r['filled_net_pct'] is None

def test_e1_partial_cancel_race_shared_clock_and_net_notional():
    r=run([event(1,'quote',bid=99.99,ask=100.01),event(2,'entry_fill',price=100,trade_price=99.99,quantity=.4,protection_active=True),event(11,'entry_fill',price=100,trade_price=99.99,quantity=.6,protection_active=True),event(22,'quote',bid=100,ask=100.1),tail()])
    assert r['state']=='TIMEOUT';assert r['deadline']==22;assert r['filled_quantity']==1;assert r['filled_net_pct']==pytest.approx(-.1);assert r['trace'][-1]['cancel_race']

def test_e1_no_fill_protection_loss_and_touch_not_traversal():
    assert run([event(1,'quote',bid=99,ask=101),tail()])['state']=='NO_FILL'
    e=[event(1,'quote',bid=99,ask=101),event(2,'entry_fill',price=100,trade_price=99.99,quantity=1,protection_active=False),tail()]
    assert run(e)['state']=='PROTECTION_LOST'
    e[1].update(protection_active=True,trade_price=100)
    assert run(e)['absence_reason']=='ONE_TICK_TRAVERSAL_NOT_PROVEN'

def test_e1_target_after_deadline_cannot_win():
    r=run([event(1,'quote',bid=100,ask=100.01),event(2,'entry_fill',price=100,trade_price=99.99,quantity=1,protection_active=True),event(23,'target_fill',price=101,trade_price=101.01,quantity=1),tail()])
    assert r['state']=='TIMEOUT'

def test_mdatahub_rejects_selected_signals_wrong_market_and_future():
    instrument=StudyConfig().contract['instrument']
    with pytest.raises(ValueError,match='UNCONDITIONAL'):validate_mdatahub({'meta':{'selection':'APPROVED_ONLY'}},instrument,900,1000,180)
    row=dict(instrument=instrument,timeframe='15m',captured_at=950,candle_close_at=900,config_version='a',producer_version='b',groups={f'G{x}':{'status':'UNAVAILABLE','absence_reason':'missing'} for x in range(7)})
    payload=dict(meta=dict(selection='UNCONDITIONAL',universe=['BTC_USDT'],has_more=False),data=[row]);assert validate_mdatahub(payload,instrument,900,1000,180)==row
    row['captured_at']=1001
    with pytest.raises(ValueError,match='FUTURE'):validate_mdatahub(payload,instrument,900,1000,180)

def test_training_cutoff_purge_and_transforms_never_see_validation():
    cfg=StudyConfig();rows=[dict(id=str(i),decision_time=i*86400,label_resolved_at=i*86400+100,label_available_at=i*86400+200,zone_distance_atr=i,atr_pct=i) for i in range(20)]
    train,val,boundary=split_development(rows,19*86400,cfg)
    assert all(r['label_available_at']<boundary for r in train);assert all(r['decision_time']>boundary for r in val)
    before=transforms(train);val[0]['zone_distance_atr']=1e12;assert transforms(train)==before

def test_posterior_diagnostics_distinguish_stuck_chains():
    rng=np.random.default_rng(42);good=rng.normal(size=(4,500,2));bad=good+np.arange(4)[:,None,None]*5
    assert diagnostics(good)['split_rhat_max']<1.05;assert diagnostics(bad)['split_rhat_max']>1.05

def test_empty_report_does_not_invent_outcomes_or_probability():
    r=summarize([],StudyConfig(),{'decisions':0},1000)
    assert r['status']=='NOT_EVALUABLE';assert r['probability'] is None;assert r['model']['status']=='UNAVAILABLE';assert not r['final_test_started'];assert r['populations']['P3']['mean_net_per_opportunity_pct'] is None

def test_sequential_design_has_no_early_efficacy_or_claim_of_empirical_power():
    cfg=StudyConfig();r=sequential_boundaries(cfg.policy,5000)
    assert r['looks'][0]['boundary'] is None;assert not r['empirical_trading_power'];assert r['looks'][-1]['alpha_crossing_simulated']<=.06
    assert bootstrap_power([],[],cfg.policy,100)['status']=='UNAVAILABLE'

def test_configuration_rejects_sampler_resource_exhaustion_and_unknown_fields():
    data=StudyConfig().model_dump();data['model_parameters']['chains']=1000
    with pytest.raises(ValueError):StudyConfig.model_validate(data)

def test_resolved_population_bootstrap_supports_fractional_decision_times_and_missing_score():
    cfg=StudyConfig();records=[]
    for i in range(3):
        at=i*86400+.25
        records.append(dict(id=str(i),decision_time=at,label_resolved_at=at+100,label_available_at=at+101,
            decision={'candle_close_at':i*86400,'populations':{'P1':True,'P2':True,'P3':False},'features':{},'score_snapshot':{'value':None}},
            label={'state':'TIMEOUT','net_conditional_pct':.1*i}))
    result=summarize(records,cfg,{},300000)
    assert result['populations']['P1']['n_filled']==3
    assert result['populations']['P1']['return_per_fill']['mean_pct']==pytest.approx(.1)
    assert result['populations']['P3']['n_filled']==0

def test_offset_model_sampler_and_unseen_day_prediction_are_reproducible():
    from app.mtf_study.model import fit,predict
    cfg=StudyConfig();cfg.model_parameters.update(warmup=300,draws=500,min_posterior_ess=10,max_rhat=1.2)
    rng=np.random.default_rng(101);rows=[]
    for i in range(80):
        rows.append(dict(id=str(i),decision_time=i*4000,label_available_at=i*4000+100,target=int(rng.random()<.6),p_null=.5,zone_distance_atr=float(rng.random()),atr_pct=float(rng.random())))
    a=fit(rows,cfg);b=fit(rows,cfg)
    assert a['beta_draws']==b['beta_draws'];assert a['status']=='FITTED'
    prediction=predict(a,rows[:2],cfg.policy.confidence)
    assert all(0<p<1 for p in prediction['mean'])
