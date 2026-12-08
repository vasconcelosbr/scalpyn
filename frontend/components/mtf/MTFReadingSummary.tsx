'use client';
import { useEffect, useState } from 'react';
import { currentReading, pendingDependency, readingStages } from '@/lib/mtfReading';
import { CheckDetails, conditionText, diagnosticValue } from './MTFCheckDetails';
import { diagnosticTitle, reasonLabel, statusLabels, type Analysis, type ProfileScore, type StructureContext, type TriggerCheck } from './types';

const labels = {PASS:'Aprovado',FAIL:'Pendente',WAITING:'Aguardando dependência',UNAVAILABLE:'Dados indisponíveis',DISABLED:'Não exigida'};
const mark = (state: keyof typeof labels) => state === 'PASS' ? '✓' : state === 'DISABLED' ? '—' : '✕';
export function MTFReadingSummary({analysis, score, now = Date.now, compact = false}: {analysis?:Analysis|null;score?:ProfileScore;now?:()=>number;compact?:boolean}) {
  const [clock,setClock] = useState(now);
  useEffect(()=> {
    let timer:ReturnType<typeof setTimeout>|undefined;
    const tick=()=>{
      const current=now();setClock(current);
      const expiries=[analysis?.entry_candidate?.valid_until,analysis?.signal_contract?.expires_at,score?.valid_until,analysis?.score?.valid_until].map(v=>Date.parse(v??'')).filter(v=>Number.isFinite(v)&&v>current);
      if(expiries.length)timer=setTimeout(tick,Math.min(...expiries)-current+1);
    };
    tick();return()=>{if(timer)clearTimeout(timer);};
  },[analysis,score,now]);
  const stages=readingStages(analysis,clock,score);
  const live=currentReading(analysis,clock);
  const checks=live ? analysis.trigger_diagnostics!.checks : [];
  // The canonical group is the requirement. Its OR children are explanatory alternatives.
  const roots=checks.filter(c=>c.role !== 'context' && c.role !== 'score' && !c.id.startsWith('rule:'));
  const date=(v?:string|null)=>v?new Date(v).toLocaleString('pt-BR'):'Não disponível';
  const row=(c:TriggerCheck)=><li key={c.id} className={`mtf-check-line ${c.state}`}><span aria-hidden="true">{mark(c.state)}</span><div><strong>{diagnosticTitle(c)}</strong><small>{labels[c.state]}{c.timeframe?` · ${c.timeframe.toUpperCase()}`:''}</small><p>{pendingDependency(c,analysis!) ?? (c.state==='DISABLED'?'Esta condição não é exigida pela configuração.':`Observado: ${diagnosticValue(c.actual,c.unit)} · Exigido: ${conditionText(c)}`)}</p><CheckDetails row={c} checks={checks} date={date} context={analysis?.trigger_diagnostics?.explanation_context}/></div></li>;
  const badges=<div className="mtf-stage-checks">{stages.map(s=><span key={s.label} className={s.state} title={`${labels[s.state]} · ${s.reason}`}><i aria-hidden="true">{mark(s.state)}</i> {s.label}<small>{labels[s.state]}</small></span>)}</div>;
  if(compact)return <div className="mtf-reading-compact">{badges}</div>;
  return <section className="mtf-reading-summary" aria-label="Resumo da posição"><header><div><small>RESUMO DA POSIÇÃO</small>{(!live || analysis.status !== 'NO_TRADE') && <h2>{live?analysis.stage_label??statusLabels[analysis.status]:'Aguardando avaliação atual'}</h2>}</div><span>Candle fechado</span></header>{badges}<p className="mtf-muted">ARMADO e GATILHO mostram suas regras. A situação final também depende do score, dos vetos e da validade dos dados.</p>{live && <><p>{analysis.stage_pending}</p>{analysis.vetoes.length>0&&<ul className="mtf-summary-vetoes">{analysis.vetoes.map(v=><li key={v}>✕ {reasonLabel(v,undefined,analysis.risk_audit?.checks)}</li>)}</ul>}<details><summary>O que falta atender · {roots.filter(c=>!['PASS','DISABLED'].includes(c.state)).length} condições</summary><ul className="mtf-reading-checklist">{roots.filter(c=>!['PASS','DISABLED'].includes(c.state)).map(row)}</ul>{roots.every(c=>['PASS','DISABLED'].includes(c.state))&&<p>Condições registradas atendidas. Consulte a situação final acima.</p>}</details><details><summary>Condições aprovadas e não exigidas</summary><ul className="mtf-reading-checklist">{roots.filter(c=>['PASS','DISABLED'].includes(c.state)).map(row)}</ul></details></>}</section>;
}

export function MTFReadingContext({analysis,context,now=Date.now}: {analysis?:Analysis;context?:StructureContext|null;now?:()=>number}) {
  const current=!!analysis&&currentReading(analysis,now())&&context?.config_hash===analysis.config_hash&&now()<Date.parse(context.valid_until);
  return <section className="mtf-card"><div className="mtf-card-title"><strong>Contexto MTF</strong><small>Leitura estrutural</small></div><div className="mtf-panel-body">{(['structure','zone','trigger'] as const).map(stage=>{const tf=analysis?.stage_timeframes?.[stage];const f=tf&&current?context?.frames[tf]:null;return <div className="mtf-data-row" key={stage}><span>{stage==='structure'?'Estrutura':stage==='zone'?'Zona':'Gatilho'} · {tf?.toUpperCase()??'—'}</span><b className={f?.trend==='UP'?'positive':f?.trend==='DOWN'?'negative':''}>{f?.trend==='UP'?'↗ Alta':f?.trend==='DOWN'?'↘ Baixa':f?.trend==='RANGE'?'↔ Lateral':'Indisponível'}</b></div>;})}<small>Direção estrutural é contexto; aprovação das regras aparece no resumo.</small></div></section>;
}
