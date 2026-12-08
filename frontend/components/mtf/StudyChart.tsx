'use client';
import {useEffect,useRef,useState} from 'react';
import {createChart,CandlestickSeries,LineSeries,ColorType,createSeriesMarkers,type UTCTimestamp} from 'lightweight-charts';
import type {StudySignal} from '@/lib/mtfStudy';
import {ZonePrimitive} from './ZonePrimitive';

export default function StudyChart({signal}:{signal:StudySignal|null}){
 const host=useRef<HTMLDivElement>(null);const [analyst,setAnalyst]=useState(false);
 // Stable serialized market payload avoids rebuilding on the live score poll.
 const payload=JSON.stringify({chart:signal?.chart,support:signal?.support,resistance:signal?.resistance,plan:signal?.plan});
 useEffect(()=>{
  if(!host.current)return;const data=JSON.parse(payload) as Pick<StudySignal,'chart'|'support'|'resistance'|'plan'>;
  const bars=data.chart?.bars??[];if(!bars.length)return;
  const chart=createChart(host.current,{autoSize:true,height:analyst?430:330,layout:{background:{type:ColorType.Solid,color:'#0b111b'},textColor:'#aab8cb'},grid:{vertLines:{color:'#162332'},horzLines:{color:'#162332'}},timeScale:{timeVisible:true}});
  const candles=chart.addSeries(CandlestickSeries,{upColor:'#5ec5a2',downColor:'#e78c8c',borderVisible:false,wickUpColor:'#5ec5a2',wickDownColor:'#e78c8c'});
  candles.setData(bars.map(b=>({...b,time:b.time as UTCTimestamp})));
  candles.attachPrimitive(new ZonePrimitive(data.chart?.zones??[],v=>v.toLocaleString('pt-BR',{maximumFractionDigits:2})));
  for(const [title,value,color] of [['Suporte inferior',data.support?.low,'#5ec5a2'],['Suporte superior',data.support?.high,'#5ec5a2'],['Resistência',data.resistance,'#e3ba79'],['Entrada hipotética',data.plan?.entry,'#aab8cb'],['Stop hipotético',data.plan?.stop,'#e78c8c'],['Alvo hipotético',data.plan?.target,'#7baedb']] as const){if(value!=null)candles.createPriceLine({price:value,color,lineWidth:1,lineStyle:2,axisLabelVisible:true,title});}
  if(analyst){
   for(const [period,color] of [[data.chart?.indicator_parameters?.ema_period??21,'#e3ba79'],[50,'#7baedb']] as const){let ema=bars[0].close;const series=chart.addSeries(LineSeries,{color,lineWidth:1,title:`EMA ${period}`,priceLineVisible:false});series.setData(bars.map(b=>{ema+=2/(period+1)*(b.close-ema);return {time:b.time as UTCTimestamp,value:ema};}));}
   const markers=(data.chart?.pivots??[]).filter(p=>bars.some(b=>b.time===p.time)).map(p=>({time:p.time as UTCTimestamp,position:p.kind==='H'?'aboveBar' as const:'belowBar' as const,shape:'circle' as const,color:'#8aa4bb',text:p.kind==='H'?'Topo confirmado':'Fundo confirmado'}));
   createSeriesMarkers(candles,markers);
   const n=data.chart?.indicator_parameters?.rsi_period??14;
   const oscillator=chart.addSeries(LineSeries,{color:'#bc9cdb',lineWidth:1,title:`RSI ${n}`,priceLineVisible:false},1);let gain=0,loss=0;
   const rsi:{time:UTCTimestamp;value:number}[]=[];
   for(let i=1;i<bars.length;i++){const d=bars[i].close-bars[i-1].close;if(i<=n){gain+=Math.max(d,0)/n;loss+=Math.max(-d,0)/n;}else{gain=(gain*(n-1)+Math.max(d,0))/n;loss=(loss*(n-1)+Math.max(-d,0))/n;}if(i>=n&&gain+loss>0)rsi.push({time:bars[i].time as UTCTimestamp,value:100*gain/(gain+loss)});}
   oscillator.setData(rsi);
  }
  chart.timeScale().fitContent();return()=>chart.remove();
 },[payload,analyst]);
 return <section className="study-chart"><div className="study-chart-heading"><h2>Preço e plano simulado</h2><button aria-pressed={analyst} onClick={()=>setAnalyst(v=>!v)}>{analyst?'Voltar ao executivo':'Analista: EMAs, RSI e pivôs'}</button></div><div ref={host} role="img" aria-label="Candles spot fechados com suporte, resistência e plano hipotético"/>{!signal?.chart?.bars.length&&<p>Gráfico aguardando candles observados.</p>}<p>Somente candles fechados. As linhas de risco não enviam ordens.</p></section>;
}
