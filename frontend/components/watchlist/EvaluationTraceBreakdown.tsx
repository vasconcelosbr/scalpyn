'use client';

export interface EvaluationTraceItem {
  type: 'filter' | 'block_rule' | 'entry_trigger' | 'signal';
  indicator: string;
  condition: string;
  expected?: string | null;
  current_value?: unknown;
  status: 'PASS' | 'FAIL' | 'SKIPPED';
  reason?: string | null;
  // Block-rule-only authoritative fields (Task #253). `outcome` is the
  // circuit-breaker label that replaces the misleading PASS/FAIL on
  // block rules; `condition_matched` is the raw mathematical result.
  outcome?: 'OK' | 'TRIPPED' | 'SKIPPED';
  condition_matched?: boolean | null;
  conditions?: Array<{
    condition: string; status: string; reason?: string | null; current_value?: unknown;
    inputs: Array<{ indicator: string; timeframe: string; reason?: string | null;
      value?: unknown; observed_value?: unknown; source_provider?: string | null;
      computed_at?: string | null; source_timestamp?: string | null }>;
  }>;
}

// Block rules use OK/TRIPPED instead of PASS/FAIL (Task #253). When the
// backend hasn't been redeployed yet, derive the outcome from the legacy
// status (FAIL ⇒ TRIPPED, PASS ⇒ OK) so historical snapshots keep working.
export function blockRuleOutcome(item: EvaluationTraceItem): 'OK' | 'TRIPPED' | 'SKIPPED' {
  if (item.outcome) return item.outcome;
  if (item.status === 'FAIL') return 'TRIPPED';
  if (item.status === 'PASS') return 'OK';
  return 'SKIPPED';
}

type SkipDisplay = {
  kind: 'cascade' | 'invalid' | 'no_data';
  label: string;
  cls: string;
  currentText: string | null;
  expectedOverride?: string;
};

export function classifySkip(item: { status: string; reason?: string | null; current_value?: unknown }): SkipDisplay | null {
  const reason = item.reason ?? null;
  if (reason === 'BLOCK_RULE_SHORT_CIRCUIT' || reason === 'NOT_NEEDED_FOR_BOOLEAN_RESULT') {
    return {
      kind: 'cascade', label: 'PULADO',
      cls: 'border-[#1E2433] bg-[#0B1220] text-[#64748B]',
      currentText: reason === 'BLOCK_RULE_SHORT_CIRCUIT'
        ? 'Não avaliado: bloqueio já definido anteriormente'
        : 'Não avaliado: resultado do grupo já definido',
    };
  }
  if (reason === 'cascade_short_circuit') {
    return {
      kind: 'cascade',
      label: 'PULADO',
      cls: 'border-[#1E2433] bg-[#0B1220] text-[#64748B]',
      currentText: '—',
      expectedOverride: 'bloco anterior já rejeitou',
    };
  }
  if (reason?.split(',').some(code => ['PERIOD_MISMATCH', 'TIMEFRAME_MISMATCH', 'INDICATOR_PERIOD_REQUIRED'].includes(code))) {
    return { kind: 'invalid', label: 'CONFIGURAÇÃO INCOMPATÍVEL',
      cls: 'border-[#78350F]/40 bg-[#1A1205] text-[#FCD34D]', currentText: inputReasonLabel(reason) };
  }
  if (reason === 'indicator_invalid_value') {
    return {
      kind: 'invalid',
      label: 'VALOR INVÁLIDO',
      cls: 'border-[#7C2D12]/50 bg-[#1A0E05] text-[#FB923C]',
      currentText: null,
    };
  }
  if (reason?.split(',').some(code => ['FEATURE_TTL_EXPIRED', 'FEATURE_STALE', 'indicator_stale'].includes(code))) {
    return { kind: 'no_data', label: 'DADOS VENCIDOS',
      cls: 'border-[#78350F]/40 bg-[#1A1205] text-[#FCD34D]', currentText: inputReasonLabel(reason) };
  }
  const isNoData =
    item.status === 'SKIPPED' || (item.status === 'FAIL' && item.current_value == null);
  if (isNoData) {
    return {
      kind: 'no_data',
      label: 'SEM DADOS',
      cls: 'border-[#78350F]/40 bg-[#1A1205] text-[#FCD34D]',
      currentText: inputReasonLabel(reason),
    };
  }
  return null;
}

