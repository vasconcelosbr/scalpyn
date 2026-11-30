"use client";

import { useEffect, useState, useMemo } from "react";
import { AlertTriangle, ArrowLeft, Loader2, Power, PowerOff, Save, Play, ShieldOff, Zap, Plus, Trash2, Target } from "lucide-react";
import useSWR from "swr";
import { apiGet, apiPatch, apiPost } from "@/lib/api";
import { ConditionBuilder, NumericInput, type ScoreRule } from "./ConditionBuilder";
import { WeightSliders } from "./WeightSliders";
import { FeatureTemporalIdentity } from "./FeatureTemporalIdentity";
import PresetIAButton from "./PresetIAButton";
import ProfileRoleSelector, { ProfileRole } from "./ProfileRoleSelector";
import { useConfig } from "@/hooks/useConfig";
import {
  BREAKOUT_REFERENCE_WINDOWS,
  PROFILE_PERIOD_DEFAULTS,
  STRATEGY_PROFILE_INDICATOR_MAP,
  indicatorOptionsForSection,
  optionsWithUnsupportedIndicator,
} from "@/lib/indicatorCatalog";
import {
  normalizeProfileRuleCondition,
  prepareProfileBlockRuleIdentities,
  prepareProfileEntryTriggerIdentities,
  prepareProfileFilterIdentities,
  prepareProfileSignalIdentities,
  profileSourcePoliciesForEditor,
  setProfileFlowWindow,
  setProfileBlockTimeframe,
  setProfileDefaultTimeframe,
  blockConditionHasTimeframe,
  profileBooleanSelection,
  updateProfileConditionIndicator,
  withProfileCalculationIdentities,
  withProfileProducerIdentities,
  profileTemporalIdentity,
  candlePolicyForTimeframe,
  serializeProfileEditorConfig,
  withoutProfileFeatureIdentity,
} from "@/lib/profileConditionState";
import { formatPreflightIssue, validateExecutionSections } from "@/lib/profileImportPreflight";
import {
  blockThresholdIndicatorOptions,
  COMPARISON_OPERATORS,
  hasCurrentPriceThreshold,
  hasInvalidBetweenBounds,
  isCurrentPriceThreshold,
} from "@/lib/profileRuleSemantics";

interface ProfileBuilderProps {
  profile?: any;
  onSave: (data: any) => Promise<void> | void;
  onCancel: () => void;
  onProfileStatusChanged?: (profile: any) => void;
}

interface ProfileStatusWatchlist {
  id: string;
  name: string;
  level: string;
  auto_refresh: boolean;
}

interface ProfileStatusPreview {
  allowed: boolean;
  idempotent: boolean;
  watchlists: ProfileStatusWatchlist[];
  blockers: ProfileStatusWatchlist[];
  open_trades_preserved: boolean;
}

interface ProfileStatusResult {
  profile: {
    id: string;
    is_active: boolean;
    updated_at: string;
  };
}

function statusErrorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

interface Condition {
  id: string;
  field: string;
  operator: string;
  value: any;
  required?: boolean;
}

type RuleConditionType = "threshold" | "boolean" | "comparison";
type RuleValue = string | number | boolean | null | undefined;

interface RuleCondition {
  max_age_seconds?: number;
  id: string;
  type: RuleConditionType;
  indicator?: string;
  left?: string;
  right?: string;
  operator: string;
  value?: RuleValue;
  min?: number;
  max?: number;
  period?: number;
  reference_window?: string;
}

interface BlockRule {
  id: string;
  name: string;
  enabled: boolean;
  logic: "AND" | "OR";
  conditions: RuleCondition[];
  reason?: string;
  timeframe?: string;
  period?: number;
}

interface EntryTrigger extends RuleCondition {
  id: string;
  required: boolean;
  enabled: boolean;
  timeframe?: string;
  period?: number;
}

const BLOCK_RULE_INDICATORS = indicatorOptionsForSection("block_rules");
const ENTRY_RULE_INDICATORS = indicatorOptionsForSection("entry_triggers");
const BLOCK_NUMERIC_RULE_INDICATORS = BLOCK_RULE_INDICATORS.filter((indicator) => indicator.kind === "number");
const ENTRY_NUMERIC_RULE_INDICATORS = ENTRY_RULE_INDICATORS.filter((indicator) => indicator.kind === "number");
const BLOCK_THRESHOLD_RULE_INDICATORS = blockThresholdIndicatorOptions(
  BLOCK_RULE_INDICATORS.filter((indicator) => indicator.kind === "number" || indicator.valueOptions),
);
const BLOCK_COMPARABLE_NUMERIC_RULE_INDICATORS = BLOCK_NUMERIC_RULE_INDICATORS.filter(
  (indicator) => indicator.value !== "breakout_distance_pct",
);
const ENTRY_COMPARABLE_NUMERIC_RULE_INDICATORS = ENTRY_NUMERIC_RULE_INDICATORS.filter(
  (indicator) => indicator.value !== "breakout_distance_pct",
);
const BLOCK_BOOLEAN_RULE_INDICATORS = BLOCK_RULE_INDICATORS.filter((indicator) => indicator.kind === "boolean");
const ENTRY_BOOLEAN_RULE_INDICATORS = ENTRY_RULE_INDICATORS.filter((indicator) => indicator.kind === "boolean");

const TIMEFRAME_OPTIONS = [
  { value: "1m",  label: "1m" },
  { value: "3m",  label: "3m" },
  { value: "5m",  label: "5m" },
  { value: "15m", label: "15m" },
  { value: "1h",  label: "1h" },
  { value: "4h",  label: "4h (4 horas)" },
];

/** Period defaults for indicators that support configurable periods */
const DEFAULT_SCORING_CONFIG = {
  enabled: true,
  selected_rule_ids: [] as string[],
  weights: { liquidity: 25, market_structure: 25, momentum: 25, signal: 25 },
};

const DEFAULT_CONFIG = {
  default_timeframe: "5m",
  filters:       { logic: "AND", conditions: [] },
  scoring:       { ...DEFAULT_SCORING_CONFIG },
  signals:       { logic: "AND", conditions: [], scoring: { ...DEFAULT_SCORING_CONFIG } },
  block_rules:   { blocks: [] },
  entry_triggers: { logic: "AND", conditions: [], scoring: { ...DEFAULT_SCORING_CONFIG } },
};

type ActiveTab = "filters" | "scoring" | "signals" | "block_rules" | "entry_triggers";

const RULE_TYPE_OPTIONS: { value: RuleConditionType; label: string }[] = [
  { value: "threshold", label: "Threshold" },
  { value: "boolean", label: "Boolean" },
  { value: "comparison", label: "Comparison" },
];

const THRESHOLD_OPERATORS = [">", "<", ">=", "<=", "==", "!=", "between"];

function createRuleCondition(type: RuleConditionType = "threshold"): RuleCondition {
  if (type === "comparison") {
    return {
      id: `cond_${Date.now()}`,
      type,
      left: "price",
      operator: ">",
      right: "ema9",
    };
  }

  if (type === "boolean") {
    return {
      id: `cond_${Date.now()}`,
      type,
      indicator: "ema9_gt_ema21",
      operator: "is_true",
      value: true,
    };
  }

  return {
    id: `cond_${Date.now()}`,
    type,
    indicator: "rsi",
    operator: "<",
    value: 60,
  };
}

function normalizeRuleCondition(raw: any, fallbackId?: string): RuleCondition {
  return normalizeProfileRuleCondition(raw, fallbackId) as RuleCondition;
}

function hasBreakoutWithoutReference(value: any): boolean {
  if (Array.isArray(value)) return value.some(hasBreakoutWithoutReference);
  if (!value || typeof value !== "object") return false;
  const indicator = value.field || value.indicator;
  if (indicator === "breakout_distance_pct" && !BREAKOUT_REFERENCE_WINDOWS.includes(value.reference_window)) {
    return true;
  }
  return Object.values(value).some(hasBreakoutWithoutReference);
}

function normalizeBlockRule(raw: any, blockIndex = 0): BlockRule {
  const id = raw?.id || `block_loaded_${blockIndex}`;
  const base = {
    ...(raw || {}),
    id,
    name: raw?.name || "New Block",
    enabled: raw?.enabled !== false,
    logic: (raw?.logic || "AND").toUpperCase() === "OR" ? "OR" as const : "AND" as const,
    reason: raw?.reason || "",
    timeframe: raw?.timeframe,
    period: raw?.period,
  };

  if (Array.isArray(raw?.conditions) && raw.conditions.length > 0) {
    return {
      ...base,
      conditions: raw.conditions.map((condition: any, conditionIndex: number) => (
        normalizeRuleCondition(condition, `cond_loaded_block_${blockIndex}_${conditionIndex}`)
      )),
    };
  }

  if (raw?.type === "range") {
    return {
      ...base,
      logic: "OR",
      conditions: [
        {
          id: `cond_loaded_block_${blockIndex}_min`,
          type: "threshold",
          indicator: raw?.indicator || "rsi",
          operator: "<",
          value: raw?.min ?? 0,
        },
        {
          id: `cond_loaded_block_${blockIndex}_max`,
          type: "threshold",
          indicator: raw?.indicator || "rsi",
          operator: ">",
          value: raw?.max ?? 100,
        },
      ],
    };
  }

  if (raw?.type === "condition" && typeof raw?.condition === "string") {
    const match = raw.condition.match(/^([a-zA-Z0-9_]+)\s*([<>!=]=?|==)\s*([a-zA-Z0-9_]+)$/);
    if (match) {
      return {
        ...base,
        conditions: [
          {
            id: `cond_loaded_block_${blockIndex}_cmp`,
            type: "comparison",
            left: match[1],
            operator: match[2] === "=" ? "==" : match[2],
            right: match[3],
          },
        ],
      };
    }
  }

  return {
    ...base,
    conditions: [
      normalizeRuleCondition({
        ...(raw || {}),
        id: `cond_loaded_block_${blockIndex}_legacy`,
        type: raw?.type === "comparison" ? "comparison" : undefined,
        indicator: raw?.indicator,
        operator: raw?.operator,
        value: raw?.value,
        left: raw?.left,
        right: raw?.right,
      }),
    ],
  };
}

function normalizeEntryTrigger(raw: any, triggerIndex = 0): EntryTrigger {
  const normalized = normalizeRuleCondition(raw, `cond_loaded_entry_${triggerIndex}`);
  return {
    ...normalized,
    id: raw?.id || normalized.id,
    required: raw?.required === true,
    enabled: raw?.enabled !== false,
    timeframe: raw?.timeframe,
    period: raw?.period,
  };
}

function normalizeBuilderCondition(raw: any, index: number) {
  const condition = raw || {};
  return {
    ...condition,
    id: condition.id || `cond_loaded_${index}`,
    field: condition.field || condition.indicator || "rsi",
    operator: condition.operator || "==",
    value: condition.value,
  };
}

