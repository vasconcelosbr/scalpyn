import test from 'node:test';
import assert from 'node:assert/strict';
import {withConfigValue} from './mtfSettings';
import type {MTFConfig} from '../components/mtf/types';
const base={timeframes:{structure:'4h',zone:'1h',trigger:'5m'},candle_limits:{'4h':300,'1h':400,'5m':500},
  presentation:{visible_candles:{'4h':80,'1h':90,'5m':100}},frame_atr:{'4h':'atr4','1h':'atr1','5m':'atr5'},
  indicators:{atr1:{family:'atr',enabled:true,timeframe:'1h',parameters:{period:14},sample_window:40},
    atr4:{family:'atr',enabled:true,timeframe:'4h',parameters:{period:14},sample_window:40}},
  rules:{armed:{conditions:[{left:{ref:'indicators.atr1'}}]}}} as unknown as MTFConfig;
test('stage selector provisions new timeframe dependencies without mutating explicit rule references',()=>{
 const before=structuredClone(base);
 const structure=withConfigValue(base,'timeframes.structure','1h');
 const next=withConfigValue(structure,'timeframes.zone','15m');
 assert.equal(next.timeframes?.zone,'15m');assert.equal(next.candle_limits['15m'],400);
 assert.equal(next.presentation?.visible_candles['15m'],90);
 assert.equal(next.indicators?.[next.frame_atr!['15m']!].timeframe,'15m');
 assert.deepEqual(next.indicators?.[next.frame_atr!['15m']!].parameters,{period:14});
 assert.deepEqual(next.rules,base.rules); assert.deepEqual(base,before);
 assert.deepEqual(withConfigValue(next,'timeframes.zone','15m'),next);
 const back=withConfigValue(next,'timeframes.zone','1h');
 assert.equal(back.frame_atr?.['15m'],next.frame_atr?.['15m']);
});
test('existing target settings and conflicting indicator IDs are preserved',()=>{
 const configured=withConfigValue(base,'timeframes.zone','15m');
 configured.candle_limits['15m']=600;
 const next=withConfigValue({...configured,timeframes:base.timeframes},'timeframes.zone','15m');
 assert.equal(next.candle_limits['15m'],600);
 const collision=structuredClone(base); collision.indicators!.atr_15m=structuredClone(collision.indicators!.atr1);
 const added=withConfigValue(collision,'timeframes.zone','15m');
 assert.equal(added.frame_atr?.['15m'],'atr_15m_stage');
 assert.equal(added.indicators?.atr_15m.timeframe,'1h');
});
test('asset veto selectors provision independent periods and preserve structure and BTC',()=>{
 const initial={...base,btc_trend_timeframe:'1h' as const};
 const down=withConfigValue(initial,'asset_downtrend_timeframe','15m');
 const next=withConfigValue(down,'asset_range_timeframe','1d');
 assert.equal(next.asset_downtrend_timeframe,'15m');
 assert.equal(next.asset_range_timeframe,'1d');
 assert.equal(next.btc_trend_timeframe,'1h');
 assert.deepEqual(next.timeframes,base.timeframes);
 assert.deepEqual(next.rules,base.rules);
 for(const tf of ['15m','1d'] as const){
  assert.equal(next.candle_limits[tf],base.candle_limits['4h']);
  assert.equal(next.indicators?.[next.frame_atr![tf]!].timeframe,tf);
  assert.equal(next.presentation?.visible_candles[tf],80);
 }
 const reset=withConfigValue(next,'asset_downtrend_timeframe',null);
 assert.equal(reset.asset_downtrend_timeframe,null);
 assert.equal(reset.asset_range_timeframe,'1d');
 assert.equal(initial.asset_downtrend_timeframe,undefined);
});
