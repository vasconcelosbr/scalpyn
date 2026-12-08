export type Timeframe = '1m' | '5m' | '15m' | '1h' | '4h' | '1d';
export type MTFStatus = 'NO_TRADE' | 'WAIT' | 'ARMED' | 'TRIGGERED';
export interface Candle { time: number; open: number; high: number; low: number; close: number; volume: number; closed: boolean }
export interface Point { time: number; value: number }
export interface Pattern { time: number; pattern: string; metrics: Record<string, number> }
export interface Pivot { time: number; price: number; label: string; kind: string; confirmed_at: number }
export interface StructureFrame {
  trend: 'UP'|'DOWN'|'RANGE'|null; pivots: Pivot[]; last_hl: Pivot|null; last_lh: Pivot|null;
  last_pivot_age_candles: number|null; atr:number|null; ema50:number|null; closed_close:number|null;
  closed_at:string|null; extension_atr:number|null; live_candle:Candle|null; live_change_pct:number|null;
}
export interface StructureContext {
  stage_timeframes?: StageTimeframes; ema_period?: number;
  source:'chart'|'observation'; as_of:string; evaluated_at:string; valid_until:string; config_hash:string;
  profile_id:string|null; frames:Record<'4h'|'1h'|'5m',StructureFrame> & Partial<Record<Timeframe,StructureFrame>>; current_price:number|null;
  current_price_source:string|null; invalidation:Pivot|null; invalidation_distance_atr:number|null;
  conflict:boolean|null; conflicts:{kind:'structure'|'flow';timeframe:Timeframe;state:string;sequence:string[];ratio:number|null}[];
  operational_effect:false;
}
export interface Zone { type: string; low: number; high: number; touches: number; available_at: number; distance_atr?: number; in_zone?: boolean; rejection?: boolean }
export interface Frame { candles: Candle[]; indicators: Record<string, Point[]>; patterns: Pattern[]; pivots: Pivot[]; patterns_removed?: [number,string][]; pivots_removed?: [number,string][]; zones?: Zone[]; warmup?: {reason: string | null}; window_start?: number; error?: string | null; stale: boolean; source: string }
export interface Plan { side: string; entry_type: string; entry: number; stop: number; tp1: number; tp2: number; rr_net: number; rr_gross: number; quantity: number; notional_usdt: number; expires_at: string; expires_after_candles: number }
export type DiagnosticState = 'PASS' | 'FAIL' | 'DISABLED' | 'UNAVAILABLE' | 'WAITING';
export interface DiagnosticWindow { start_at: number|string|null; end_at: number|string|null; candle_count: number|null; scope?:'analysis_history'|'indicator_sample' }
export interface DiagnosticInput {
  ref?: string|null; constant?: unknown; timeframe?: Timeframe|null; close_at?: number|null;
  valid_until?: number|null; configuration?: IndicatorInstance|null; window?: DiagnosticWindow|null;
  parameters?: Record<string,unknown>; method?: string;
}
export interface RuleTrace { state: DiagnosticState; check_id?: string; logic?: 'AND'|'OR'; children?: RuleTrace[] }
export interface CheckExplanation {
  version: 'mtf_check_explanation_v1'; description: string; method: string;
  parameters: Record<string,unknown>; timeframes: Timeframe[]; window?: DiagnosticWindow;
  domain?: string; operational_timeframe?: Timeframe|null;
  inputs?: {left: DiagnosticInput; right: DiagnosticInput};
  source_symbol?: string|null; source?: string|null;
  evidence?: {direction?: string|null; intact?: boolean|null; broken_at?: number|null; complete?:boolean;
    last_break?: {at:number; pivot:Pivot; close:number}|null; pivots?: Pivot[]; closed_at?: number|null;
    reference_candle?: {open_at:string; close_at:string; close:number}|null; reason?: string|null};
}
export interface DiagnosticContext {
  version: string; cutoff: number; symbol: string; mode:'CLOSED'|'PREVIEW';
  source?: string|null; config_hash?: string; observed_at?: string;
}
export interface TriggerCheck {
  id: string; label: string; actual: number | string | boolean | null;
  operator: string; expected: number | string | boolean | number[] | null; unit: string;
  role: 'required' | 'veto' | 'score' | 'context'; timeframe: Timeframe | null;
  state: DiagnosticState; gap: number | null; note: string | null;
  points?: number; maximum_points?: number;
  explanation?: CheckExplanation; rule_tree?: RuleTrace;
  left?: RuleOperand; right?: RuleOperand; configuration?: IndicatorInstance|null;
  previous?: {actual:number|string|boolean|null; expected:number|string|boolean|null; close_at:number;
    left_sample?: DiagnosticInput|null; right_sample?: DiagnosticInput|null}|null;
}
export interface TriggerDiagnostics {
  version: 'mtf_trigger_diagnostics_v1'; status: MTFStatus;
  candle_close_at_utc?: string | null; observed_at_utc?: string; config_hash?: string;
  checks: TriggerCheck[];
  explanation_context?: DiagnosticContext;
  patterns: { pattern: string; state: DiagnosticState; conditions: TriggerCheck[] }[];
}
export interface StageTimeframes { structure: Timeframe; zone: Timeframe; trigger: Timeframe }
export interface Analysis {
  stage_label?: string; stage_pending?: string; trigger_blockers?: string[];
  /** Compatibility metadata for the MTF plan; never authorizes Shadow admission. */
  simulation_ready?: boolean;
  progressive_filters?: {enabled:boolean;version:string};
  risk_audit?: {version:string; status:'PASS'|'BLOCK'|'PENDING'; checks:TriggerCheck[]; reasons:string[]};
  signal_contract?: {signal_id:string; eligible:boolean; signal_status:string; confirmed_at:string|null; expires_at:string|null; config_hash:string; audit_version:string|null};
  stage_results?: {armed:boolean;trigger:boolean};
  stage_timeframes?: StageTimeframes;
  rules_diagnostics?: TriggerCheck[];
  btc_trend_timeframe?: Timeframe;
  btc_context?: {
    version: 'mtf_btc_context_v1'; active_timeframe: Timeframe; veto_enabled: boolean; exempt: boolean;
    frames: Record<string, {trend: 'UP' | 'DOWN' | 'RANGE' | null; reason: string | null;
      pivots_used: Pivot[]; reference_candle: {open_at: string; close_at: string; close: number} | null}>;
  };
  profile_id?: string | null;
  profile_hash?: string | null; indicator_identity?: {config_hash?: string};
  entry_candidate?: EntryCandidate | null;
  pump_flow?: PumpFlowContext;
  trigger_diagnostics?: TriggerDiagnostics;
  evaluation_id?: string; symbol: string; status: MTFStatus; observed_at_utc: string; evaluated_at_utc: string;
  candle_closed_5m: string | null; candle_close_at_utc?: string; config_hash: string; mode: 'SHADOW'; operational_effect: false;
  context_4h: { trend: string; last_pivots: string[]; strength: string; last_candle_pattern: string | null };
  zone_1h: Zone | null; zones: Zone[]; trigger_5m: (Pattern & { volume_ratio: number | null; type: string }) | null;
  plan: Plan | null; score: ProfileScore;
  vetoes: string[]; explanation: string[]; unavailable_profile_indicators: string[]; spread_pct: number | null; btc_trend: string | null;
}
export interface FormingPreview {
  delivery?: 'stream'; source_event_at?: number;
  version: 'mtf_forming_preview_v1'; symbol: string; config_hash: string;
  state: 'AVAILABLE' | 'UNAVAILABLE'; reason: string | null; confirmation: 'CLOSE_ONLY'; operational_effect: false;
  observed_at_utc: string; valid_until: string; candle_open_at_utc: string | null; candle_close_at_utc: string | null;
  refresh_seconds: number; diagnostics: Pick<TriggerDiagnostics, 'checks' | 'patterns'> | null;
}
export interface ChartData { forming_preview?: FormingPreview; structure_context?: StructureContext | null; symbol: string; frames: Record<string, Frame>; analysis: Analysis; as_of: string; profile: Profile | null; indicator_config: Record<string, unknown>; cursor?: string; transport?: 'full'|'delta'; price_format?: {precision: number; min_move: number; source: string} | null }
export interface Profile { id: string; name: string; default_timeframe?: string }
export interface Watchlist { id: string; name: string; profile_id?: string }
export interface ProfileScore {
  source?: string; total: number | null; raw?: number | null; maximum?: number | null;
  components: Record<string, number>; calibrated?: false; available?: boolean; gate_passed?: boolean;
  profile_id?: string; profile_name?: string; watchlist_id?: string; decision_id?: string;
  evaluated_at?: string; valid_until?: string; matrix_hash?: string; profile_hash?: string;
  gates?: unknown[]; reasons?: string[]; breakdown?: Record<string, unknown>;
}
export interface Asset { profile_score?: ProfileScore; structure_context?: StructureContext | null; symbol: string; current_price?: number | null; price_snapshot_at?: string | null; alpha_score?: number | null; profile_id?: string; mtf?: Analysis | null }
export interface IndicatorInstance { family:string; output:string; parameters:Record<string,unknown>; timeframe:Timeframe; enabled:boolean; display:boolean; sample_window:number }
export interface RuleOperand { ref?:string; value?:number|string|boolean|number[] }
export interface RuleCondition { id:string; label:string; enabled?:boolean; left:RuleOperand; operator:string; right:RuleOperand }
export interface RuleGroup { logic:'AND'|'OR'; conditions:(RuleCondition|RuleGroup)[] }
export interface MTFConfig {
  live_processing?: {enabled:boolean;progressive_ui:boolean;reconcile_seconds:number;evaluation_poll_seconds:number;request_timeout_seconds:number;lease_seconds:number;retry_seconds:number;dispatch_batch:number;cache_seconds:number;calculation_lock_seconds:number};
  progressive_filters?: {enabled:boolean;armed_allow_empty:boolean;trigger_allow_empty:boolean}|null;
  context_audit?: {enabled:boolean; mode:'enforce'; allow_countertrend:false; require_structure_alignment:boolean; require_zone_alignment:boolean; require_structure_integrity:boolean; require_trigger_lh_break:boolean; require_stop_beyond_trigger_swing:boolean; require_stop_beyond_arming_zone:boolean; require_min_stop_atr?:boolean; require_min_reference_rr?:boolean; min_stop_atr_trigger:number; min_reference_rr_gross:number; require_positive_reference_reward_net:boolean};
  stop_sizing?: {enabled:boolean; target_pct:number; gross_rr:number};
  timeframes?: StageTimeframes | null;
  indicators?: Record<string,IndicatorInstance> | null;
  frame_atr?: Partial<Record<Timeframe,string>> | null;
  rules?: {armed:RuleGroup;trigger:RuleGroup;vetoes:(RuleCondition|RuleGroup)[];scoring:{id:string;points:number;when:RuleGroup}[]} | null;
  btc_trend_timeframe?: Timeframe;
  schema_version: string; enabled: boolean; calibrated: false; default_watchlist: string; monitored_watchlists: string[];
  asset_downtrend_timeframe?: Timeframe | null;
  asset_range_timeframe?: Timeframe | null;
  poll_seconds: number; history_page_size: number; candle_limits: Record<Timeframe, number>; stale_tf_multiplier: number;
  presentation?: Presentation;
  [key: string]: unknown;
}
export interface Presentation {
  entry_band_enabled?: boolean | null;
  fear_greed?: { enabled: boolean; refresh_seconds: number; max_age_seconds: number } | null;
  target_pct?: number;
  visible_candles: Record<Timeframe,number>; panel_heights: Record<string,number>;
  default_indicators: string[]; markers_max: number; markers_recent_signals: number;
  pivots_per_type: number; marker_min_range_atr: number; zones_per_side: number;
  removal_confirmations: number; retry_initial_seconds: number; retry_max_seconds: number;
  watchlist_poll_seconds: number; autoscale_clip_pct: number; pair_metadata_ttl_seconds: number;
  reason_labels: Record<string,string>;
}
export interface EntryCandidate {
  state: 'WAITING' | 'BLOCKED' | 'CONFIRMED' | 'UNAVAILABLE'; reason: string | null;
  timeframe: Timeframe; low: number | null; high: number | null; support_low: number | null; support_high: number | null;
  atr: number | null; proximity_atr: number; entry: number | null; evaluated_at: string; valid_until: string;
  config_hash: string; vetoes: string[]; operational_effect: false;
}
export interface Preferences { theme: 'dark' | 'light'; timezone: 'America/Sao_Paulo' | 'UTC'; sound: boolean; aligned_only: boolean;
  last_symbol?: string | null; last_watchlist?: string | null; last_timeframe?: Timeframe | null;
  enabled_indicators?: string[] | null; show_patterns?: boolean; show_pivots?: boolean; show_zones?: boolean;
  collapsed_panels?: string[]; clipped_scale?: boolean;
  show_target?: boolean;
}
export interface ConfigSchema { type?: string; $ref?: string; $defs?: Record<string, ConfigSchema>; properties?: Record<string, ConfigSchema>; anyOf?: ConfigSchema[]; items?: ConfigSchema; additionalProperties?: ConfigSchema | boolean; minimum?: number; maximum?: number; exclusiveMinimum?: number; exclusiveMaximum?: number; enum?: unknown[]; required?: string[]; minItems?: number }
export interface Bootstrap { effective_preset?: MTFConfig | null; effective_config?: MTFConfig|null; conversion_error?:string|null; catalog?: {stage_filters?:Record<"armed"|"trigger",Record<string,string>>;editor?:{contexts:Record<string,{label:string;kind:string;options?:string[]}>;parameters:Record<string,Record<string,{label:string;type:string;unit:string;exclusiveMinimum:number}>>};indicators:Record<string,{parameters:string[];outputs:string[]}>;timeframes:Timeframe[];context_fields:string[];operators:string[]}; pump_flow_preset?: Record<string, unknown>; config: MTFConfig | null; preset: MTFConfig; presentation_preset: Presentation; watchlists: Watchlist[]; profiles: Profile[]; preferences: Partial<Preferences>; inherited_atr?: { enabled?: boolean; period?: number } | null; config_schema?: ConfigSchema }
export interface HistoryItem { evaluation: Analysis; observed_at: string; shadow: { status: string; pnl_pct?: number | null; pnl_usdt?: number | null; fill?: number; ambiguous?: boolean; reason?: string } | null }
export interface MTFReport { groups: { timeframe?: Timeframe; pattern: string; config_hash: string; n: number; mean_pct: number; ambiguous: number; sample_sufficient: boolean; confidence_interval: [number,number] | null; fee_per_side_pct: number; slippage_pct: number }[]; confidence_level: number; formula: string; origin: string; method: string }
// NO_TRADE remains an engine state; it has no display tag in the MTF UI.
export const statusLabels: Record<MTFStatus, string | null> = { NO_TRADE: null, WAIT: 'AGUARDAR', ARMED: 'ARMADO', TRIGGERED: 'GATILHO' };
export const patternLabels: Record<string, string> = { ENGULF_BULL: 'Engolfo de alta', ENGULF_BEAR: 'Engolfo de baixa', PIN_BULL: 'Martelo / Pin de alta', PIN_BEAR: 'Pin de baixa', SHOOTING_STAR: 'Estrela cadente', DOJI: 'Doji', HARAMI: 'Harami', INSIDE_BAR: 'Inside Bar', MARUBOZU_BULL: 'Marubozu de alta', MARUBOZU_BEAR: 'Marubozu de baixa' };
export const patternShort: Record<string, string> = { ENGULF_BULL: 'ENG', ENGULF_BEAR: 'ENG', PIN_BULL: 'MART', PIN_BEAR: 'PIN', SHOOTING_STAR: 'EC', DOJI: 'DOJI', HARAMI: 'HAR', INSIDE_BAR: 'IB', MARUBOZU_BULL: 'MARU', MARUBOZU_BEAR: 'MARU' };
export const shadowLabels: Record<string,string> = {PENDING:'Entrada pendente',OPEN:'Em acompanhamento',TP:'Alvo',SL:'Stop',EXPIRED:'Expirado',UNRESOLVED:'Sem resolução'};
export function readingLabel(line:string) {
  line = line.replace(/^SEM TRADE:\s*/i, '');
  const labels={...patternLabels,UP:'alta',DOWN:'baixa',RANGE:'lateral'};
  return Object.entries(labels).reduce((text,[code,label])=>text.replace(new RegExp(`\\b${code}\\b`,'g'),label),line);
}
export const number = (value: number | undefined | null, digits = 5) => value == null || !Number.isFinite(value) ? '—' : value.toLocaleString('pt-BR', { maximumFractionDigits: digits });