export function inputReasonLabel(reason?: string | null): string {
  const labels: Record<string, string> = {
    FEATURE_TTL_EXPIRED: 'Leitura vencida para a validade configurada desta regra',
    FEATURE_STALE: 'A fonte marcou a leitura desta regra como desatualizada',
    FEATURE_AGE_UNKNOWN: 'Não foi possível confirmar a idade da leitura desta regra',
    FEATURE_IDENTITY_NOT_AVAILABLE: 'Indicador indisponível com a origem e os parâmetros exigidos pela regra',
    FEATURE_PROVENANCE_AMBIGUOUS: 'Mais de uma origem compatível; não foi possível confirmar a leitura',
    FEATURE_IDENTITY_HASH_MISMATCH: 'Identidade da leitura incompatível com a regra',
    DATA_UNAVAILABLE: 'Dado necessário para esta regra indisponível',
    PERIOD_MISMATCH: 'Período da regra ausente ou diferente do indicador calculado',
    TIMEFRAME_MISMATCH: 'Timeframe da regra diferente do indicador calculado',
    INDICATOR_PERIOD_REQUIRED: 'Informe o período do ADX usado em DI+ e DI-',
    indicator_identity_mismatch: 'Origem ou parâmetros incompatíveis com a regra',
    indicator_stale: 'Dados vencidos para a validade configurada',
    indicator_candle_not_closed: 'Candle ainda não fechado',
    indicator_invalid_value: 'Valor inválido',
    indicator_not_available: 'Indicador ausente no timeframe solicitado',
  };
  return reason?.split(',').filter(Boolean).map(code => labels[code] ?? `Motivo informado: ${code}`).join('; ') || 'Avaliação indisponível; motivo não informado';
}

export function ConditionInputDetails({ item }: { item: EvaluationTraceItem }) {
  if (!item.conditions?.length) return null;
  return <div className="mt-2 space-y-2 border-t border-current/15 pt-2">
    {item.conditions.map((condition, index) => <div key={index} className="text-[11px]">
      <div>{condition.condition} · {condition.status === 'SKIPPED' ? 'Não avaliada' : condition.status === 'PASS' ? 'Condição atendida' : 'Condição não atendida'}</div>
      {condition.inputs.map((input, i) => <div key={i} className="mt-1 text-[#CBD5E1] break-words">
        <span className="font-mono">{input.indicator} · {input.timeframe} · {formatEvaluationTraceValue(input.value ?? input.observed_value)}</span>
        {input.reason && <span className="ml-2 text-amber-300">{inputReasonLabel(input.reason)} (não utilizado)</span>}
        <div className="text-[#94A3B8]">Origem: {input.source_provider || 'não disponível'} · Calculado: {input.computed_at || 'não disponível'} · Candle: {input.source_timestamp || 'não disponível'}</div>
      </div>)}
    </div>)}
  </div>;
}

