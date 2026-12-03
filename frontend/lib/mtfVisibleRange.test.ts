import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { IChartApi, ISeriesApi, LogicalRange } from 'lightweight-charts';
import { candleTimeRange, initialCandleRange, observeCandleRange } from './mtfVisibleRange';

const range = (from: number, to: number) => ({ from, to }) as LogicalRange;
function series(rows: { index: number; time: number }[]) {
  return { dataByIndex(index: number, direction: number) {
    const row = direction === 1 ? rows.find(r => r.index >= index) : rows.findLast(r => r.index <= index);
    return row ? { time: row.time } : null;
  } } as ISeriesApi<'Candlestick'>;
}

test('visible range tolerates empty or replaced timelines and out-of-history bounds', () => {
  const candles = series([{index:2,time:100},{index:4,time:200},{index:7,time:300}]);
  assert.deepEqual(candleTimeRange(range(-10,100),candles),{from:100,to:300});
  assert.deepEqual(candleTimeRange(range(2.5,5),candles),{from:100,to:200});
  assert.equal(candleTimeRange(range(10,20),candles),null);
  assert.equal(candleTimeRange(range(-10,0),candles),null);
  assert.equal(candleTimeRange(range(3,3),candles),null);
  assert.equal(candleTimeRange(range(0,10),series([])),null);
  assert.equal(candleTimeRange(null,candles),null);
  assert.equal(candleTimeRange(range(NaN,10),candles),null);
  assert.equal(candleTimeRange(range(0,Infinity),candles),null);
});

test('logical observer waits for all series updates and cancels work on unmount', () => {
  const originalRaf = globalThis.requestAnimationFrame, originalCancel = globalThis.cancelAnimationFrame;
  const jobs = new Map<number, FrameRequestCallback>(); let id=0;
  globalThis.requestAnimationFrame = fn => {jobs.set(++id,fn);return id;};
  globalThis.cancelAnimationFrame = key => {jobs.delete(key);};
  let listener: (() => void) | undefined;
  let current = range(0,10);
  const values: unknown[] = [];
  const scale = {
    getVisibleRange: () => {throw new Error('Value is null');},
    getVisibleLogicalRange: () => current,
    subscribeVisibleTimeRangeChange: () => {throw new Error('unsafe synchronous conversion');},
    subscribeVisibleLogicalRangeChange: (fn: () => void) => {listener=fn;},
    unsubscribeVisibleLogicalRangeChange: (fn: () => void) => {assert.equal(listener,fn);listener=undefined;},
  };
  try {
    const stop = observeCandleRange({timeScale:()=>scale} as unknown as IChartApi,series([{index:4,time:200},{index:7,time:300}]),v=>values.push(v));
    listener!();current=range(5,10);listener!();
    assert.equal(jobs.size,1);
    assert.deepEqual(values,[]);
    const callback=[...jobs.values()][0];jobs.clear();callback(0);
    assert.deepEqual(values,[{from:300,to:300}]);
    listener!();const cancelled=[...jobs.values()][0];stop();
    assert.equal(jobs.size,0);assert.equal(listener,undefined);
    cancelled(0);assert.equal(values.length,1);
  } finally {globalThis.requestAnimationFrame=originalRaf;globalThis.cancelAnimationFrame=originalCancel;}
});

test('initial framing never sends invalid bounds for missing configuration or empty candles', () => {
  assert.equal(initialCandleRange(0,120),null);
  assert.deepEqual(initialCandleRange(1,120),{from:0,to:0});
  assert.deepEqual(initialCandleRange(300,120),{from:180,to:299});
  for(const invalid of [undefined,NaN,Infinity,0,-1]) assert.deepEqual(initialCandleRange(300,invalid),{from:0,to:299});
});
