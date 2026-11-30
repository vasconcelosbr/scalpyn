'use client';
import type { MTFConfig } from './types';
import { disableStage, stageSummary, type StageFields } from '../../lib/mtfProgressiveFilters';
import { configValue, withConfigValue } from '../../lib/mtfSettings';

export function MTFProgressiveFilters({config, fields, disabled, onChange, undo, onUndoChange}: {
  config:MTFConfig; fields:StageFields; disabled:boolean; onChange:(config:MTFConfig)=>void;
  undo:MTFConfig|null; onUndoChange:(config:MTFConfig|null)=>void;
}) {
  return <section className="mtf-settings-section" aria-label="Desativação em lote">
    <h3>Ajuste gradual de ARMADO e GATILHO</h3>
    <p>Desative as exigências estratégicas da etapa e reative cada condição no editor visual. Parâmetros e grupos E/OU são preservados. As alterações só serão aplicadas após validar, revisar e salvar.</p>
    <p>Universo do Consolidado: aprovados no M5. Sem filtros de ARMADO, podem ficar armados; sem filtros de GATILHO, armados podem avançar para gatilho. Dados válidos e score aprovado no perfil continuam obrigatórios. O Shadow valida sua própria cotação, indicadores e plano de saída. Afeta o gráfico, o Consolidado e novas simulações Shadow; não autoriza ordens reais.</p>
    <div className="mtf-settings-grid">{(['armed','trigger'] as const).map(stage=>{
      const title=stage==='armed'?'ARMADO':'GATILHO';
      const summary=stageSummary(config,stage,fields);
      return <div className="mtf-setting" key={stage}>
        <h4>{title}</h4><p>{summary.filter(s=>s.enabled).length} de {summary.length} exigências estratégicas ativas</p>
        <button type="button" className="mtf-settings-json" disabled={disabled} onClick={()=>{onUndoChange(structuredClone(config));onChange(disableStage(config,stage,fields));}}>Desativar todos os filtros de {title}</button>
        <details><summary>Exigências incluídas e reativação individual</summary>
          <ul>{stageSummary(config,stage,fields).map((item,i)=><li key={i}>{item.enabled?'Ativo':'Desativado'} · {item.label}</li>)}</ul>
          <p>Reative as condições nos grupos de {title}{stage==='armed'?' e nos Vetos personalizados':''}. Os filtros adicionais podem ser reativados abaixo.</p>
          {Object.entries(fields[stage]).map(([path,label])=><label key={path} className="mtf-progressive-toggle"><input type="checkbox" disabled={disabled} checked={configValue(config,path)===true} onChange={e=>onChange(withConfigValue(config,path,e.target.checked))}/>{label}{path.startsWith('context_audit.')&&!config.context_audit?.enabled?' · auditoria desativada':''}</label>)}
        </details>
      </div>;
    })}</div>
    {undo&&<button type="button" className="mtf-settings-json" disabled={disabled} onClick={()=>{onChange(undo);onUndoChange(null);}}>Desfazer última desativação e restaurar o rascunho anterior</button>}
    {config.progressive_filters?.enabled&&<p role="status">Ajuste gradual configurado. Reativar uma condição volta a restringir sua etapa. Sem dados: aguardando dados. Armado sem plano MTF: Plano MTF pendente. ARMADO e GATILHO seguem o fluxo normal do Shadow, sujeito às suas próprias validações e à ausência de operação já aberta.</p>}
  </section>;
}
