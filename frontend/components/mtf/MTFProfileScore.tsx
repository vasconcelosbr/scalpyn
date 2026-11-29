import Link from 'next/link';
import { number, type ProfileScore } from './types';
import { profileScoreValue } from '@/lib/mtfProfileScore';

export function MTFProfileScore({ score, date }: { score?: ProfileScore | null; date: (value?: string | null) => string }) {
  const value = profileScoreValue(score);
  return <section className="mtf-card" aria-label="Score do perfil">
    <div className="mtf-card-title"><strong>Score do perfil</strong><span>{number(value, 1)}</span></div>
    <div className="mtf-panel-body">
      <p>{score?.profile_name ?? 'Perfil indisponível'}</p>
      <p className="mtf-muted">Mesma avaliação usada na Watchlist. Os vetos do MTF não reduzem esta pontuação.</p>
      {value === null && <p role="status">Score indisponível. Aguardando avaliação atual do perfil.</p>}
      {score?.evaluated_at && <p>Avaliado em {date(score.evaluated_at)}</p>}
      {score?.valid_until && <p>Válido até {date(score.valid_until)}</p>}
      <Link href="/settings/score">Abrir Score Engine Configuration</Link>
      {!!score?.gates?.length && <details><summary>Critérios de score do perfil · {score.gate_passed ? 'Atendidos' : 'Pendentes'}</summary><pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words text-xs">{JSON.stringify(score.gates, null, 2)}</pre></details>}
      {value !== null && !score?.gates?.length && <p>Sem condição de score configurada no perfil ou na Watchlist. Nenhum mínimo adicional é aplicado pelo MTF.</p>}
      <details><summary>Composição e origem da avaliação</summary><pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words text-xs">{JSON.stringify({
        components: score?.components, breakdown: score?.breakdown, profile_id: score?.profile_id,
        watchlist_id: score?.watchlist_id, decision_id: score?.decision_id,
        matrix_hash: score?.matrix_hash, profile_hash: score?.profile_hash, reasons: score?.reasons,
      }, null, 2)}</pre></details>
    </div>
  </section>;
}
