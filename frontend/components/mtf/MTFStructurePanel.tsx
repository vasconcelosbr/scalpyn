'use client';
import {useEffect,useState} from 'react';
import {currentStructure,structurePresentation,structureTooltip,signed,conflictText} from '@/lib/mtfStructure';
import {number,type Analysis,type StructureContext} from './types';

function useStructure(value:StructureContext|null|undefined,analysis:Analysis|undefined|null) {
  const [now,setNow]=useState(()=>Date.now());
  useEffect(()=>{
    setNow(Date.now());
    const expires=Date.parse(value?.valid_until??'');
    if(!Number.isFinite(expires)||expires<=Date.now())return;
    const timer=setTimeout(()=>setNow(Date.now()),expires-Date.now());return()=>clearTimeout(timer);
  },[value]);
  return currentStructure(value,analysis,now);
}
function Conflict({context,compact=false}:{context:StructureContext|null;compact?:boolean}) {
  return context?.conflict?<span className="mtf-conflict" tabIndex={0} title={conflictText(context)} aria-label={`Conflito MTF. ${conflictText(context)}`}>{compact?'⚠':'⚠ Conflito MTF'}<span role="tooltip">{conflictText(context)}</span></span>:null;
}
const structureTimeframe=(analysis?:Analysis|null,context?:StructureContext|null)=>context?.stage_timeframes?.structure??analysis?.stage_timeframes?.structure??'4h';
const directionOf=(analysis?:Analysis|null,context?:StructureContext|null)=>context?context.frames[structureTimeframe(analysis,context)]?.trend:analysis?.context_4h.last_pivots?.length?analysis.context_4h.trend:null;
const sequenceOf=(analysis?:Analysis|null,context?:StructureContext|null)=>{
  const tf=structureTimeframe(analysis,context), points=context?.frames[tf]?.pivots;
  if(points?.length)return points.map(p=>p.label);
  return tf===(analysis?.stage_timeframes?.structure??'4h')?analysis?.context_4h.last_pivots??[]:[];
};
const tone=(analysis?:Analysis|null,context?:StructureContext|null)=>context?.conflict===true?'mtf-structure-conflicted':context?.conflict===false?analysis?.context_4h.trend==='UP'?'positive':analysis?.context_4h.trend==='DOWN'?'negative':'':'';

export function MTFStructureCompact({analysis,context:value}:{analysis?:Analysis|null;context?:StructureContext|null}) {
  const context=useStructure(value,analysis);
  const tf=structureTimeframe(analysis,context), display=structurePresentation(directionOf(analysis,context),sequenceOf(analysis,context),tf);
  return <span className="mtf-structure-compact"><span tabIndex={0} title={display.explanation} aria-label={`${display.label}. ${display.explanation}`} className={tone(analysis,context)}>{display.label}{display.mixed?` · ${tf.toUpperCase()}`:''}</span><small title={`Extensão do fechamento ${tf} em relação à EMA${context?.ema_period ?? 50}`}>{signed(context?.frames[tf]?.extension_atr)} ATR</small><Conflict context={context} compact/></span>;
}

export function MTFStructurePanel({analysis,context:value,variant='card',precision,timezone='UTC'}:{analysis?:Analysis;context?:StructureContext|null;variant?:'header'|'card';precision?:number;timezone?:string}) {
  const context=useStructure(value,analysis),frame=context?.frames[structureTimeframe(analysis,context)];
  const structureTf=structureTimeframe(analysis,context).toUpperCase(), emaPeriod=context?.ema_period ?? 50;
  const direction=directionOf(analysis,context);
  const sequence=sequenceOf(analysis,context), display=structurePresentation(direction,sequence,structureTf);
  const change=frame?.live_change_pct;
  const against=change!=null&&((direction==='UP'&&change<0)||(direction==='DOWN'&&change>0));
  const price=(v?:number|null)=>v==null?'—':precision==null?v.toLocaleString('pt-BR',{maximumSignificantDigits:16}):number(v,precision);
  const date=(v:string)=>new Date(v).toLocaleString('pt-BR',{timeZone:timezone});
  return <section className={`mtf-structure-panel ${variant}`} aria-label="Estrutura, estado e conflito MTF">
    <div className="mtf-structure-title"><span title={display.explanation} tabIndex={0}>Estrutura {structureTf}</span><strong className={tone(analysis,context)}>{display.label}</strong><Conflict context={context}/>{context?.conflict==null&&<small className="mtf-structure-note">Conflito: indisponível</small>}</div>
    <p className="mtf-structure-sequence" title={display.explanation}>{sequence.length?sequence.slice(-4).join('·'):'Pivôs indisponíveis'}</p>
    {display.mixed&&<p className="mtf-structure-note">{display.explanation}</p>}
    <div className="mtf-structure-metrics">
      <div><span>Idade do último pivô</span><b>{frame?.last_pivot_age_candles==null?'—':`Confirmado há ${frame.last_pivot_age_candles} candles ${structureTf}`}</b></div>
      <div><span>Invalidação estrutural {context?.invalidation?.label??''}</span><b>{price(context?.invalidation?.price)}</b><small>Preço − nível: {signed(context?.invalidation_distance_atr)} ATR</small></div>
      <div><span>Extensão · candle fechado</span><b>{frame?.extension_atr==null?'—':`${signed(frame.extension_atr)} ATR da EMA${emaPeriod}`}</b><small>Sem classificação de extensão</small></div>
    </div>
    <p className={`mtf-structure-live ${against?'against':''}`}>{change==null?`Candle ${structureTf} em formação: indisponível`:`${against?`Candle ${structureTf} em formação contra a estrutura`:`Candle ${structureTf} em formação`}: ${signed(change,2)}%`} <small>em formação · não gera sinal</small></p>
    <div className="mtf-structure-lower">{([context?.stage_timeframes?.zone??analysis?.stage_timeframes?.zone ?? '1h',context?.stage_timeframes?.trigger??analysis?.stage_timeframes?.trigger ?? '5m'] as const).filter((tf,i,all)=>all.indexOf(tf)===i).map(tf=>{const f=context?.frames[tf], lower=structurePresentation(f?.trend,f?.pivots.map(p=>p.label)??[],tf);return <span key={tf} title={lower.explanation}>Estrutura {tf.toUpperCase()}: <b>{lower.label}</b></span>;})}</div>
    <p className="mtf-structure-note">{structureTooltip} {context?`Leitura ${date(context.as_of)}. `:''}Invalidação estrutural é uma referência visual; o stop do plano permanece separado.</p>
  </section>;
}
