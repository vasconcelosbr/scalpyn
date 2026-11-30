import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { MTFConfig, RuleCondition } from '../components/mtf/types';
import { disableStage, stageConditions, stageSummary } from './mtfProgressiveFilters';

const leaf=(id:string):RuleCondition=>({id,label:id,enabled:true,left:{ref:'zone.near'},operator:'=',right:{value:true}});
const fields={armed:{'veto_filters.asset_range':'Lateralidade'},trigger:{'context_audit.require_min_stop_atr':'Stop mínimo'}};
const fixture=()=>({schema_version:'mtf_chart_v3',rules:{armed:{logic:'OR',conditions:[leaf('near'),{logic:'AND',conditions:[leaf('trend')]}]},
  trigger:{logic:'AND',conditions:[leaf('trigger')]},vetoes:[leaf('veto')],scoring:[]},
  veto_filters:{asset_range:true},context_audit:{enabled:true,require_min_stop_atr:true,min_stop_atr_trigger:.1},
  indicators:{rsi:{period:14}},stop_sizing:{target_pct:1,gross_rr:2}} as unknown as MTFConfig);

test('bulk is stage-local, preserves parameters/trees and source object, and reactivation restricts',()=>{
  const original=fixture(),before=structuredClone(original),armed=disableStage(original,'armed',fields);
  assert.deepEqual(original,before);
  assert(stageConditions(armed,'armed').every(c=>!c.enabled));
  assert(stageConditions(armed,'trigger').every(c=>c.enabled));
  assert.equal(armed.rules!.armed.logic,'OR');
  assert.deepEqual(armed.indicators,original.indicators);
  assert.deepEqual(armed.stop_sizing,original.stop_sizing);
  assert.equal(armed.context_audit!.min_stop_atr_trigger,.1);
  const both=disableStage(armed,'trigger',fields);
  assert.equal(stageSummary(both,'armed',fields).filter(s=>s.enabled).length,0);
  assert.equal(stageSummary(both,'trigger',fields).filter(s=>s.enabled).length,0);
  stageConditions(both,'trigger')[0].enabled=true;
  assert.equal(stageSummary(both,'trigger',fields).filter(s=>s.enabled).length,1);
  assert(both.progressive_filters!.trigger_allow_empty);
  assert.equal(both.context_audit!.min_stop_atr_trigger,.1);
});
