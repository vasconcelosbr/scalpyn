'use client';
import { useState } from 'react';
import type { Bootstrap, IndicatorInstance, MTFConfig, Timeframe } from './types';
import { withConfigValue } from '@/lib/mtfSettings';
import { indicatorUses } from '@/lib/mtfRuleEditor';

function PeriodList({value,onCommit}:{value:unknown;onCommit:(v:number[])=>void}) {
  const [text,setText]=useState(Array.isArray(value)?value.join(', '):'');
  return <input aria-label="Períodos" value={text} placeholder="Períodos separados por vírgula" onChange={e=>setText(e.target.value)} onBlur={()=>onCommit(text.split(',').map(v=>v.trim()===''?NaN:Number(v)))}/>;
}

export function MTFIndicatorEditor({config,catalog,onChange,selected,onSelect,disabled}:{config:MTFConfig;catalog:NonNullable<Bootstrap['catalog']>;onChange:(c:MTFConfig)=>void;selected:string;onSelect:(id:string)=>void;disabled?:boolean}) {
  const [newId,setNewId]=useState(''), [notice,setNotice]=useState('');
  const instances=config.indicators??{}, instance=instances[selected], uses=indicatorUses(config,selected);
  const write=(id:string,value:IndicatorInstance) => onChange({...config,indicators:{...instances,[id]:value}});
  const patch=(value:Partial<IndicatorInstance>) => write(selected,{...instance,...value});
  const outputs=instance?.family==='ema'?(Array.isArray(instance.parameters.periods)?instance.parameters.periods.map(p=>`ema${p}`):[]):instance?.family==='rsi'?['rsi',`rsi_${instance.parameters.period}`]:catalog.indicators[instance?.family]?.outputs??[];
  const add=(copy:boolean) => {
    const id=newId.trim();
    if(!id||id.includes('.')||instances[id]){setNotice('Informe um identificador único, sem ponto.');return;}
    if(copy&&instance)write(id,structuredClone(instance));
    else write(id,{family:'',output:'',parameters:{},timeframe:config.timeframes!.trigger,enabled:false,display:false,sample_window:NaN});
    setNewId('');setNotice('');onSelect(id);
  };
  return <fieldset className="mtf-rule-editor" disabled={disabled}><legend>Indicadores e ATR por timeframe</legend>
    <p>Editar uma instância altera todos os usos listados. Duplique para criar parâmetros independentes. Exibição no gráfico e participação nas regras são configurações separadas.</p>
    <div className="mtf-rule-toolbar"><label>Instância<select aria-label="Instância do indicador" value={selected} onChange={e=>onSelect(e.target.value)}><option value="">Selecionar indicador</option>{Object.entries(instances).map(([id,i])=><option key={id} value={id}>{id} · {i.output} · {i.timeframe.toUpperCase()}</option>)}</select></label>
      <label>Identificador novo<input value={newId} onChange={e=>setNewId(e.target.value)} placeholder="Nome único"/></label><button type="button" onClick={()=>add(false)}>Criar indicador</button><button type="button" disabled={!instance} onClick={()=>add(true)}>Duplicar indicador</button></div>
    {notice&&<p role="alert">{notice}</p>}
    {instance&&<section className="mtf-rule-condition"><h3>{selected}</h3><p className="mtf-rule-help">{uses.length?`Usado em: ${uses.join(' · ')}`:'Sem referências nas regras ou no ATR.'}</p>
      <div className="mtf-settings-grid">
        <label>Família<select value={instance.family} onChange={e=>{const family=e.target.value;patch({family,output:'',parameters:Object.fromEntries((catalog.indicators[family]?.parameters??[]).map(p=>[p,p==='periods'?[]:NaN]))});}}><option value="">Selecionar família</option>{Object.keys(catalog.indicators).map(f=><option key={f}>{f}</option>)}</select></label>
        <label>Saída<select value={instance.output} onChange={e=>patch({output:e.target.value})}><option value="">Selecionar saída</option>{instance.output&&!outputs.includes(instance.output)&&<option value={instance.output}>{instance.output} · revisar parâmetros</option>}{outputs.map(o=><option key={o}>{o}</option>)}</select></label>
        <label>Timeframe<select value={instance.timeframe} onChange={e=>patch({timeframe:e.target.value as Timeframe})}>{catalog.timeframes.map(tf=><option key={tf}>{tf}</option>)}</select><small>Prepare também histórico e ATR deste timeframe em Compartilhados.</small>{!config.frame_atr?.[instance.timeframe]&&<button type="button" onClick={()=>{const next=withConfigValue(config,'timeframes.trigger',instance.timeframe);next.timeframes={...config.timeframes!};onChange(next);}}>Preparar histórico e ATR deste timeframe</button>}</label>
        <label>Janela de cálculo (candles)<input type="number" step="1" value={Number.isFinite(instance.sample_window)?instance.sample_window:''} onChange={e=>patch({sample_window:e.target.value===''?NaN:Number(e.target.value)})}/><small>Deve atender aos períodos da família e ser menor que o histórico.</small></label>
        {(catalog.indicators[instance.family]?.parameters??[]).map(key=>{
          const meta=catalog.editor?.parameters[instance.family]?.[key], value=instance.parameters[key];
          return <label key={key}>{meta?.label??key}{key==='periods'?<PeriodList key={selected} value={value} onCommit={v=>patch({parameters:{...instance.parameters,[key]:v}})}/>:<input aria-label={meta?.label??key} type="number" step={meta?.type==='integer'?'1':'any'} value={typeof value==='number'&&Number.isFinite(value)?value:''} onChange={e=>patch({parameters:{...instance.parameters,[key]:e.target.value===''?NaN:Number(e.target.value)}})}/>}
            <small>{meta?.unit} · valor positivo; demais relações validadas pelo motor.</small></label>;
        })}
        <label className="mtf-rule-enabled"><input type="checkbox" checked={instance.enabled} disabled={instance.enabled&&uses.length>0} onChange={e=>patch({enabled:e.target.checked})}/>Ativo para cálculo</label>
        <label className="mtf-rule-enabled"><input type="checkbox" checked={instance.display} onChange={e=>patch({display:e.target.checked})}/>Exibir no gráfico</label>
      </div>
      <button type="button" disabled={uses.length>0} onClick={()=>{const next={...instances};delete next[selected];onChange({...config,indicators:next});onSelect('');}}>Remover indicador</button>
      {uses.length>0&&<small>Remova ou substitua as referências antes de desativar ou excluir.</small>}
    </section>}
    <section className="mtf-rule-group"><h3>ATR efetivo de cada timeframe</h3><div className="mtf-settings-grid">{Object.keys(config.candle_limits).map(tf=><label key={tf}>ATR · {tf.toUpperCase()}<select value={config.frame_atr?.[tf as Timeframe]??''} onChange={e=>onChange({...config,frame_atr:{...config.frame_atr,[tf]:e.target.value}})}><option value="">Selecionar ATR</option>{Object.entries(instances).filter(([,i])=>i.enabled&&i.family==='atr'&&i.timeframe===tf).map(([id])=><option key={id}>{id}</option>)}</select></label>)}</div></section>
  </fieldset>;
}
