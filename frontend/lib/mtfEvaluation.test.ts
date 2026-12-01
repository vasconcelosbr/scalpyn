import {test} from 'node:test';
import assert from 'node:assert/strict';
import {acceptEvaluation,currentEvaluation,type OfficialEvaluation} from './mtfEvaluation';
import type {Analysis} from '../components/mtf/types';

const sample:OfficialEvaluation={symbol:'ENA_USDT',profile_id:'profile',config_hash:'cfg',generation:2,
  state:'ready',analysis:{status:'ARMED'} as Analysis,valid_until:'2026-12-01T12:00:00Z',reason_codes:[],as_of:'now'};
test('late generations and other contexts cannot replace current official reading',()=>{
  assert.equal(acceptEvaluation(sample,{...sample,generation:1},'ENA_USDT','profile'),false);
  assert.equal(acceptEvaluation(null,sample,'OTHER_USDT','profile'),false);
  assert.equal(acceptEvaluation(null,sample,'ENA_USDT','other-profile'),false);
  assert.equal(acceptEvaluation(sample,{...sample,generation:3},'ENA_USDT','profile'),true);
});
test('approval disappears on expiry or pending/error even if a slow chart retains ARMED',()=>{
  assert.equal(currentEvaluation(sample,Date.parse(sample.valid_until!)),undefined);
  assert.equal(currentEvaluation({...sample,state:'calculating'},0),undefined);
  assert.equal(currentEvaluation({...sample,valid_until:null},0),undefined);
  assert.equal(currentEvaluation(sample,Date.parse(sample.valid_until!)-1)?.status,'ARMED');
});
