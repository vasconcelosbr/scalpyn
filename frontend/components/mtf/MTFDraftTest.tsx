'use client';
import { useState } from 'react';
import { apiFetch } from '@/lib/api';
import type { Analysis, Bootstrap, MTFConfig } from './types';
import { statusLabels } from './types';
import { CheckDetails, diagnosticValue } from './MTFCheckDetails';

export function MTFDraftTest({config,boot,disabled}:{config:MTFConfig;boot:Bootstrap;disabled?:boolean}) {
  const [watchlist,setWatchlist]=useState(config.default_watchlist), [symbol,setSymbol]=useState('');
  const [assets,setAssets]=useState<{symbol:string}[]>([]), [busy,setBusy]=useState(false), [error,setError]=useState('');
  const [result,setResult]=useState<{analysis:Analysis;as_of:string;fingerprint:string}|null>(null);
  const fingerprint=JSON.stringify({config,watchlist,symbol});
  const load=async()=>{setBusy(true);setError('');try{const data=await apiFetch<{items:{symbol:string}[]}>(`/mtf/watchlist?watchlist_id=${encodeURIComponent(watchlist)}`);setAssets(data.items);setSymbol(data.items.some(i=>i.symbol===symbol)?symbol:data.items[0]?.symbol??'');}catch(e){setError(String(e));}finally{setBusy(false);}};
  const test=async()=>{setBusy(true);setError('');setResult(null);try{const data=await apiFetch<{analysis:Analysis;as_of:string}>('/mtf/config/evaluate',{method:'POST',body:JSON.stringify({config,watchlist_id:watchlist,symbol})});setResult({...data,fingerprint});}catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy(false);}};
  const checks=result?.analysis.trigger_diagnostics?.checks??result?.analysis.rules_diagnostics??[];
  return <section className="mtf-settings-section mtf-draft-test"><h3>Testar rascunho no ativo</h3><p>Consulta manual de candles fechados no motor MTF. Não salva configuração, avaliação, sinal ou operação. Score e vetos continuam sendo apresentados pelo mesmo motor.</p>
    <fieldset disabled={disabled||busy} className="mtf-rule-toolbar"><label>Watchlist do teste<select value={watchlist} onChange={e=>{setWatchlist(e.target.value);setAssets([]);setSymbol('');setResult(null);}}>{boot.watchlists.map(w=><option key={w.id} value={w.id}>{w.name}</option>)}</select></label><button type="button" onClick={load}>Carregar ativos</button>
      <label>Ativo do teste<select value={symbol} onChange={e=>setSymbol(e.target.value)}><option value="">Selecionar ativo</option>{assets.map(a=><option key={a.symbol}>{a.symbol}</option>)}</select></label><button type="button" disabled={!symbol} onClick={test}>Testar sem salvar</button></fieldset>
    {busy&&<p role="status">Consultando dados e avaliando rascunho…</p>}{error&&<p role="alert" className="mtf-field-error">{error}</p>}
    {result&&<div className="mtf-draft-result" aria-live="polite"><p>{result.analysis.stage_label}{result.analysis.stage_pending ? ` · ${result.analysis.stage_pending}` : ""}</p><h4>Resultado do rascunho · {result.analysis.symbol}{statusLabels[result.analysis.status] ? ` · ${statusLabels[result.analysis.status]}` : ''}</h4><p>{new Date(result.as_of).toLocaleString('pt-BR')} · Candles fechados · Sem publicação</p>{fingerprint!==result.fingerprint&&<p role="alert">Rascunho alterado após o teste. Teste novamente antes de usar este resultado.</p>}
      {checks.map((row,i)=><section key={`${row.id}-${i}`} className="mtf-rule-condition"><strong>{row.label} · {row.state}</strong><p>Observado: {diagnosticValue(row.actual,row.unit)} · Exigido: {row.operator} {Array.isArray(row.expected)?row.expected.join(' a '):diagnosticValue(row.expected,row.unit)} · {row.timeframe?.toUpperCase()??'Sem timeframe próprio'}</p><CheckDetails row={row} checks={checks} date={v=>v==null?'Não disponível':new Date(typeof v==='number'?v*1000:v).toLocaleString('pt-BR')} context={result.analysis.trigger_diagnostics?.explanation_context}/></section>)}
    </div>}
  </section>;
}
