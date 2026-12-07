import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {MTFReadingSummary} from '../components/mtf/MTFReadingSummary';
import {currentReading,readingStages,readingZones,pendingDependency} from './mtfReading';
import {oneHourOutcome} from './mtfStudyHorizon';
import {watchlistArmingAnalysis} from './mtfArmingRoadmap';
import type {Analysis,Frame,TriggerCheck} from '../components/mtf/types';
const row=(id:string,state:TriggerCheck['state'],role:TriggerCheck['role']='required'):TriggerCheck=>({id,label:id,state,role,actual:true,expected:true,operator:'=',unit:'',timeframe:'1h',gap:null,note:null});
function analysis():Analysis{return {symbol:'BTC_USDT',profile_id:'profile',status:'WAIT',vetoes:[],config_hash:'same',stage_results:{armed:true,trigger:false},
  entry_candidate:{state:'UNAVAILABLE',reason:'NO_SUPPORT',config_hash:'same',valid_until:new Date(2000).toISOString()},
  trigger_diagnostics:{config_hash:'same',status:'WAIT',checks:[row('evaluation_current','PASS'),row('rules:ARMADO','PASS'),row('rules:GATILHO','FAIL'),row('OR alternative','FAIL','context'),row('not required','DISABLED')],patterns:[]}} as unknown as Analysis;}
test('no support does not hide approved arming; failed OR child remains contextual',()=>{
  const a=analysis();assert.equal(currentReading(a,1000),true);
  assert.deepEqual(readingStages(a,1000).map(s=>s.state),['PASS','FAIL','UNAVAILABLE','PASS']);
  assert.equal(watchlistArmingAnalysis({symbol:a.symbol,profile_id:'profile',mtf:a},a.symbol,'profile',1000),a);
  const html=renderToStaticMarkup(createElement(MTFReadingSummary,{analysis:a,now:()=>1000}));
  assert.ok(!html.includes('OR alternative'));assert.ok(html.includes('Não exigida'));
  assert.equal(a.status,'WAIT'); // Presentation never promotes the final status.
});
test('expiry and hash mismatch remove approval; score has its independent expiry',()=>{
  const a=analysis();assert.equal(currentReading(a,2000),false);
  assert.equal(readingStages(a,2000)[0].state,'UNAVAILABLE');
  a.entry_candidate!.config_hash='other';assert.equal(currentReading(a,1000),false);a.entry_candidate!.config_hash='same';
  a.trigger_diagnostics!.config_hash='other';assert.equal(currentReading(a,1000),false);
});
test('pending stop names the actual dependency and does not label missing indicators as plan problems',()=>{
  const a=analysis();assert.match(pendingDependency(row('stop_valid','WAITING'),a)!,/GATILHO/);
  a.stage_results!.armed=false;assert.match(pendingDependency(row('stop_valid','WAITING'),a)!,/ARMADO/);
  assert.equal(pendingDependency(row('rsi','UNAVAILABLE'),a),null);
});
test('zones keep type, provenance, confirmation time and separate timeframes',()=>{
  const f={candles:[{time:100,closed:true,close:100}],zones:[{type:'RESISTANCE',low:80,high:90,available_at:90},{type:'SUPPORT',low:94,high:96,available_at:90},{type:'RESISTANCE',low:103,high:105,available_at:90},{type:'SUPPORT',low:98,high:99,available_at:200}],stale:false} as Frame;
  const rows=readingZones({'1h':f,'4h':{...f,stale:true}},'1h','4h',110);
  assert.equal(rows[0].support?.low,94);assert.equal(rows[0].resistance?.low,103);
  assert.equal(rows[1].support,undefined);assert.ok(rows[1].reason);
  assert.equal(readingZones({'1h':f},'1h','1h',110).length,1);
  assert.equal(readingZones({'1h':f},'1h','1h',110)[0].origin,'both');
});
test('one hour is elapsed time, not an arbitrary candle count; frozen sizing never mutates strategy',()=>{
  const sizing={enabled:true,target_pct:1,gross_rr:2};
  assert.deepEqual(oneHourOutcome(sizing,'15m'),{target_pct:1,stop_pct:.5,horizon_candles:4,horizon_seconds:3600});
  assert.equal(oneHourOutcome(sizing,'1h')?.horizon_candles,1);
  assert.equal(oneHourOutcome(sizing,'4h'),null);assert.equal(oneHourOutcome({...sizing,gross_rr:0},'1h'),null);
  assert.deepEqual(sizing,{enabled:true,target_pct:1,gross_rr:2});
});
