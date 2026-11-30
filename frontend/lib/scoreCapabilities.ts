export interface ScoreIndicator {
  id: string; label: string; kind: 'number' | 'boolean' | 'string'; category: string;
  operators: string[]; description: string; unit: string; source: string;
  timeframes: string[]; value_options: string[]; reference_windows: string[];
  calculation: {period?: number; parameters?: Record<string, unknown>};
  exhaustion_allowed: boolean;
}
export interface ScoreCapabilities {
  kind: string; schema_version: string; indicators: ScoreIndicator[];
  operators: Record<string, {value_mode: string; fields: string[]}>;
  entry_exhaustion_default: Record<string, any>; candle_features: Record<string, string>;
  [key: string]: any;
}
export function downloadScoreJson(payload: unknown, name: string) {
  const url=URL.createObjectURL(new Blob([JSON.stringify(payload,null,2)],{type:'application/json;charset=utf-8'}));
  const a=document.createElement('a'); a.href=url; a.download=name; a.click(); URL.revokeObjectURL(url);
}
export function assertScoreRule(rule: any, catalog: ScoreCapabilities) {
  const identity=(r:any)=>JSON.stringify(Object.entries(r).filter(([,v])=>v!=null).sort(([a],[b])=>a.localeCompare(b)));
  if(catalog.legacy_rules?.some((old:any)=>identity(old.rule)===identity(rule)))return;
  const spec=catalog.indicators.find(i=>i.id===rule.indicator);
  if(!spec) throw new Error(`Indicador indisponível: ${rule.indicator}`);
  if(!spec.operators.includes(rule.operator)) throw new Error(`Operador incompatível com ${rule.indicator}`);
  if(!Number.isFinite(rule.points)) throw new Error('Points deve ser numérico');
  if(rule.operator==='between' && (!Number.isFinite(rule.min)||!Number.isFinite(rule.max)||rule.min>rule.max)) throw new Error('Informe Min e Max válidos e ordenados');
  if(spec.reference_windows.length && !spec.reference_windows.includes(rule.reference_window))throw new Error('Informe a janela de referência');
  if(catalog.operators[rule.operator]?.value_mode==='value') {
    if(spec.value_options.length&&!spec.value_options.includes(rule.value))throw new Error('Valor textual inválido');
    if(spec.kind==='boolean' && typeof rule.value!=='boolean')throw new Error('Valor deve ser booleano');
    if(spec.kind==='number' && !(typeof rule.value==='number'&&Number.isFinite(rule.value)) && !catalog.indicators.some(i=>i.id===rule.value&&i.kind==='number') && !(typeof rule.value==='string'&&rule.value.trim()&&Number.isFinite(Number(rule.value))))throw new Error('Valor deve ser número ou indicador numérico');
  }
}
