import test from 'node:test';
import assert from 'node:assert/strict';
import {createMTFPreviewClock} from './mtfPreviewClock';
import {formingPreviewCurrent} from './mtfTriggerReadiness';
import type {Analysis,FormingPreview} from '../components/mtf/types';

const server=Date.parse('2026-12-07T02:34:00Z');
const analysis={symbol:'BTC_USDT',config_hash:'cfg'} as Analysis;
const preview:FormingPreview={version:'mtf_forming_preview_v1',symbol:'BTC_USDT',config_hash:'cfg',state:'AVAILABLE',
  reason:null,confirmation:'CLOSE_ONLY',operational_effect:false,observed_at_utc:new Date(server).toISOString(),
  valid_until:new Date(server+45000).toISOString(),candle_open_at_utc:'2026-12-07T02:30:00Z',
  candle_close_at_utc:'2026-12-07T02:45:00Z',refresh_seconds:15,diagnostics:{checks:[],patterns:[]}};

test('server time accepts fresh previews with workstation clocks behind or ahead',()=>{
  for (const skew of [-7000,3600000]) {
    const clock=createMTFPreviewClock(()=>200,()=>server+skew);
    assert.equal(formingPreviewCurrent(preview,analysis,clock.now()),false);
    clock.observe(new Date(server).toUTCString(),0);
    assert.equal(clock.now(),server+1200);
    assert.equal(formingPreviewCurrent(preview,analysis,clock.now()),true);
  }
});

test('monotonic clock ignores workstation changes and retains server expiration',()=>{
  let elapsed=200,wall=server-7000;
  const clock=createMTFPreviewClock(()=>elapsed,()=>wall);
  clock.observe(new Date(server).toUTCString(),0);
  wall+=3600000;elapsed+=1000;
  assert.equal(clock.now(),server+2200);
  assert.equal(formingPreviewCurrent(preview,analysis,clock.now()),true);
  elapsed+=43000;
  assert.equal(formingPreviewCurrent(preview,analysis,clock.now()),false);
  clock.observe(new Date(server).toUTCString(),elapsed);
  assert.equal(formingPreviewCurrent(preview,analysis,clock.now()),false); // Cannot resurrect expired data.
});

test('invalid samples do not change the clock and future diagnostics stay rejected',()=>{
  const clock=createMTFPreviewClock(()=>200,()=>server-7000);
  for(const header of [null,'invalid']) clock.observe(header,0);
  assert.equal(clock.now(),server-7000);
  clock.observe(new Date(server).toUTCString(),300);
  assert.equal(clock.now(),server-7000);
  clock.observe(new Date(server).toUTCString(),0);
  assert.equal(formingPreviewCurrent({...preview,observed_at_utc:new Date(server+10000).toISOString()},analysis,clock.now()),false);
});
