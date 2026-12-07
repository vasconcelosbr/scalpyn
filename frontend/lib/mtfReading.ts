import type { Analysis, DiagnosticState, Frame, ProfileScore, TriggerCheck, Zone } from '../components/mtf/types';
import { profileScoreValue } from './mtfProfileScore';

export type ReadingStage = { label: string; state: DiagnosticState; reason: string };
export function currentReading(a: Analysis | null | undefined, now: number): a is Analysis {
  const d = a?.trigger_diagnostics;
  if (!a || !d || d.config_hash !== a.config_hash || d.status !== a.status ||
    a.vetoes.some(v => ['EVALUATION_STALE', 'CONFIG_CHANGED'].includes(v))) return false;
  if (a.entry_candidate && (a.entry_candidate.config_hash !== a.config_hash || a.entry_candidate.evaluated_at !== a.evaluated_at_utc)) return false;
  const validity = d.checks.find(c => c.id === 'evaluation_current');
  const expires = Date.parse(a.entry_candidate?.valid_until ?? a.signal_contract?.expires_at ?? '');
  return validity?.state === 'PASS' && Number.isFinite(expires) && now < expires;
}
export function readingStages(a: Analysis | null | undefined, now: number, score?: ProfileScore): ReadingStage[] {
  const live = currentReading(a, now);
  const stage = (label: string, id: string): ReadingStage => {
    const row = live ? a.trigger_diagnostics!.checks.find(c => c.id === id) : undefined;
    return { label, state: row?.state ?? 'UNAVAILABLE', reason: row?.note ?? (row ? row.state === 'PASS' ? 'Condições do grupo atendidas.' : 'Consulte as condições do grupo no resumo.' : live ? 'Condição não registrada nesta avaliação.' : 'Aguardando avaliação atual válida.') };
  };
  const s = score ?? (live ? a.score : undefined);
  const hasScore = profileScoreValue(s, now) != null && typeof s?.gate_passed === 'boolean';
  return [stage('ARMADO', 'rules:ARMADO'), stage('GATILHO', 'rules:GATILHO'),
    { label: 'SCORE', state: hasScore ? s!.gate_passed ? 'PASS' : 'FAIL' : 'UNAVAILABLE',
      reason: hasScore ? s!.gate_passed ? 'Gate do perfil aprovado.' : 'Score não atende ao gate do perfil.' : 'Score atual indisponível.' },
    { label: 'VETOS', state: !live ? 'UNAVAILABLE' : a.vetoes.length ? 'FAIL' : 'PASS',
      reason: !live ? 'Aguardando avaliação atual válida.' : a.vetoes.length ? 'Existem bloqueios ativos; consulte os motivos.' : 'Sem veto ativo nesta avaliação.' }];
}
export function pendingDependency(row: TriggerCheck, a: Analysis): string | null {
  if (!['WAITING', 'UNAVAILABLE'].includes(row.state)) return null;
  // Only plan checks depend on the confirmed entry. Indicator gaps retain their own evidence.
  if (!['stop_valid', 'stop_distance', 'targets', 'risk_valid', 'risk_reward', 'plan'].includes(row.id)) return null;
  if (!a.stage_results) return row.note;
  if (!a.stage_results.armed) return 'Plano ainda não calculado: falta aprovar as regras de ARMADO.';
  if (!a.stage_results.trigger) return 'Plano ainda não calculado: falta confirmar o GATILHO no candle fechado.';
  return 'Regras confirmadas; faltam dados válidos para calcular o plano.';
}
export type ReadingZone = Zone & { timeframe: string; origin: 'chart' | 'strategy' | 'both'; drawAt?: number };
export function readingZones(frames: Record<string, Frame>, chartTf: string, zoneTf: string | undefined, cutoff: number): { timeframe: string; origin: ReadingZone['origin']; support?: ReadingZone; resistance?: ReadingZone; reason?: string }[] {
  const reference = frames[chartTf]?.candles.filter(c=>c.closed && c.time<=cutoff).at(-1)?.close;
  return [...new Set([chartTf, ...(zoneTf ? [zoneTf] : [])])].map(timeframe => {
    const origin = timeframe === chartTf ? timeframe === zoneTf ? 'both' : 'chart' : 'strategy';
    const frame = frames[timeframe];
    if (!frame || frame.stale || frame.error || reference == null) return { timeframe, origin, reason: 'Histórico atual indisponível neste período.' };
    const valid = (frame.zones ?? []).filter(z => z.available_at <= cutoff && Number.isFinite(z.low) && Number.isFinite(z.high) && z.low > 0 && z.high >= z.low);
    const support = valid.filter(z => z.type === 'SUPPORT' && z.low <= reference).sort((a,b) => Math.abs(reference-Math.min(reference,a.high))-Math.abs(reference-Math.min(reference,b.high)) || b.available_at-a.available_at)[0];
    const resistance = valid.filter(z => z.type === 'RESISTANCE' && z.high >= reference).sort((a,b) => Math.abs(Math.max(reference,a.low)-reference)-Math.abs(Math.max(reference,b.low)-reference) || b.available_at-a.available_at)[0];
    return { timeframe, origin, support: support ? {...support, timeframe, origin} : undefined, resistance: resistance ? {...resistance, timeframe, origin} : undefined };
  });
}
