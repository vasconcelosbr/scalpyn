'use client';
import {useEffect, useState} from 'react';
import {apiFetch} from '@/lib/api';
import {acceptEvaluation, currentEvaluation, type CandleData, type OfficialEvaluation} from '@/lib/mtfEvaluation';
import type {MTFConfig} from './types';

export function useMTFProgressive(cfg: MTFConfig | null, watchlist: string, symbol: string, profile: string, refresh: number) {
  const enabled = !!cfg?.live_processing?.progressive_ui && watchlist === 'l3-consolidated';
  const context = JSON.stringify([watchlist,symbol,profile,cfg,refresh]);
  const [candles,setCandles] = useState<{context:string;value:CandleData}|null>(null);
  const [official,setOfficial] = useState<{context:string;value:OfficialEvaluation}|null>(null);
  const [failure,setFailure] = useState<{context:string;value:string}|null>(null);
  const [now,setNow] = useState(Date.now);
  useEffect(()=>{
    if (!enabled || !cfg || !symbol) return;
    const controller = new AbortController();
    let evaluationTimer: ReturnType<typeof setTimeout>;
    let candleTimer: ReturnType<typeof setTimeout>;
    const signal=()=>AbortSignal.any([controller.signal,AbortSignal.timeout(cfg.live_processing!.request_timeout_seconds*1000)]);
    const query = new URLSearchParams({symbol,watchlist_id:watchlist});
    if (profile) query.set('profile_id',profile);
    let previous: OfficialEvaluation | null = null;
    const pollEvaluation = async () => {
      try {
        const value = await apiFetch<OfficialEvaluation>(`/mtf/evaluation?${query}`,{signal:signal()});
        if (!controller.signal.aborted && acceptEvaluation(previous,value,symbol,profile)) {
          previous=value;setOfficial({context,value});setFailure(null);setNow(Date.now());
        } else if (!controller.signal.aborted && value.reason_codes.includes('REFERENCE_PROFILE_CHANGED')) {
          previous=null;setOfficial(null);setFailure({context,value:'Perfil representante alterado; atualizando avaliação'});
        }
      } catch {
        if (!controller.signal.aborted) {setOfficial(null);setFailure({context,value:'Consulta da avaliação indisponível'});}
      } finally {
        if (!controller.signal.aborted) evaluationTimer=setTimeout(pollEvaluation,cfg.live_processing!.evaluation_poll_seconds*1000);
      }
    };
    const pollCandles = async () => {
      try {
        const value=await apiFetch<CandleData>(`/mtf/chart/candles?${query}`,{signal:signal()});
        if (!controller.signal.aborted && value.symbol===symbol && (!profile || value.profile?.id===profile)) setCandles({context,value});
      } catch { /* Evaluation delivery remains independent of market transport. */ }
      finally {if(!controller.signal.aborted) candleTimer=setTimeout(pollCandles,cfg.poll_seconds*1000);}
    };
    void pollEvaluation(); void pollCandles();
    return ()=>{controller.abort();clearTimeout(evaluationTimer);clearTimeout(candleTimer);};
  },[enabled,context,cfg,watchlist,symbol,profile]);
  const value=official?.context===context?official.value:null;
  useEffect(()=>{
    const expires=Date.parse(value?.valid_until ?? '');
    if(!Number.isFinite(expires)) return;
    const timer=setTimeout(()=>setNow(Date.now()),Math.max(0,expires-Date.now()));
    return ()=>clearTimeout(timer);
  },[value]);
  return {enabled,candles:candles?.context===context && (!value || candles.value.config_hash===value.config_hash)?candles.value:null,
    analysis:currentEvaluation(value,now),evaluation:value,
    state:value?.analysis && !currentEvaluation(value,now)?'expired' as const:value?.state??'pending',
    error:failure?.context===context?failure.value:null};
}
