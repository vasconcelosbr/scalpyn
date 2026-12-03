import assert from 'node:assert/strict';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import test from 'node:test';
import { FrozenScoreBreakdown, type FrozenScoreEvidence } from '../components/watchlist/FrozenScoreBreakdown';
import { WatchlistDecisionTable, type WatchlistDecisionItem } from '../components/watchlist/RejectedAssetTable';
import { watchlistDecisionRowKey } from './watchlistDecisionIdentity';
const evidence: FrozenScoreEvidence = {status:'COMPLETE',decision_id:'frozen',evaluated_at:'2026-11-30T18:00:00Z',matrix_hash:'original-matrix',calculation:{total:55.2,unrounded_score:55.2,earned_points:69,possible_points:125,confidence_affects_points:false,rules:[{rule_id:'rsi',category:'momentum',rule:{indicator:'rsi',operator:'between',min:40,max:60},resolved_indicator:'rsi',actual:55.2,operands:{rsi:{value:55.2,source:'gate_candles'}},possible_points:69,awarded_points:69,matched:true,status:'MATCHED'},{rule_id:'price',category:'signal',rule:{indicator:'price',operator:'>',value:10},resolved_indicator:'price',actual:null,operands:{price:null},possible_points:56,awarded_points:0,matched:false,status:'DATA_UNAVAILABLE'}]}};
test('clickable breakdown explains exact frozen arithmetic and unavailable inputs',()=>{
 const html=renderToStaticMarkup(createElement(FrozenScoreBreakdown,{score:55.2,evidence,pending:true}));
 assert.match(html,/<summary/);assert.match(html,/Score Breakdown/);assert.match(html,/69 \/ 125 × 100 = 55.2/);
 assert.match(html,/rsi: 55.2/);assert.match(html,/\[40, 60\]/);assert.match(html,/Dado indisponível/);
 assert.match(html,/price: Não disponível/);assert.match(html,/não representam uma aprovação atual/);
 assert.doesNotMatch(html,/Sem regras configuradas/);
});
test('old scores and differing totals are never silently reconstructed',()=>{
 const old=renderToStaticMarkup(createElement(FrozenScoreBreakdown,{score:55.2,evidence:{status:'NOT_RECORDED'}}));
 assert.match(old,/Composição não registrada/);assert.doesNotMatch(old,/Sem regras configuradas/);
 const different=renderToStaticMarkup(createElement(FrozenScoreBreakdown,{score:70,evidence:{...evidence,status:'TOTAL_DIFFERS'}}));
 assert.match(different,/difere do score exibido/);
});
test('frozen operands explain their own timeframe and missing source',()=>{
 const captured=structuredClone(evidence);
 captured.calculation!.rules[0].operands.rsi!.extras={timeframe:'5m',source_timestamp:'2026-11-30T17:55:00Z'};
 captured.calculation!.rules[1].operands.price={value:null,extras:{timeframe:'5m',unavailable_reason:'SOURCE_STALE'}};
 const html=renderToStaticMarkup(createElement(FrozenScoreBreakdown,{score:55.2,evidence:captured}));
 assert.match(html,/Timeframe da fonte: 5m/);
 assert.match(html,/Horário da fonte:/);
 assert.match(html,/Dados da fonte vencidos/);
 assert.match(html,/Dado indisponível/);
});
test('valid distance operands stay readable without optional producer metadata',()=>{
 const captured=structuredClone(evidence);
 captured.calculation!.rules=[{
  rule_id:'ema200',category:'market_structure',rule:{indicator:'ema200_distance_pct',operator:'>',value:0},
  resolved_indicator:'ema200_distance_pct',actual:8.9485,
  operands:{ema200_distance_pct:{value:8.9485,source:'gate_candles',status:'VALID',extras:{timeframe:'5m',source_timestamp:'2026-12-03T16:35:00Z'}}},
  possible_points:3,awarded_points:3,matched:true,status:'MATCHED',
 }];
 const html=renderToStaticMarkup(createElement(FrozenScoreBreakdown,{score:55.2,evidence:captured}));
 assert.match(html,/ema200_distance_pct: 8.9485/);
 assert.match(html,/Timeframe da fonte: 5m/);
 assert.match(html,/Pontuou/);
 assert.doesNotMatch(html,/Dado indisponível|Origem ou candle inválido/);
});
for(const status of ['approved','rejected','awaiting_data'] as const)test(`${status} shows the same captured breakdown`,()=>{
 const item:WatchlistDecisionItem={symbol:'ALGO_USDT',status,profile_id:'p',alpha_score:55.2,score_breakdown:evidence,failed_indicators:[],conditions:[],current_values:{},expected_values:{},details:{filters:[],indicators:[],conditions:[],current_values:{},expected_values:{},evaluation_trace:[]}};
 const html=renderToStaticMarkup(createElement(WatchlistDecisionTable,{items:[item],loading:false,expandedRow:watchlistDecisionRowKey(item),onExpandedRowChange:()=>{}}));
 assert.match(html,/frozen-score-breakdown/);assert.match(html,/69 \/ 125 × 100 = 55.2/);
});
