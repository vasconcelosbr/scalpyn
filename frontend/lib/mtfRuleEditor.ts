import type { MTFConfig, RuleCondition, RuleGroup, RuleOperand } from '../components/mtf/types';

export type RuleNode = RuleCondition | RuleGroup;
export const isGroup = (node: RuleNode): node is RuleGroup => 'logic' in node;
export const freshId = () => `rule_${crypto.randomUUID().replaceAll('-', '')}`;
export function newCondition(): RuleCondition {
  // An incomplete, disabled draft cannot silently introduce a trading criterion.
  return {id:freshId(),label:'Nova condição',enabled:false,left:{ref:''},operator:'=',right:{value:''}};
}
export function duplicateNode(node: RuleNode): RuleNode {
  return isGroup(node) ? {...node,conditions:node.conditions.map(duplicateNode)} : {...structuredClone(node),id:freshId()};
}
export function groupAt(root: RuleGroup, path: number[]): RuleGroup {
  return path.reduce((group,index) => group.conditions[index] as RuleGroup, root);
}
export function moveNode(root: RuleGroup, from: number[], toGroup: number[]): RuleGroup {
  if (!from.length || (toGroup.length >= from.length && from.every((v,i)=>toGroup[i]===v))) return root;
  const next = structuredClone(root), parent = groupAt(next,from.slice(0,-1));
  // Keep the target object before removal shifts sibling indexes.
  const target = groupAt(next,toGroup);
  const [node] = parent.conditions.splice(from.at(-1)!,1);
  target.conditions.push(node);
  return next;
}
export function allGroups(root: RuleGroup, path: number[] = []): {path:number[];label:string}[] {
  return [{path,label:path.length ? `Grupo ${path.map(v=>v+1).join('.')} · ${root.logic==='AND'?'E':'OU'}`:'Grupo principal'},
    ...root.conditions.flatMap((node,i)=>isGroup(node)?allGroups(node,[...path,i]):[])];
}
export function indicatorUses(config: MTFConfig, id: string): string[] {
  const uses: string[] = [];
  const visit = (node: RuleNode, stage: string) => {
    if (isGroup(node)) node.conditions.forEach(n=>visit(n,stage));
    else if ([node.left.ref,node.right.ref].includes(`indicators.${id}`)) uses.push(`${stage}: ${node.label}`);
  };
  if (config.rules) {
    visit(config.rules.armed,'ARMADO'); visit(config.rules.trigger,'GATILHO');
    config.rules.vetoes.forEach(n=>visit(n,'Veto'));
    config.rules.scoring.forEach(n=>visit(n.when,'Score legado (preservado)'));
  }
  Object.entries(config.frame_atr??{}).forEach(([tf,ref])=>{if(ref===id)uses.push(`ATR ${tf.toUpperCase()}`);});
  return uses;
}
export function operandText(o: RuleOperand): string {
  if (o.ref) return o.ref;
  return typeof o.value==='boolean' ? o.value?'Sim':'Não' : Array.isArray(o.value)?o.value.join(' a '):String(o.value??'Não definido');
}
export const operatorLabels: Record<string,string> = {'=':'igual a','!=':'diferente de','>':'maior que','>=':'maior ou igual a','<':'menor que','<=':'menor ou igual a',between:'entre',crosses_above:'cruza acima de',crosses_below:'cruza abaixo de'};
export function ruleSummary(node: RuleNode): string {
  return isGroup(node) ? `(${node.conditions.map(ruleSummary).join(node.logic==='AND'?' E ':' OU ')})`
    : `${node.enabled===false?'[desativada] ':''}${operandText(node.left)} ${operatorLabels[node.operator]??node.operator} ${operandText(node.right)}`;
}
export function configChanges(before: unknown, after: unknown, path=''): {path:string;before:unknown;after:unknown}[] {
  if (JSON.stringify(before)===JSON.stringify(after)) return [];
  if (before && after && typeof before==='object' && typeof after==='object' && !Array.isArray(before) && !Array.isArray(after)) {
    const a=before as Record<string,unknown>, b=after as Record<string,unknown>;
    return [...new Set([...Object.keys(a),...Object.keys(b)])].flatMap(key=>configChanges(a[key],b[key],path?`${path}.${key}`:key));
  }
  return [{path,before,after}];
}
