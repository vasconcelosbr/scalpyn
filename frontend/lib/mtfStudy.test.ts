import {test} from 'node:test';
import assert from 'node:assert/strict';
import {operationText,studyStates,firstCard,probabilityAvailable,chanceReason,type StudySignal} from './mtfStudy';
test('operational faults do not wait for a new candle',()=>{assert.equal(operationText(false,false),'Falha de conexão');assert.equal(operationText(true,true),'Dado vencido');});
test('eligibility explicitly remains simulation',()=>{assert.match(studyStates.ELIGIBLE_SIMULATED,/simulado/);assert.match(studyStates.ELIGIBLE_SIMULATED,/sem autorização operacional/);});
test('missing signal selects probability limitations',()=>{assert.equal(firstCard(null),'chance');});
test('probability needs explicit availability, and zero is a value',()=>{
 const signal={probability:{status:'AVAILABLE',value:0}} as StudySignal;
 assert.equal(probabilityAvailable(signal),true);
 signal.probability.status='UNAVAILABLE';assert.equal(probabilityAvailable(signal),false);
 signal.probability={status:'AVAILABLE',value:NaN};assert.equal(probabilityAvailable(signal),false);
});
test('all first blockers select market-language details',()=>{
 for(const key of ['regime','zona','gatilho','plano','score','dados']){
  assert.equal(firstCard({first_blocker:key} as StudySignal),key);
 }
 assert.match(chanceReason('CURRENT_PROFILE_VERSION_REQUIRES_DEVELOPMENT'),/perfil mudou/);
});
