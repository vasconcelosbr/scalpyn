import type { MTFConfig, RuleCondition, RuleGroup } from '../components/mtf/types';
import { isGroup } from './mtfRuleEditor';
import { configValue, withConfigValue } from './mtfSettings';

export type Stage = 'armed' | 'trigger';
export type StageFields = Record<Stage, Record<string, string>>;
export function stageConditions(config: MTFConfig, stage: Stage): RuleCondition[] {
  const leaves = (node: RuleGroup | RuleCondition): RuleCondition[] => isGroup(node) ? node.conditions.flatMap(leaves) : [node];
  if (!config.rules) return [];
  return [...leaves(config.rules[stage]), ...(stage === 'armed' ? config.rules.vetoes.flatMap(leaves) : [])];
}

// Preserve the complete trees, indicator instances and numeric parameters.
export function disableStage(config: MTFConfig, stage: Stage, fields: StageFields): MTFConfig {
  if (config.schema_version !== 'mtf_chart_v3' || !config.rules) throw new Error('Carregue a configuração completa antes de desativar filtros.');
  let next = structuredClone(config);
  stageConditions(next, stage).forEach(condition => { condition.enabled = false; });
  Object.keys(fields[stage]).forEach(path => { next = withConfigValue(next, path, false); });
  next.progressive_filters = {enabled:true, armed_allow_empty:false, trigger_allow_empty:false,
    ...next.progressive_filters, [`${stage}_allow_empty`]:true};
  next.progressive_filters.enabled = true;
  return next;
}

export function stageSummary(config: MTFConfig, stage: Stage, fields: StageFields) {
  const conditions = stageConditions(config, stage).map(c => ({label:c.label || c.id, enabled:c.enabled}));
  const filters = Object.entries(fields[stage]).map(([path,label]) => ({label,
    enabled:configValue(config,path) === true && (!path.startsWith('context_audit.') || config.context_audit?.enabled === true)}));
  return [...conditions,...filters];
}