export function mergeChart(previous: ChartData | null, incoming: ChartData): ChartData {
  if (incoming.transport !== 'delta') return incoming;
  if (!previous || previous.symbol !== incoming.symbol || previous.analysis.config_hash !== incoming.analysis.config_hash || previous.profile?.id !== incoming.profile?.id) throw new Error('Contexto incremental inválido');
  const merge = <T extends { time: number }>(old: T[], updates: T[], start?: number) =>
    [...new Map([...old, ...updates].map(p => [p.time, p])).values()].filter(p => start == null || p.time >= start).sort((a,b)=>a.time-b.time);
  const frames = { ...incoming.frames };
  for (const tf of Object.keys(frames) as Timeframe[]) {
    const f = frames[tf], old = previous.frames[tf];
    const overlays = <T extends {time:number}>(before:T[], updates:T[], removed:[number,string][], discriminator:(p:T)=>string) => {
      const key=(p:T)=>`${p.time}:${discriminator(p)}`;
      const map=new Map(before.map(p=>[key(p),p]));removed.forEach(([t,k])=>map.delete(`${t}:${k}`));updates.forEach(p=>map.set(key(p),p));
      return [...map.values()].sort((a,b)=>a.time-b.time);
    };
    frames[tf] = { ...f, zones:f.zones??old.zones, candles: merge(old.candles, f.candles, f.window_start),
      patterns:overlays(old.patterns,f.patterns,f.patterns_removed??[],p=>p.pattern),
      pivots:overlays(old.pivots,f.pivots,f.pivots_removed??[],p=>p.kind),
      indicators: Object.fromEntries(Object.entries(f.indicators).map(([k,v]) => [k, merge(old.indicators[k] ?? [], v, f.window_start)])) };
  }
  return { ...incoming, frames };
}

