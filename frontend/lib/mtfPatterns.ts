export type StudyCandle = {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
};
export type Formation = {
  id: string;
  family: string;
  direction: string;
  state: string;
  known_at: number;
  confirmed_at: number | null;
  valid_until: number;
  coverage?: string;
  conditions: Record<string, unknown>;
  missing_conditions: string[];
  events: { kind: string; at: number; price: number }[];
  geometry: {
    lines: { role: string; points: { time: number; price: number }[] }[];
  };
};
export type PatternSnapshot = {
  snapshot_id: string;
  identity: {
    symbol: string;
    timeframe: string;
    as_of: number;
    closed_at: number | null;
  };
  status: string;
  reasons: string[];
  formations: Formation[];
  freshness: { valid_until: number | null; closed_at: number | null };
  coverage: Record<string, unknown>;
  study_hash: string;
  source_hash: string;
  data_hash: string;
  similarity: {
    status: string;
    raw_n: number;
    deduplicated_n: number;
    distance: number | null;
  };
  historical_outcomes: {
    numerator: number;
    denominator: number;
    frequency: number | null;
    effective_n: number;
    class_counts: Record<string, number>;
  };
  outcome_contract: {
    target_pct: number;
    stop_pct: number;
    horizon_candles: number;
    horizon_seconds?: number | null;
  } | null;
  estimate: {
    status: string;
    probability: number | null;
    reasons: string[];
    baseline?: number;
    effective_n?: number;
    calibration_id?: string;
    uncertainty?: {
      low: number;
      high: number;
      level: number;
      method: string;
    } | null;
  };
};
export type StudyConfig = {
  enabled: boolean;
  timeframes: Record<string, { candles: number; lookback_days: number }>;
  detector: { families: string[] };
  outcome: PatternSnapshot["outcome_contract"];
  validation: Record<string, number> | null;
  processing: { poll_seconds: number; request_deadline_seconds: number };
  [key: string]: unknown;
};
export type PatternOverlay = {
  symbol: string;
  timeframe: string;
  formation: Formation;
  validUntil: number;
};
export const formationLabels: Record<string, string> = {
  structure: "Estrutura",
  range: "Range",
  channel: "Canal",
  flag: "Bandeira",
  pennant: "Flâmula",
  triangle: "Triângulo",
  wedge: "Cunha",
  double_top: "Topo duplo",
  double_bottom: "Fundo duplo",
  triple_top: "Topo triplo",
  triple_bottom: "Fundo triplo",
  head_shoulders: "Ombro-cabeça-ombro",
  inverse_head_shoulders: "OCO invertido",
};
export const studyStates: Record<string, string> = {
  READY: "Disponível",
  UNSUPPORTED_HORIZON: "Horizonte incompatível com este período",
  FORMING: "Em formação",
  CONFIRMED: "Confirmada",
  INVALIDATED: "Invalidada",
  EXPIRED: "Vencida",
  UNCALIBRATED: "Não calibrada",
  UNCONFIGURED: "Estudo não configurado",
  INSUFFICIENT_SAMPLE: "Amostra insuficiente",
  PARTIAL_COVERAGE: "Cobertura parcial",
  OUT_OF_DISTRIBUTION: "Fora da distribuição validada",
  REJECTED: "Reprovada na validação",
  APPROVED: "Modelo aprovado",
  STALE: "Dados vencidos",
  UNAVAILABLE: "Indisponível",
  CANCELLED: "Cancelado",
  PENDING: "Aguardando pesquisa",
  QUEUED: "Na fila de pesquisa",
  RUNNING: "Processando pesquisa",
};
export const studyReasons: Record<string, string> = {
  CLOSED_BREAKOUT: "Rompimento confirmado no fechamento",
  OPPOSITE_BREAKOUT: "Rompimento na direção oposta",
  INVALIDATION: "Invalidação da formação",
  BREAKOUT: "Rompimento confirmado",
  FALSE_BREAKOUT: "Falso rompimento",
  RETEST: "Reteste observado",
  PULLBACK: "Retração observada",
  HORIZON_NOT_DIVISIBLE: "Este período não permite avaliar exatamente o horizonte de uma hora. Selecione um período menor ou igual que divida uma hora.",
  RESEARCH_SERVICE_DISABLED: "Pesquisa ainda desativada no servidor.",
  RESEARCH_INFRASTRUCTURE_REQUIRED:
    "Infraestrutura de pesquisa ainda não disponível.",
  OUTCOME_CONTRACT_REQUIRED: "Defina alvo, stop e horizonte do estudo.",
  APPROVED_MODEL_REQUIRED: "Nenhum modelo aprovado para este estudo.",
  CANONICAL_FEATURES_OR_HISTORY_UNAVAILABLE:
    "Indicadores canônicos ou histórico incompletos.",
  TEMPORALLY_INDEPENDENT_EVENTS_REQUIRED:
    "Faltam ocorrências históricas independentes.",
  MODEL_NOT_VALID_AT_CUTOFF: "Modelo fora de validade para esta janela.",
  EFFECTIVE_NEIGHBORS_REQUIRED: "Amostra efetiva de semelhantes insuficiente.",
  STUDY_CHANGED: "Configuração diferente da validada.",
  STALE_CLOSED_CANDLE: "Último candle fechado está desatualizado.",
  BASELINE_IMPROVEMENT_UNPROVEN: "Ganho sobre a taxa-base não comprovado.",
  VALIDATION_POLICY_REQUIRED:
    "Defina a política de aprovação antes da calibração.",
};
export const studyReason = (s: string) => studyReasons[s] ?? s;
export function compatibleSnapshot(
  s: PatternSnapshot,
  symbol: string,
  tf: string,
) {
  return s.identity.symbol === symbol && s.identity.timeframe === tf;
}
export function currentProbability(
  s: PatternSnapshot,
  now: number,
): number | null {
  return s.estimate.status === "READY" &&
    s.freshness.valid_until != null &&
    now < s.freshness.valid_until &&
    Number.isFinite(s.estimate.probability)
    ? s.estimate.probability
    : null;
}