function normalizeProfileConfig(rawConfig: any) {
  return {
    ...DEFAULT_CONFIG,
    ...(rawConfig || {}),
    filters: {
      ...(rawConfig?.filters || {}),
      logic: rawConfig?.filters?.logic || "AND",
      conditions: (rawConfig?.filters?.conditions || []).map(normalizeBuilderCondition),
    },
    signals: {
      ...(rawConfig?.signals || {}),
      logic: rawConfig?.signals?.logic || "AND",
      conditions: (rawConfig?.signals?.conditions || []).map(normalizeBuilderCondition),
      scoring: rawConfig?.signals?.scoring ?? { ...DEFAULT_SCORING_CONFIG },
    },
    block_rules: {
      ...(rawConfig?.block_rules || {}),
      blocks: (rawConfig?.block_rules?.blocks || []).map(normalizeBlockRule),
    },
    entry_triggers: {
      ...(rawConfig?.entry_triggers || {}),
      logic: rawConfig?.entry_triggers?.logic || "AND",
      logic_preview_text: rawConfig?.entry_triggers?.logic_preview_text,
      conditions: (rawConfig?.entry_triggers?.conditions || []).map(normalizeEntryTrigger),
      scoring: rawConfig?.entry_triggers?.scoring ?? { ...DEFAULT_SCORING_CONFIG },
    },
  };
}

interface ScoreEngineConfigPanelProps {
  scoreRules: ScoreRule[];
  selectedIds: string[];
  onToggleRuleId: (id: string) => void;
  onClearSelection: () => void;
  isEnabled: boolean;
  weights: { liquidity: number; market_structure: number; momentum: number; signal: number };
  onUpdateWeights: (weights: any) => void;
  onToggleEnabled: (enabled: boolean) => void;
  testid?: string;
}

function ScoreEngineConfigPanel({
  scoreRules,
  selectedIds,
  onToggleRuleId,
  onClearSelection,
  isEnabled,
  weights,
  onUpdateWeights,
  onToggleEnabled,
  testid = "score-engine",
}: ScoreEngineConfigPanelProps) {
  const knownRuleIds = new Set(scoreRules.map((rule) => rule.id));
  const orphanSelectedIds = selectedIds.filter((id) => !knownRuleIds.has(id));
  return (
    <div className="space-y-6">
      <div className="space-y-3">
        <div>
          <h3 className="font-semibold text-[var(--text-primary)]">Score Engine Configuration</h3>
          <p className="text-[12px] text-[var(--text-secondary)]">
            Select which global scoring rules apply to this profile. Unselected rules will not affect the Alpha Score.
            {scoreRules.length === 0 && " (Configure scoring rules in Settings → Score Engine)"}
          </p>
        </div>
        {orphanSelectedIds.length > 0 && (
          <div
            className="rounded-lg border border-yellow-500/25 bg-yellow-500/8 px-3 py-2 text-[12px] text-yellow-400"
            data-testid={`${testid}-orphan-rule-ids`}
          >
            {orphanSelectedIds.length} regra{orphanSelectedIds.length > 1 ? "s" : ""} selecionada{orphanSelectedIds.length > 1 ? "s" : ""} neste
            profile não existe{orphanSelectedIds.length > 1 ? "m" : ""} na matriz global de Score:
            <span className="ml-1 font-mono">{orphanSelectedIds.join(", ")}</span>.
            {" "}Importe/salve a matriz com esses IDs em{" "}
            <a href="/settings/score" className="text-[var(--accent-primary)] hover:underline">Settings → Score Engine</a>.
          </div>
        )}
        {scoreRules.length > 0 ? (
          <div className="space-y-1.5" data-testid={`${testid}-rule-selection`}>
            {scoreRules.map((rule) => {
              const isExplicitlySelected = selectedIds.includes(rule.id);
              return (
                <div
                  key={rule.id}
                  className={`flex items-center gap-3 px-3 py-2 rounded-lg border cursor-pointer transition-colors ${
                    isExplicitlySelected
                      ? "bg-[var(--accent-primary)]/8 border-[var(--accent-primary)]/30"
                      : selectedIds.length > 0
                      ? "bg-[var(--bg-secondary)] border-[var(--border-subtle)] opacity-50"
                      : "bg-[var(--bg-secondary)] border-[var(--border-subtle)]"
                  }`}
                  onClick={() => onToggleRuleId(rule.id)}
                  data-testid={`${testid}-rule-toggle-${rule.id}`}
                >
                  <div className={`w-4 h-4 rounded border-2 flex items-center justify-center shrink-0 ${
                    isExplicitlySelected
                      ? "bg-[var(--accent-primary)] border-[var(--accent-primary)]"
                      : "border-[var(--border-default)]"
                  }`}>
                    {isExplicitlySelected && (
                      <svg className="w-2.5 h-2.5 text-white" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={3}>
                        <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
                      </svg>
                    )}
                  </div>
                  <div className="flex-1 min-w-0">
                    <span className="text-[13px] font-medium text-[var(--text-primary)]">
                      {rule.indicator}
                    </span>
                    <span className="text-[11px] text-[var(--text-tertiary)] ml-2">
                      {rule.operator} {rule.min != null && rule.max != null ? `${rule.min}–${rule.max}` : rule.value ?? ""}
                    </span>
                  </div>
                  <span className="text-[11px] text-[var(--text-tertiary)] capitalize shrink-0">
                    {(rule.category || "").replace("_", " ")}
                  </span>
                  <span className="text-[12px] font-mono font-semibold text-[var(--accent-primary)] shrink-0">
                    {rule.points} pts
                  </span>
                </div>
              );
            })}
            {selectedIds.length > 0 && (
              <button
                className="text-[11px] text-[var(--text-tertiary)] hover:text-[var(--text-secondary)] mt-1"
                onClick={onClearSelection}
                data-testid={`${testid}-rules-clear-selection`}
              >
                Clear selection (use all rules)
              </button>
            )}
          </div>
        ) : (
          <div className="p-4 text-center bg-[var(--bg-secondary)] rounded-lg border border-dashed border-[var(--border-subtle)]">
            <Target className="w-6 h-6 text-[var(--text-tertiary)] mx-auto mb-2" />
            <p className="text-[12px] text-[var(--text-tertiary)]">
              No global scoring rules configured. Go to{" "}
              <a href="/settings/score" className="text-[var(--accent-primary)] hover:underline">
                Settings → Score Engine
              </a>{" "}
              to add scoring rules.
            </p>
          </div>
        )}
      </div>

      <div className="space-y-3 pt-4 border-t border-[var(--border-subtle)]">
        <div className="flex items-center justify-between">
          <div>
            <h3 className="font-semibold text-[var(--text-primary)]">Alpha Score Weights</h3>
            <p className="text-[12px] text-[var(--text-secondary)]">Customize how the Alpha Score categories are weighted</p>
          </div>
          <label className="flex items-center gap-2 cursor-pointer">
            <span className="text-[12px] text-[var(--text-secondary)]">
              {isEnabled ? "Enabled" : "Disabled"}
            </span>
            <div
              className={`relative w-10 h-5 rounded-full transition-colors ${
                isEnabled ? "bg-[var(--accent-primary)]" : "bg-[var(--bg-secondary)]"
              }`}
              onClick={() => onToggleEnabled(!isEnabled)}
            >
              <div className={`absolute top-0.5 w-4 h-4 rounded-full bg-white transition-transform ${
                isEnabled ? "translate-x-5" : "translate-x-0.5"
              }`} />
            </div>
          </label>
        </div>
        {isEnabled ? (
          <WeightSliders weights={weights} onChange={onUpdateWeights} />
        ) : (
          <div className="p-8 text-center bg-[var(--bg-secondary)] rounded-lg">
            <p className="text-[var(--text-tertiary)] text-[13px]">
              Alpha Score Weights are disabled. Default weights will be used.
            </p>
          </div>
        )}
      </div>
    </div>
  );
}