export function visibleMarks(frame: Frame, config: Presentation, preferences: Preferences, trigger?: Pattern | null) {
  const selected: { time: number; label: string; above: boolean; pattern: boolean }[] = [];
  const used = new Set<number>();
  const add = (p: Pattern) => {
    if (used.has(p.time) || selected.length >= config.markers_max) return;
    used.add(p.time); selected.push({time:p.time,label:patternShort[p.pattern] ?? p.pattern,
      above:p.pattern.includes('BEAR') || p.pattern==='SHOOTING_STAR',pattern:true});
  };
  if (preferences.show_patterns !== false) {
    if (trigger && frame.candles.some(c=>c.time===trigger.time)) add(trigger);
    const major = new Set(['ENGULF_BULL','ENGULF_BEAR','PIN_BULL','SHOOTING_STAR','MARUBOZU_BULL','MARUBOZU_BEAR']);
    for (const p of [...frame.patterns].reverse()) {
      if (used.size >= config.markers_recent_signals + (trigger ? 1 : 0)) break;
      if (major.has(p.pattern) && p.metrics.atr > 0 && p.metrics.range >= config.marker_min_range_atr*p.metrics.atr) add(p);
    }
  }
  if (preferences.show_pivots !== false) {
    const counts: Record<string,number> = {};
    for (const p of [...frame.pivots].reverse()) {
      if (selected.length >= config.markers_max) break;
      if ((counts[p.label] ?? 0) >= config.pivots_per_type) continue;
      counts[p.label] = (counts[p.label] ?? 0) + 1;
      selected.push({time:p.time,label:p.label,above:p.kind==='H',pattern:false});
    }
  }
  return selected.sort((a,b)=>a.time-b.time);
}

