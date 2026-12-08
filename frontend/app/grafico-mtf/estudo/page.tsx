'use client';
import {useEffect,useRef,useState} from 'react';
import Link from 'next/link';
import {apiFetch} from '@/lib/api';
import {studyStates,studyMissing,operationText,firstCard,type StudySignal} from '@/lib/mtfStudy';
import './style.css';

type Config={enabled:boolean;contract:{eligibility:{target_pct:number;min_net_rr:number;max_stop_pct:number;zone_distance_atr_max:number}};operation_stale_seconds:number;[key:string]:unknown};
type Current={signal:StudySignal|null;live_reference?:{status:string;value:{profile_name:string;watchlist_name:string;total:number|null;gates?:{section:string;configuration:Record<string,unknown>;passed:boolean}[]}|null};operation:{state:string;checked_at:number;last_capture_at:number|null};enabled:boolean};
type Report={population_counts:{decisions:number;p1:number;p2:number;p3:number};status:string;reasons:string[]};
const fmt=(v:number|null|undefined,unit='')=>v==null?'Não disponível':`${v.toLocaleString('pt-BR',{maximumFractionDigits:3})}${unit}`;
const cards=['regime','zona','gatilho','plano','chance'] as const;
const titles={regime:'Regime',zona:'Zona 1H',gatilho:'Gatilho',plano:'Plano',chance:'Chance'};
export default function SpotStudy(){
 const [cfg,setCfg]=useState<Config|null>(null),[current,setCurrent]=useState<Current|null>(null),[report,setReport]=useState<Report|null>(null);
 const [selected,setSelected]=useState('chance'),[connected,setConnected]=useState(true),[saving,setSaving]=useState(false),[message,setMessage]=useState('');
 const [now,setNow]=useState(0);
 const seen=useRef<number|null>(null);
 useEffect(()=>{setNow(Date.now()/1000);let disposed=false;let timer:ReturnType<typeof setTimeout>;
  async function refresh(){try{
   const [boot,next,stats]=await Promise.all([apiFetch<{config:Config}>('/mtf/study/bootstrap'),apiFetch<Current>('/mtf/study/current'),apiFetch<Report>('/mtf/study/report')]);
   if(disposed)return;setCfg(boot.config);setCurrent(next);setReport(stats);setConnected(true);
   if(seen.current!==next.signal?.candle_close_at){setSelected(new URLSearchParams(window.location.search).get('detalhe')||firstCard(next.signal));seen.current=next.signal?.candle_close_at??null;}
  }catch{if(!disposed)setConnected(false);}finally{if(!disposed)timer=setTimeout(refresh,5000);}}
  void refresh();const clock=setInterval(()=>setNow(Date.now()/1000),1000);
  return()=>{disposed=true;clearTimeout(timer);clearInterval(clock);};
 // One poll loop; it never submits a study or modifies configuration.
 },[]);
 const signal=current?.signal??null;
 const expired=!signal||now-(current?.operation.last_capture_at??0)>(cfg?.operation_stale_seconds??180);
 async function toggle(){if(!cfg)return;setSaving(true);setMessage('');try{
  await apiFetch('/mtf/study/config',{method:'PUT',body:JSON.stringify({...cfg,enabled:!cfg.enabled})});
  setCfg({...cfg,enabled:!cfg.enabled});setMessage(cfg.enabled?'Coleta pausada; evidências preservadas.':'Coleta habilitada para pesquisa.');
 }catch{setMessage('Não foi possível salvar a configuração.');}finally{setSaving(false);}}
 function choose(key:string){setSelected(key);history.replaceState(null,'',`?detalhe=${key}`);}
 const values={regime:signal?.gates.regime?'✓ Permite':'! Bloqueia',zona:fmt(signal?.support?.distance_atr,' ATR'),gatilho:signal?.gates.trigger?'✓ Presente':'◷ Aguarda',plano:fmt(cfg?.contract.eligibility.target_pct,'% de alvo'),chance:'n/c'};
 return <main className="study-shell">
  <header><div><Link href="/grafico-mtf">← Gráfico MTF</Link><p className="study-eyebrow">PESQUISA · SPOT · M15 L3</p><h1>Repique em suporte</h1></div><div className="study-instrument">BTC / USDT<strong>{fmt(signal?.reference_price,' USDT')}</strong></div></header>
  <section className="study-summary" aria-live="polite"><div><span className="study-kicker">Perfil e score atuais · candles fechados</span><h2>{signal?studyStates[signal.status]??'Dados indisponíveis':'Aguardando primeira observação'}</h2><p>{signal?studyMissing[signal.first_blocker]:'Falta: coletar e avaliar um candle fechado de spot.'}</p></div><aside><strong className={!connected||expired?'study-alert':''}>{operationText(connected,expired)}</strong><span>{signal?`Observado há ${Math.max(0,Math.floor(now-(current?.operation.last_capture_at??now)))} s`:'Sem observação'}</span><span>Próximo fechamento em {Math.ceil((900-now%900)/60)} min</span><small>Ao vivo · não gera sinal</small></aside></section>
  <nav className="study-cards" aria-label="Etapas do estudo">{cards.map(key=><button key={key} aria-pressed={selected===key} onClick={()=>choose(key)}><span>{titles[key]}</span><strong>{values[key]}</strong><small>{key==='chance'?'Probabilidade não calibrada':key==='plano'?`Stop ${fmt(signal?.plan?.distance_pct,'%')} · RR ${fmt(signal?.plan?.net_rr)}`:key==='gatilho'?'Somente candle fechado':'Clique para ver o critério'}</small></button>)}</nav>
  <section className="study-live-score"><strong>Referência ativa: {current?.live_reference?.value?.watchlist_name??'M15'} L3</strong><span>Perfil {current?.live_reference?.value?.profile_name??'aguardando'} · Score {fmt(current?.live_reference?.value?.total)} · configuração e score livres para atualizar</span></section>
  <section className="study-detail"><h2>{titles[selected as keyof typeof titles]??'Dados do estudo'}</h2>
   {selected==='regime'&&<><p>Estrutura suficiente e íntegra, permitindo alta ou range.</p>{Object.entries(signal?.regimes??{}).map(([tf,r])=><p key={tf}><strong>{tf.toUpperCase()}</strong> · {r.direction==='UP'?'Alta':r.direction==='DOWN'?'Baixa':'Neutro'} · {r.classification==='RANGE'?'Range':r.classification==='MIXED'?'Estrutura mista':'Tendência'} · {r.intact?'íntegra':'rompida'}</p>)}</>}
   {selected==='zona'&&<><p>Suporte: {fmt(signal?.support?.low,' USDT')} — {fmt(signal?.support?.high,' USDT')}</p><p>Distância observada: {fmt(signal?.support?.distance_atr,' ATR')} · limite: {fmt(cfg?.contract.eligibility.zone_distance_atr_max,' ATR')}</p><p>Também exige espaço até a resistência para o alvo e sua margem.</p></>}
   {selected==='gatilho'&&<p>{signal?.gates.trigger?'Padrão de alta confirmado.':'Aguardar rejeição ou engolfo de alta no candle fechado, após a condição de zona.'}</p>}
   {selected==='plano'&&<><p>Stop estrutural: {fmt(signal?.plan?.stop,' USDT')} · alvo: {fmt(signal?.plan?.target,' USDT')}</p><p>RR líquido observado: {fmt(signal?.plan?.net_rr)} · mínimo: {fmt(cfg?.contract.eligibility.min_net_rr)}</p><p>Custos de pesquisa por lado: taxa {fmt(signal?.costs_snapshot?.value?.fee_per_side_pct,'%')} + slippage {fmt(signal?.costs_snapshot?.value?.slippage_pct,'%')}. A taxa efetiva da conta não foi verificada.</p><p>Stop e saídas são contrafactuais de pesquisa. A regra operacional do spot permanece independente.</p></>}
   {selected==='chance'&&<><p>Chance não disponível. Não há modelo e calibrador validados para o candidato spot.</p><p>Confluência: {fmt(signal?.confluence.value)} · leitura técnica, não probabilidade.</p><p>O perfil continua ativo e pode mudar. As observações são separadas por versão, sem travar a configuração.</p></>}
  </section>
  <section className="study-collection"><div><h2>Coleta e amostra</h2><p>Contextos: {fmt(report?.population_counts.p1)} · ordens hipotéticas: {fmt(report?.population_counts.p2)} · decisões completas: {fmt(report?.population_counts.p3)}</p><p>Sem autorização para enviar ordens ou promover um perfil.</p></div><button disabled={!cfg||saving} onClick={()=>void toggle()}>{saving?'Salvando…':cfg?.enabled?'Pausar coleta':'Habilitar coleta'}</button></section>
  {message&&<p role="status">{message}</p>}
  <details className="study-audit"><summary>Auditoria e evidências</summary><p>Fontes públicas Gate; horários de disponibilidade preservados. Dados ausentes não são imputados.</p><pre>{JSON.stringify({signal,live_reference:current?.live_reference,report,config:cfg},null,2)}</pre></details>
 </main>;
}
