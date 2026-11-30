"use client";

import { Plus, Trash2 } from "lucide-react";
import { useState, useEffect, useMemo, useRef } from "react";
import {
  BREAKOUT_REFERENCE_WINDOWS,
  PROFILE_PERIOD_DEFAULTS,
  STRATEGY_PROFILE_INDICATOR_MAP,
  indicatorOptionsForSection,
  optionsWithUnsupportedIndicator,
  type StrategyProfileSection,
} from "@/lib/indicatorCatalog";
import {
  isProfileComparisonCondition,
  profileConditionManualUpdates,
  profileConditionPrimaryIndicator,
  profileTemporalIdentity,
  profileConditionTimeframeUpdates,
  candlePolicyForTimeframe,
  updateProfileConditionIndicator,
  type ProfileSourcePolicies,
} from "@/lib/profileConditionState";
import { FeatureTemporalIdentity } from "./FeatureTemporalIdentity";

export function numFmt(n: number | null): string {
  if (n === null) return "";
  if (Object.is(n, -0)) return "0";
  return String(n);
}

export function numParse(s: string): number | null {
  const normalized = s.trim().replace(",", ".");
  if (normalized === "" || normalized === "-" || normalized === "." || normalized === "-.") return null;
  const n = parseFloat(normalized);
  return isNaN(n) ? null : n;
}

export function NumericInput({
  value,
  onChange,
  disabled,
  className,
  placeholder,
  "data-testid": dataTestId,
}: {
  value: number | null;
  onChange: (v: number | null) => void;
  disabled?: boolean;
  className?: string;
  placeholder?: string;
  "data-testid"?: string;
}) {
  const [raw, setRaw] = useState(() => numFmt(value));
  const focused = useRef(false);

  useEffect(() => {
    if (!focused.current) setRaw(numFmt(value));
  }, [value]);

  return (
    <input
      className={className}
      type="text"
      inputMode="decimal"
      value={raw}
      disabled={disabled}
      placeholder={placeholder}
      data-testid={dataTestId}
      onFocus={() => { focused.current = true; }}
      onChange={(e) => {
        const v = e.target.value;
        setRaw(v);
        onChange(numParse(v));
      }}
      onBlur={() => {
        focused.current = false;
        const parsed = numParse(raw);
        if (parsed === null) {
          setRaw(numFmt(value));
        } else {
          setRaw(numFmt(parsed));
          onChange(parsed);
        }
      }}
    />
  );
}

type ConditionValue = string | number | boolean | null | undefined;

export interface ScoreRule {
  id: string;
  indicator: string;
  operator: string;
  value?: ConditionValue;
  min?: number;
  max?: number;
  points?: number;
  category?: string;
  reference_window?: string;
}

interface Condition {
  max_age_seconds?: number;
  resolved_operands?: Record<string, Record<string, any>>;
  id: string;
  field: string;
  type?: "threshold" | "boolean" | "comparison";
  indicator?: string;
  left?: string;
  right?: string;
  operator: string;
  value: ConditionValue;
  min?: number;
  max?: number;
  required?: boolean;
  timeframe?: string;
  period?: number;
  rule_id?: string;
  points?: number;
  category?: string;
  reference_window?: string;
}

interface ConditionBuilderProps {
  conditions: Condition[];
  onChange: (conditions: Condition[]) => void;
  section?: Extract<StrategyProfileSection, "filters" | "signals">;
  showRequired?: boolean;
  defaultTimeframe?: string;
  scoreRules?: ScoreRule[];
  showPoints?: boolean;
  sourcePolicies?: ProfileSourcePolicies;
}

const OPERATORS = [
  { value: ">", label: ">" },
  { value: ">=", label: ">=" },
  { value: "<", label: "<" },
  { value: "<=", label: "<=" },
  { value: "==", label: "=" },
  { value: "!=", label: "!=" },
  { value: "between", label: "entre" },
];

const BOOLEAN_OPERATORS = [{ value: "==", label: "is" }];

const TIMEFRAME_OPTIONS = [
  { value: "", label: "Default" },
  { value: "1m", label: "1m" },
  { value: "3m", label: "3m" },
  { value: "5m", label: "5m" },
  { value: "15m", label: "15m" },
  { value: "1h", label: "1h" },
  { value: "4h", label: "4h" },
];

function buildRuleLabel(rule: ScoreRule) {
  const points = Number(rule.points ?? 0);
  const category = (rule.category || "").replaceAll("_", " ");
  const reference = rule.reference_window ? ` • ${rule.reference_window}` : "";
  if (rule.operator === "between") {
    return `${rule.operator} ${rule.min ?? "?"} - ${rule.max ?? "?"}${reference} • ${points} pts${category ? ` • ${category}` : ""}`;
  }
  return `${rule.operator} ${rule.value ?? "—"} • ${points} pts${category ? ` • ${category}` : ""}`;
}

