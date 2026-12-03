"use client";

import { formatDateTime } from '@/lib/datetime';

type Operand = { value: unknown; source?: string; timestamp?: string; status?: string; extras?: { timeframe?: string; period?: number; source_timestamp?: string; unavailable_reason?: string } };
export type FrozenScoreRule = {
  rule_id: string; category: string; resolved_indicator: string; actual: unknown;
  rule: { indicator?: string; operator?: string; value?: unknown; min?: number; max?: number; timeframe?: string; period?: number };
  operands: Record<string, Operand | null>; possible_points: number; awarded_points: number;
  status: string; matched: boolean;
};
export type FrozenScoreEvidence = {
  status: 'COMPLETE' | 'NOT_RECORDED' | 'TOTAL_DIFFERS'; decision_id?: string;
  evaluated_at?: string | null; recorded_score?: number | null; matrix_hash?: string | null;
  calculation?: { rules: FrozenScoreRule[]; earned_points: number; possible_points: number;
    total: number; unrounded_score: number; confidence_affects_points: boolean } | null;
};

const categories: Record<string, string> = { liquidity: 'Liquidez', market_structure: 'Estrutura de mercado', momentum: 'Momentum', signal: 'Sinal' };
const statuses: Record<string, string> = { MATCHED: 'Pontuou', NOT_MATCHED: 'Não atendida', DATA_UNAVAILABLE: 'Dado indisponível', IGNORED_NON_POSITIVE_POINTS: 'Não pontuável neste motor' };
const unavailableReasons: Record<string, string> = {
  SOURCE_NOT_AVAILABLE: 'Série de origem indisponível',
  SOURCE_IDENTITY_INVALID: 'Origem ou candle inválido',
  SOURCE_TIME_INVALID: 'Horário da fonte inválido',
  SOURCE_STALE: 'Dados da fonte vencidos',
  SOURCE_VALUE_UNAVAILABLE: 'Indicador sem valor válido na fonte',
};
const scoreTimestamp = (value: string) => formatDateTime(value, { dateStyle: 'short', timeStyle: 'medium' });
export function scoreEvidenceValue(value: unknown): string {
  if (value == null) return 'Não disponível';
  if (typeof value === 'boolean') return value ? 'Sim' : 'Não';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}
export function scoreRuleCondition(row: FrozenScoreRule): string {
  const r = row.rule;
  return `${r.indicator ?? row.resolved_indicator} ${r.operator ?? ''} ${r.operator === 'between'
    ? `[${scoreEvidenceValue(r.min)}, ${scoreEvidenceValue(r.max)}]`
    : r.value == null ? '' : scoreEvidenceValue(r.value)}`.trim();
}