// RISK_AUDIT vetoes carry the full check id after the prefix ("RISK_AUDIT:audit:zone_alignment").
// The frozen audit checks hold the backend label, timeframe and state, so each veto names
// the check that failed instead of collapsing into a generic "(AUDIT)".
export const diagnosticTitles: Record<string,string> = {
  btc_downtrend: 'Tendência estrutural do Bitcoin',
  'rules:GATILHO': 'Condições do gatilho de entrada',
  'rules:ARMADO': 'Condições para armar a entrada',
  'audit:structure_alignment': 'Direção da estrutura principal',
  'audit:zone_alignment': 'Direção estrutural do período da zona',
  'audit:structure_integrity': 'Integridade da estrutura principal',
  'audit:zone_integrity': 'Integridade da estrutura do período da zona',
};
export const diagnosticTitle = (row: Pick<TriggerCheck,'id'|'label'>) => diagnosticTitles[row.id] ?? row.label;
export function reasonLabel(code: string, config?: Presentation, checks?: TriggerCheck[]) {
  const sep = code.indexOf(':');
  const key = sep < 0 ? code : code.slice(0, sep);
  const suffix = sep < 0 ? '' : code.slice(sep + 1);
  if (key === 'RISK_AUDIT' && suffix) {
    const title = config?.reason_labels[key] ?? 'Auditoria de risco';
    const check = checks?.find(c => c.id === suffix);
    if (!check) return `${title}: ${diagnosticTitles[suffix] ?? 'verificação'} — detalhes indisponíveis nesta avaliação`;
    const tf = check.timeframe ? ` · ${check.timeframe.toUpperCase()}` : '';
    const states: Record<DiagnosticState,string> = {PASS:'atendido',FAIL:'reprovado',UNAVAILABLE:'dado indisponível',WAITING:'aguardando',DISABLED:'desativado'};
    return `${title}: ${diagnosticTitle(check)}${tf} — ${states[check.state]}`;
  }
  const scoreReasons: Record<string,string> = {
    PROFILE_SCORE_UNAVAILABLE: 'Score do perfil indisponível: aguardando avaliação válida da Watchlist',
    PROFILE_SCORE_GATE_FAILED: 'A avaliação não atende ao critério de score configurado no perfil',
  };
  const label = config?.reason_labels[key] ?? scoreReasons[key] ?? (key === 'INVALID_PLAN' ? 'Plano inválido: entrada, stop ou risco inconsistente' : 'Condição de análise indisponível');
  return suffix ? `${label} (${suffix.toUpperCase()})` : label;
}

export interface FlowReading {
  state: string; reason?: string | null; ratio?: number | null; net_usdt?: number | null;
  coverage?: number; usable_minutes?: number; expected_minutes?: number; buy_persistence?: number | null;
  window_start?: string; window_end?: string;
}
export interface PumpFlowContext {
  config?: {asset_window?: Timeframe};
  confirmation: string; capital: Partial<Record<Timeframe, FlowReading>>; asset: Partial<FlowReading>;
  captured_at?: string; cutoff?: string; config_hash?: string; reasons?: string[];
}
export interface FlowComparison {
  status: string; minimum_sample: number;
  groups: {flow_config_hash: string; mtf_config_hash: string; cohort: string; observations: number;
    closed: number; mean_net_pct: number | null; ambiguous: number}[];
}
