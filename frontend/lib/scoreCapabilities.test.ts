import test from 'node:test';
import assert from 'node:assert/strict';
import {assertScoreRule, type ScoreCapabilities} from './scoreCapabilities';
import {buildScoreConfigExport} from './scoreConfigExport';

const catalog={operators:{'>':{value_mode:'value'},between:{value_mode:'range'},is_true:{value_mode:'none'},'==':{value_mode:'value'}},indicators:[
  {id:'price',kind:'number',operators:['>','between'],value_options:[],reference_windows:[]},
  {id:'ema50',kind:'number',operators:['>','between'],value_options:[],reference_windows:[]},
  {id:'psar_trend',kind:'string',operators:['=='],value_options:['bullish','bearish'],reference_windows:[]},
  {id:'di_trend',kind:'boolean',operators:['is_true','=='],value_options:[],reference_windows:[]},
]} as unknown as ScoreCapabilities;
test('numeric references and type-specific values share catalogue validation',()=>{
  assert.doesNotThrow(()=>assertScoreRule({indicator:'price',operator:'>',value:'ema50',points:5},catalog));
  assert.throws(()=>assertScoreRule({indicator:'price',operator:'>',value:'psar_trend',points:5},catalog));
  assert.throws(()=>assertScoreRule({indicator:'price',operator:'between',min:20,max:10,points:5},catalog));
  assert.throws(()=>assertScoreRule({indicator:'psar_trend',operator:'==',value:'up',points:5},catalog));
  assert.doesNotThrow(()=>assertScoreRule({indicator:'di_trend',operator:'is_true',points:5},catalog));
});
test('export round trip retains independent exhaustion and an empty principal matrix',()=>{
  const exhaustion={formula_version:'configured_entry_exhaustion_v1',components:[{id:'one',weight:0.2}]};
  const output=buildScoreConfigExport({weights:{},thresholds:{},autoSelectTopN:0,autoSelectMinScore:0,scoringRules:[],entryExhaustion:exhaustion});
  assert.deepEqual(JSON.parse(JSON.stringify(output)).entry_exhaustion,exhaustion);
  assert.deepEqual(output.scoring_rules,[]);
  assert.equal(output.auto_select_min_score,0);
});
