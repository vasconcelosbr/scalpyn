"""Synthetic fixtures validate wiring and failure gates, not market performance."""
from copy import deepcopy
import numpy as np
import pytest
from app.mtf_study.contracts import StudyConfig,digest
from app.mtf_study.transforms import fit_features,apply_features,apply_records
from app.mtf_study.development import candidates
from app.mtf_study.inference import infer,project,fingerprint,model_blocker
from app.mtf_study.context import validate_mdatahub


def test_training_ecdf_midrank_ignores_validation_and_preserves_raw_records():
    train=[{'id':str(i),'label_available_at':i+1,'decision':{'features':{'bb_width':{'value':v}}}} for i,v in enumerate([1,2,2,4])]
    before=deepcopy(train);transform=fit_features(train,4)
    assert apply_features({'bb_width':{'value':2}},transform)['bb_width_percentile']['value']==.5
    assert apply_features({'bb_width':{'value':999}},transform)['bb_width_percentile']['value']==1
    assert apply_features({'bb_width':{'value':0}},transform)['bb_width_percentile']['value']==0
    assert apply_records(train,transform)[1]['decision']['features']['bb_width_percentile']['transform_id']==transform['transform_id']
    assert train==before
    assert fit_features(train,5)['status']=='UNAVAILABLE'


def test_candle_anatomy_vector_uses_one_training_transform_not_validation_fit():
    cfg=StudyConfig();cfg.policy.development_min_observations=10
    rows=[]
    for i in range(30):
        body=.1+(i%3)*.1;lower=.2+(i%4)*.05
        rows.append({'target':i%2,'p_null':.5,'decision':{'features':{'candle_anatomy':{'value':dict(body=body,lower_wick=lower,upper_wick=1-body-lower)}}}})
    a=next(r for r in candidates(rows,rows,cfg.policy) if r['name']=='candle_anatomy')
    changed=deepcopy(rows)
    for r in changed:r['decision']['features']['candle_anatomy']['value']=dict(body=.9,lower_wick=.05,upper_wick=.05)
    b=next(r for r in candidates(rows,changed,cfg.policy) if r['name']=='candle_anatomy')
    assert a['status']=='TESTED_DEVELOPMENT_ONLY'
    assert a['training_transform']==b['training_transform']
    assert len(a['coefficients'])==3
    assert not a['sign_inverted_automatically']


def fixture():
    cfg=StudyConfig()
    row={'decision_time':1000,'candle_close_at':900,'plan':{'valid':True},'populations':{'P1':True,'P2':True,'P3':True},
         'features':{'zone_distance_atr':{'status':'AVAILABLE','value':.2,'available_at_observed':999},
                     'atr_pct':{'status':'AVAILABLE','value':.1},'bb_width':{'status':'AVAILABLE','value':.03}},
         'score_snapshot':{'value':{'config_version':'current','total':79}},'costs_snapshot':{'value':{'fee_per_side_pct':.1}}}
    model={'status':'FITTED','cuts':{'zone_distance_atr':[.1,.3],'atr_pct':[.2,.4]},'beta_draws':np.zeros((100,5)).tolist(),
           'day_prior_sigma':.5,'training_max_available_at':800,'diagnostics':{'split_rhat_max':1,'posterior_ess_min':100}}
    artifact={'available_at_observed':950,'value':{'analysis_cutoff':900,'model':model,'calibration':{'status':'PASS'},
              'inference_profile_versions':['current'],'inference_cost_versions':[digest(row['costs_snapshot']['value'])],
              'development':{'train_n':119,'validation_n':119}}}
    null={'status':'AVAILABLE','p_null_TP_given_fill':.5,'prior_max_close_at':960}
    return cfg,row,artifact,null


