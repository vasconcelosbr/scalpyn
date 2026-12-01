import type { Analysis, ChartData } from '../components/mtf/types';

export type CandleData = Omit<ChartData, 'analysis'> & {config_hash: string};
export interface OfficialEvaluation {
  symbol: string; profile_id: string | null; config_hash: string; generation: number | null;
  analysis: Analysis | null; valid_until: string | null;
  state: 'pending'|'calculating'|'source_unavailable'|'expired'|'condition_not_met'|'ready'|'removed';
  reason_codes: string[]; as_of: string;
}
export const evaluationLabels: Record<OfficialEvaluation['state'],string> = {
  pending:'Aguardando processamento', calculating:'Calculando avaliação',
  source_unavailable:'Fonte ou cálculo indisponível', expired:'Avaliação vencida',
  condition_not_met:'Condição da estratégia não atendida', ready:'Avaliação atual', removed:'Ativo saiu da watchlist',
};

export function acceptEvaluation(previous: OfficialEvaluation | null, next: OfficialEvaluation, symbol: string, profile: string) {
  return next.symbol === symbol && (!profile || next.profile_id === profile)
    && (!previous || previous.generation == null || next.generation != null && next.generation >= previous.generation);
}

export function currentEvaluation(value: OfficialEvaluation | null, now: number): Analysis | undefined {
  if (!value?.analysis || !['ready','condition_not_met'].includes(value.state)) return undefined;
  const expires = Date.parse(value.valid_until ?? '');
  return Number.isFinite(expires) && now < expires ? value.analysis : undefined;
}
