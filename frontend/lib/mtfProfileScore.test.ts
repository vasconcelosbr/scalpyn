import assert from 'node:assert/strict';
import test from 'node:test';
import { profileScoreValue, assetProfileScore } from './mtfProfileScore';
import type { ProfileScore, Asset } from '../components/mtf/types';
const score: ProfileScore = { source:'profile_score_v1',total:62,available:true,components:{},valid_until:'2026-11-29T18:00:00Z' };
const now = Date.parse('2026-11-29T17:59:00Z');
test('profile score is preserved including zero; missing is never legacy fallback', () => {
  assert.equal(profileScoreValue(score,now),62);
  assert.equal(profileScoreValue({...score,total:0},now),0);
  assert.equal(profileScoreValue({...score,available:false},now),null);
  assert.equal(profileScoreValue({...score,source:undefined},now),null);
  assert.equal(profileScoreValue(score,Date.parse(score.valid_until!)),null);
});
test('list uses current representative profile score instead of frozen MTF score',()=>{
  const asset={symbol:'AAVE_USDT',profile_score:score,mtf:{score:{total:0,raw:29}}} as Asset;
  assert.equal(assetProfileScore(asset),score);
  assert.equal(profileScoreValue(assetProfileScore(asset),now),62);
});
