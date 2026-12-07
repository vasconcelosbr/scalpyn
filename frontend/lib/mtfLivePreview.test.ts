import test from 'node:test';
import assert from 'node:assert/strict';
import { applyLivePreview, retainLivePreview, needsPreviewRecovery, type PreviewEvent } from './mtfLivePreview';
import type { ChartData, FormingPreview } from '../components/mtf/types';
const open=Date.parse('2026-12-03T17:45:00Z'), now=open+30000;
const candle={time:open/1000,open:10,high:12,low:9,close:11,volume:5,closed:false};
const preview:FormingPreview={version:'mtf_forming_preview_v1',symbol:'BTC_USDT',config_hash:'cfg',state:'AVAILABLE',delivery:'stream',
 observed_at_utc:new Date(now-1000).toISOString(),valid_until:new Date(now+45000).toISOString(),confirmation:'CLOSE_ONLY',operational_effect:false,
 candle_open_at_utc:new Date(open).toISOString(),candle_close_at_utc:new Date(open+300000).toISOString(),reason:null,refresh_seconds:15,diagnostics:{checks:[],patterns:[]}};
const data={symbol:'BTC_USDT',analysis:{symbol:'BTC_USDT',status:'ARMED',config_hash:'cfg'},frames:{'5m':{candles:[candle]}},forming_preview:{...preview,delivery:undefined}} as unknown as ChartData;
const event:PreviewEvent={type:'preview',symbol:'BTC_USDT',config_hash:'cfg',timeframe:'5m',candle:{...candle,close:12},preview};
test('stream replaces only preview and forming candle, preserving official object',()=>{
 const next=applyLivePreview(data,event,now)!;
 assert.equal(next.analysis,data.analysis);assert.equal(next.analysis.status,'ARMED');
 assert.equal(next.frames['5m'].candles.at(-1)!.close,12);assert.equal(data.frames['5m'].candles.at(-1)!.close,11);
});
test('first live event initializes progressive REST without a preview',()=>{
 const initial={...data,forming_preview:undefined},next=applyLivePreview(initial,event,now)!;
 assert.equal(next.forming_preview,event.preview);assert.equal(next.analysis,initial.analysis);
 const multi={...initial,frames:{...initial.frames,'15m':{...initial.frames['5m'],candles:[candle]}}};
 assert.equal(applyLivePreview(multi,{...event,timeframe:'15m'},now)!.forming_preview,event.preview);
});
test('wrong context older events invalid clocks and closed candles are rejected',()=>{
 for(const patch of [{symbol:'ETH_USDT'},{config_hash:'other'},{timeframe:'1m'},{profile_id:'other'},{profile_hash:'other'},{indicator_hash:'other'},
  {candle:{...candle,closed:true}},{candle:{...candle,time:candle.time+300}},
  {preview:{...preview,operational_effect:true}},{preview:{...preview,observed_at_utc:new Date(now-2000).toISOString()}},
  {preview:{...preview,observed_at_utc:new Date(now+1000).toISOString()}},{preview:{...preview,valid_until:new Date(now).toISOString()}},
  {preview:{...preview,candle_open_at_utc:new Date(open-300000).toISOString()}},
  {preview:{...preview,candle_close_at_utc:new Date(open+900000).toISOString()}},{preview:{...preview,diagnostics:null}}])
  assert.equal(applyLivePreview(data,{...event,...patch} as PreviewEvent,now),data);
 const closed={...data,frames:{'5m':{...data.frames['5m'],candles:[{...candle,closed:true}]}}};
 assert.equal(applyLivePreview(closed,event,now),closed);
});
test('REST without a preview retains fresh live data and new official analysis',()=>{
 const live=applyLivePreview(data,event,now)!;
 const rest={...data,analysis:{...data.analysis,status:'WAIT' as const},forming_preview:undefined};
 const merged=retainLivePreview(live,rest,now);
 assert.equal(merged.forming_preview,event.preview);assert.equal(merged.frames['5m'].candles.at(-1)!.close,12);
 assert.equal(merged.analysis,rest.analysis);assert.equal(rest.frames['5m'].candles.at(-1)!.close,11);
});
test('rollover expiry disconnect and context changes invalidate retained preview',()=>{
 const live=applyLivePreview(data,event,now)!,rest={...data,forming_preview:undefined};
 for(const next of [{...rest,symbol:'ETH_USDT'},{...rest,analysis:{...rest.analysis,config_hash:'other'}},
  {...rest,analysis:{...rest.analysis,profile_id:'other'}},{...rest,analysis:{...rest.analysis,profile_hash:'other'}},
  {...rest,analysis:{...rest.analysis,indicator_identity:{config_hash:'other'}}},
  {...rest,frames:{'5m':{...rest.frames['5m'],candles:[{...candle,time:candle.time+300}]}}},
  {...rest,frames:{'5m':{...rest.frames['5m'],candles:[{...candle,closed:true}]}}}])
  assert.equal(retainLivePreview(live,next,now),next);
 assert.equal(retainLivePreview(live,rest,Date.parse(preview.valid_until)),rest);
 const offline={...live,forming_preview:{...preview,state:'UNAVAILABLE' as const}};
 assert.equal(retainLivePreview(offline,rest,now),rest);
});
test('new candle and nondefault trigger timeframe bootstrap from current frames',()=>{
 const nextOpen=open+900000,nextNow=nextOpen+30000,nextCandle={...candle,time:nextOpen/1000};
 const next={...data,forming_preview:undefined,analysis:{...data.analysis,stage_timeframes:{structure:'4h',zone:'1h',trigger:'15m'}},
  frames:{'15m':{...data.frames['5m'],candles:[nextCandle]}}} as ChartData;
 const update={...event,timeframe:'15m',candle:nextCandle,preview:{...preview,candle_open_at_utc:new Date(nextOpen).toISOString(),
  candle_close_at_utc:new Date(nextOpen+900000).toISOString(),observed_at_utc:new Date(nextNow-1000).toISOString(),valid_until:new Date(nextNow+45000).toISOString()}};
 assert.equal(applyLivePreview(next,update,nextNow)!.forming_preview,update.preview);
});
test('unavailable live diagnostics invalidate the current preview',()=>{
 const unavailable={...event,preview:{...preview,state:'UNAVAILABLE' as const,diagnostics:null,reason:'PREVIEW_DATA_UNAVAILABLE'}};
 assert.equal(applyLivePreview(data,unavailable,now)!.forming_preview,unavailable.preview);
});

