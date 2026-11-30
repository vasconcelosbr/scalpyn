'use client';
import type { Bootstrap, MTFConfig, RuleGroup, RuleOperand } from './types';
import { allGroups, duplicateNode, isGroup, moveNode, newCondition, operatorLabels, ruleSummary, type RuleNode } from '@/lib/mtfRuleEditor';

type Props = {root:RuleGroup;onChange:(root:RuleGroup)=>void;config:MTFConfig;catalog:NonNullable<Bootstrap['catalog']>;disabled?:boolean;onIndicator:(id:string)=>void;label:string;listRoot?:boolean};
export function MTFRuleEditor({root,onChange,config,catalog,disabled,onIndicator,label,listRoot}:Props) {
  const refs = [...Object.entries(config.indicators??{}).map(([id,i])=>({ref:`indicators.${id}`,label:`${id} · ${i.output} · ${i.timeframe.toUpperCase()}${i.enabled?'':' · desativado'}`})),
    ...catalog.context_fields.map(ref=>({ref,label:catalog.editor?.contexts[ref]?.label??ref}))];
  const contextTimeframe=(ref?:string)=>{const role=ref?.split('.')[0];if(role==='btc')return config.btc_trend_timeframe?.toUpperCase();if(role==='volume')return config.timeframes?.trigger.toUpperCase();if(role==='flow')return ref?.startsWith('flow.capital.')?ref.split('.')[2].toUpperCase():String((config.pump_flow as {asset_window?:string})?.asset_window??'').toUpperCase();return config.timeframes?.[role as 'structure'|'zone'|'trigger']?.toUpperCase()??'Sem série temporal própria';};
  const kind = (ref?:string) => catalog.editor?.contexts[ref??'']?.kind??'number';
  const operand = (value:RuleOperand,change:(v:RuleOperand)=>void,name:string,range=false,peer?:RuleOperand) => {
    const type=value.ref!=null?'ref':Array.isArray(value.value)?'range':typeof value.value;
    const options=catalog.editor?.contexts[peer?.ref??'']?.options;
    return <fieldset className="mtf-rule-operand"><legend>{name}</legend>
      <label>Tipo<select aria-label={`${name} · tipo`} value={range?'range':type} disabled={range} onChange={e=>change(e.target.value==='ref'?{ref:''}:{value:e.target.value==='boolean'?true:e.target.value==='number'?Number.NaN:''})}>
        {range?<option value="range">Intervalo numérico</option>:<><option value="ref">Indicador ou contexto</option><option value="number">Número</option><option value="boolean">Sim / Não</option><option value="string">Texto</option></>}
      </select></label>
      {!range&&type==='ref'?<><label>Fonte<select aria-label={`${name} · fonte`} value={value.ref} onChange={e=>change({ref:e.target.value})}><option value="">Selecionar fonte</option>{value.ref&&!refs.some(r=>r.ref===value.ref)&&<option value={value.ref}>{value.ref} · referência ausente</option>}{refs.map(r=><option key={r.ref} value={r.ref}>{r.label}</option>)}</select></label>
        {value.ref?.startsWith('indicators.')&&<button type="button" onClick={()=>onIndicator(value.ref!.slice(11))}>Editar indicador</button>}
        <small>{value.ref?.startsWith('indicators.')?`Timeframe: ${config.indicators?.[value.ref.slice(11)]?.timeframe??'ausente'}`:`Contexto: ${value.ref??''} · ${kind(value.ref)} · ${contextTimeframe(value.ref)}`}</small></>
      :range?<div className="mtf-rule-range">{[0,1].map(i=><label key={i}>{i?'Máximo':'Mínimo'}<input type="number" step="any" value={Number.isFinite((value.value as number[])?.[i])?(value.value as number[])[i]:''} onChange={e=>{const pair=Array.isArray(value.value)?[...value.value]:[NaN,NaN];pair[i]=e.target.value===''?NaN:Number(e.target.value);change({value:pair});}}/></label>)}</div>
      :type==='boolean'?<label>Valor<select value={String(value.value)} onChange={e=>change({value:e.target.value==='true'})}><option value="true">Sim</option><option value="false">Não</option></select></label>
      :type==='string'&&options?<label>Valor<select value={String(value.value)} onChange={e=>change({value:e.target.value})}><option value="">Selecionar</option>{[...new Set([...options,String(value.value??'')])].filter(Boolean).map(v=><option key={v}>{v}</option>)}</select></label>
      :<label>Valor<input type={type==='number'?'number':'text'} step="any" value={typeof value.value==='number'&&!Number.isFinite(value.value)?'':String(value.value??'')} onChange={e=>change({value:type==='number'?(e.target.value===''?NaN:Number(e.target.value)):e.target.value})}/></label>}
    </fieldset>;
  };
  const update = (path:number[],node:RuleNode) => {
    if(!path.length){onChange(node as RuleGroup);return;}
    const next=structuredClone(root);let parent=next;for(const i of path.slice(0,-1))parent=parent.conditions[i] as RuleGroup;
    parent.conditions[path.at(-1)!]=node;onChange(next);
  };
  const remove = (path:number[]) => {const next=structuredClone(root);let parent=next;for(const i of path.slice(0,-1))parent=parent.conditions[i] as RuleGroup;parent.conditions.splice(path.at(-1)!,1);onChange(next);};
  const render = (node:RuleNode,path:number[]):React.ReactNode => <section className={isGroup(node)?'mtf-rule-group':'mtf-rule-condition'} key={isGroup(node)?path.join('.'):node.id} aria-label={isGroup(node)?`${label} · grupo ${path.join('.')||'principal'}`:node.label}>
    <div className="mtf-rule-toolbar">{isGroup(node)&&listRoot&&!path.length?<strong>Lista de vetos independentes</strong>:isGroup(node)?<label>Combinação<select value={node.logic} onChange={e=>update(path,{...node,logic:e.target.value as 'AND'|'OR'})}><option value="AND">E · todas as condições</option><option value="OR">OU · alguma condição</option></select></label>:<><label className="mtf-rule-enabled"><input type="checkbox" checked={node.enabled!==false} onChange={e=>update(path,{...node,enabled:e.target.checked})}/>Ativa</label><label>Nome<input value={node.label} onChange={e=>update(path,{...node,label:e.target.value})}/></label><small>ID: {node.id}</small></>}
    {!!path.length&&<div className="mtf-rule-actions"><button type="button" onClick={()=>{const next=structuredClone(root);let parent=next;for(const i of path.slice(0,-1))parent=parent.conditions[i] as RuleGroup;parent.conditions.splice(path.at(-1)!+1,0,duplicateNode(node));onChange(next);}}>Duplicar</button>
      <button type="button" aria-label="Mover acima" disabled={path.at(-1)===0} onClick={()=>{const next=structuredClone(root);let p=next;for(const i of path.slice(0,-1))p=p.conditions[i] as RuleGroup;const i=path.at(-1)!;[p.conditions[i-1],p.conditions[i]]=[p.conditions[i],p.conditions[i-1]];onChange(next);}}>↑</button>
      <label>Mover para<select value="" onChange={e=>{if(e.target.value)onChange(moveNode(root,path,JSON.parse(e.target.value)));}}><option value="">Selecionar grupo</option>{allGroups(root).filter(g=>!(g.path.length>=path.length&&path.every((v,i)=>g.path[i]===v))).map(g=><option key={JSON.stringify(g.path)} value={JSON.stringify(g.path)}>{g.label} · final</option>)}</select></label>
      <button type="button" onClick={()=>remove(path)}>Remover</button></div>}
    </div>
    {isGroup(node)?<><p className="mtf-rule-help" hidden={listRoot&&!path.length}>{node.logic==='AND'?'Todas as condições ativas devem ser atendidas.':'Uma condição ativa atendida é suficiente.'} Dados indisponíveis em qualquer condição ativa tornam o grupo indisponível, inclusive em OU.</p>{node.conditions.map((child,i)=>render(child,[...path,i]))}
      {!node.conditions.length&&<p role="alert">Grupo vazio: adicione uma condição ou remova este grupo.</p>}
      <div className="mtf-rule-actions"><button type="button" onClick={()=>update(path,{...node,conditions:[...node.conditions,newCondition()]})}>+ Condição</button><button type="button" onClick={()=>update(path,{...node,conditions:[...node.conditions,{logic:'AND',conditions:[newCondition()]}]})}>+ Grupo E/OU</button></div></>
    :<><div className="mtf-rule-comparison">{operand(node.left,v=>update(path,{...node,left:v}),'Observado')}
      <label className="mtf-rule-operator">Operador<select value={node.operator} onChange={e=>update(path,{...node,operator:e.target.value,right:e.target.value==='between'?{value:[NaN,NaN]}:node.operator==='between'?{value:NaN}:node.right})}>{catalog.operators.map(op=><option key={op} value={op}>{operatorLabels[op]??op}</option>)}</select></label>
      {operand(node.right,v=>update(path,{...node,right:v}),'Exigido',node.operator==='between',node.left)}</div><p className="mtf-rule-summary">{ruleSummary(node)}</p>{node.operator.startsWith("crosses_")&&<small>O cruzamento compara dois candles consecutivos fechados da fonte observada. Dados ausentes mantêm a condição indisponível.</small>}</>}
  </section>;
  return <fieldset className="mtf-rule-editor" disabled={disabled}><legend>{label}</legend>{render(root,[])}</fieldset>;
}