export function FrozenScoreBreakdown({ evidence, score, pending = false }: {
  evidence?: FrozenScoreEvidence | null; score: number | null; pending?: boolean;
}) {
  const calculation = evidence?.calculation;
  return <details className="rounded-xl border border-[#1E2433] bg-[#0A0B10] p-4" data-testid="frozen-score-breakdown">
    <summary className="cursor-pointer text-sm font-semibold text-[#CBD5E1] focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400" data-testid="score-breakdown-toggle">
      Score Breakdown <span className="ml-3 font-mono text-[#FBBF24]">{score == null ? '—' : `${score}/100`}</span>
      <span className="ml-3 text-xs font-normal text-[#94A3B8]">Ver indicadores e composição</span>
    </summary>
    <div className="mt-4 space-y-4">
      {evidence?.evaluated_at && <p className="text-xs text-[#94A3B8]">Avaliação registrada: {scoreTimestamp(evidence.evaluated_at)} · Decisão {evidence.decision_id}</p>}
      {pending && <p className="text-xs text-amber-300">Composição da última avaliação registrada. O ativo está aguardando dados; estes valores não representam uma aprovação atual.</p>}
      {!calculation ? <p className="text-sm text-[#94A3B8]">Composição não registrada nesta avaliação. Não é possível reconstruir os indicadores e pontos com segurança a partir do total. Consulte uma avaliação mais recente.</p> : <>
        <div className="rounded-lg border border-[#273349] bg-[#111827] p-3" data-testid="score-calculation-formula">
          <p className="text-xs text-[#94A3B8]">Pontos obtidos / pontos possíveis × 100</p>
          <p className="mt-1 font-mono text-sm text-white">{calculation.possible_points > 0
            ? `${calculation.earned_points} / ${calculation.possible_points} × 100 = ${calculation.total}`
            : `Sem pontos possíveis: total ${calculation.total}`}</p>
          <p className="mt-2 text-xs text-[#94A3B8]">O total é limitado ao intervalo de 0 a 100 e arredondado pelo motor. Regras não atendidas ou sem dados não somam pontos, mas seus pontos possíveis permanecem no denominador. A confiança não multiplica a pontuação.</p>
        </div>
        {(evidence?.status === 'TOTAL_DIFFERS' || calculation.total !== score) && <p className="text-sm text-amber-300">O subtotal técnico registrado ({calculation.total}) difere do score exibido ({score}). A composição desse ajuste não está disponível neste registro; a tabela explica apenas o subtotal técnico.</p>}
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="text-[#94A3B8]"><tr>{['Indicador e condição', 'Valores usados', 'Resultado', 'Pontos obtidos / possíveis'].map(label => <th key={label} className="px-3 py-2 font-medium">{label}</th>)}</tr></thead>
            <tbody>{calculation.rules.map((row, index) => <tr key={`${row.rule_id}-${index}`} className="border-t border-[#1E2433] align-top" data-testid={`score-rule-${row.rule_id}`}>
              <td className="min-w-[220px] px-3 py-3 text-[#CBD5E1]"><div className="font-mono">{scoreRuleCondition(row)}</div><div className="mt-1 text-[#94A3B8]">{categories[row.category] ?? row.category}</div><div className="mt-1 text-[10px] text-[#94A3B8]">Regra: {row.rule_id}</div>
                {row.rule.timeframe && <div className="mt-1">Timeframe configurado na regra: {row.rule.timeframe}</div>}
              </td>
              <td className="min-w-[230px] px-3 py-3 text-[#CBD5E1]">{Object.entries(row.operands).map(([name, operand]) => <div key={name} className="mb-2"><div className="font-mono">{name}: {scoreEvidenceValue(operand?.value)}</div><div className="mt-1 text-[10px] text-[#94A3B8]">Fonte: {operand?.source ?? 'Não registrada'} · {operand?.status ?? 'Sem dados'}</div>{operand?.extras?.timeframe && <div className="text-[10px] text-[#94A3B8]">Timeframe da fonte: {operand.extras.timeframe}</div>}{operand?.extras?.source_timestamp && <div className="text-[10px] text-[#94A3B8]">Horário da fonte: {scoreTimestamp(operand.extras.source_timestamp)}</div>}{operand?.extras?.unavailable_reason && <div className="text-[10px] text-amber-300">{unavailableReasons[operand.extras.unavailable_reason] ?? 'Dados da fonte indisponíveis'}</div>}{operand?.timestamp && <div className="text-[10px] text-[#94A3B8]">Registro: {scoreTimestamp(operand.timestamp)}</div>}</div>)}</td>
              <td className={`px-3 py-3 ${row.matched ? 'text-emerald-300' : row.status === 'DATA_UNAVAILABLE' ? 'text-amber-300' : 'text-[#94A3B8]'}`}>{statuses[row.status] ?? row.status}</td>
              <td className="whitespace-nowrap px-3 py-3 font-mono text-[#CBD5E1]">{row.awarded_points} / {row.possible_points}</td>
            </tr>)}</tbody>
          </table>
        </div>
        {calculation.rules.length === 0 && <p className="text-xs text-[#94A3B8]">Nenhuma regra pontuável registrada nesta avaliação.</p>}
        {evidence?.matrix_hash && <details className="text-xs text-[#94A3B8]"><summary className="cursor-pointer">Identificação da matriz utilizada</summary><p className="mt-2 break-all font-mono">{evidence.matrix_hash}</p></details>}
      </>}
    </div>
  </details>;
}
