export type StudySignal = {
  status: string; first_blocker: string; candle_close_at: number; decision_time: number;
  reference_price?: number; gates: Record<string, boolean | null>;
  absence_reasons: string[]; trigger_patterns?: string[];
  support?: {low:number;high:number;distance_atr:number}|null;
  plan?: {entry:number;stop:number;target:number;distance_pct:number;net_rr:number}|null;
  resistance?:number|null;
  chart?:{bars:{time:number;open:number;high:number;low:number;close:number}[];pivots:{time:number;price:number;kind:string}[];zones?:{type:string;low:number;high:number;touches:number;available_at:number}[];indicator_parameters?:{ema_period:number;rsi_period:number}};
  regimes?: Record<string,{direction:string;classification:string;sufficiency:string;intact:boolean}>;
  probability: {value:null;absence_reason:string};
  confluence: {value:number|null;coverage?:number;is_probability?:false};
  populations: {P1:boolean;P2:boolean;P3:boolean};
  spec_hash:string;run_id:string;
  costs_snapshot?:{value:{fee_per_side_pct:number|null;slippage_pct:number|null}|null};
};
export const studyStates:Record<string,string>={DATA_UNAVAILABLE:'Dados indisponíveis',REGIME_BLOCKED:'Bloqueado pelo regime',SCORE_BLOCKED:'Bloqueado pelo score',WAIT_ZONE:'Aguardando zona',WAIT_TRIGGER:'Na zona · aguardando gatilho',INVALID_PLAN:'Plano inválido',OCCUPIED:'Simulação em andamento',ELIGIBLE_SIMULATED:'Elegível (simulado) · sem autorização operacional'};
export const studyMissing:Record<string,string>={dados:'Falta: completar os dados observados, incluindo o score atual do perfil spot.',regime:'Falta: estrutura permitida e íntegra nos períodos de contexto.',score:'Falta: score atual atender ao critério do perfil.',zona:'Falta: proximidade do suporte e espaço até a resistência.',gatilho:'Falta: padrão de alta no fechamento do candle.',plano:'Falta: stop estrutural e relação retorno/risco dentro dos limites.',operacao:'Aguardar o encerramento da simulação anterior.',chance:'O cenário é elegível somente para simulação.'};
export function operationText(connected:boolean,expired:boolean){return !connected?'Falha de conexão':expired?'Dado vencido':'Sem posição real · pesquisa';}
export function firstCard(signal:StudySignal|null){const key=signal?.first_blocker;return key==='regime'?'regime':key==='zona'?'zona':key==='gatilho'?'gatilho':key==='plano'?'plano':key==='score'?'score':key==='dados'?'dados':'chance';}
