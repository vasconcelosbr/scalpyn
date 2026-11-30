import test from 'node:test';
import assert from 'node:assert/strict';
import {configChanges,duplicateNode,indicatorUses,moveNode,newCondition,ruleSummary} from './mtfRuleEditor';
import {settingsDraft,settingsForSave} from './mtfSettings';
import type {Bootstrap,MTFConfig,RuleGroup} from '../components/mtf/types';

const condition={id:'original',label:'RSI',enabled:true,left:{ref:'indicators.rsi'},operator:'between',right:{value:[30,70]}};
const root:RuleGroup={logic:'AND',conditions:[condition,{logic:'OR',conditions:[{...condition,id:'second'}]}]};
test('nested edits preserve IDs and values; copies get independent IDs',()=>{
 const before=structuredClone(root),copy=duplicateNode(root) as RuleGroup;
 assert.deepEqual(root,before);assert.notEqual((copy.conditions[0] as typeof condition).id,condition.id);
 assert.deepEqual((copy.conditions[0] as typeof condition).right,condition.right);
 const moved=moveNode(root,[0],[1]);assert.equal(moved.conditions.length,1);
 assert.equal(((moved.conditions[0] as RuleGroup).conditions[1] as typeof condition).id,'original');
 assert.deepEqual(root,before);assert.equal(moveNode(root,[1],[1]),root);
 assert.match(ruleSummary(root),/ OU | E /);assert.equal(newCondition().enabled,false);
});
test('all indicator references including veto and ATR prevent removal',()=>{
 const config={rules:{armed:root,trigger:root,vetoes:[condition],scoring:[{when:root}]},frame_atr:{'1h':'rsi'}} as unknown as MTFConfig;
 const uses=indicatorUses(config,'rsi');assert(uses.some(v=>v.startsWith('ARMADO')));assert(uses.some(v=>v.startsWith('Veto')));assert(uses.includes('ATR 1H'));assert(uses.some(v=>v.startsWith('Score legado')));
 assert.deepEqual(indicatorUses(config,'unused'),[]);
});
test('visual no-op save preserves full loaded contract including legacy scores',()=>{
 const config={schema_version:'mtf_chart_v3',rules:{armed:root,trigger:root,vetoes:[],scoring:[{id:'legacy',points:7,when:root}]},presentation:{target_pct:1},force_patterns:[],rejection_patterns:[]} as unknown as MTFConfig;
 const boot={config,preset:config,presentation_preset:config.presentation} as Bootstrap;
 const before=structuredClone(config),saved=settingsForSave(settingsDraft(config,boot),config,boot);
 assert.deepEqual(saved,before);assert.deepEqual(config,before);assert.deepEqual(configChanges(before,saved),[]);
 const edited={...saved,rules:{...saved.rules!,armed:moveNode(root,[0],[1])}};
 assert.deepEqual(configChanges(saved,edited).map(c=>c.path),['rules.armed.conditions']);
});