export function formatEvaluationTraceValue(value: unknown): string {
  if (value == null) return '—';
  if (typeof value === 'number') {
    const abs = Math.abs(value);
    if (abs >= 100) return value.toFixed(1);
    if (abs >= 1) return value.toFixed(2);
    return value.toFixed(4);
  }
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'string') return value;
  if (Array.isArray(value) || typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

export function EvaluationTraceBreakdown({
  items,
  emptyMessage = 'No rules configured.',
}: {
  items: EvaluationTraceItem[];
  emptyMessage?: string;
}) {
  const blockRules = items.filter((item) => item.type === 'block_rule');
  const filters = items.filter((item) => item.type === 'filter');
  const entryTriggers = items.filter((item) => item.type === 'entry_trigger');
  const signals = items.filter((item) => item.type === 'signal');

  return (
    <div className="grid grid-cols-1 gap-4">
      <TraceSection title="Block Rules" items={blockRules} emptyMessage={emptyMessage} />
      <TraceSection title="Filters" items={filters} emptyMessage={emptyMessage} />
      <TraceSection title="Entry Triggers" items={entryTriggers} emptyMessage={emptyMessage} />
      <TraceSection title="Signals" items={signals} emptyMessage={emptyMessage} />
    </div>
  );
}

function TraceSection({
  title,
  items,
  emptyMessage,
}: {
  title: string;
  items: EvaluationTraceItem[];
  emptyMessage: string;
}) {
  return (
    <div className="rounded-xl border border-[#1E2433] bg-[#0A0B10] p-4">
      <div className="mb-3 text-[11px] font-semibold uppercase tracking-wider text-[#4B5563]">{title}</div>
      <div className="space-y-2">
        {items.map((item, index) => {
          const skip = classifySkip(item);
          const isBlockRule = item.type === 'block_rule';
          const blockOutcome = isBlockRule ? blockRuleOutcome(item) : null;
          // For block rules the orange/purple palette tracks OK/TRIPPED.
          // OK uses orange (not green) because a "block rule that didn't
          // trip" is still a risk gate the operator should notice — green
          // would imply "all clear" which is a Filter/Signal vocabulary.
          const cls = isBlockRule
            ? skip
              ? skip.cls
              : blockOutcome === 'OK'
                ? 'border-[#7C2D12]/40 bg-[#1A0E08] text-[#FDBA74]'
                : blockOutcome === 'TRIPPED'
                  ? 'border-[#6B21A8]/40 bg-[#1A0A2A] text-[#D8B4FE]'
                  : 'border-[#1E2433] bg-[#06080E] text-[#64748B]'
            : item.status === 'PASS'
              ? 'border-[#14532D]/40 bg-[#061E14] text-[#86EFAC]'
              : skip
                ? skip.cls
                : item.status === 'FAIL'
                  ? 'border-[#7F1D1D]/25 bg-[#150A0A] text-[#FCA5A5]'
                  : 'border-[#1E2433] bg-[#06080E] text-[#64748B]';

          const badgeLabel = skip
            ? skip.label
            : isBlockRule
              ? blockOutcome
              : item.status;

          const intentLine = isBlockRule && !skip
            ? blockOutcome === 'TRIPPED'
              ? 'condição disparou — ativo bloqueado'
              : blockOutcome === 'OK'
                ? 'condição não disparou — ativo livre'
                : null
            : null;

          // "Expected" makes no sense for block rules — the operator does
          // not *expect* the dangerous condition to trip. Use "Threshold"
          // there instead.
          const expectedLabel = isBlockRule ? 'Threshold' : 'Expected';

          return (
            <div key={index} className={`rounded-lg border px-3 py-2 text-xs ${cls}`}>
              <div className="flex items-center justify-between gap-3">
                <span className="font-semibold">{item.indicator}</span>
                <span className="font-mono text-[10px]">{badgeLabel}</span>
              </div>
              <div className="mt-1 text-[#CBD5E1]">{item.condition}</div>
              {intentLine && (
                <div className="mt-0.5 text-[10px] italic opacity-75">{intentLine}</div>
              )}
              <ConditionInputDetails item={item} />
              <div className="mt-1 flex flex-wrap gap-3 text-[11px]">
                <span className="break-all">
                  Current:{' '}
                  <span className="font-mono">
                    {skip && skip.currentText
                      ? <span className="italic opacity-60">{skip.currentText}</span>
                      : formatEvaluationTraceValue(item.current_value)}
                  </span>
                </span>
                <span className="break-all">
                  {expectedLabel}:{' '}
                  <span className="font-mono">
                    {skip?.expectedOverride ?? (item.expected ?? '—')}
                  </span>
                </span>
              </div>
            </div>
          );
        })}
        {items.length === 0 && <div className="text-xs text-[#4B5563]">{emptyMessage}</div>}
      </div>
    </div>
  );
}
