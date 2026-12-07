import test, {type TestContext} from 'node:test';
import assert from 'node:assert/strict';
import {connectMTFPreview} from './mtfPreviewConnection';
import type {PreviewEvent} from './mtfLivePreview';

const now=Date.parse('2026-12-06T23:00:00Z');
function fixture(t:TestContext, accepted=true, getUrl?: (signal:AbortSignal)=>Promise<string>) {
  t.mock.timers.enable({apis:['setTimeout','Date'],now});
  const sockets:WebSocket[]=[],reasons:string[]=[],sent:string[]=[],closed:WebSocket[]=[];
  const stop=connectMTFPreview({
    getUrl:getUrl ?? (async()=> 'wss://example.test/mtf/stream'),
    createSocket:()=>{
      const socket={onopen:null,onmessage:null,onclose:null,onerror:null,
        send:(value:string)=>sent.push(value),close:()=>closed.push(socket)} as unknown as WebSocket;
      sockets.push(socket);return socket;
    },
    authentication:()=>({symbol:'BTC_USDT'}),
    accept:()=>accepted,
    recover:reason=>reasons.push(reason),
    silenceMs:45000,requestTimeoutMs:15000,retryInitialMs:1000,retryMaxMs:8000,
  });
  t.after(stop);
  const emit=(value:unknown,socket=sockets.at(-1)!)=>socket.onmessage?.call(socket,{data:JSON.stringify(value)} as MessageEvent);
  const preview=()=>({type:'preview',preview:{state:'AVAILABLE',valid_until:new Date(Date.now()+45000).toISOString()}} as PreviewEvent);
  return {sockets,reasons,sent,closed,stop,emit,preview};
}

test('silent open socket triggers REST recovery and reconnects',async t=>{
  const f=fixture(t);await Promise.resolve();
  const socket=f.sockets[0];socket.onopen?.call(socket,{} as Event);
  assert.deepEqual(JSON.parse(f.sent[0]),{symbol:'BTC_USDT'});
  t.mock.timers.tick(45000);
  assert.deepEqual(f.reasons,['STREAM_TIMEOUT']);assert.deepEqual(f.closed,[socket]);
  t.mock.timers.tick(1000);await Promise.resolve();
  assert.equal(f.sockets.length,2);
  f.emit(f.preview());t.mock.timers.tick(44000);
  assert.equal(f.reasons.length,1);
});

test('closed and failed sockets recover immediately without duplicate reconnects',async t=>{
  const f=fixture(t);await Promise.resolve();
  const first=f.sockets[0],oldClose=first.onclose!;
  first.onerror?.call(first,{} as Event);oldClose.call(first,{} as CloseEvent);
  assert.deepEqual(f.reasons,['STREAM_DISCONNECTED']);
  t.mock.timers.tick(1000);await Promise.resolve();
  const second=f.sockets[1];second.onclose?.call(second,{} as CloseEvent);
  assert.deepEqual(f.reasons,['STREAM_DISCONNECTED','STREAM_DISCONNECTED']);
  t.mock.timers.tick(1999);await Promise.resolve();assert.equal(f.sockets.length,2);
  t.mock.timers.tick(1);await Promise.resolve();assert.equal(f.sockets.length,3);
});

test('rejected events cannot keep an unusable connection alive',async t=>{
  const f=fixture(t,false);await Promise.resolve();
  t.mock.timers.tick(30000);f.emit(f.preview());
  t.mock.timers.tick(15000);
  assert.deepEqual(f.reasons,['STREAM_TIMEOUT']);
});

test('accepted preview renews lease only until its own expiration',async t=>{
  const f=fixture(t);await Promise.resolve();
  t.mock.timers.tick(30000);
  f.emit({...f.preview(),preview:{state:'AVAILABLE',valid_until:new Date(Date.now()+5000).toISOString()}});
  t.mock.timers.tick(4999);assert.deepEqual(f.reasons,[]);
  t.mock.timers.tick(1);assert.deepEqual(f.reasons,['STREAM_TIMEOUT']);
});

test('rollover and unavailable diagnostics request recovery',async t=>{
  const f=fixture(t);await Promise.resolve();f.emit({type:'resync'});
  assert.deepEqual(f.reasons,['STREAM_RESYNC']);
  t.mock.timers.tick(1000);await Promise.resolve();
  f.emit({...f.preview(),preview:{state:'UNAVAILABLE',reason:'PREVIEW_DATA_UNAVAILABLE'}});
  assert.deepEqual(f.reasons,['STREAM_RESYNC','PREVIEW_DATA_UNAVAILABLE']);
});

test('URL timeout and late completion cannot create an abandoned socket',async t=>{
  let resolve!:(url:string)=>void;
  const f=fixture(t,true,()=>new Promise(r=>{resolve=r;}));
  t.mock.timers.tick(15000);resolve('wss://example.test/late');await Promise.resolve();
  assert.deepEqual(f.reasons,['STREAM_TIMEOUT']);assert.equal(f.sockets.length,0);
});

test('context disposal cancels retries and ignores obsolete events',async t=>{
  const f=fixture(t);await Promise.resolve();
  const oldMessage=f.sockets[0].onmessage!,oldSocket=f.sockets[0];
  f.stop();oldMessage.call(oldSocket,{data:JSON.stringify({type:'resync'})} as MessageEvent);
  t.mock.timers.tick(120000);await Promise.resolve();
  assert.deepEqual(f.reasons,[]);assert.equal(f.sockets.length,1);
});