def test_inference_conditional_research_probability_and_own_null_not_a_score():
    cfg,row,artifact,null=fixture()
    p=infer(row,artifact,null,cfg)
    assert p['status']=='AVAILABLE';assert p['value']==pytest.approx(.5)
    assert p['null_probability']==.5;assert not p['final_forward_validated'];assert not p['operational_authority']
    row['score_snapshot']['value']['total']=99
    assert infer(row,artifact,null,cfg)==p
    null['prior_max_close_at']=1001
    assert infer(row,artifact,null,cfg)['absence_reason']=='NULL_FUTURE_DATA'


@pytest.mark.parametrize('mutation,reason',[
    ('future','MODEL_NOT_AVAILABLE_AT_DECISION'),('profile','CURRENT_PROFILE_VERSION_REQUIRES_DEVELOPMENT'),
    ('cost','CURRENT_COSTS_REQUIRE_DEVELOPMENT'),('calibration','DEVELOPMENT_CALIBRATION_REQUIRED'),
    ('diagnostics','MODEL_DIAGNOSTICS_AND_SAMPLE_REQUIRED'),('not_eligible','ELIGIBLE_P2_AND_VALID_PLAN_REQUIRED')])
def test_inference_gates_do_not_freeze_or_rewrite_profile(mutation,reason):
    cfg,row,a,n=fixture()
    if mutation=='future':a['available_at_observed']=1001
    if mutation=='profile':row['score_snapshot']['value']['config_version']='edited'
    if mutation=='cost':row['costs_snapshot']['value']['fee_per_side_pct']=.2
    if mutation=='calibration':a['value']['calibration']['status']='FAIL'
    if mutation=='diagnostics':a['value']['model']['status']='DIAGNOSTICS_FAILED'
    if mutation=='not_eligible':row['populations']['P2']=False
    before=deepcopy(row)
    assert infer(row,a,n,cfg)['absence_reason']==reason
    assert row==before;assert cfg.profile_mode=='ACTIVE_LIVE'


def test_projection_ignores_read_timestamps_but_rejects_changed_plan_profile_and_staleness():
    cfg,row,a,n=fixture();sidecar={'value':{'decision_time':1000,'fingerprint':fingerprint(row),'probability':infer(row,a,n,cfg)}}
    row['features']['zone_distance_atr']['available_at_observed']=1010
    assert project(row,sidecar,cfg,1010)['probability']['status']=='AVAILABLE'
    assert project(row,sidecar,cfg,1200)['probability']['absence_reason']=='PREDICTION_EXPIRED'
    row['plan']['entry']=101
    assert project(row,sidecar,cfg,1010)['probability']['absence_reason']=='LIVE_INPUTS_CHANGED_AWAIT_CAPTURE'


@pytest.mark.parametrize('payload',[None,[],{'meta':None},{'meta':{'selection':'UNCONDITIONAL','universe':['BTC_USDT'],'has_more':False},'data':[False]}])
def test_malformed_external_payload_is_explicitly_unavailable(payload):
    with pytest.raises(ValueError):validate_mdatahub(payload,StudyConfig().contract['instrument'],900,1000,180)


def test_planned_power_resamples_target_calendar_not_observed_sample_length():
    from app.mtf_study.power import planned_bootstrap_power
    cfg=StudyConfig();cfg.policy.development_min_observations=10
    values=np.random.default_rng(24).normal(0,.35,40).tolist();times=(np.arange(40)*86400).tolist()
    a=planned_bootstrap_power(values,times,20,cfg.policy,300)
    b=planned_bootstrap_power(values,times,20,cfg.policy,300)
    assert a==b
    assert a['planned_calendar_bins']>a['observed_calendar_bins']
    assert a['achieved_effective_n_estimate']==pytest.approx(a['var_individual_returns']/a['var_planned_bootstrap_means'])
    assert a['power']==a['successes']/a['valid_replicates']
    assert not a['final_forward_validated'];assert not a['operational_authority']
    assert planned_bootstrap_power([],[],None,cfg.policy,300)['status']=='UNAVAILABLE'