export function ProfileBuilder({ profile, onSave, onCancel, onProfileStatusChanged }: ProfileBuilderProps) {
  const isMtfProfile = profile?.profile_type === "MTF_LAYER";
  const { config: globalScoreConfig } = useConfig("score");
  const { config: spotEngineConfig } = useConfig("spot_engine");
  const { config: indicatorConfig } = useConfig("indicators");
  const [name, setName]                     = useState(profile?.name || "");
  const [description, setDescription]       = useState(profile?.description || "");
  const [config, setConfig]                 = useState<any>(() => normalizeProfileConfig(profile?.config));
  const [profileRole, setProfileRole]       = useState<ProfileRole | null>(profile?.profile_role || null);
  const { data: producerCatalog } = useSWR<{ indicators: any[] }>("/config/score/catalog", (url: string) => apiGet<{ indicators: any[] }>(url), { revalidateOnFocus: false });
  const sourcePolicies = useMemo(
    () => withProfileProducerIdentities(withProfileCalculationIdentities(
      profileSourcePoliciesForEditor(spotEngineConfig, profile?.profile_type, profileRole, config), indicatorConfig,
    ), producerCatalog),
    [spotEngineConfig, indicatorConfig, producerCatalog, profile?.profile_type, profileRole, config.l3_order_flow_window_seconds],
  );
  const [activeTab, setActiveTab]           = useState<ActiveTab>("filters");
  const [testResult, setTestResult]         = useState<any>(null);
  const [testing, setTesting]               = useState(false);
  const [saving, setSaving]                 = useState(false);
  const [profileStatus, setProfileStatus]   = useState(() => ({
    is_active: profile?.is_active !== false,
    updated_at: profile?.updated_at || null,
  }));
  const [statusDialogOpen, setStatusDialogOpen] = useState(false);
  const [statusPreview, setStatusPreview]   = useState<ProfileStatusPreview | null>(null);
  const [statusReason, setStatusReason]     = useState("");
  const [statusLoading, setStatusLoading]   = useState(false);
  const [statusError, setStatusError]       = useState<string | null>(null);
  const [scoringEnabled, setScoringEnabled] = useState(
    profile?.config?.scoring?.enabled !== false
  );
  const [signalsScoringEnabled, setSignalsScoringEnabled] = useState(
    profile?.config?.signals?.scoring?.enabled !== false
  );
  const [entryTriggersScoringEnabled, setEntryTriggersScoringEnabled] = useState(
    profile?.config?.entry_triggers?.scoring?.enabled !== false
  );
  const scoreRules = useMemo<ScoreRule[]>(
    () => ((globalScoreConfig?.scoring_rules as ScoreRule[] | undefined) || []).map((rule) => ({
      ...rule,
      category: rule.category || "",
      points: Number(rule.points ?? 0),
    })),
    [globalScoreConfig]
  );

  useEffect(() => {
    setProfileStatus({
      is_active: profile?.is_active !== false,
      updated_at: profile?.updated_at || null,
    });
  }, [profile?.is_active, profile?.updated_at]);

  const handleSave = async () => {
    if (!name.trim()) { alert("Profile name is required"); return; }
    // Calculation identity is completed from governed config before its final validation.
    const structuralIssues = validateExecutionSections(config, "config", true).filter(
      issue => !["INDICATOR_PERIOD_REQUIRED", "TIMEFRAME_REQUIRED"].includes(issue.code),
    );
    if (structuralIssues.length > 0) {
      alert(`Configuração incompatível:\n${structuralIssues.slice(0, 8).map(formatPreflightIssue).join("\n")}`);
      return;
    }
    if (hasCurrentPriceThreshold(config.block_rules?.blocks)) {
      alert("Price é o preço atual do ativo. Em Block Rules, altere esta condição para Comparison e escolha o indicador de comparação.");
      return;
    }
    if (hasInvalidBetweenBounds(config)) {
      alert("Toda condição between exige Min e Max preenchidos, com Min menor ou igual a Max.");
      return;
    }
    if (hasBreakoutWithoutReference(config)) {
      alert("Breakout Distance % exige uma janela de referência (5m, 15m, 30m ou 1h).");
      return;
    }
    const requiresEntryFeatureIdentity = isMtfProfile || ![
      "universe_filter", "primary_filter", "score_engine",
    ].includes(String(profileRole || ""));
    let configForSave = config;
    if (requiresEntryFeatureIdentity) {
      const policies = sourcePolicies;
      const currentConfig = normalizeProfileConfig(profile?.config);
      const preparedFilters = prepareProfileFilterIdentities(
        configForSave, policies, currentConfig,
      );
      const preparedSignals = prepareProfileSignalIdentities(
        preparedFilters.config, policies, currentConfig,
      );
      const preparedTriggers = prepareProfileEntryTriggerIdentities(
        preparedSignals.config, policies, currentConfig,
      );
      const issues = [
        ...preparedFilters.issues, ...preparedSignals.issues,
        ...preparedTriggers.issues,
      ];
      if (issues.length > 0) {
        alert(
          "Não foi possível identificar a fonte governada de todas as Filters/Signals/Entry Triggers/Block Rules. "
          + "Revise as políticas de proveniência do Spot Engine antes de salvar:\n"
          + issues.slice(0, 8).join("\n"),
        );
        return;
      }
      configForSave = preparedTriggers.config;
    }
    // Block identities apply to L2 editors too, independently of entry gates.
    const preparedBlocks = prepareProfileBlockRuleIdentities(
      configForSave, sourcePolicies, normalizeProfileConfig(profile?.config),
    );
    if (preparedBlocks.issues.length) {
      alert("Revise a identidade dos Block Rules antes de salvar:\n" + preparedBlocks.issues.join("\n"));
      return;
    }
    configForSave = preparedBlocks.config;
    const identityIssues = validateExecutionSections(configForSave, "config", true);
    if (identityIssues.length) {
      alert(`Configuração incompatível:\n${identityIssues.map(formatPreflightIssue).join("\n")}`);
      return;
    }
    setSaving(true);
    const profileData = {
      name,
      description,
      config: serializeProfileEditorConfig(configForSave),
      profile_role: profileRole,
      pipeline_order: profileRole
        ? { universe_filter: 0, primary_filter: 1, score_engine: 2, acquisition_queue: 3 }[profileRole] ?? 99
        : 99,
      ...(profile?.id ? {
        expected_profile_version_id: profile.expected_profile_version_id,
        expected_profile_config_hash: profile.expected_profile_config_hash,
      } : {}),
    };
    try {
      await onSave(profileData);
    } finally {
      setSaving(false);
    }
  };

  const openStatusDialog = async () => {
    if (!profile?.id || !profileStatus.updated_at) return;
    setStatusDialogOpen(true);
    setStatusPreview(null);
    setStatusReason("");
    setStatusError(null);
    setStatusLoading(true);
    try {
      const preview = await apiPost<ProfileStatusPreview>(`/profiles/${profile.id}/status-preview`, {
        is_active: !profileStatus.is_active,
        reason: "Prévia solicitada pela interface",
        expected_updated_at: profileStatus.updated_at,
      });
      setStatusPreview(preview);
    } catch (error: unknown) {
      setStatusError(statusErrorMessage(error, "Não foi possível verificar o impacto da alteração."));
    } finally {
      setStatusLoading(false);
    }
  };

  const closeStatusDialog = () => {
    if (statusLoading) return;
    setStatusDialogOpen(false);
    setStatusPreview(null);
    setStatusReason("");
    setStatusError(null);
  };

  const applyStatusChange = async () => {
    if (!profile?.id || !profileStatus.updated_at || !statusReason.trim() || statusPreview?.allowed !== true) return;
    setStatusLoading(true);
    setStatusError(null);
    try {
      const result = await apiPatch<ProfileStatusResult>(`/profiles/${profile.id}/status`, {
        is_active: !profileStatus.is_active,
        reason: statusReason.trim(),
        expected_updated_at: profileStatus.updated_at,
      });
      setProfileStatus({
        is_active: result.profile.is_active,
        updated_at: result.profile.updated_at,
      });
      onProfileStatusChanged?.(result.profile);
      setStatusDialogOpen(false);
      setStatusPreview(null);
      setStatusReason("");
    } catch (error: unknown) {
      setStatusError(statusErrorMessage(error, "Não foi possível alterar o estado do profile."));
    } finally {
      setStatusLoading(false);
    }
  };

  const handleTest = async () => {
    setTesting(true);
    try {
      const prepared = prepareProfileBlockRuleIdentities(config, sourcePolicies, normalizeProfileConfig(profile?.config));
      if (prepared.issues.length) throw new Error("Block Rules: " + prepared.issues.join(", "));
      const result = await apiPost("/profiles/test-config", {
        config: serializeProfileEditorConfig(prepared.config),
        profile_role: profileRole,
      });
      setTestResult(result);
    } catch (e: any) {
      alert(`Test failed: ${e.message}`);
    }
    setTesting(false);
  };

  // ── Update helpers ──────────────────────────────────────────────────────────
  const updateFilters  = (conditions: Condition[], logic: string) =>
    setConfig((c: any) => ({ ...c, filters: { logic, conditions } }));

  const updateSignals  = (conditions: Condition[], logic: string) =>
    setConfig((c: any) => ({ ...c, signals: { ...c.signals, logic, conditions } }));

  const updateWeights  = (weights: any) =>
    setConfig((c: any) => ({ ...c, scoring: { ...c.scoring, weights } }));

  const toggleScoringRuleId = (ruleId: string) =>
    setConfig((c: any) => {
      const current: string[] = c.scoring?.selected_rule_ids ?? [];
      const next = current.includes(ruleId)
        ? current.filter((id: string) => id !== ruleId)
        : [...current, ruleId];
      return { ...c, scoring: { ...c.scoring, selected_rule_ids: next } };
    });

  const toggleScoringEnabled = (enabled: boolean) => {
    setScoringEnabled(enabled);
    setConfig((c: any) => ({ ...c, scoring: { ...c.scoring, enabled } }));
  };

  const toggleSignalsScoringRuleId = (ruleId: string) =>
    setConfig((c: any) => {
      const current: string[] = c.signals?.scoring?.selected_rule_ids ?? [];
      const next = current.includes(ruleId)
        ? current.filter((id: string) => id !== ruleId)
        : [...current, ruleId];
      return { ...c, signals: { ...c.signals, scoring: { ...c.signals?.scoring, selected_rule_ids: next } } };
    });

  const updateSignalsWeights = (weights: any) =>
    setConfig((c: any) => ({ ...c, signals: { ...c.signals, scoring: { ...c.signals?.scoring, weights } } }));

  const toggleSignalsScoringEnabled = (enabled: boolean) => {
    setSignalsScoringEnabled(enabled);
    setConfig((c: any) => ({ ...c, signals: { ...c.signals, scoring: { ...c.signals?.scoring, enabled } } }));
  };

  const toggleEntryTriggersScoringRuleId = (ruleId: string) =>
    setConfig((c: any) => {
      const current: string[] = c.entry_triggers?.scoring?.selected_rule_ids ?? [];
      const next = current.includes(ruleId)
        ? current.filter((id: string) => id !== ruleId)
        : [...current, ruleId];
      return { ...c, entry_triggers: { ...c.entry_triggers, scoring: { ...c.entry_triggers?.scoring, selected_rule_ids: next } } };
    });

  const updateEntryTriggersWeights = (weights: any) =>
    setConfig((c: any) => ({ ...c, entry_triggers: { ...c.entry_triggers, scoring: { ...c.entry_triggers?.scoring, weights } } }));

  const toggleEntryTriggersScoringEnabled = (enabled: boolean) => {
    setEntryTriggersScoringEnabled(enabled);
    setConfig((c: any) => ({ ...c, entry_triggers: { ...c.entry_triggers, scoring: { ...c.entry_triggers?.scoring, enabled } } }));
  };

  // ── Block Rules helpers ─────────────────────────────────────────────────────
  const addBlock = () =>
    setConfig((c: any) => ({
      ...c,
      block_rules: {
        ...c.block_rules,
        blocks: [
          ...(c.block_rules?.blocks || []),
          {
            id: `block_${Date.now()}`,
            name: "New Block",
            enabled: true,
            logic: "AND",
            conditions: [createRuleCondition("comparison")],
            reason: "",
          },
        ],
      },
    }));

  const removeBlock = (id: string) =>
    setConfig((c: any) => ({
      ...c,
      block_rules: { ...c.block_rules, blocks: (c.block_rules?.blocks || []).filter((b: BlockRule) => b.id !== id) },
    }));

  const updateBlock = (id: string, field: string, value: any) =>
    setConfig((c: any) => ({
      ...c,
      block_rules: {
        ...c.block_rules,
        blocks: (c.block_rules?.blocks || []).map((b: BlockRule) => b.id === id
          ? field === "timeframe" ? setProfileBlockTimeframe(b, value, c.default_timeframe || "5m") : { ...b, [field]: value }
          : b),
      },
    }));

  const addBlockCondition = (blockId: string) =>
    setConfig((c: any) => ({
      ...c,
      block_rules: {
        ...c.block_rules,
        blocks: (c.block_rules?.blocks || []).map((block: BlockRule) => (
          block.id === blockId
            ? { ...block, conditions: [...(block.conditions || []), createRuleCondition("comparison")] }
            : block
        )),
      },
    }));

  const updateBlockCondition = (blockId: string, conditionId: string, updates: Partial<RuleCondition>) =>
    setConfig((c: any) => ({
      ...c,
      block_rules: {
        ...c.block_rules,
        blocks: (c.block_rules?.blocks || []).map((block: BlockRule) => (
          block.id === blockId
            ? {
                ...block,
                conditions: (block.conditions || []).map((condition) => (
                  condition.id === conditionId ? updateProfileConditionIndicator(condition, updates) : condition
                )),
              }
            : block
        )),
      },
    }));

  const removeBlockCondition = (blockId: string, conditionId: string) =>
    setConfig((c: any) => ({
      ...c,
      block_rules: {
        ...c.block_rules,
        blocks: (c.block_rules?.blocks || []).map((block: BlockRule) => (
          block.id === blockId
            ? {
                ...block,
                conditions: (block.conditions || []).filter((condition) => condition.id !== conditionId),
              }
            : block
        )),
      },
    }));

  // ── Entry Trigger helpers ───────────────────────────────────────────────────
  const addTrigger = () =>
    setConfig((c: any) => ({
      ...c,
      entry_triggers: {
        ...c.entry_triggers,
        conditions: [
          ...(c.entry_triggers?.conditions || []),
          {
            ...createRuleCondition("comparison"),
            id: `entry_${Date.now()}`,
            required: false,
            enabled: true,
          },
        ],
      },
    }));

  const removeTrigger = (id: string) =>
    setConfig((c: any) => ({
      ...c,
      entry_triggers: {
        ...c.entry_triggers,
        conditions: (c.entry_triggers?.conditions || []).filter((t: EntryTrigger) => t.id !== id),
      },
    }));

  const updateTrigger = (id: string, field: string, value: any) =>
    setConfig((c: any) => ({
      ...c,
      entry_triggers: {
        ...c.entry_triggers,
        conditions: (c.entry_triggers?.conditions || []).map((t: EntryTrigger) =>
          t.id === id
            ? {
                ...(
                  ["type", "indicator", "left", "right"].includes(field)
                    ? withoutProfileFeatureIdentity(t as unknown as Record<string, unknown>)
                    : t
                ),
                [field]: value,
              }
            : t
        ),
      },
    }));

  const updateEntryLogic = (logic: string) =>
    setConfig((c: any) => ({ ...c, entry_triggers: { ...c.entry_triggers, logic } }));

  const buildEntryLogicPreview = (
    conditions: EntryTrigger[],
    defaultTimeframe: string,
    logic: string,
  ) => {
    const describe = (trigger: EntryTrigger, requiredLabel = false) => {
      const identity = profileTemporalIdentity(trigger, sourcePolicies, defaultTimeframe);
      const tf = identity.source === "decision_context" ? "" : ` (${identity.label})`;
      let conditionText = "";

      if (trigger.type === "comparison") {
        conditionText = trigger.operator === "between"
          ? `${trigger.left} between ${trigger.min} and ${trigger.max}`
          : `${trigger.left} ${trigger.operator} ${trigger.right}`;
      } else if (trigger.type === "boolean") {
        const booleanValue =
          trigger.operator === "is_false" || trigger.value === false
            ? "False"
            : trigger.operator === "is_true" || trigger.value === true
              ? "True"
              : String(trigger.value ?? trigger.operator ?? "True");
        conditionText = `${trigger.indicator}${tf} = ${booleanValue}`;
      } else if (trigger.operator === "between") {
        conditionText = `between ${trigger.min} and ${trigger.max}`;
      } else {
        conditionText = `${trigger.operator} ${trigger.value}`;
      }

      if (trigger.type === "comparison") {
        return `  ${requiredLabel ? "[REQUIRED] " : ""}${conditionText}${tf}`.trimEnd();
      }

      return `  ${requiredLabel ? "[REQUIRED] " : ""}${trigger.indicator}${tf} ${conditionText}`.trimEnd();
    };

    const required = conditions.filter((t) => t.enabled && t.required);
    const optional = conditions.filter((t) => t.enabled && !t.required);
    const lines: string[] = ["IF ("];

    if (required.length > 0) {
      lines.push(required.map((trigger) => describe(trigger, true)).join("\n  AND\n"));
    }

    if (optional.length > 0) {
      if (required.length > 0) lines.push("  AND");
      lines.push("  (");
      lines.push(optional.map((trigger) => describe(trigger)).join(`\n    ${logic}\n`));
      lines.push("  )");
    }

    if (required.length === 0 && optional.length === 0) {
      lines.push("  No active entry triggers");
    }

    lines.push(") → ALLOW TRADE ENTRY");
    return lines.join("\n");
  };

  // ── Normalização safety-net (frontend) ─────────────────────────────────────
  const normalizePresetConfig = (incoming: any): any => {
    const FIELD_ALIASES: Record<string, string> = {
      "change_24h_pct":   "change_24h",
      "price_change_24h": "change_24h",
      "change_pct_24h":   "change_24h",
      "atr_pct":          "atr_percent",
      "atr_percentage":   "atr_percent",
      "bollinger_width":  "bb_width",
      "stochastic_k":     "stoch_k",
      "stochastic_d":     "stoch_d",
      "z_score":          "zscore",
    };

    const fixConditions = (conditions: any[]): any[] => {
      if (!Array.isArray(conditions)) return conditions;
      return conditions.map((cond) => {
        let field = cond.field || cond.indicator || "";
        let value = cond.value;
        if (FIELD_ALIASES[field]) field = FIELD_ALIASES[field];
        if (typeof value === "string") {
          const parsed = parseFloat(value.replace(",", "."));
          if (!isNaN(parsed)) value = parsed;
        }
        if (field === "volume_24h" && typeof value === "number") {
          const abs = Math.abs(value);
          if (value < 0)       field = "change_24h";
          else if (abs <= 5)   field = "atr_percent";
          else if (abs <= 100) field = "change_24h";
        }
        return { ...cond, field, value };
      });
    };

    const fixBlocks = (blocks: any[]): any[] => {
      if (!Array.isArray(blocks)) return [];
      return blocks.map((block) => normalizeBlockRule({
        ...block,
        indicator: FIELD_ALIASES[block.indicator || ""] || block.indicator,
      }));
    };

    return {
      ...incoming,
      filters: incoming.filters ? {
        ...incoming.filters,
        conditions: fixConditions(incoming.filters.conditions ?? []),
      } : incoming.filters,
      signals: incoming.signals ? {
        ...incoming.signals,
        conditions: fixConditions(incoming.signals.conditions ?? []),
        scoring: incoming.signals.scoring ?? { ...DEFAULT_SCORING_CONFIG },
      } : { logic: "AND", conditions: [], scoring: { ...DEFAULT_SCORING_CONFIG } },
      block_rules: incoming.block_rules ? {
        ...incoming.block_rules,
        blocks: fixBlocks(incoming.block_rules.blocks ?? []),
      } : { blocks: [] },
      entry_triggers: incoming.entry_triggers ? {
        logic: incoming.entry_triggers.logic || "AND",
        logic_preview_text: incoming.entry_triggers.logic_preview_text,
        conditions: fixConditions(incoming.entry_triggers.conditions ?? []).map((c: any) => normalizeEntryTrigger({
          ...c,
          indicator: c.field || c.indicator || "rsi",
          enabled: c.enabled !== false,
          required: c.required || false,
        })),
        scoring: incoming.entry_triggers.scoring ?? { ...DEFAULT_SCORING_CONFIG },
      } : { logic: "AND", conditions: [], scoring: { ...DEFAULT_SCORING_CONFIG } },
    };
  };

  const handlePresetIASuccess = (result: any) => {
    if (result?.config) {
      const normalized = normalizePresetConfig(result.config);
      setConfig(normalized);
      if (normalized.scoring?.enabled !== undefined) {
        setScoringEnabled(normalized.scoring.enabled !== false);
      }
      if (normalized.signals?.scoring?.enabled !== undefined) {
        setSignalsScoringEnabled(normalized.signals.scoring.enabled !== false);
      }
      if (normalized.entry_triggers?.scoring?.enabled !== undefined) {
        setEntryTriggersScoringEnabled(normalized.entry_triggers.scoring.enabled !== false);
      }
    }
  };

  const blocks: BlockRule[]           = config.block_rules?.blocks || [];
  const entryConditions: EntryTrigger[] = config.entry_triggers?.conditions || [];
  const entryLogic: string            = config.entry_triggers?.logic || "AND";
  const autoEntryLogicPreview = useMemo(
    () => buildEntryLogicPreview(entryConditions, config.default_timeframe || "5m", entryLogic),
    [entryConditions, config.default_timeframe, entryLogic]
  );

  const TABS: { key: ActiveTab; label: string; count?: number; icon?: React.ReactNode }[] = [
    { key: "filters",       label: "Filters",       count: config.filters?.conditions?.length ?? 0 },
    { key: "scoring",       label: "Scoring" },
    { key: "signals",       label: "Signals",       count: config.signals?.conditions?.length ?? 0 },
    { key: "block_rules",   label: "Block Rules",   count: blocks.filter(b => b.enabled).length,   icon: <ShieldOff className="w-3.5 h-3.5" /> },
    { key: "entry_triggers",label: "Entry Triggers",count: entryConditions.filter(t => t.enabled).length, icon: <Zap className="w-3.5 h-3.5" /> },
  ];

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center gap-4">
        <button className="btn btn-secondary p-2" onClick={onCancel} data-testid="back-btn">
          <ArrowLeft className="w-4 h-4" />
        </button>
        <div className="flex-1">
          <div className="flex items-center gap-3">
            <h1 className="text-2xl font-bold tracking-tight text-[var(--text-primary)]">
              {profile ? "Edit Profile" : "Create Profile"}
            </h1>
            {profile?.id && (
              <span
                data-testid="profile-status-badge"
                className={`rounded-full border px-2.5 py-1 text-[10px] font-bold tracking-[0.14em] ${
                  profileStatus.is_active
                    ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                    : "border-slate-500/40 bg-slate-500/10 text-slate-300"
                }`}
              >
                {profileStatus.is_active ? "ATIVO" : "INATIVO"}
              </span>
            )}
          </div>
          <p className="text-[var(--text-secondary)] text-[13px]">Define your strategy configuration</p>
        </div>
        {profile?.id && (
          <button
            type="button"
            data-testid="profile-status-action"
            onClick={openStatusDialog}
            className={`btn border ${
              profileStatus.is_active
                ? "border-amber-500/40 bg-amber-500/10 text-amber-200 hover:bg-amber-500/20"
                : "border-emerald-500/40 bg-emerald-500/10 text-emerald-200 hover:bg-emerald-500/20"
            }`}
          >
            {profileStatus.is_active ? <PowerOff className="mr-2 h-4 w-4" /> : <Power className="mr-2 h-4 w-4" />}
            {profileStatus.is_active ? "Inativar profile" : "Reativar profile"}
          </button>
        )}
        {profile?.id && (
          <PresetIAButton
            profileId={profile.id}
            profileRole={profileRole ?? profile.profile_role}
            size="sm"
            onSuccess={handlePresetIASuccess}
          />
        )}
        <button className="btn btn-secondary" onClick={handleTest} disabled={testing} data-testid="test-config-btn">
          <Play className="w-4 h-4 mr-2" />
          {testing ? "Testing..." : "Test Config"}
        </button>
        <button className="btn btn-primary" onClick={handleSave} disabled={saving} data-testid="save-profile-btn">
          <Save className="w-4 h-4 mr-2" />
          {saving ? "Saving..." : "Save Profile"}
        </button>
      </div>

      {isMtfProfile && (
        <div
          data-testid="mtf-governed-editor-notice"
          className="rounded-xl border border-violet-400/25 bg-violet-400/[0.08] px-4 py-3 text-sm text-violet-100"
        >
          Edição manual governada: ao salvar, o sistema valida o contrato atual,
          registra a auditoria e cria uma nova versão imutável Shadow.
        </div>
      )}

      {statusDialogOpen && (
        <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm" data-testid="profile-status-dialog">
          <div className="w-full max-w-xl overflow-hidden rounded-2xl border border-white/10 bg-[#10131d] shadow-2xl shadow-black/60">
            <div className="border-b border-white/10 px-6 py-5">
              <div className="flex items-start gap-3">
                <div className={`rounded-xl p-2.5 ${profileStatus.is_active ? "bg-amber-500/10 text-amber-300" : "bg-emerald-500/10 text-emerald-300"}`}>
                  {profileStatus.is_active ? <PowerOff className="h-5 w-5" /> : <Power className="h-5 w-5" />}
                </div>
                <div>
                  <h2 className="text-lg font-semibold text-white">
                    {profileStatus.is_active ? "Inativar profile" : "Reativar profile"}
                  </h2>
                  <p className="mt-1 text-sm text-slate-400">
                    {profile?.name} · {(profileRole || profile?.profile_role || "sem camada").toString().toUpperCase()}
                  </p>
                </div>
              </div>
            </div>

            <div className="space-y-4 px-6 py-5">
              {statusLoading && !statusPreview ? (
                <div className="flex items-center gap-3 rounded-xl border border-white/10 bg-white/[0.03] p-4 text-sm text-slate-300">
                  <Loader2 className="h-4 w-4 animate-spin" /> Verificando associações e contrato…
                </div>
              ) : null}

              {statusError && (
                <div className="rounded-xl border border-red-500/30 bg-red-500/10 p-4 text-sm text-red-200">{statusError}</div>
              )}

              {statusPreview && (
                <>
                  <div className="rounded-xl border border-white/10 bg-white/[0.03] p-4 text-sm text-slate-300">
                    {profileStatus.is_active
                      ? "Novos candidatos, sinais, shadows e ordens deste profile serão interrompidos."
                      : "As regras, a versão e o vínculo atuais serão validados novamente antes da reativação."}
                    <p className="mt-2 text-emerald-300">Trades e shadows já abertos continuarão sendo acompanhados normalmente.</p>
                  </div>

                  <div>
                    <p className="mb-2 text-xs font-semibold uppercase tracking-[0.12em] text-slate-500">Watchlists impactadas</p>
                    {statusPreview.watchlists?.length ? (
                      <div className="max-h-36 space-y-2 overflow-y-auto">
                        {statusPreview.watchlists.map((watchlist: any) => (
                          <div key={watchlist.id} className="flex items-center justify-between rounded-lg border border-white/10 bg-black/20 px-3 py-2 text-sm">
                            <span className="text-slate-200">{watchlist.name}</span>
                            <span className="rounded-md bg-white/5 px-2 py-1 text-[10px] font-bold text-slate-400">{watchlist.level}</span>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <p className="text-sm text-slate-500">Nenhuma associação atual.</p>
                    )}
                  </div>

                  {statusPreview.blockers?.length > 0 && (
                    <div className="flex gap-3 rounded-xl border border-amber-500/30 bg-amber-500/10 p-4 text-sm text-amber-100">
                      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                      <p>Este profile alimenta uma camada upstream. Associe um substituto ou desabilite corretamente o contrato antes de inativá-lo.</p>
                    </div>
                  )}

                  <div>
                    <label className="mb-2 block text-xs font-semibold uppercase tracking-[0.12em] text-slate-500">Justificativa obrigatória</label>
                    <textarea
                      value={statusReason}
                      onChange={(event) => setStatusReason(event.target.value)}
                      rows={3}
                      data-testid="profile-status-reason"
                      placeholder="Descreva o motivo operacional desta alteração"
                      className="w-full resize-none rounded-xl border border-white/10 bg-black/25 px-3 py-3 text-sm text-white outline-none transition focus:border-blue-500/60"
                    />
                  </div>
                </>
              )}
            </div>

            <div className="flex justify-end gap-3 border-t border-white/10 bg-black/15 px-6 py-4">
              <button type="button" className="btn btn-secondary" onClick={closeStatusDialog} disabled={statusLoading}>Cancelar</button>
              <button
                type="button"
                data-testid="confirm-profile-status"
                onClick={applyStatusChange}
                disabled={statusLoading || !statusReason.trim() || statusPreview?.allowed !== true}
                className={`btn ${profileStatus.is_active ? "bg-amber-500 text-black hover:bg-amber-400" : "bg-emerald-500 text-black hover:bg-emerald-400"} disabled:cursor-not-allowed disabled:opacity-40`}
              >
                {statusLoading && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                {profileStatus.is_active ? "Confirmar inativação" : "Confirmar reativação"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Basic Info + Watchlist */}
      <div className="card">
        <div className="card-body p-6 space-y-4">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="space-y-2">
              <label className="label">Profile Name</label>
              <input
                className="input"
                placeholder="e.g., High Volume Momentum"
                value={name}
                onChange={(e) => setName(e.target.value)}
                readOnly={isMtfProfile}
                data-testid="profile-name-input"
              />
            </div>
            <div className="space-y-2">
              <label className="label">Default Timeframe</label>
              <select
                className="input"
                value={config.default_timeframe || "5m"}
                onChange={(e) => setConfig((c: any) => setProfileDefaultTimeframe(c, e.target.value))}
                data-testid="default-timeframe-select"
              >
                {TIMEFRAME_OPTIONS.map((tf) => (
                  <option key={tf.value} value={tf.value}>{tf.label}</option>
                ))}
              </select>
              <p className="text-[11px] text-[var(--text-tertiary)]">
                Ao selecionar, aplica a todos os indicadores de candles do profile, inclusive os já inseridos.
                Capitalização, preço atual, livro de ofertas e janelas de fluxo não são alterados.
              </p>
            </div>
          </div>

          {!isMtfProfile && profileRole === "acquisition_queue" && (
            <div className="space-y-2">
              <label className="label" htmlFor="profile-flow-window">Janela de fluxo do perfil</label>
              <select id="profile-flow-window" className="input"
                value={config.l3_order_flow_window_seconds ?? ""}
                onChange={(e) => setConfig((c: any) => setProfileFlowWindow(c, Number(e.target.value)))}>
                <option value="" disabled>Coleta legada (sem seleção por perfil)</option>
                <option value={60}>1 minuto (60 s)</option>
                <option value={300}>5 minutos (300 s)</option>
              </select>
              <p className="text-[11px] text-[var(--text-tertiary)]">
                Janela móvel de negócios para Taker Ratio, Volume Delta e seus volumes de compra/venda,
                em todas as condições deste perfil. Aguarda dados completos antes de avaliar.
              </p>
            </div>
          )}

          <div className="space-y-2">
            <label className="label">Description</label>
            <textarea
              className="input min-h-[80px]"
              placeholder="Describe your strategy..."
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              data-testid="profile-description-input"
            />
          </div>

          <div className="pt-2">
            <ProfileRoleSelector
              value={profileRole}
              onChange={(role) => setProfileRole(role)}
              disabled={isMtfProfile}
            />
          </div>
        </div>
      </div>

      {/* Tabs */}
      <div className="flex border-b border-[var(--border-default)] overflow-x-auto">
        {TABS.map(({ key, label, count, icon }) => (
          <button
            key={key}
            className={`flex items-center gap-1.5 px-4 py-2 text-sm font-medium transition-colors whitespace-nowrap ${
              activeTab === key
                ? "text-[var(--accent-primary)] border-b-2 border-[var(--accent-primary)]"
                : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            }`}
            onClick={() => setActiveTab(key)}
            data-testid={`tab-${key}`}
          >
            {icon}
            {label}
            {count !== undefined && (
              <span className="ml-1 px-1.5 py-0.5 rounded-full bg-[var(--bg-hover)] text-[11px]">
                {count}
              </span>
            )}
          </button>
        ))}
      </div>

      {/* Tab Content */}
      <div className="card">
        <div className="card-body p-6">

          {/* ── FILTERS ── */}
          {activeTab === "filters" && (
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <div>
                  <h3 className="font-semibold text-[var(--text-primary)]">Filter Conditions</h3>
                  <p className="text-[12px] text-[var(--text-secondary)]">Assets must pass these binary conditions to be included. Scoring rules are configured in the Scoring tab.</p>
                </div>
                <select
                  className="input w-24"
                  value={config.filters?.logic ?? "AND"}
                  onChange={(e) => updateFilters(config.filters?.conditions ?? [], e.target.value)}
                  data-testid="filter-logic-select"
                >
                  <option value="AND">AND</option>
                  <option value="OR">OR</option>
                </select>
              </div>
              <ConditionBuilder
                conditions={config.filters?.conditions ?? []}
                onChange={(conditions) => updateFilters(conditions, config.filters?.logic ?? "AND")}
                section="filters"
                showRequired={false}
                defaultTimeframe={config.default_timeframe || "5m"}
                sourcePolicies={sourcePolicies}
                scoreRules={scoreRules}
              />
            </div>
          )}

          {/* ── SCORING ── */}
          {activeTab === "scoring" && (
            <ScoreEngineConfigPanel
              scoreRules={scoreRules}
              selectedIds={config.scoring?.selected_rule_ids ?? []}
              onToggleRuleId={toggleScoringRuleId}
              onClearSelection={() => setConfig((c: any) => ({ ...c, scoring: { ...c.scoring, selected_rule_ids: [] } }))}
              isEnabled={scoringEnabled}
              weights={config.scoring?.weights ?? { liquidity: 25, market_structure: 25, momentum: 25, signal: 25 }}
              onUpdateWeights={updateWeights}
              onToggleEnabled={toggleScoringEnabled}
              testid="scoring"
            />
          )}

          {/* ── SIGNALS ── */}
          {activeTab === "signals" && (
            <div className="space-y-6">
              <ScoreEngineConfigPanel
                scoreRules={scoreRules}
                selectedIds={config.signals?.scoring?.selected_rule_ids ?? []}
                onToggleRuleId={toggleSignalsScoringRuleId}
                onClearSelection={() => setConfig((c: any) => ({ ...c, signals: { ...c.signals, scoring: { ...c.signals?.scoring, selected_rule_ids: [] } } }))}
                isEnabled={signalsScoringEnabled}
                weights={config.signals?.scoring?.weights ?? { liquidity: 25, market_structure: 25, momentum: 25, signal: 25 }}
                onUpdateWeights={updateSignalsWeights}
                onToggleEnabled={toggleSignalsScoringEnabled}
                testid="signals-scoring"
              />
              <div className="space-y-4 pt-4 border-t border-[var(--border-subtle)]">
                <div className="flex items-center justify-between">
                  <div>
                    <h3 className="font-semibold text-[var(--text-primary)]">Signal Entry Conditions</h3>
                    <p className="text-[12px] text-[var(--text-secondary)]">Define when a trading signal should be triggered</p>
                  </div>
                  <select
                    className="input w-24"
                    value={config.signals?.logic ?? "AND"}
                    onChange={(e) => updateSignals(config.signals?.conditions ?? [], e.target.value)}
                    data-testid="signal-logic-select"
                  >
                    <option value="AND">AND</option>
                    <option value="OR">OR</option>
                  </select>
                </div>
                <ConditionBuilder
                  conditions={config.signals?.conditions ?? []}
                  onChange={(conditions) => updateSignals(conditions, config.signals?.logic ?? "AND")}
                  section="signals"
                  showRequired={true}
                  defaultTimeframe={config.default_timeframe || "5m"}
                  sourcePolicies={sourcePolicies}
                />
              </div>
            </div>
          )}

          {/* ── BLOCK RULES ── */}
          {activeTab === "block_rules" && (
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <div>
                  <h3 className="font-semibold text-[var(--text-primary)]">Block Rules</h3>
                  <p className="text-[12px] text-[var(--text-secondary)]">
                    Hard veto conditions — assets matching any rule are immediately blocked from the watchlist
                  </p>
                </div>
                <button onClick={addBlock} className="btn btn-secondary text-[12px] px-3 py-1.5">
                  <Plus className="w-3.5 h-3.5 mr-1" />
                  Add Block
                </button>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {blocks.map((block) => (
                  <div
                    key={block.id}
                    className={`card ${block.enabled ? "border-l-4 border-l-[var(--color-loss)]" : "opacity-60"}`}
                  >
                    <div className="p-4 space-y-3">
                      <div className="flex items-center justify-between gap-2">
                        <input
                          type="text"
                          className="input h-8 text-[13px] font-semibold flex-1"
                          value={block.name}
                          onChange={(e) => updateBlock(block.id, "name", e.target.value)}
                          placeholder="Block name"
                        />
                        <div className="flex items-center gap-2 shrink-0">
                          <div
                            className={`toggle ${block.enabled ? "active" : ""}`}
                            onClick={() => updateBlock(block.id, "enabled", !block.enabled)}
                          >
                            <div className="knob" />
                          </div>
                          <button
                            onClick={() => removeBlock(block.id)}
                            className="btn-icon w-7 h-7 flex items-center justify-center hover:text-[var(--color-loss)]"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>

                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="text-[11px] text-[var(--text-secondary)]">Logic</span>
                          <select
                            className="input h-8 w-20 text-[12px]"
                            value={block.logic || "AND"}
                            onChange={(e) => updateBlock(block.id, "logic", e.target.value)}
                          >
                            <option value="AND">AND</option>
                            <option value="OR">OR</option>
                          </select>
                        </div>
                        <button
                          type="button"
                          className="btn btn-secondary text-[11px] px-2.5 py-1"
                          onClick={() => addBlockCondition(block.id)}
                        >
                          <Plus className="w-3.5 h-3.5 mr-1" />
                          Condition
                        </button>
                      </div>

                      {/* Timeframe / Period overrides */}
                      {block.conditions.some(blockConditionHasTimeframe) && (
                        <div className="grid grid-cols-2 gap-2">
                          <div className="space-y-1">
                            <label className="label text-[11px]">Timeframe</label>
                            <select
                              className="input h-8 text-[12px]"
                              value={block.timeframe || ""}
                              aria-label="Timeframe do bloco"
                              onChange={(e) => updateBlock(block.id, "timeframe", e.target.value || undefined)}
                            >
                              <option value="">{config.default_timeframe || "5m"} (default)</option>
                              {TIMEFRAME_OPTIONS.map((tf) => (
                                <option key={tf.value} value={tf.value}>{tf.label}</option>
                              ))}
                            </select>
                          </div>
                          <div className="text-[11px] text-[var(--text-tertiary)] flex items-end pb-2">
                            Shared across this block rule
                          </div>
                        </div>
                      )}

                      <div className="space-y-2">
                        {block.conditions.map((condition) => (
                          <div key={condition.id} className="flex items-center gap-2 flex-wrap rounded-md border border-[var(--border-subtle)] p-2">
                            <select
                              className="input h-8 text-[12px] min-w-[120px]"
                              value={condition.type}
                              onChange={(e) => {
                                const nextCondition = createRuleCondition(e.target.value as RuleConditionType);
                                updateBlockCondition(block.id, condition.id, {
                                  type: nextCondition.type,
                                  indicator: nextCondition.indicator,
                                  left: nextCondition.left,
                                  right: nextCondition.right,
                                  operator: nextCondition.operator,
                                  value: nextCondition.value,
                                  min: nextCondition.min,
                                  max: nextCondition.max,
                                });
                              }}
                            >
                              {RULE_TYPE_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>{option.label}</option>
                              ))}
                            </select>

                            <FeatureTemporalIdentity condition={condition} policies={sourcePolicies} defaultTimeframe={block.timeframe || config.default_timeframe || "5m"} />
                            {["liquidity_score", "orderbook_depth_usdt", "rvol_strict"].includes(condition.indicator || "") && (
                              <div className="w-full text-xs text-[var(--text-secondary)] space-y-2">
                                <p>{condition.indicator === "liquidity_score" ? "Componente do score de liquidez calculado pelo motor de score. Fonte: robust_score."
                                  : condition.indicator === "orderbook_depth_usdt" ? "Snapshot do livro Gate: soma em USDT dos níveis de compra e venda coletados. Uma leitura ausente ou vencida permanece indisponível."
                                  : "Volume do candle fechado dividido pela média dos candles anteriores, excluindo o candle avaliado da média. O período segue a configuração do produtor."}</p>
                                <label className="flex items-center gap-2">Validade máxima dos dados (segundos)
                                  <input type="number" min="1" step="1" className="input h-8 w-28"
                                    aria-label="Validade máxima do indicador"
                                    value={condition.max_age_seconds ?? (condition.indicator === "rvol_strict" ? candlePolicyForTimeframe(sourcePolicies.ohlcv || {}, block.timeframe || config.default_timeframe || "").max_age_seconds : sourcePolicies[condition.indicator === "liquidity_score" ? "decision_context" : "live_order_book"]?.max_age_seconds) as number ?? ""}
                                    placeholder="Configurar"
                                    onChange={(e) => updateBlockCondition(block.id, condition.id, { max_age_seconds: e.target.value === "" ? undefined : Number(e.target.value) })} />
                                </label>
                                {!producerCatalog && <p className="text-amber-400">Aguardando o catálogo de origem dos indicadores.</p>}
                              </div>
                            )}
                            {condition.type === "comparison" ? (
                              <>
                                <select
                                  className="input h-8 text-[12px] min-w-[120px]"
                                  value={condition.left || "price"}
                                  onChange={(e) => updateBlockCondition(block.id, condition.id, { left: e.target.value })}
                                >
                                  {optionsWithUnsupportedIndicator(BLOCK_COMPARABLE_NUMERIC_RULE_INDICATORS, condition.left || "price").map((indicator) => (
                                    <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                                  ))}
                                </select>
                                {(PROFILE_PERIOD_DEFAULTS[condition.left || ""] !== undefined || STRATEGY_PROFILE_INDICATOR_MAP.get(condition.left || "")?.requiresPeriod) && (
                                  <input
                                    type="number"
                                    className="input h-8 w-20 text-[12px] font-mono text-center"
                                    value={condition.period ?? (condition.indicator === "rvol_strict" ? producerCatalog?.indicators.find((row: any) => row.id === "rvol_strict")?.calculation?.period : "") ?? ""}
                                    onChange={(e) => {
                                      const v = parseInt(e.target.value, 10);
                                      updateBlockCondition(block.id, condition.id, { period: isNaN(v) ? undefined : v });
                                    }}
                                    placeholder={PROFILE_PERIOD_DEFAULTS[condition.left || ""] == null ? "Período ADX" : `P:${PROFILE_PERIOD_DEFAULTS[condition.left || ""]}`}
                                    title={PROFILE_PERIOD_DEFAULTS[condition.left || ""] == null ? "Período do ADX usado em DI+ e DI-" : `Period (default: ${PROFILE_PERIOD_DEFAULTS[condition.left || ""]})`}
                                  />
                                )}
                                <select
                                  className="input h-8 text-[12px] w-20"
                                  value={condition.operator}
                                  onChange={(e) => updateBlockCondition(block.id, condition.id, {
                                    operator: e.target.value,
                                    min: undefined,
                                    max: undefined,
                                  })}
                                >
                                  {COMPARISON_OPERATORS.map((operator) => (
                                    <option key={operator} value={operator}>{operator}</option>
                                  ))}
                                </select>
                                {condition.operator === "between" ? (
                                  <>
                                    <input
                                      type="number"
                                      className="input h-8 w-20 text-[12px] font-mono"
                                      value={condition.min ?? ""}
                                      onChange={(e) => updateBlockCondition(block.id, condition.id, { min: e.target.value === "" ? undefined : Number(e.target.value) })}
                                      placeholder="Min"
                                      required
                                    />
                                    <input
                                      type="number"
                                      className="input h-8 w-20 text-[12px] font-mono"
                                      value={condition.max ?? ""}
                                      onChange={(e) => updateBlockCondition(block.id, condition.id, { max: e.target.value === "" ? undefined : Number(e.target.value) })}
                                      placeholder="Max"
                                      required
                                    />
                                  </>
                                ) : (
                                  <select
                                    className="input h-8 text-[12px] min-w-[120px]"
                                    value={condition.right || "ema9"}
                                    onChange={(e) => updateBlockCondition(block.id, condition.id, { right: e.target.value })}
                                  >
                                    {optionsWithUnsupportedIndicator(BLOCK_COMPARABLE_NUMERIC_RULE_INDICATORS, condition.right || "ema9").map((indicator) => (
                                      <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                                    ))}
                                  </select>
                                )}
                              </>
                            ) : condition.type === "boolean" ? (
                              <>
                                <select
                                  className="input h-8 text-[12px] min-w-[140px]"
                                  value={condition.indicator || "ema9_gt_ema21"}
                                  onChange={(e) => updateBlockCondition(block.id, condition.id, { indicator: e.target.value })}
                                >
                                  {optionsWithUnsupportedIndicator(BLOCK_BOOLEAN_RULE_INDICATORS, condition.indicator || "ema9_gt_ema21").map((indicator) => (
                                    <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                                  ))}
                                </select>
                                {(PROFILE_PERIOD_DEFAULTS[condition.indicator || ""] !== undefined || STRATEGY_PROFILE_INDICATOR_MAP.get(condition.indicator || "")?.requiresPeriod) && (
                                  <input
                                    type="number"
                                    className="input h-8 w-20 text-[12px] font-mono text-center"
                                    value={condition.period ?? (condition.indicator === "rvol_strict" ? producerCatalog?.indicators.find((row: any) => row.id === "rvol_strict")?.calculation?.period : "") ?? ""}
                                    onChange={(e) => {
                                      const v = parseInt(e.target.value, 10);
                                      updateBlockCondition(block.id, condition.id, { period: isNaN(v) ? undefined : v });
                                    }}
                                    placeholder={PROFILE_PERIOD_DEFAULTS[condition.indicator || ""] == null ? "Período" : `P:${PROFILE_PERIOD_DEFAULTS[condition.indicator || ""]}`}
                                    title={PROFILE_PERIOD_DEFAULTS[condition.indicator || ""] == null ? "Período do indicador na configuração do produtor" : `Period (default: ${PROFILE_PERIOD_DEFAULTS[condition.indicator || ""]})`}
                                  />
                                )}
                                <select
                                  className="input h-8 text-[12px] w-24"
                                  aria-label="Valor booleano do bloqueio"
                                  value={profileBooleanSelection(condition)}
                                  onChange={(e) => {
                                    const booleanValue = e.target.value === "true";
                                    updateBlockCondition(block.id, condition.id, {
                                      operator: booleanValue ? "is_true" : "is_false",
                                      value: booleanValue,
                                    });
                                  }}
                                >
                                  <option value="" disabled>Selecionar</option>
                                  <option value="true">True</option>
                                  <option value="false">False</option>
                                </select>
                              </>
                            ) : (
                              <>
                                <select
                                  className="input h-8 text-[12px] min-w-[140px]"
                                  value={condition.indicator || "rsi"}
                                  aria-label="Indicador do bloqueio"
                                  onChange={(e) => {
                                    const categorical = STRATEGY_PROFILE_INDICATOR_MAP.get(e.target.value)?.valueOptions;
                                    const wasCategorical = STRATEGY_PROFILE_INDICATOR_MAP.get(condition.indicator || "")?.valueOptions;
                                    updateBlockCondition(block.id, condition.id, {
                                      indicator: e.target.value,
                                      reference_window: undefined,
                                      ...(categorical || wasCategorical ? {
                                        operator: categorical ? "==" : "<",
                                        value: categorical ? "" : undefined,
                                        min: undefined,
                                        max: undefined,
                                      } : {}),
                                    });
                                  }}
                                >
                                  {isCurrentPriceThreshold(condition) && (
                                    <option value="price" disabled>Price — use Comparison</option>
                                  )}
                                  {optionsWithUnsupportedIndicator(BLOCK_THRESHOLD_RULE_INDICATORS, condition.indicator || "rsi").map((indicator) => (
                                    <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                                  ))}
                                </select>
                                {isCurrentPriceThreshold(condition) ? (
                                  <span className="text-[11px] text-amber-400">
                                    Preço atual do ativo. Altere o tipo para Comparison.
                                  </span>
                                ) : (
                                  <>
                                    {condition.indicator === "breakout_distance_pct" && (
                                      <select
                                        className="input h-8 text-[12px] w-20"
                                        value={condition.reference_window || ""}
                                        onChange={(e) => updateBlockCondition(block.id, condition.id, { reference_window: e.target.value || undefined })}
                                        required
                                        aria-label="Breakout reference window"
                                      >
                                        <option value="" disabled>Janela</option>
                                        {BREAKOUT_REFERENCE_WINDOWS.map((window) => (
                                          <option key={window} value={window}>{window}</option>
                                        ))}
                                      </select>
                                    )}
                                    {(PROFILE_PERIOD_DEFAULTS[condition.indicator || ""] !== undefined || STRATEGY_PROFILE_INDICATOR_MAP.get(condition.indicator || "")?.requiresPeriod) && (
                                  <input
                                    type="number"
                                    className="input h-8 w-20 text-[12px] font-mono text-center"
                                    value={condition.period ?? (condition.indicator === "rvol_strict" ? producerCatalog?.indicators.find((row: any) => row.id === "rvol_strict")?.calculation?.period : "") ?? ""}
                                    onChange={(e) => {
                                      const v = parseInt(e.target.value, 10);
                                      updateBlockCondition(block.id, condition.id, { period: isNaN(v) ? undefined : v });
                                    }}
                                    placeholder={PROFILE_PERIOD_DEFAULTS[condition.indicator || ""] == null ? "Período" : `P:${PROFILE_PERIOD_DEFAULTS[condition.indicator || ""]}`}
                                    title={PROFILE_PERIOD_DEFAULTS[condition.indicator || ""] == null ? "Período do indicador na configuração do produtor" : `Period (default: ${PROFILE_PERIOD_DEFAULTS[condition.indicator || ""]})`}
                                  />
                                    )}
                                    <select
                                  className="input h-8 text-[12px] w-24"
                                  value={condition.operator}
                                  onChange={(e) => {
                                    const operator = e.target.value;
                                    updateBlockCondition(block.id, condition.id, {
                                      operator,
                                      value: operator === "between" ? undefined : condition.value,
                                      min: undefined,
                                      max: undefined,
                                    });
                                  }}
                                >
                                  {(STRATEGY_PROFILE_INDICATOR_MAP.get(condition.indicator || "")?.valueOptions
                                    ? ["==", "!="] : THRESHOLD_OPERATORS).map((operator) => (
                                    <option key={operator} value={operator}>{operator === "between" ? "between" : operator}</option>
                                  ))}
                                    </select>
                                    {STRATEGY_PROFILE_INDICATOR_MAP.get(condition.indicator || "")?.valueOptions ? (
                                      <select
                                        className="input h-8 w-36 text-[12px] font-mono"
                                        aria-label="Estado do indicador para bloqueio"
                                        value={typeof condition.value === "string" ? condition.value : ""}
                                        onChange={(e) => updateBlockCondition(block.id, condition.id, { value: e.target.value })}
                                        required
                                      >
                                        <option value="" disabled>Selecionar estado</option>
                                        {typeof condition.value === "string" && condition.value !== "" &&
                                          !STRATEGY_PROFILE_INDICATOR_MAP.get(condition.indicator || "")?.valueOptions?.includes(condition.value) && (
                                            <option value={condition.value} disabled>{condition.value} (valor importado)</option>
                                          )}
                                        {STRATEGY_PROFILE_INDICATOR_MAP.get(condition.indicator || "")?.valueOptions?.map(value => (
                                          <option key={value} value={value}>{value}</option>
                                        ))}
                                      </select>
                                    ) : condition.operator === "between" ? (
                                  <>
                                    <input
                                      type="number"
                                      className="input h-8 w-20 text-[12px] font-mono"
                                      value={condition.min ?? ""}
                                      onChange={(e) => updateBlockCondition(block.id, condition.id, { min: e.target.value === "" ? undefined : Number(e.target.value) })}
                                      placeholder="Min"
                                      required
                                    />
                                    <input
                                      type="number"
                                      className="input h-8 w-20 text-[12px] font-mono"
                                      value={condition.max ?? ""}
                                      onChange={(e) => updateBlockCondition(block.id, condition.id, { max: e.target.value === "" ? undefined : Number(e.target.value) })}
                                      placeholder="Max"
                                      required
                                    />
                                  </>
                                    ) : (
                                      <input
                                        type="number"
                                        className="input h-8 w-24 text-[12px] font-mono"
                                        value={typeof condition.value === "number" ? condition.value : Number(condition.value ?? 0)}
                                        onChange={(e) => updateBlockCondition(block.id, condition.id, { value: parseFloat(e.target.value) || 0 })}
                                      />
                                    )}
                                  </>
                                )}
                              </>
                            )}

                            <button
                              type="button"
                              onClick={() => removeBlockCondition(block.id, condition.id)}
                              className="btn-icon w-7 h-7 flex items-center justify-center hover:text-[var(--color-loss)] ml-auto"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        ))}
                      </div>

                      <input
                        type="text"
                        className="input h-8 text-[12px]"
                        value={block.reason || ""}
                        onChange={(e) => updateBlock(block.id, "reason", e.target.value)}
                        placeholder="Reason (e.g. Overbought extreme)"
                      />
                    </div>
                  </div>
                ))}
              </div>

              {blocks.length === 0 && (
                <div className="text-center py-12 text-[var(--text-tertiary)] text-[13px]">
                  No block rules defined. All assets will pass the block check for this profile.
                </div>
              )}
            </div>
          )}

          {/* ── ENTRY TRIGGERS ── */}
          {activeTab === "entry_triggers" && (
            <div className="space-y-6">
              <ScoreEngineConfigPanel
                scoreRules={scoreRules}
                selectedIds={config.entry_triggers?.scoring?.selected_rule_ids ?? []}
                onToggleRuleId={toggleEntryTriggersScoringRuleId}
                onClearSelection={() => setConfig((c: any) => ({ ...c, entry_triggers: { ...c.entry_triggers, scoring: { ...c.entry_triggers?.scoring, selected_rule_ids: [] } } }))}
                isEnabled={entryTriggersScoringEnabled}
                weights={config.entry_triggers?.scoring?.weights ?? { liquidity: 25, market_structure: 25, momentum: 25, signal: 25 }}
                onUpdateWeights={updateEntryTriggersWeights}
                onToggleEnabled={toggleEntryTriggersScoringEnabled}
                testid="entry-triggers-scoring"
              />
              <div className="space-y-4 pt-4 border-t border-[var(--border-subtle)]">
              <div className="flex items-center justify-between">
                <div>
                  <h3 className="font-semibold text-[var(--text-primary)]">Entry Triggers</h3>
                  <p className="text-[12px] text-[var(--text-secondary)]">
                    Conditions that must be met to allow trade execution (L3 only)
                  </p>
                </div>
                <div className="flex items-center gap-3">
                  <div className="flex items-center gap-2">
                    <span className="text-[12px] text-[var(--text-secondary)]">Logic:</span>
                    <select
                      className="input h-8 w-20 text-[12px]"
                      value={entryLogic}
                      onChange={(e) => updateEntryLogic(e.target.value)}
                    >
                      <option value="AND">AND</option>
                      <option value="OR">OR</option>
                    </select>
                  </div>
                  <button onClick={addTrigger} className="btn btn-secondary text-[12px] px-3 py-1.5">
                    <Plus className="w-3.5 h-3.5 mr-1" />
                    Add Trigger
                  </button>
                </div>
              </div>

              <div className="space-y-2">
                {entryConditions.map((trig) => (
                  <div
                    key={trig.id}
                    className={`flex items-center gap-3 p-3 rounded-[var(--radius-md)] border ${
                      trig.enabled
                        ? "border-[var(--border-default)] bg-[var(--bg-surface)]"
                        : "border-[var(--border-subtle)] bg-[var(--bg-base)] opacity-60"
                    }`}
                    >
                      <div
                        className={`toggle ${trig.enabled ? "active" : ""}`}
                        onClick={() => updateTrigger(trig.id, "enabled", !trig.enabled)}
                      >
                        <div className="knob" />
                      </div>
                    <select
                      className="input h-8 text-[12px] w-32"
                      value={trig.type}
                      onChange={(e) => {
                        const nextCondition = createRuleCondition(e.target.value as RuleConditionType);
                        updateTrigger(trig.id, "type", nextCondition.type);
                        updateTrigger(trig.id, "indicator", nextCondition.indicator);
                        updateTrigger(trig.id, "left", nextCondition.left);
                        updateTrigger(trig.id, "right", nextCondition.right);
                        updateTrigger(trig.id, "operator", nextCondition.operator);
                        updateTrigger(trig.id, "value", nextCondition.value);
                        updateTrigger(trig.id, "min", nextCondition.min);
                        updateTrigger(trig.id, "max", nextCondition.max);
                      }}
                    >
                      {RULE_TYPE_OPTIONS.map((option) => (
                        <option key={option.value} value={option.value}>{option.label}</option>
                      ))}
                    </select>
                    {trig.type === "comparison" ? (
                      <>
                        <select
                          className="input h-8 text-[12px] w-36"
                          value={trig.left || "price"}
                          onChange={(e) => updateTrigger(trig.id, "left", e.target.value)}
                        >
                          {optionsWithUnsupportedIndicator(ENTRY_COMPARABLE_NUMERIC_RULE_INDICATORS, trig.left || "price").map((indicator) => (
                            <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                          ))}
                        </select>
                        <select
                          className="input h-8 text-[12px] w-20"
                          value={trig.operator}
                          onChange={(e) => {
                            updateTrigger(trig.id, "operator", e.target.value);
                            updateTrigger(trig.id, "min", undefined);
                            updateTrigger(trig.id, "max", undefined);
                          }}
                        >
                          {COMPARISON_OPERATORS.map((operator) => (
                            <option key={operator} value={operator}>{operator}</option>
                          ))}
                        </select>
                        {trig.operator === "between" ? (
                          <>
                            <NumericInput
                              className="input h-8 text-[12px] w-20 font-mono"
                              value={typeof trig.min === "number" ? trig.min : null}
                              onChange={(value) => updateTrigger(trig.id, "min", value ?? undefined)}
                              placeholder="Min"
                            />
                            <NumericInput
                              className="input h-8 text-[12px] w-20 font-mono"
                              value={typeof trig.max === "number" ? trig.max : null}
                              onChange={(value) => updateTrigger(trig.id, "max", value ?? undefined)}
                              placeholder="Max"
                            />
                          </>
                        ) : (
                          <select
                            className="input h-8 text-[12px] w-36"
                            value={trig.right || "ema9"}
                            onChange={(e) => updateTrigger(trig.id, "right", e.target.value)}
                          >
                            {optionsWithUnsupportedIndicator(ENTRY_COMPARABLE_NUMERIC_RULE_INDICATORS, trig.right || "ema9").map((indicator) => (
                              <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                            ))}
                          </select>
                        )}
                      </>
                    ) : trig.type === "boolean" ? (
                      <>
                        <select
                          className="input h-8 text-[12px] w-36"
                          value={trig.indicator || "ema9_gt_ema21"}
                          onChange={(e) => updateTrigger(trig.id, "indicator", e.target.value)}
                        >
                          {optionsWithUnsupportedIndicator(ENTRY_BOOLEAN_RULE_INDICATORS, trig.indicator || "ema9_gt_ema21").map((indicator) => (
                            <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                          ))}
                        </select>
                        <select
                          className="input h-8 text-[12px] w-24"
                          value={trig.operator === "is_false" ? "false" : "true"}
                          onChange={(e) => {
                            const booleanValue = e.target.value === "true";
                            updateTrigger(trig.id, "operator", booleanValue ? "is_true" : "is_false");
                            updateTrigger(trig.id, "value", booleanValue);
                          }}
                        >
                          <option value="true">True</option>
                          <option value="false">False</option>
                        </select>
                      </>
                    ) : (
                      <>
                        <select
                          className="input h-8 text-[12px] w-36"
                          value={trig.indicator || "rsi"}
                          onChange={(e) => {
                            updateTrigger(trig.id, "indicator", e.target.value);
                            updateTrigger(trig.id, "reference_window", undefined);
                          }}
                        >
                          {optionsWithUnsupportedIndicator(ENTRY_NUMERIC_RULE_INDICATORS, trig.indicator || "rsi").map((indicator) => (
                            <option key={indicator.value} value={indicator.value}>{indicator.label}</option>
                          ))}
                        </select>
                        {trig.indicator === "breakout_distance_pct" && (
                          <select
                            className="input h-8 text-[12px] w-20"
                            value={trig.reference_window || ""}
                            onChange={(e) => updateTrigger(trig.id, "reference_window", e.target.value || undefined)}
                            required
                            aria-label="Breakout reference window"
                          >
                            <option value="" disabled>Janela</option>
                            {BREAKOUT_REFERENCE_WINDOWS.map((window) => (
                              <option key={window} value={window}>{window}</option>
                            ))}
                          </select>
                        )}
                        <select
                          className="input h-8 text-[12px] w-20"
                          value={trig.operator}
                          onChange={(e) => {
                            const op = e.target.value;
                            if (op === "between") {
                              updateTrigger(trig.id, "operator", op);
                              updateTrigger(trig.id, "min", undefined);
                              updateTrigger(trig.id, "max", undefined);
                              updateTrigger(trig.id, "value", undefined);
                            } else if (trig.operator === "between") {
                              updateTrigger(trig.id, "operator", op);
                              updateTrigger(trig.id, "value", undefined);
                              updateTrigger(trig.id, "min", undefined);
                              updateTrigger(trig.id, "max", undefined);
                            } else {
                              updateTrigger(trig.id, "operator", op);
                            }
                          }}
                        >
                          {THRESHOLD_OPERATORS.map((operator) => (
                            <option key={operator} value={operator}>{operator === "between" ? "entre" : operator}</option>
                          ))}
                        </select>
                        {trig.operator === "between" ? (
                          <>
                            <NumericInput
                              className="input h-8 text-[12px] w-20 font-mono"
                              value={typeof trig.min === "number" ? trig.min : null}
                              onChange={(v) => updateTrigger(trig.id, "min", v ?? undefined)}
                              placeholder="Min"
                            />
                            <span className="text-[11px] text-[var(--text-secondary)] font-medium">e</span>
                            <NumericInput
                              className="input h-8 text-[12px] w-20 font-mono"
                              value={typeof trig.max === "number" ? trig.max : null}
                              onChange={(v) => updateTrigger(trig.id, "max", v ?? undefined)}
                              placeholder="Max"
                            />
                          </>
                        ) : (
                          <NumericInput
                            className="input h-8 text-[12px] w-20 font-mono"
                            value={typeof trig.value === "number" ? trig.value : null}
                            onChange={(v) => updateTrigger(trig.id, "value", v)}
                          />
                        )}
                      </>
                    )}
                    <FeatureTemporalIdentity condition={trig} policies={sourcePolicies} defaultTimeframe={config.default_timeframe || "5m"} />
                    {/* Timeframe override */}
                    {profileTemporalIdentity(trig, sourcePolicies).showTimeframe && (
                      <select
                        className="input h-8 text-[11px] w-[68px]"
                        value={trig.timeframe || ""}
                        onChange={(e) => updateTrigger(trig.id, "timeframe", e.target.value || undefined)}
                        title={`Timeframe (default: ${config.default_timeframe || "5m"})`}
                      >
                        <option value="">{config.default_timeframe || "5m"}</option>
                        {TIMEFRAME_OPTIONS.map((tf) => (
                          <option key={tf.value} value={tf.value}>{tf.label}</option>
                        ))}
                      </select>
                    )}
                    {/* Period override */}
                    {trig.type !== "comparison" && (PROFILE_PERIOD_DEFAULTS[trig.indicator || ""] !== undefined || STRATEGY_PROFILE_INDICATOR_MAP.get(trig.indicator || "")?.requiresPeriod) && (
                      <input
                        type="number"
                        min={1}
                        className="input h-8 text-[11px] w-14 font-mono"
                        value={trig.period ?? ""}
                        onChange={(e) => {
                          const v = parseInt(e.target.value, 10);
                          updateTrigger(trig.id, "period", isNaN(v) ? undefined : v);
                        }}
                        placeholder={PROFILE_PERIOD_DEFAULTS[trig.indicator || ""] == null ? "Período ADX" : `P:${PROFILE_PERIOD_DEFAULTS[trig.indicator || ""]}`}
                        title={PROFILE_PERIOD_DEFAULTS[trig.indicator || ""] == null ? "Período do ADX usado em DI+ e DI-" : `Period (default: ${PROFILE_PERIOD_DEFAULTS[trig.indicator || ""]})`}
                      />
                    )}
                    <label className="flex items-center gap-1.5 text-[12px] cursor-pointer">
                      <input
                        type="checkbox"
                        checked={trig.required}
                        onChange={(e) => updateTrigger(trig.id, "required", e.target.checked)}
                        className="accent-[var(--accent-primary)]"
                      />
                      <span className={trig.required ? "text-[var(--color-warning)] font-semibold" : "text-[var(--text-secondary)]"}>
                        Required
                      </span>
                    </label>
                    <button
                      onClick={() => removeTrigger(trig.id)}
                      className="btn-icon w-7 h-7 flex items-center justify-center hover:text-[var(--color-loss)] ml-auto"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                ))}
              </div>

              {entryConditions.length === 0 && (
                <div className="text-center py-12 text-[var(--text-tertiary)] text-[13px]">
                  No entry triggers defined. Trades will be allowed by default.
                </div>
              )}

              {entryConditions.length > 0 && (
                <div className="card bg-[var(--bg-base)]">
                  <div className="p-4">
                    <div className="flex items-center justify-between gap-3 mb-2">
                      <p className="text-[11px] text-[var(--text-tertiary)] font-semibold uppercase tracking-wider">
                        Logic Preview <span className="text-[10px] normal-case font-normal text-[var(--text-tertiary)]">(somente leitura — edite os campos acima)</span>
                      </p>
                    </div>
                    <textarea
                      readOnly
                      tabIndex={-1}
                      className="input min-h-[220px] text-[12px] font-mono text-[var(--text-secondary)] cursor-default select-text"
                      value={autoEntryLogicPreview}
                    />
                  </div>
                </div>
              )}
              </div>
            </div>
          )}

        </div>
      </div>

      {/* Test Results */}
      {testResult && (
        <div className="card border-l-4 border-l-[var(--accent-primary)]">
          <div className="card-body p-6">
            <h3 className="font-semibold text-[var(--text-primary)] mb-4">Test Results</h3>
            <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
              {[
                { label: "Total Assets",  value: testResult.summary?.total_assets || 0,       color: "var(--text-primary)" },
                { label: "After Filter",  value: testResult.summary?.after_filter || 0,        color: "var(--color-profit)" },
                { label: "Filter Rate",   value: testResult.summary?.filter_rate || "0%",      color: "var(--text-primary)" },
                { label: "Signals",       value: testResult.summary?.signals_triggered || 0,   color: "var(--accent-primary)" },
              ].map(({ label, value, color }) => (
                <div key={label}>
                  <div className="text-[var(--text-tertiary)] text-xs">{label}</div>
                  <div className="text-xl font-bold" style={{ color }}>{value}</div>
                </div>
              ))}
            </div>
            {testResult.sample_assets?.length > 0 && (
              <div className="mt-4">
                <div className="text-[var(--text-tertiary)] text-xs mb-2">Top Matched Assets</div>
                <div className="flex flex-wrap gap-2">
                  {testResult.sample_assets.slice(0, 5).map((asset: any) => (
                    <span key={asset.symbol} className="px-2 py-1 rounded bg-[var(--bg-secondary)] text-[var(--text-primary)] text-xs">
                      {asset.symbol} ({asset.score?.total_score?.toFixed(1) || 0})
                    </span>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