function applyScoreRule(rule: ScoreRule): Partial<Condition> {
  return {
    field: rule.indicator,
    operator: rule.operator,
    value: rule.operator === "between" ? undefined : rule.value,
    min: rule.operator === "between" ? rule.min : undefined,
    max: rule.operator === "between" ? rule.max : undefined,
    rule_id: rule.id,
    points: Number(rule.points ?? 0),
    category: rule.category,
    reference_window: rule.reference_window,
  };
}

export function ConditionBuilder({
  conditions,
  onChange,
  section = "filters",
  showRequired = false,
  defaultTimeframe = "5m",
  scoreRules = [],
  showPoints = false,
  sourcePolicies,
}: ConditionBuilderProps) {
  const indicatorFields = useMemo(() => indicatorOptionsForSection(section), [section]);
  const getFieldType = (field: string) =>
    indicatorFields.find((candidate) => candidate.value === field)?.kind || "number";

  const fieldsByGroup = (group: string) =>
    indicatorFields.filter((field) => field.group === group);

  const getRulesForField = (field: string) =>
    scoreRules.filter((rule) => rule.indicator === field);

  const getSelectedRule = (condition: Condition) =>
    getRulesForField(profileConditionPrimaryIndicator(condition)).find((rule) => rule.id === condition.rule_id);

  const updateCondition = (index: number, updates: Partial<Condition>) => {
    onChange(conditions.map((condition, currentIndex) => (
      currentIndex === index ? updateProfileConditionIndicator(condition, updates) : condition
    )));
  };

  const addCondition = () => {
    const defaultRule = showPoints ? getRulesForField("rsi")[0] : undefined;
    onChange([
      ...conditions,
      {
        id: `cond_${Date.now()}`,
        field: defaultRule?.indicator || "rsi",
        operator: defaultRule?.operator || "<",
        value: defaultRule?.operator === "between" ? undefined : (defaultRule?.value ?? 30),
        min: defaultRule?.operator === "between" ? defaultRule.min : undefined,
        max: defaultRule?.operator === "between" ? defaultRule.max : undefined,
        required: false,
        ...(showPoints ? {
          rule_id: defaultRule?.id,
          points: Number(defaultRule?.points ?? 0),
          category: defaultRule?.category,
        } : {}),
      },
    ]);
  };

  const removeCondition = (index: number) => {
    onChange(conditions.filter((_, currentIndex) => currentIndex !== index));
  };

  return (
    <div className="space-y-3">
      {conditions.map((condition, index) => {
        const isComparison = isProfileComparisonCondition(condition);
        const primaryIndicator = profileConditionPrimaryIndicator(condition);
        const renderedFields = optionsWithUnsupportedIndicator(indicatorFields, primaryIndicator);
        const unsupportedField = renderedFields.find((field) => field.unsupported);
        const fieldType = getFieldType(primaryIndicator);
        const isBetween = condition.operator === "between";
        const operators = fieldType === "boolean" ? BOOLEAN_OPERATORS : OPERATORS;
        const availableRules = getRulesForField(primaryIndicator);
        const selectedRule = getSelectedRule(condition);
        const ruleLocked = Boolean(showPoints && selectedRule);
        const points = Number(selectedRule?.points ?? condition.points ?? 0);
        const temporal = profileTemporalIdentity(condition, sourcePolicies, defaultTimeframe);

        return (
          <div
            key={condition.id}
            className="flex items-center gap-2 p-3 bg-[var(--bg-secondary)] rounded-lg flex-wrap"
            data-testid={`condition-${index}`}
          >
            <select
              className="input flex-1 min-w-[140px]"
              value={primaryIndicator}
              onChange={(event) => {
                const newField = event.target.value;
                const newType = getFieldType(newField);
                const fieldRules = getRulesForField(newField);
                const firstRule = showPoints ? fieldRules[0] : undefined;
                const updates: Partial<Condition> = profileConditionManualUpdates({
                  field: newField,
                  reference_window: undefined,
                }, showPoints);

                if (isComparison) {
                  updates.left = newField;
                }

                if (firstRule) {
                  Object.assign(updates, applyScoreRule(firstRule));
                } else if (newType === "boolean") {
                  updates.value = true;
                  updates.operator = "==";
                  updates.min = undefined;
                  updates.max = undefined;
                } else if (typeof condition.value === "boolean") {
                  updates.value = 0;
                }

                updateCondition(index, updates);
              }}
              data-testid={`condition-field-${index}`}
            >
              {unsupportedField && (
                <option value={unsupportedField.value}>{unsupportedField.label}</option>
              )}
              <optgroup label="Preco e Volume">
                {fieldsByGroup("price").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </optgroup>
              <optgroup label="Liquidez Real">
                {fieldsByGroup("liquidity").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </optgroup>
              <optgroup label="Price Position">
                {fieldsByGroup("price_position").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </optgroup>
              <optgroup label="Momentum">
                {fieldsByGroup("momentum").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </optgroup>
              <optgroup label="Tendencia e Estrutura">
                {fieldsByGroup("trend").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </optgroup>
              <optgroup label="EMA e Alinhamento">
                {fieldsByGroup("ema").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </optgroup>
              <optgroup label="Scores">
                {fieldsByGroup("scores").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </optgroup>
            </select>

            {condition.field === "breakout_distance_pct" && (
              <select
                className="input w-24"
                value={condition.reference_window || ""}
                onChange={(event) => updateCondition(index, { reference_window: event.target.value || undefined })}
                aria-label="Breakout reference window"
                required
              >
                <option value="" disabled>Janela</option>
                {BREAKOUT_REFERENCE_WINDOWS.map((window) => (
                  <option key={window} value={window}>{window}</option>
                ))}
              </select>
            )}

            {showPoints && availableRules.length > 0 && (
              <select
                className="input min-w-[220px] max-w-[280px]"
                value={condition.rule_id ?? ""}
                onChange={(event) => {
                  const rule = availableRules.find((candidate) => candidate.id === event.target.value);
                  if (!rule) {
                    updateCondition(index, { rule_id: undefined, points: 0, category: undefined });
                    return;
                  }
                  updateCondition(index, applyScoreRule(rule));
                }}
                data-testid={`condition-rule-${index}`}
              >
                <option value="">Manual</option>
                {availableRules.map((rule) => (
                  <option key={rule.id} value={rule.id}>
                    {buildRuleLabel(rule)}
                  </option>
                ))}
              </select>
            )}

            <select
              className="input w-24"
              value={condition.operator}
              onChange={(event) => {
                const operator = event.target.value;
                const updates: Partial<Condition> = profileConditionManualUpdates({
                  operator,
                }, showPoints);
                if (operator === "between") {
                  updates.min = undefined;
                  updates.max = undefined;
                  updates.value = undefined;
                } else if (condition.operator === "between") {
                  updates.value = undefined;
                  updates.min = undefined;
                  updates.max = undefined;
                }
                updateCondition(index, updates);
              }}
              disabled={ruleLocked}
              data-testid={`condition-operator-${index}`}
            >
              {operators.map((operator) => (
                <option key={operator.value} value={operator.value}>{operator.label}</option>
              ))}
            </select>

            {isComparison && (
              <select
                className="input flex-1 min-w-[140px]"
                value={condition.right || ""}
                onChange={(event) => updateCondition(index, { right: event.target.value })}
                data-testid={`condition-right-${index}`}
                aria-label="Right comparison indicator"
              >
                {optionsWithUnsupportedIndicator(indicatorFields, condition.right || "").map((field) => (
                  <option key={field.value} value={field.value}>{field.label}</option>
                ))}
              </select>
            )}

            {isComparison ? null : fieldType === "boolean" ? (
              <select
                className="input w-24"
                value={condition.value ? "true" : "false"}
                onChange={(event) => updateCondition(index, profileConditionManualUpdates({
                  value: event.target.value === "true",
                }, showPoints))}
                disabled={ruleLocked}
                data-testid={`condition-value-${index}`}
              >
                <option value="true">True</option>
                <option value="false">False</option>
              </select>
            ) : fieldType === "string" ? (
              <input
                className="input w-32"
                type="text"
                value={(condition.value as string) || ""}
                onChange={(event) => updateCondition(index, profileConditionManualUpdates({
                  value: event.target.value,
                }, showPoints))}
                disabled={ruleLocked}
                placeholder="Valor"
                data-testid={`condition-value-${index}`}
              />
            ) : isBetween ? (
              <>
                <NumericInput
                  className="input w-20"
                  value={typeof condition.min === "number" ? condition.min : null}
                  onChange={(v) => updateCondition(index, profileConditionManualUpdates({
                    min: v ?? undefined,
                  }, showPoints))}
                  disabled={ruleLocked}
                  placeholder="Min"
                  data-testid={`condition-min-${index}`}
                />
                <span className="text-[var(--text-secondary)] text-xs font-medium">e</span>
                <NumericInput
                  className="input w-20"
                  value={typeof condition.max === "number" ? condition.max : null}
                  onChange={(v) => updateCondition(index, profileConditionManualUpdates({
                    max: v ?? undefined,
                  }, showPoints))}
                  disabled={ruleLocked}
                  placeholder="Max"
                  data-testid={`condition-max-${index}`}
                />
              </>
            ) : (
              <NumericInput
                className="input w-28"
                value={typeof condition.value === "number" ? condition.value : numParse(String(condition.value ?? "")) ?? null}
                onChange={(v) => updateCondition(index, profileConditionManualUpdates({
                  value: v,
                }, showPoints))}
                disabled={ruleLocked}
                data-testid={`condition-value-${index}`}
              />
            )}

            {showPoints && (
              <div className="min-w-[88px]">
                <div className="px-3 py-2 rounded-md border border-[var(--border-default)] bg-[var(--bg-primary)] text-[12px] font-semibold text-[var(--text-primary)] text-center">
                  {points} pts
                </div>
                {selectedRule?.category && (
                  <div className="mt-1 text-[10px] text-[var(--text-tertiary)] text-center capitalize">
                    {selectedRule.category.replaceAll("_", " ")}
                  </div>
                )}
              </div>
            )}

            <FeatureTemporalIdentity condition={condition} policies={sourcePolicies} defaultTimeframe={defaultTimeframe} />
            {temporal.showTimeframe && (
              <select
                className="input w-[72px] text-[11px]"
                value={condition.timeframe || ""}
                onChange={(event) => updateCondition(index, profileConditionTimeframeUpdates(condition, event.target.value, sourcePolicies, defaultTimeframe))}
                title={`Timeframe (default: ${defaultTimeframe})`}
                data-testid={`condition-timeframe-${index}`}
              >
                {TIMEFRAME_OPTIONS.map((timeframe) => (
                  <option key={timeframe.value} value={timeframe.value}>
                    {timeframe.value === "" ? defaultTimeframe : timeframe.label}
                  </option>
                ))}
              </select>
            )}

            {temporal.showTimeframe && <label className="text-[11px] text-[var(--text-secondary)]">
              Validade (s)
              <input className="input ml-1 w-20 text-[11px]" type="number" min={1}
                title="Idade máxima permitida para o indicador e seu candle fechado"
                value={condition.max_age_seconds ?? candlePolicyForTimeframe(sourcePolicies?.ohlcv || {}, condition.timeframe || defaultTimeframe).max_age_seconds as number ?? ""}
                onChange={(event) => {
                  const age = event.target.value ? Number(event.target.value) : undefined;
                  updateCondition(index, { max_age_seconds: age,
                    ...(condition.resolved_operands ? { resolved_operands: Object.fromEntries(Object.entries(condition.resolved_operands).map(([side, reference]) => [side, { ...(reference as object), max_age_seconds: age }])) } : {}) });
                }} data-testid={`condition-validity-${index}`} />
            </label>}

            {temporal.showPeriod && (PROFILE_PERIOD_DEFAULTS[primaryIndicator] !== undefined || STRATEGY_PROFILE_INDICATOR_MAP.get(primaryIndicator)?.requiresPeriod) && (
              <input
                className="input w-20 text-[11px] font-mono"
                type="number"
                min={1}
                value={condition.period ?? ""}
                onChange={(event) => {
                  const value = parseInt(event.target.value, 10);
                  updateCondition(index, { period: Number.isNaN(value) ? undefined : value });
                }}
                placeholder={PROFILE_PERIOD_DEFAULTS[primaryIndicator] == null ? "Período ADX" : `P:${PROFILE_PERIOD_DEFAULTS[primaryIndicator]}`}
                title={PROFILE_PERIOD_DEFAULTS[primaryIndicator] == null ? "Período do ADX usado em DI+ e DI-" : `Period (default: ${PROFILE_PERIOD_DEFAULTS[primaryIndicator]})`}
                data-testid={`condition-period-${index}`}
              />
            )}

            {showRequired && (
              <label className="flex items-center gap-1 text-[11px] text-[var(--text-secondary)] whitespace-nowrap">
                <input
                  type="checkbox"
                  checked={condition.required || false}
                  onChange={(event) => updateCondition(index, { required: event.target.checked })}
                  className="w-3 h-3"
                  data-testid={`condition-required-${index}`}
                />
                Obrig.
              </label>
            )}

            <button
              className="btn btn-secondary p-2 text-red-500 hover:bg-red-500/10"
              onClick={() => removeCondition(index)}
              data-testid={`remove-condition-${index}`}
            >
              <Trash2 className="w-3.5 h-3.5" />
            </button>
          </div>
        );
      })}

      <button
        className="btn btn-secondary w-full"
        onClick={addCondition}
        data-testid="add-condition-btn"
      >
        <Plus className="w-4 h-4 mr-2" />
        Adicionar Condicao
      </button>
    </div>
  );
}
