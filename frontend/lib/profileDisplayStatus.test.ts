import assert from 'node:assert/strict';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import test from 'node:test';
import { WatchlistDecisionTable, type WatchlistDecisionItem } from '../components/watchlist/RejectedAssetTable';
import { watchlistDecisionRowKey } from './watchlistDecisionIdentity';
import { classifySkip, inputReasonLabel } from '../components/watchlist/EvaluationTraceBreakdown';

function item(status: WatchlistDecisionItem['status']): WatchlistDecisionItem {
  return { symbol:'BTC_USDT',status,stage:'L3',profile_id:'profile',data_reasons:['FEATURE_TTL_EXPIRED'],
    failed_indicators:[],conditions:[],current_values:{},expected_values:{},
    details:{filters:[],indicators:[],conditions:[],current_values:{},expected_values:{},evaluation_trace:[]} };
}
function render(value: WatchlistDecisionItem) {
  return renderToStaticMarkup(createElement(WatchlistDecisionTable, {items:[value],loading:false,
    expandedRow:watchlistDecisionRowKey(value),onExpandedRowChange:()=>{}}));
}
test('stale data renders its own state and is not counted as a rejection',()=>{
  const html=render(item('awaiting_data'));
  assert.match(html,/Aguardando dados/);
  assert.match(html,/A entrada permanece sem autorização/);
  assert.match(html,/Leitura do indicador desatualizada/);
  assert.match(html,/Rejected<\/div><div[^>]*>0<\/div>/);
  assert.doesNotMatch(html,/Sem autorização de entrada confirmada/);
});

test('awaiting evaluation keeps individual fresh expired missing and skipped reasons',()=>{
  const value=item('awaiting_data');
  value.details.evaluation_trace=[
    {type:'block_rule',indicator:'rsi',condition:'rsi >= 90',current_value:95,status:'FAIL',outcome:'TRIPPED'},
    {type:'block_rule',indicator:'rvol_strict',condition:'rvol_strict < 0.5',current_value:null,status:'SKIPPED',reason:'BLOCK_RULE_SHORT_CIRCUIT',outcome:'SKIPPED'},
    {type:'filter',indicator:'adx',condition:'adx >= 22',current_value:25,status:'SKIPPED',reason:'FEATURE_TTL_EXPIRED'},
    {type:'signal',indicator:'ema',condition:'ema > 0',current_value:null,status:'SKIPPED',reason:'FEATURE_IDENTITY_NOT_AVAILABLE'},
  ];
  const html=render(value);
  assert.match(html,/Aguardando dados/);assert.match(html,/A entrada permanece sem autorização/);
  assert.match(html,/TRIPPED/);assert.match(html,/PULADO/);
  assert.match(html,/DADOS VENCIDOS/);assert.match(html,/SEM DADOS/);
  assert.match(html,/Leitura vencida para a validade configurada desta regra/);
  assert.match(html,/Indicador indisponível com a origem e os parâmetros exigidos/);
  assert.doesNotMatch(html,/Avaliação indisponível; consulte as condições/);
  assert.equal(classifySkip({status:'PASS',current_value:25}),null);
  assert.equal(classifySkip({status:'SKIPPED',reason:'FEATURE_AGE_UNKNOWN'})?.label,'SEM DADOS');
  assert.match(inputReasonLabel('NEW_SOURCE_REASON'),/NEW_SOURCE_REASON/);
});
test('profile rejection does not invent a global flow restriction',()=>{
  const html=render(item('rejected'));
  assert.doesNotMatch(html,/Aguardando dados de fluxo atualizados|Sem autorização de entrada confirmada/);
  assert.match(html,/Rejected<\/div><div[^>]*>1<\/div>/);
});


test('skipped block predicates stay visible with thresholds and no missing-data claim',()=>{
  const value=item('rejected');
  value.details.evaluation_trace=[
    {type:'block_rule',indicator:'rvol_strict',condition:'rvol_strict < 0.5',expected:'0.5',current_value:null,status:'SKIPPED',reason:'BLOCK_RULE_SHORT_CIRCUIT',outcome:'SKIPPED'},
    {type:'block_rule',indicator:'bb_upper_distance_pct',condition:'bb_upper_distance_pct > -1',expected:'-1',current_value:null,status:'SKIPPED',reason:'BLOCK_RULE_SHORT_CIRCUIT',outcome:'SKIPPED'},
    {type:'block_rule',indicator:'di_trend',condition:'di_trend is_false False',expected:'False',current_value:null,status:'SKIPPED',reason:'NOT_NEEDED_FOR_BOOLEAN_RESULT',outcome:'SKIPPED'},
  ];
  const html=render(value);
  assert.match(html,/rvol_strict/);assert.match(html,/bb_upper_distance_pct/);
  assert.match(html,/PULADO/);assert.match(html,/bloqueio já definido anteriormente/);
  assert.match(html,/resultado do grupo já definido/);
  assert.match(html,/>0.5<\/span>/);assert.match(html,/>-1<\/span>/);
  assert.doesNotMatch(html,/SEM DADOS|TRIPPED|condição não disparou/);
});