test('REST recovery is required on startup silence expiry and disconnection',()=>{
 assert.equal(needsPreviewRecovery(null,now),true);
 assert.equal(needsPreviewRecovery({...data,forming_preview:undefined},now),true);
 assert.equal(needsPreviewRecovery(data,now),true); // REST continues until live delivery is valid.
 const live=applyLivePreview(data,event,now)!;
 assert.equal(needsPreviewRecovery(live,now),false);
 assert.equal(needsPreviewRecovery(live,Date.parse(preview.valid_until)),true);
 assert.equal(needsPreviewRecovery({...live,forming_preview:{...preview,state:'UNAVAILABLE',diagnostics:null}},now),true);
});

test('freshest valid preview wins when REST recovery races the live channel',()=>{
 const live=applyLivePreview(data,event,now)!;
 const recovered={...data,forming_preview:{...preview,delivery:undefined,observed_at_utc:new Date(now).toISOString()}};
 assert.equal(retainLivePreview(live,recovered,now),recovered);
 assert.equal(applyLivePreview(recovered,event,now),recovered); // Older stream must not rewind it.
 const older={...recovered,forming_preview:{...recovered.forming_preview,observed_at_utc:new Date(now-2000).toISOString()}};
 assert.equal(retainLivePreview(live,older,now).forming_preview,live.forming_preview);
 assert.equal(recovered.analysis,data.analysis);
});
