export type StudySignal = {
  status: string; first_blocker: string; candle_close_at: number; decision_time: number;
  reference_price?: number; gates: Record<string, boolean | null>;
  absence_reasons: string[]; trigger_patterns?: string[];
  support?: {low:number;high:number;distance_atr:number}|null;
  plan?: {entry:number;stop:number;target:number;distance_pct:number;net_rr:number}|null;
  resistance?:number|null;
  chart?:{bars:{time:number;open:number;high:number;low:number;close:number}[];pivots:{time:number;price:number;kind:string}[];zones?:{type:string;low:number;high:number;touches:number;available_at:number}[];indicator_parameters?:{ema_period:number;rsi_period:number}};
  regimes?: Record<string,{direction:string;classification:string;sufficiency:string;intact:boolean}>;
  probability: {status?:string;value:number|null;absence_reason?:string;credibility_interval?:[number,number];confidence?:number;null_probability?:number;effective_n_return?:number|null;training_n?:number;validation_n?:number;validation_scope?:string;condition?:string};
  confluence: {value:number|null;coverage?:number;is_probability?:false};
  populations: {P1:boolean;P2:boolean;P3:boolean};
  spec_hash:string;run_id:string;
  costs_snapshot?:{value:{fee_per_side_pct:number|null;slippage_pct:number|null}|null};
};
export const studyStates:Record<string,string>={DATA_UNAVAILABLE:'Dados indisponíveis',REGIME_BLOCKED:'Bloqueado pelo regime',SCORE_BLOCKED:'Bloqueado pelo score',WAIT_ZONE:'Aguardando zona',WAIT_TRIGGER:'Na zona · aguardando gatilho',INVALID_PLAN:'Plano inválido',OCCUPIED:'Simulação em andamento',ELIGIBLE_SIMULATED:'Elegível (simulado) · sem autorização operacional'};
export const studyMissing:Record<string,string>={dados:'Falta: completar os dados observados, incluindo o score atual do perfil spot.',regime:'Falta: estrutura permitida e íntegra nos períodos de contexto.',score:'Falta: score atual atender ao critério do perfil.',zona:'Falta: proximidade do suporte e espaço até a resistência.',gatilho:'Falta: padrão de alta no fechamento do candle.',plano:'Falta: stop estrutural e relação retorno/risco dentro dos limites.',operacao:'Aguardar o encerramento da simulação anterior.',chance:'O cenário é elegível somente para simulação.'};
export function operationText(connected:boolean,expired:boolean){return !connected?'Falha de conexão':expired?'Dado vencido':'Sem posição real · pesquisa';}
export function firstCard(signal:StudySignal|null){const key=signal?.first_blocker;return key==='regime'?'regime':key==='zona'?'zona':key==='gatilho'?'gatilho':key==='plano'?'plano':key==='score'?'score':key==='dados'?'dados':'chance';}
export function probabilityAvailable(signal:StudySignal|null){return signal?.probability?.status==='AVAILABLE'&&signal.probability.value!=null&&Number.isFinite(signal.probability.value)&&signal.probability.value>=0&&signal.probability.value<=1;}
export function chanceReason(reason?:string){
 const reasons:Record<string,string>={
  ELIGIBLE_P2_AND_VALID_PLAN_REQUIRED:'Aguardar contexto, gatilho e plano válidos para esta estimativa.',
  PRIOR_DEVELOPMENT_ARTIFACT_REQUIRED:'Aguardar amostra e modelo disponíveis antes da observação.',
  MODEL_DIAGNOSTICS_AND_SAMPLE_REQUIRED:'A amostra ou os diagnósticos do modelo ainda não atendem aos critérios.',
  DEVELOPMENT_CALIBRATION_REQUIRED:'A calibração fora do treino ainda não atende aos critérios.',
  CURRENT_PROFILE_VERSION_REQUIRES_DEVELOPMENT:'O perfil mudou; esta versão ainda precisa de validação no desenvolvimento.',
  CURRENT_COSTS_REQUIRE_DEVELOPMENT:'Os custos mudaram; a estimativa aguarda desenvolvimento compatível.',
  CURRENT_NONDEGENERATE_NULL_REQUIRED:'O cenário nulo específico desta observação ainda não está disponível.',
  LIVE_INPUTS_CHANGED_AWAIT_CAPTURE:'A leitura atual mudou; aguardar nova avaliação compatível.',
  PREDICTION_EXPIRED:'A estimativa venceu; aguardar nova observação.',
  DECISION_INFERENCE_PENDING:'A avaliação desta observação ainda está em processamento.',
 };
 return reasons[reason??'']??'Não há modelo e calibração disponíveis para esta observação.';
}
