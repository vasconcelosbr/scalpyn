import {test} from 'node:test';
import assert from 'node:assert/strict';
import {operationText,studyStates,firstCard} from './mtfStudy';
test('operational faults do not wait for a new candle',()=>{assert.equal(operationText(false,false),'Falha de conexão');assert.equal(operationText(true,true),'Dado vencido');});
test('eligibility explicitly remains simulation',()=>{assert.match(studyStates.ELIGIBLE_SIMULATED,/simulado/);assert.match(studyStates.ELIGIBLE_SIMULATED,/sem autorização operacional/);});
test('missing signal selects probability limitations',()=>{assert.equal(firstCard(null),'chance');});
