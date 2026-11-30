"use client";

import { applyShadowSourceFilter, shadowSourceLabel, shadowEntrySignalLabel, type ApprovedOrigin, applyShadowEntrySignalFilter, type EntrySignalFilter } from "@/lib/shadowSources";

import { useCallback, useEffect, useMemo, useState, useRef } from "react";
import { useRouter } from "next/navigation";
import { TrailingStatus } from '@/components/shadow-portfolio/TrailingStatus';
import type { ShadowTrailingView } from '@/lib/shadowTrailingView';
import { formatDateTime, displayDateTimeToUtcIso } from '@/lib/datetime';
import {
  Activity,
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  ChevronDown,
  ChevronUp,
  Clock,
  Hourglass,
  RefreshCw,
  Sparkles,
  Target,
  TrendingDown,
  TrendingUp,
  X,
} from "lucide-react";
import { apiGet, ApiError } from "@/lib/api";
import DetailedReportWorkspace from "@/components/shadow-portfolio/DetailedReportWorkspace";
import ProfilePerformanceDashboard from "@/components/shadow-portfolio/ProfilePerformanceDashboard";

// ── theme (alinhado com /dashboard/performance) ──────────────────────────────
const C = {
  bg: "#0A0B10",
  surface: "#10121A",
  elevated: "#161824",
  border: "rgba(255,255,255,0.06)",
  borderStrong: "rgba(255,255,255,0.12)",
  text: "#E6E8EE",
  muted: "#8A91A4",
  dim: "#5A6075",
  green: "#22B97A",
  red: "#E5484D",
  blue: "#4F7BF7",
  amber: "#F2A33A",
  purple: "#9D7CF7",
} as const;

// ── domain types (espelham backend/app/schemas/shadow_trade.py) ──────────────
type ShadowStatus = "PENDING" | "RUNNING" | "COMPLETED" | "ERROR";
type ShadowOutcome = "TP_HIT" | "SL_HIT" | "TRAILING_STOP" | "FLOW_STRUCTURE_EXIT" | "TIMEOUT" | null;

interface ShadowConsolidationProfile {
  rank: number;
  profile_id: string | null;
  profile_name: string | null;
  profile_version: string | null;
  profile_version_id: string | null;
  watchlist_id: string | null;
  watchlist_name: string | null;
  rejection_stage: string | null;
  rejection_reasons: unknown;
  selection_metrics: Record<string, number>;
}

interface ShadowConsolidation {
  enforcement: boolean;
  projection: "PERSISTED" | "LEGACY_ACTIVE_READ";
  event_id: string;
  rule_version: string;
  lane: string | null;
  timeframe: string | null;
  candle_open: string | null;
  primary_profile: ShadowConsolidationProfile;
  candidate_count: number;
  associated_count: number;
  candidates: ShadowConsolidationProfile[];
  associated_profiles: ShadowConsolidationProfile[];
  selection_rule: string[];
  selection_metrics: Record<string, number>;
}

interface ShadowTradeRead {
  source?: string | null;
  mtf_observation_id?: string | null;
  entry_signal?: "ARMED" | "TRIGGERED" | null;
  id: string;
  symbol: string;
  direction: string | null;
  entry_price: number | null;
  current_price: number | null;
  exit_price?: number | null;
  l3_exit?: { state?: string; mode?: string; floor_price?: number; quality?: string; checked_at?: string; reason?: string } | null;
  trailing_view?: ShadowTrailingView | null;
  tp_price: number | null;
  sl_price: number | null;
  amount_usdt: number;
  outcome: ShadowOutcome;
  pnl_pct: number | null;
  pnl_usdt: number | null;
  status: ShadowStatus;
  skip_reason: string | null;
  holding_seconds: number | null;
  created_at: string | null;
  completed_at: string | null;
  entry_timestamp: string | null;
  profile_id: string | null;
  profile_name: string | null;
  consolidation?: ShadowConsolidation | null;
}

function consolidationTooltip(item: ShadowTradeRead): string | undefined {
  if (!item.consolidation) return item.profile_name ?? undefined;
  return item.consolidation.candidates
    .map((candidate) => {
      const reasons = Array.isArray(candidate.rejection_reasons)
        ? candidate.rejection_reasons
            .map((reason) => typeof reason === "string" ? reason : JSON.stringify(reason))
            .join("; ")
        : candidate.rejection_reasons
        ? JSON.stringify(candidate.rejection_reasons)
        : "sem motivo registrado";
      return `#${candidate.rank} ${candidate.profile_name ?? candidate.profile_id ?? "Profile"}: ${reasons}`;
    })
    .join("\n");
}

interface ShadowTradeListResponse {
  items: ShadowTradeRead[];
  total: number;
  page: number;
  page_size: number;
}

interface ShadowTradeSummary {
  total: number;
  pending: number;
  completed: number;
  win: number;
  loss: number;
  trailing: number;
  timeout: number;
  positive: number;
  measured: number;
  win_rate: number;
  total_pnl_usdt: number;
  avg_pnl_pct: number;
  period_start: string | null;
  period_end: string | null;
}

interface ShadowTradeDetail extends ShadowTradeRead {
  strategy: string | null;
  entry_timestamp: string | null;
  exit_price: number | null;
  exit_timestamp: string | null;
  tp_pct: number | null;
  sl_pct: number | null;
  timeout_candles: number | null;
  decision_id: number | null;
  last_processed_time: string | null;
  updated_at: string | null;
  config_snapshot: Record<string, unknown> | null;
  features_snapshot: Record<string, unknown> | null;
  features_snapshot_exit: Record<string, unknown> | null;
  decision_strategy: string | null;
  decision_score: number | null;
  decision_decision: string | null;
  decision_event_type: string | null;
  decision_l1_pass: boolean | null;
  decision_l2_pass: boolean | null;
  decision_l3_pass: boolean | null;
  decision_latency_ms: number | null;
  decision_created_at: string | null;
  decision_reasons: Record<string, unknown> | null;
  decision_metrics: Record<string, unknown> | null;
  // Task #316 — par entry/exit flat para o painel side-by-side.
  // Backend só preenche quando ENABLE_EXIT_METRICS_UI=true.
  entry_metrics: Record<string, unknown> | null;
  exit_metrics: Record<string, unknown> | null;
  // Strategy Lab fields (migration 077)
  profile_version: string | null;
  strategy_type: string | null;
  rules_snapshot: Record<string, unknown> | null;
  ml_probability: number | null;
  ml_model_id: string | null;
  final_priority_score: number | null;
}

interface ProfileItem {
  id: string;
  name: string;
  description: string | null;
  is_active: boolean;
}

interface ProfileReportRow {
  profile_id: string;
  profile_name: string;
  watchlist_id: string | null;
  watchlist_name: string | null;
  level: string;
  total: number;
  total_trades: number;
  open_count: number;
  open_trades: number;
  win_count: number;
  wins: number;
  decided_count: number;
  completed_trades: number;
  win_rate: number | null;
  pnl_total_usdt: number;
  pnl_avg_pct: number | null;
  avg_pnl_pct: number | null;
  avg_holding_win_seconds: number | null;
  tp_4h_count: number;
  tp_4h_wins: number;
  tp_4h_rate: number | null;
  ev_score: number;
  stat_confidence: string;
  delta_win_rate_vs_baseline: number;
  delta_pnl_vs_baseline: number;
  priority: string;
  priority_reason: string;
  operational_class: string;
  rank_position: number;
  score_components: Record<string, number>;
  computed_at: string;
}
type ProfileClass =
  | "GOOD_4H"
  | "SLOW_WINNER"
  | "GOOD_SHADOW_BAD_4H"
  | "BAD_BOTH"
  | "LOW_SAMPLE"
  | "NO_TRADES";

function classifyProfile(row: ProfileReportRow): ProfileClass {
  if (row.total === 0) return "NO_TRADES";
  if (row.decided_count < 20) return "LOW_SAMPLE";
  const wr = row.win_rate ?? 0;
  const r4h = row.tp_4h_rate ?? 0;
  if (wr >= 50 && r4h >= 40) return "GOOD_4H";
  if (wr >= 50 && r4h < 40) return "SLOW_WINNER";
  if (wr < 50 && r4h >= 20) return "GOOD_SHADOW_BAD_4H";
  return "BAD_BOTH";
}

const CLASS_META: Record<ProfileClass, { label: string; color: string }> = {
  GOOD_4H:            { label: "GOOD 4H",   color: "#22B97A" },
  SLOW_WINNER:        { label: "SLOW WIN",  color: "#F2A33A" },
  GOOD_SHADOW_BAD_4H: { label: "SHADOW/4H", color: "#9D7CF7" },
  BAD_BOTH:           { label: "BAD",        color: "#E5484D" },
  LOW_SAMPLE:         { label: "LOW N",      color: "#5A6075" },
  NO_TRADES:          { label: "EMPTY",      color: "#5A6075" },
};

interface ProfileIntelligenceCandidate {
  profile_id: string;
  watchlist_id: string | null;
  watchlist_name: string | null;
}

// ── filter shape ─────────────────────────────────────────────────────────────
type StatusFilter = "ALL" | "OPEN" | "TP_HIT" | "SL_HIT" | "TRAILING_STOP" | "TIMEOUT";

interface FilterState {
  entrySignal: EntrySignalFilter;
  status: StatusFilter;
  symbol: string;
  minDate: string; // <input type="datetime-local"> value, DISPLAY_TZ (GMT-3) wall-clock
  maxDate: string;
  page: number;
  pageSize: number;
}

const DEFAULT_FILTER: FilterState = {
  entrySignal: "ALL",
  status: "ALL",
  symbol: "",
  minDate: "",
  maxDate: "",
  page: 1,
  pageSize: 50,
};

// ── formatters ───────────────────────────────────────────────────────────────
function fmtUsd(n: number | null | undefined, dp = 2): string {
  if (n === null || n === undefined || !isFinite(n)) return "—";
  const abs = Math.abs(n);
  const formatted = abs.toLocaleString("en-US", {
    minimumFractionDigits: dp,
    maximumFractionDigits: dp,
  });
  return n < 0 ? `-$${formatted}` : `$${formatted}`;
}

function fmtPct(n: number | null | undefined, dp = 2): string {
  if (n === null || n === undefined || !isFinite(n)) return "—";
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toFixed(dp)}%`;
}

function fmtPrice(n: number | null | undefined): string {
  if (n === null || n === undefined || !isFinite(n)) return "—";
  const abs = Math.abs(n);
  if (abs === 0) return "$0";
  if (abs < 0.0001) return `$${n.toExponential(2)}`;
  if (abs < 0.01) return `$${n.toFixed(6)}`;
  if (abs < 1) return `$${n.toFixed(4)}`;
  if (abs < 1000) return `$${n.toFixed(2)}`;
  if (abs < 1_000_000) return `$${(n / 1000).toFixed(2)}K`;
  return `$${(n / 1_000_000).toFixed(2)}M`;
}

function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return "—";
    return formatDateTime(d, {
      day: "2-digit",
      month: "2-digit",
      year: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "—";
  }
}

function fmtHolding(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || seconds < 0) return "—";
  if (seconds < 60) return `${seconds}s`;
  const mins = Math.floor(seconds / 60);
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hours < 24) return `${hours}h ${remMins}m`;
  const days = Math.floor(hours / 24);
  const remHours = hours % 24;
  return `${days}d ${remHours}h`;
}

// ── status / outcome helpers ─────────────────────────────────────────────────
interface BadgeStyle {
  bg: string;
  fg: string;
  border: string;
  label: string;
}

function statusStyle(status: ShadowStatus): BadgeStyle {
  switch (status) {
    case "PENDING":
      return { bg: `${C.amber}22`, fg: C.amber, border: `${C.amber}55`, label: "Pendente" };
    case "RUNNING":
      return { bg: `${C.blue}22`, fg: C.blue, border: `${C.blue}55`, label: "Em andamento" };
    case "COMPLETED":
      return { bg: `${C.muted}22`, fg: C.text, border: `${C.muted}55`, label: "Finalizado" };
    case "ERROR":
      return { bg: `${C.red}22`, fg: C.red, border: `${C.red}55`, label: "Erro" };
  }
}

function outcomeStyle(outcome: ShadowOutcome): BadgeStyle | null {
  if (!outcome) return null;
  switch (outcome) {
    case "TP_HIT":
      return { bg: `${C.green}22`, fg: C.green, border: `${C.green}55`, label: "TP" };
    case "SL_HIT":
      return { bg: `${C.red}22`, fg: C.red, border: `${C.red}55`, label: "SL" };
    case "FLOW_STRUCTURE_EXIT":
      return { bg: `${C.amber}22`, fg: C.amber, border: `${C.amber}55`, label: "Fluxo + estrutura" };
    case "TRAILING_STOP":
      return { bg: `${C.amber}22`, fg: C.amber, border: `${C.amber}55`, label: "Trailing" };
    case "TIMEOUT":
      return { bg: `${C.purple}22`, fg: C.purple, border: `${C.purple}55`, label: "Prazo operacional" };
  }
}

function Badge({ style }: { style: BadgeStyle }) {
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        background: style.bg,
        color: style.fg,
        border: `1px solid ${style.border}`,
        borderRadius: 4,
        padding: "2px 8px",
        fontSize: 10.5,
        fontWeight: 600,
        letterSpacing: 0.4,
        textTransform: "uppercase",
        whiteSpace: "nowrap",
      }}
    >
      {style.label}
    </span>
  );
}

// ── stat card (alinhado com /dashboard/performance) ──────────────────────────
function StatCard({
  label,
  value,
  sub,
  accent,
  icon,
}: {
  label: string;
  value: string;
  sub?: string;
  accent?: "green" | "red" | "amber" | "blue" | "purple";
  icon?: React.ReactNode;
}) {
  const accentColor =
    accent === "green"
      ? C.green
      : accent === "red"
      ? C.red
      : accent === "amber"
      ? C.amber
      : accent === "blue"
      ? C.blue
      : accent === "purple"
      ? C.purple
      : C.text;
  return (
    <div
      style={{
        background: C.elevated,
        border: `1px solid ${C.border}`,
        borderRadius: 10,
        padding: "14px 16px",
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 6,
          fontSize: 11,
          color: C.muted,
          letterSpacing: 0.6,
          textTransform: "uppercase",
        }}
      >
        {icon}
        <span>{label}</span>
      </div>
      <div
        style={{
          fontSize: 22,
          fontWeight: 600,
          fontVariantNumeric: "tabular-nums",
          color: accentColor,
          marginTop: 6,
        }}
      >
        {value}
      </div>
      {sub ? (
        <div
          style={{
            fontSize: 11,
            color: C.muted,
            fontVariantNumeric: "tabular-nums",
            marginTop: 4,
          }}
        >
          {sub}
        </div>
      ) : null}
    </div>
  );
}

// ── filter bar ───────────────────────────────────────────────────────────────
const STATUS_TABS: { key: StatusFilter; label: string }[] = [
  { key: "ALL", label: "Todos" },
  { key: "OPEN", label: "Em aberto" },
  { key: "TP_HIT", label: "TP" },
  { key: "SL_HIT", label: "SL" },
  { key: "TRAILING_STOP", label: "Stop móvel" },
  { key: "TIMEOUT", label: "Prazo operacional" },
];

function FilterBar({
  filter,
  onChange,
  onRefresh,
  loading,
}: {
  filter: FilterState;
  onChange: (next: FilterState) => void;
  onRefresh: () => void;
  loading: boolean;
}) {
  return (
    <div
      style={{
        background: C.surface,
        border: `1px solid ${C.border}`,
        borderRadius: 10,
        padding: "10px 14px",
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 12,
        flexWrap: "wrap",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
        {STATUS_TABS.map((tab) => {
          const active = filter.status === tab.key;
          return (
            <button
              key={tab.key}
              onClick={() => onChange({ ...filter, status: tab.key, page: 1 })}
              style={{
                background: active ? C.elevated : "transparent",
                color: active ? C.text : C.muted,
                border: `1px solid ${active ? C.borderStrong : C.border}`,
                borderRadius: 6,
                padding: "5px 12px",
                fontSize: 11.5,
                cursor: "pointer",
                letterSpacing: 0.4,
              }}
            >
              {tab.label}
            </button>
          );
        })}
      </div>

      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <label style={{ color: C.muted, fontSize: 11.5 }}>
          Origem do sinal{" "}
          <select
            aria-label="Origem do sinal"
            value={filter.entrySignal}
            onChange={event => onChange({ ...filter, entrySignal: event.target.value as EntrySignalFilter, page: 1 })}
            style={{ background: C.elevated, border: `1px solid ${C.border}`, color: C.text,
              borderRadius: 6, padding: "6px 10px", fontSize: 11.5 }}
          >
            <option value="ALL">Todos</option>
            <option value="ARMED">Armado</option>
            <option value="TRIGGERED">Gatilho</option>
          </select>
        </label>
        <input
          type="text"
          value={filter.symbol}
          onChange={(e) =>
            onChange({ ...filter, symbol: e.target.value.toUpperCase(), page: 1 })
          }
          placeholder="Símbolo (ex.: BTC_USDT)"
          style={{
            background: C.elevated,
            border: `1px solid ${C.border}`,
            color: C.text,
            borderRadius: 6,
            padding: "6px 10px",
            fontSize: 11.5,
            width: 170,
            outline: "none",
          }}
        />
        <input
          type="datetime-local"
          value={filter.minDate}
          onChange={(e) => onChange({ ...filter, minDate: e.target.value, page: 1 })}
          style={{
            background: C.elevated,
            border: `1px solid ${C.border}`,
            color: C.text,
            borderRadius: 6,
            padding: "6px 10px",
            fontSize: 11.5,
            outline: "none",
            colorScheme: "dark",
          }}
          title="Data e hora inicial (GMT-3)"
        />
        <span style={{ color: C.dim, fontSize: 11 }}>até</span>
        <input
          type="datetime-local"
          value={filter.maxDate}
          onChange={(e) => onChange({ ...filter, maxDate: e.target.value, page: 1 })}
          style={{
            background: C.elevated,
            border: `1px solid ${C.border}`,
            color: C.text,
            borderRadius: 6,
            padding: "6px 10px",
            fontSize: 11.5,
            outline: "none",
            colorScheme: "dark",
          }}
          title="Data e hora final (GMT-3)"
        />
        <button
          onClick={onRefresh}
          disabled={loading}
          style={{
            background: C.elevated,
            border: `1px solid ${C.borderStrong}`,
            color: C.text,
            borderRadius: 6,
            padding: "6px 12px",
            fontSize: 11.5,
            cursor: loading ? "default" : "pointer",
            display: "inline-flex",
            alignItems: "center",
            gap: 6,
            opacity: loading ? 0.6 : 1,
          }}
          title="Atualizar"
        >
          <RefreshCw size={13} className={loading ? "spin" : ""} />
          {loading ? "Carregando…" : "Atualizar"}
        </button>
      </div>
      <style jsx>{`
        .spin {
          animation: spin 1s linear infinite;
        }
        @keyframes spin {
          from {
            transform: rotate(0deg);
          }
          to {
            transform: rotate(360deg);
          }
        }
      `}</style>
    </div>
  );
}

// ── summary cards ────────────────────────────────────────────────────────────
function SummaryCards({
  data,
  loading,
}: {
  data: ShadowTradeSummary | null;
  loading: boolean;
}) {
  const placeholder = loading || !data;
  const pnlAccent: "green" | "red" =
    data && data.total_pnl_usdt >= 0 ? "green" : "red";
  const avgAccent: "green" | "red" = data && data.avg_pnl_pct >= 0 ? "green" : "red";
  const winRateAccent: "green" | "red" | undefined = !data
    ? undefined
    : data.win_rate >= 50
    ? "green"
    : "red";

  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "repeat(5, 1fr)",
        gap: 12,
      }}
    >
      <StatCard
        label="Total"
        icon={<Activity size={12} />}
        value={placeholder ? "—" : String(data!.total)}
        sub={placeholder ? "" : `${data!.completed} finalizados`}
      />
      <StatCard
        label="Em aberto"
        icon={<Hourglass size={12} />}
        value={placeholder ? "—" : String(data!.pending)}
        accent="amber"
        sub="PENDING + RUNNING"
      />
      <StatCard
        label="Win Rate"
        icon={<Target size={12} />}
        value={placeholder ? "—" : `${data!.win_rate.toFixed(1)}%`}
        accent={winRateAccent}
        sub={
          placeholder
            ? ""
            : `${data!.positive}/${data!.measured} positivos · TP ${data!.win} · SL ${data!.loss} · TR ${data!.trailing} · TO ${data!.timeout}`
        }
      />
      <StatCard
        label="P&L Total"
        icon={
          data && data.total_pnl_usdt >= 0 ? (
            <ArrowUpRight size={12} />
          ) : (
            <ArrowDownRight size={12} />
          )
        }
        value={placeholder ? "—" : fmtUsd(data!.total_pnl_usdt)}
        accent={pnlAccent}
        sub="Soma dos finalizados"
      />
      <StatCard
        label="P&L Médio"
        icon={
          data && data.avg_pnl_pct >= 0 ? (
            <TrendingUp size={12} />
          ) : (
            <TrendingDown size={12} />
          )
        }
        value={placeholder ? "—" : fmtPct(data!.avg_pnl_pct)}
        accent={avgAccent}
        sub="Por trade finalizado"
      />
    </div>
  );
}

// ── trade table ──────────────────────────────────────────────────────────────
type TradeSortKey =
  | "entry_price"
  | "current_price"
  | "tp_price"
  | "sl_price"
  | "pnl_pct"
  | "pnl_usdt"
  | "holding_seconds";

const COLS: {
  key: string;
  label: string;
  align?: "left" | "right" | "center";
  sortKey?: TradeSortKey;
}[] = [
  { key: "created_at", label: "Aberto em" },
  { key: "profile", label: "Perfil" },
  { key: "entry_signal", label: "Origem do sinal", align: "center" },
  { key: "ev_score", label: "EV Score", align: "right" },
  { key: "symbol", label: "Símbolo" },
  { key: "status", label: "Status", align: "center" },
  { key: "entry", label: "Entrada", align: "right", sortKey: "entry_price" },
  { key: "current", label: "Preço / Saída", align: "right", sortKey: "current_price" },
  { key: "tp", label: "TP", align: "right", sortKey: "tp_price" },
  { key: "sl", label: "SL inicial / Piso", align: "right", sortKey: "sl_price" },
  { key: "outcome", label: "Resultado", align: "center" },
  { key: "pnl_pct", label: "P&L %", align: "right", sortKey: "pnl_pct" },
  { key: "pnl_usdt", label: "P&L $", align: "right", sortKey: "pnl_usdt" },
  { key: "holding", label: "Holding", align: "right", sortKey: "holding_seconds" },
  { key: "completed_at", label: "Fechado em" },
];

function TradeTable({
  items,
  loading,
  error,
  profileEvScores,
  onRowClick,
}: {
  items: ShadowTradeRead[];
  loading: boolean;
  error: string | null;
  profileEvScores: Record<string, number>;
  onRowClick: (trade: ShadowTradeRead) => void;
}) {
  // Tick a cada 30s para o "Holding" das operações em aberto avançar
  // visualmente sem precisar de refetch. P&L em aberto também usa esse
  // Re-render when the parent receives a fresh portfolio snapshot.
  const [nowTick, setNowTick] = useState<number>(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNowTick(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, []);

  const [tradeSortKey, setTradeSortKey] = useState<TradeSortKey | null>(null);
  const [tradeSortDir, setTradeSortDir] = useState<"asc" | "desc">("desc");

  const handleTradeSort = (key: TradeSortKey) => {
    if (tradeSortKey === key) {
      setTradeSortDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setTradeSortKey(key);
      setTradeSortDir("desc");
    }
  };

  const TradeSortBtn = ({ col }: { col: TradeSortKey }) => {
    const active = tradeSortKey === col;
    return (
      <button
        onClick={(e) => {
          e.stopPropagation();
          handleTradeSort(col);
        }}
        style={{
          background: "transparent",
          border: "none",
          cursor: "pointer",
          padding: "0 2px",
          color: active ? C.blue : C.dim,
          verticalAlign: "middle",
          lineHeight: 0,
        }}
      >
        {active && tradeSortDir === "asc" ? (
          <ChevronUp size={11} />
        ) : active && tradeSortDir === "desc" ? (
          <ChevronDown size={11} />
        ) : (
          <ChevronDown size={11} style={{ opacity: 0.3 }} />
        )}
      </button>
    );
  };

  const sorted = useMemo(() => {
    if (!tradeSortKey) return items;
    const now = Date.now();
    const getLive = (it: ShadowTradeRead, key: TradeSortKey): number | null => {
      const isOpen = it.status === "PENDING" || it.status === "RUNNING";
      if (key === "pnl_pct") {
        if (isOpen && it.entry_price != null && it.current_price != null && it.entry_price > 0) {
          return ((it.current_price - it.entry_price) / it.entry_price) * 100;
        }
        return it.pnl_pct ?? null;
      }
      if (key === "pnl_usdt") {
        if (isOpen && it.entry_price != null && it.current_price != null && it.entry_price > 0 && it.amount_usdt) {
          const pct = ((it.current_price - it.entry_price) / it.entry_price) * 100;
          return (it.amount_usdt * pct) / 100;
        }
        return it.pnl_usdt ?? null;
      }
      if (key === "holding_seconds") {
        if (isOpen) {
          const ref = it.entry_timestamp ?? it.created_at;
          if (ref) {
            try {
              const ms = new Date(ref).getTime();
              if (!isNaN(ms)) return Math.max(0, Math.floor((now - ms) / 1000));
            } catch { /* ignore */ }
          }
        }
        return it.holding_seconds ?? null;
      }
      return (it as unknown as Record<string, number | null>)[key] ?? null;
    };
    return [...items].sort((a, b) => {
      const nullVal = tradeSortDir === "asc" ? Infinity : -Infinity;
      const av = getLive(a, tradeSortKey) ?? nullVal;
      const bv = getLive(b, tradeSortKey) ?? nullVal;
      return tradeSortDir === "asc" ? av - bv : bv - av;
    });
  }, [items, tradeSortKey, tradeSortDir, nowTick]);

  if (error) {
    return (
      <div
        style={{
          background: C.surface,
          border: `1px solid ${C.red}55`,
          borderRadius: 10,
          padding: 16,
          color: C.red,
          fontSize: 12,
          display: "flex",
          alignItems: "center",
          gap: 8,
        }}
      >
        <AlertTriangle size={14} />
        Erro ao carregar shadow trades: {error}
      </div>
    );
  }

  if (loading && items.length === 0) {
    return (
      <div
        style={{
          background: C.surface,
          border: `1px solid ${C.border}`,
          borderRadius: 10,
          padding: 24,
          color: C.muted,
          fontSize: 12,
          textAlign: "center",
        }}
      >
        Carregando…
      </div>
    );
  }

  if (!loading && items.length === 0) {
    return (
      <div
        style={{
          background: C.surface,
          border: `1px solid ${C.border}`,
          borderRadius: 10,
          padding: 24,
          color: C.muted,
          fontSize: 12,
          textAlign: "center",
        }}
      >
        Nenhum shadow trade no filtro selecionado.
      </div>
    );
  }

  return (
    <div
      style={{
        background: C.surface,
        border: `1px solid ${C.border}`,
        borderRadius: 10,
        overflow: "auto",
      }}
    >
      <table
        style={{
          width: "100%",
          borderCollapse: "collapse",
          fontSize: 12,
          color: C.text,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        <thead>
          <tr style={{ background: C.elevated }}>
            {COLS.map((col) => (
              <th
                key={col.key}
                style={{
                  textAlign: col.align ?? "left",
                  padding: "10px 12px",
                  fontSize: 10.5,
                  fontWeight: 600,
                  color: C.muted,
                  letterSpacing: 0.5,
                  textTransform: "uppercase",
                  borderBottom: `1px solid ${C.border}`,
                  whiteSpace: "nowrap",
                }}
              >
                {col.label}
                {col.sortKey && <TradeSortBtn col={col.sortKey} />}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {sorted.map((it) => {
            const sStyle = statusStyle(it.status);
            const oStyle = outcomeStyle(it.outcome);
            // Para trades em aberto (sem pnl_pct persistido), calcula
            // P&L "marked-to-market" usando current_price vs entry_price.
            // Para trades fechados, usa o valor persistido pelo monitor.
            const isOpen = it.status === "PENDING" || it.status === "RUNNING";
            const livePnlPct: number | null =
              isOpen && it.entry_price != null && it.current_price != null && it.entry_price > 0
                ? ((it.current_price - it.entry_price) / it.entry_price) * 100
                : it.pnl_pct;
            const livePnlUsdt: number | null =
              isOpen && livePnlPct != null && it.amount_usdt
                ? (it.amount_usdt * livePnlPct) / 100
                : it.pnl_usdt;
            // Holding "ao vivo" enquanto a operação está em aberto:
            // entry_timestamp → agora. Para fechados, usa holding_seconds
            // persistido (= entry → exit).
            const entryRef = it.entry_timestamp ?? it.created_at;
            let liveHolding: number | null = it.holding_seconds;
            if (isOpen && entryRef) {
              try {
                const entryMs = new Date(entryRef).getTime();
                if (!isNaN(entryMs)) {
                  liveHolding = Math.max(
                    0,
                    Math.floor((nowTick - entryMs) / 1000),
                  );
                }
              } catch {
                /* keep null */
              }
            }
            const pnlPctColor =
              livePnlPct === null
                ? C.dim
                : livePnlPct >= 0
                ? C.green
                : C.red;
            const pnlUsdtColor =
              livePnlUsdt === null
                ? C.dim
                : livePnlUsdt >= 0
                ? C.green
                : C.red;
            return (
              <tr
                key={it.id}
                onClick={() => onRowClick(it)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onRowClick(it);
                  }
                }}
                tabIndex={0}
                role="button"
                aria-label={`Abrir detalhe de ${it.symbol}`}
                style={{
                  borderBottom: `1px solid ${C.border}`,
                  cursor: "pointer",
                  transition: "background 80ms ease",
                  outline: "none",
                }}
                onFocus={(e) =>
                  ((e.currentTarget as HTMLElement).style.background = C.elevated)
                }
                onBlur={(e) =>
                  ((e.currentTarget as HTMLElement).style.background = "transparent")
                }
                onMouseEnter={(e) =>
                  ((e.currentTarget as HTMLElement).style.background = C.elevated)
                }
                onMouseLeave={(e) =>
                  ((e.currentTarget as HTMLElement).style.background = "transparent")
                }
              >
                <td style={{ padding: "10px 12px", whiteSpace: "nowrap", color: C.muted }}>
                  {fmtDateTime(it.created_at)}
                </td>
                <td
                  style={{ padding: "10px 12px", maxWidth: 220 }}
                  title={consolidationTooltip(it)}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                    <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                      {it.consolidation?.primary_profile.profile_name ?? it.profile_name ?? "—"}
                      <div style={{ fontSize: 10, color: C.muted }}>{shadowSourceLabel(it.source)}</div>
                    </span>
                    {it.consolidation && it.consolidation.associated_count > 0 && (
                      <span style={{ flexShrink: 0, border: `1px solid ${C.purple}55`, borderRadius: 999, padding: "1px 6px", color: C.purple, fontSize: 9, fontWeight: 700 }}>
                        +{it.consolidation.associated_count} associados
                      </span>
                    )}
                  </div>
                </td>
                <td
                  title="Estado do sinal registrado na abertura da simulação"
                  style={{ padding: "10px 12px", textAlign: "center", whiteSpace: "nowrap", fontWeight: 600,
                    color: it.entry_signal === "TRIGGERED" ? C.green : it.entry_signal === "ARMED" ? C.blue : C.dim }}
                >
                  {shadowEntrySignalLabel(it.entry_signal)}
                </td>
                <td
                  style={{
                    padding: "10px 12px",
                    textAlign: "right",
                    color: it.profile_id != null && profileEvScores[it.profile_id] != null
                      ? profileEvScores[it.profile_id] >= 60
                        ? C.green
                        : profileEvScores[it.profile_id] >= 30
                        ? C.amber
                        : C.red
                      : C.dim,
                    fontWeight: 700,
                  }}
                >
                  {it.profile_id != null && profileEvScores[it.profile_id] != null
                    ? profileEvScores[it.profile_id].toFixed(2)
                    : "—"}
                </td>
                <td style={{ padding: "10px 12px", fontWeight: 600 }}>{it.symbol}</td>
                <td style={{ padding: "10px 12px", textAlign: "center" }}>
                  <Badge style={sStyle} />
                  {isOpen && it.trailing_view && <TrailingStatus view={it.trailing_view} symbol={it.symbol} />}
                </td>
                <td style={{ padding: "10px 12px", textAlign: "right" }}>
                  {fmtPrice(it.entry_price)}
                </td>
                <td
                  style={{
                    padding: "10px 12px",
                    textAlign: "right",
                    color:
                      it.current_price == null || it.entry_price == null
                        ? C.text
                        : it.current_price >= it.entry_price
                        ? C.green
                        : C.red,
                    fontVariantNumeric: "tabular-nums",
                  }}
                  title={
                    it.current_price != null && it.entry_price != null
                      ? `${(((it.current_price - it.entry_price) / it.entry_price) * 100).toFixed(2)}% vs entrada`
                      : undefined
                  }
                >
                  {fmtPrice(isOpen ? it.current_price : (it.exit_price ?? null))}
                </td>
                <td style={{ padding: "10px 12px", textAlign: "right", color: C.green }}>
                  {fmtPrice(it.tp_price)}
                </td>
                <td style={{ padding: "10px 12px", textAlign: "right", color: C.red }}>
                  {fmtPrice(it.sl_price)}
                    {it.trailing_view?.floor.price != null && <div style={{ color: C.green, fontSize: 11 }}>
                      Piso: {fmtPrice(it.trailing_view.floor.price)}
                    </div>}
                </td>
                <td style={{ padding: "10px 12px", textAlign: "center" }}>
                  {oStyle ? <Badge style={oStyle} /> : <span style={{ color: C.dim }}>—</span>}
                </td>
                <td
                  style={{
                    padding: "10px 12px",
                    textAlign: "right",
                    color: pnlPctColor,
                    fontWeight: 600,
                  }}
                >
                  {fmtPct(livePnlPct)}
                </td>
                <td
                  style={{
                    padding: "10px 12px",
                    textAlign: "right",
                    color: pnlUsdtColor,
                    fontWeight: 600,
                  }}
                >
                  {fmtUsd(livePnlUsdt)}
                </td>
                <td
                  style={{
                    padding: "10px 12px",
                    textAlign: "right",
                    whiteSpace: "nowrap",
                    color: it.outcome === "TP_HIT" ? C.green : C.muted,
                    fontVariantNumeric: "tabular-nums",
                  }}
                  title={
                    liveHolding != null
                      ? `${liveHolding}s ${
                          isOpen ? "em aberto" : it.outcome === "TP_HIT" ? "até bater o TP" : "até fechar"
                        }`
                      : undefined
                  }
                >
                  {fmtHolding(liveHolding)}
                </td>
                <td style={{ padding: "10px 12px", whiteSpace: "nowrap", color: C.muted }}>
                  {fmtDateTime(it.completed_at)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// ── pagination ───────────────────────────────────────────────────────────────
function Pagination({
  page,
  pageSize,
  total,
  onChange,
}: {
  page: number;
  pageSize: number;
  total: number;
  onChange: (page: number) => void;
}) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const from = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const to = Math.min(page * pageSize, total);

  const btn = (label: string, target: number, disabled: boolean) => (
    <button
      onClick={() => !disabled && onChange(target)}
      disabled={disabled}
      style={{
        background: C.elevated,
        border: `1px solid ${C.border}`,
        color: disabled ? C.dim : C.text,
        borderRadius: 6,
        padding: "5px 10px",
        fontSize: 11.5,
        cursor: disabled ? "default" : "pointer",
        opacity: disabled ? 0.5 : 1,
      }}
    >
      {label}
    </button>
  );

  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        padding: "8px 4px",
        fontSize: 11.5,
        color: C.muted,
      }}
    >
      <span>
        {from}–{to} de {total}
      </span>
      <div style={{ display: "flex", gap: 6 }}>
        {btn("«", 1, page === 1)}
        {btn("‹", page - 1, page === 1)}
        <span style={{ alignSelf: "center", padding: "0 6px" }}>
          {page} / {totalPages}
        </span>
        {btn("›", page + 1, page >= totalPages)}
        {btn("»", totalPages, page >= totalPages)}
      </div>
    </div>
  );
}

// ── detail modal ─────────────────────────────────────────────────────────────
function DetailRow({
  label,
  value,
  color,
}: {
  label: string;
  value: React.ReactNode;
  color?: string;
}) {
  return (
    <div
      style={{
        display: "flex",
        justifyContent: "space-between",
        padding: "8px 0",
        borderBottom: `1px solid ${C.border}`,
        fontSize: 12,
      }}
    >
      <span style={{ color: C.muted }}>{label}</span>
      <span
        style={{
          color: color ?? C.text,
          fontWeight: 500,
          fontVariantNumeric: "tabular-nums",
          textAlign: "right",
        }}
      >
        {value}
      </span>
    </div>
  );
}

function DecisionAuditBlock({ data }: { data: ShadowTradeDetail }) {
  const reasons = data.decision_reasons
    ? Object.entries(data.decision_reasons)
    : [];
  const metrics = data.decision_metrics
    ? Object.entries(data.decision_metrics)
    : [];
  const hasAny =
    data.decision_id !== null ||
    reasons.length > 0 ||
    metrics.length > 0 ||
    data.decision_l1_pass !== null ||
    data.decision_l2_pass !== null ||
    data.decision_l3_pass !== null;

  if (!hasAny) {
    return null;
  }

  const passColor = (v: boolean | null) =>
    v === null ? C.dim : v ? C.green : C.red;
  const passLabel = (v: boolean | null) =>
    v === null ? "—" : v ? "PASS" : "FAIL";

  const fmtMetric = (v: unknown): string => {
    if (v === null || v === undefined) return "—";
    if (typeof v === "number") {
      if (!Number.isFinite(v)) return String(v);
      return Number.isInteger(v) ? String(v) : v.toFixed(2);
    }
    if (typeof v === "boolean") return v ? "true" : "false";
    if (typeof v === "object") {
      const obj = v as Record<string, unknown>;
      if ("value" in obj && typeof obj.value !== "object") {
        return fmtMetric(obj.value);
      }
      return JSON.stringify(v);
    }
    return String(v);
  };

  return (
    <div>
      <div
        style={{
          fontSize: 11,
          color: C.muted,
          letterSpacing: 0.6,
          textTransform: "uppercase",
          marginBottom: 8,
          display: "flex",
          alignItems: "center",
          gap: 8,
        }}
      >
        Auditoria da Decisão (L1/L2/L3)
        {data.decision_strategy ? (
          <span
            style={{
              fontFamily: "monospace",
              fontSize: 10,
              color: C.text,
              background: C.bg,
              border: `1px solid ${C.border}`,
              borderRadius: 4,
              padding: "1px 6px",
              letterSpacing: 0,
              textTransform: "none",
            }}
          >
            {data.decision_strategy}
          </span>
        ) : null}
        {data.decision_score !== null ? (
          <span
            style={{
              fontFamily: "monospace",
              fontSize: 10,
              color: C.text,
              letterSpacing: 0,
              textTransform: "none",
            }}
          >
            score {data.decision_score.toFixed(1)}
          </span>
        ) : null}
        {data.decision_created_at ? (
          <span
            style={{
              fontSize: 10,
              color: C.dim,
              letterSpacing: 0,
              textTransform: "none",
            }}
          >
            • {fmtDateTime(data.decision_created_at)}
          </span>
        ) : null}
      </div>
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "1fr 1fr 1fr",
          gap: 12,
        }}
      >
        {/* Reasons */}
        <div
          style={{
            background: C.bg,
            border: `1px solid ${C.border}`,
            borderRadius: 6,
            padding: 10,
            maxHeight: 260,
            overflow: "auto",
          }}
        >
          <div
            style={{
              fontSize: 10,
              color: C.dim,
              textTransform: "uppercase",
              letterSpacing: 0.6,
              marginBottom: 6,
            }}
          >
            Reasons
          </div>
          {reasons.length === 0 ? (
            <div style={{ fontSize: 11.5, color: C.dim }}>—</div>
          ) : (
            <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
              {reasons.map(([k, v]) => {
                const label = String(v);
                const ok = label.toUpperCase() === "OK";
                return (
                  <span
                    key={k}
                    style={{
                      fontSize: 10.5,
                      fontFamily: "monospace",
                      padding: "2px 6px",
                      borderRadius: 4,
                      border: `1px solid ${ok ? C.green : C.red}`,
                      color: ok ? C.green : C.red,
                      background: "transparent",
                    }}
                  >
                    {k}: {label}
                  </span>
                );
              })}
            </div>
          )}
        </div>

        {/* Metrics */}
        <div
          style={{
            background: C.bg,
            border: `1px solid ${C.border}`,
            borderRadius: 6,
            padding: 10,
            maxHeight: 260,
            overflow: "auto",
          }}
        >
          <div
            style={{
              fontSize: 10,
              color: C.dim,
              textTransform: "uppercase",
              letterSpacing: 0.6,
              marginBottom: 6,
            }}
          >
            Metrics
          </div>
          {metrics.length === 0 ? (
            <div style={{ fontSize: 11.5, color: C.dim }}>—</div>
          ) : (
            metrics
              .sort((a, b) => a[0].localeCompare(b[0]))
              .map(([k, v]) => (
                <div
                  key={k}
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    gap: 12,
                    fontSize: 11,
                    padding: "2px 0",
                  }}
                >
                  <span style={{ color: C.muted }}>{k}</span>
                  <span
                    style={{
                      color: C.text,
                      fontFamily: "monospace",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {fmtMetric(v)}
                  </span>
                </div>
              ))
          )}
        </div>

        {/* Timeline */}
        <div
          style={{
            background: C.bg,
            border: `1px solid ${C.border}`,
            borderRadius: 6,
            padding: 10,
          }}
        >
          <div
            style={{
              fontSize: 10,
              color: C.dim,
              textTransform: "uppercase",
              letterSpacing: 0.6,
              marginBottom: 6,
            }}
          >
            Timeline
          </div>
          {(
            [
              ["L1", data.decision_l1_pass],
              ["L2", data.decision_l2_pass],
              ["L3", data.decision_l3_pass],
            ] as const
          ).map(([label, passed]) => (
            <div
              key={label}
              style={{
                display: "flex",
                justifyContent: "space-between",
                fontSize: 11,
                padding: "3px 0",
              }}
            >
              <span style={{ fontFamily: "monospace", color: C.text }}>
                {label}
              </span>
              <span style={{ color: passColor(passed) }}>
                {passLabel(passed)}
              </span>
            </div>
          ))}
          <div
            style={{
              fontSize: 10.5,
              color: C.muted,
              marginTop: 6,
              borderTop: `1px solid ${C.border}`,
              paddingTop: 6,
            }}
          >
            Latency total:{" "}
            <span
              style={{ fontFamily: "monospace", color: C.text }}
            >
              {data.decision_latency_ms ?? 0}ms
            </span>
          </div>
        </div>
      </div>
    </div>
  );
}

// Task #312: a partir desta data, TODO shadow fechado deve ter
// ``features_snapshot_exit`` preenchido (snapshot real OU marcador
// ``{"_capture_failed": True, ...}``) graças à fortificação do
// ``_capture_exit_features`` (helper agora nunca propaga exceção e
// nunca deixa NULL) + split de transações em ``_record_simulation_one_async``.
// Para trades fechados ANTES desta data, manter a mensagem antiga
// ("antes da Task #306") como fallback. Para trades posteriores com
// NULL, mostrar mensagem técnica que sinaliza regressão imediata —
// não mascarar como "trade antigo".
const SHADOW_EXIT_CAPTURE_INVARIANT_SINCE = new Date(
  "2026-05-20T00:00:00Z",
);

function exitSnapshotEmptyMessage(data: ShadowTradeDetail): string {
  if (data.status !== "COMPLETED") {
    return "Trade ainda em aberto — snapshot da saída será capturado quando TP/SL/timeout for atingido.";
  }
  const exit = data.features_snapshot_exit as Record<string, unknown> | null;
  if (exit && exit["_capture_failed"] === true) {
    return "Snapshot indisponível no fechamento — indicadores estavam stale ou ausentes no provider.";
  }
  // features_snapshot_exit === null neste branch
  const closedAt = data.completed_at ? new Date(data.completed_at) : null;
  if (closedAt && closedAt >= SHADOW_EXIT_CAPTURE_INVARIANT_SINCE) {
    return "Snapshot ausente — captura não chegou a executar (regressão pós-Task #312). Abrir ticket.";
  }
  return "Snapshot ainda não capturado para este trade (fechado antes da Task #306).";
}

// Macro-context keys stored in features_snapshot for ML but not meaningful
// as trade indicators — filtered from ENTRADA/SAÍDA display panels.
const MACRO_KEYS = new Set([
  "sp500_change_1h", "nasdaq_change_1h", "russell2000_change_1h",
  "vix_value", "vix_change_1h",
  "dxy_value", "dxy_change_1h",
  "us10y_yield", "us10y_change_1h",
  "btc_dominance", "btc_dominance_change",
  "crypto_market_cap_change", "crypto_volume_change",
  "fear_greed_index", "macro_context_available",
]);

function SnapshotBlock({
  title,
  data,
  emptyMessage,
  filterMacro,
}: {
  title: string;
  data: Record<string, unknown> | null;
  emptyMessage?: string;
  filterMacro?: boolean;
}) {
  // Task #306: o capture de saída pode gravar um marcador
  // `{"_capture_failed": true, "_reason": "..."}` quando o provider de
  // indicadores estava sem dados no instante do fechamento. Tratamos
  // esse caso como "sem dados informativos" (não renderiza as duas
  // chaves técnicas) e exibe a mensagem contextual.
  const captureFailed =
    !!data && typeof data === "object" && data["_capture_failed"] === true;
  const isEmpty = !data || Object.keys(data).length === 0 || captureFailed;
  if (isEmpty) {
    return (
      <div>
        <div
          style={{
            fontSize: 11,
            color: C.muted,
            letterSpacing: 0.6,
            textTransform: "uppercase",
            marginBottom: 8,
          }}
        >
          {title}
        </div>
        <div
          style={{
            fontSize: 11.5,
            color: C.dim,
            background: C.bg,
            border: `1px solid ${C.border}`,
            borderRadius: 6,
            padding: 10,
          }}
        >
          {emptyMessage ?? "Sem dados."}
        </div>
      </div>
    );
  }
  const entries = Object.entries(data)
    .filter(([k]) => !filterMacro || !MACRO_KEYS.has(k))
    .sort((a, b) => a[0].localeCompare(b[0]));
  return (
    <div>
      <div
        style={{
          fontSize: 11,
          color: C.muted,
          letterSpacing: 0.6,
          textTransform: "uppercase",
          marginBottom: 8,
        }}
      >
        {title}
      </div>
      <div
        style={{
          background: C.bg,
          border: `1px solid ${C.border}`,
          borderRadius: 6,
          padding: "8px 12px",
          maxHeight: 240,
          overflow: "auto",
        }}
      >
        {entries.map(([k, v]) => {
          let display: string;
          if (v === null || v === undefined) {
            display = "—";
          } else if (typeof v === "number") {
            display = Number.isInteger(v) ? String(v) : v.toFixed(4);
          } else if (typeof v === "boolean") {
            display = v ? "true" : "false";
          } else if (typeof v === "object") {
            display = JSON.stringify(v);
          } else {
            display = String(v);
          }
          return (
            <div
              key={k}
              style={{
                display: "flex",
                justifyContent: "space-between",
                gap: 12,
                fontSize: 11.5,
                padding: "4px 0",
                borderBottom: `1px solid ${C.border}`,
                fontFamily:
                  "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace",
              }}
            >
              <span style={{ color: C.muted }}>{k}</span>
              <span
                style={{
                  color: C.text,
                  textAlign: "right",
                  wordBreak: "break-all",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {display}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

// Task #316 — Painel comparativo Entry | Exit lado-a-lado com delta.
//
// Catálogo dinâmico: união ordenada das chaves de ``entry`` ∪ ``exit``
// (descartando chaves internas começadas em ``_`` — _capture_error,
// _capture_failed, etc.). Sem nenhuma lista hardcoded de indicadores
// (runbook §4.1). Renderiza linhas com Δ absoluto e %; sem comparação
// quando algum lado é não-numérico ou ausente.
const _INTERNAL_PREFIX = "_";

function _isScalarNumber(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

function _formatValue(v: unknown): string {
  if (v === null || v === undefined) return "—";
  if (typeof v === "number") {
    return Number.isInteger(v) ? String(v) : v.toFixed(4);
  }
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

function _formatDelta(entry: unknown, exit_: unknown): {
  abs: string;
  pct: string;
  color: string;
} {
  if (!_isScalarNumber(entry) || !_isScalarNumber(exit_)) {
    return { abs: "—", pct: "—", color: C.dim };
  }
  const delta = exit_ - entry;
  const pct = entry !== 0 ? (delta / Math.abs(entry)) * 100 : 0;
  const color = delta > 0 ? C.green : delta < 0 ? C.red : C.muted;
  const absStr =
    (delta >= 0 ? "+" : "") +
    (Number.isInteger(delta) ? String(delta) : delta.toFixed(4));
  const pctStr =
    entry !== 0
      ? (pct >= 0 ? "+" : "") + pct.toFixed(2) + "%"
      : "—";
  return { abs: absStr, pct: pctStr, color };
}

function EntryExitCompareBlock({
  entry,
  exit,
  exitEmptyMessage,
}: {
  entry: Record<string, unknown> | null;
  exit: Record<string, unknown> | null;
  exitEmptyMessage: string;
}) {
  const entryObj = entry ?? {};
  const exitObj = exit ?? {};
  const allKeys = Array.from(
    new Set([...Object.keys(entryObj), ...Object.keys(exitObj)]),
  )
    .filter((k) => !k.startsWith(_INTERNAL_PREFIX))
    .sort((a, b) => a.localeCompare(b));

  const hasEntry = entry !== null && Object.keys(entryObj).length > 0;
  const hasExit = exit !== null && Object.keys(exitObj).length > 0;

  return (
    <div>
      <div
        style={{
          fontSize: 11,
          color: C.muted,
          letterSpacing: 0.6,
          textTransform: "uppercase",
          marginBottom: 8,
        }}
      >
        Comparativo Entry | Exit (Δ)
      </div>
      <div
        style={{
          background: C.bg,
          border: `1px solid ${C.border}`,
          borderRadius: 6,
          padding: "8px 12px",
          maxHeight: 320,
          overflow: "auto",
        }}
      >
        {allKeys.length === 0 ? (
          <div style={{ fontSize: 11.5, color: C.dim }}>
            {hasEntry || hasExit
              ? "Sem indicadores comparáveis."
              : exitEmptyMessage}
          </div>
        ) : (
          <>
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "1.4fr 1fr 1fr 1fr",
                gap: 8,
                fontSize: 10.5,
                color: C.muted,
                paddingBottom: 6,
                borderBottom: `1px solid ${C.border}`,
                letterSpacing: 0.4,
                textTransform: "uppercase",
              }}
            >
              <span>Indicador</span>
              <span style={{ textAlign: "right" }}>Entry</span>
              <span style={{ textAlign: "right" }}>Exit</span>
              <span style={{ textAlign: "right" }}>Δ</span>
            </div>
            {allKeys.map((k) => {
              const e = entryObj[k];
              const x = exitObj[k];
              const delta = _formatDelta(e, x);
              return (
                <div
                  key={k}
                  style={{
                    display: "grid",
                    gridTemplateColumns: "1.4fr 1fr 1fr 1fr",
                    gap: 8,
                    fontSize: 11.5,
                    padding: "4px 0",
                    borderBottom: `1px solid ${C.border}`,
                    fontFamily:
                      "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  <span style={{ color: C.muted }}>{k}</span>
                  <span style={{ color: C.text, textAlign: "right" }}>
                    {_formatValue(e)}
                  </span>
                  <span style={{ color: C.text, textAlign: "right" }}>
                    {_formatValue(x)}
                  </span>
                  <span
                    style={{
                      color: delta.color,
                      textAlign: "right",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {delta.abs}
                    {delta.pct !== "—" ? (
                      <span style={{ color: C.dim, marginLeft: 6 }}>
                        ({delta.pct})
                      </span>
                    ) : null}
                  </span>
                </div>
              );
            })}
          </>
        )}
      </div>
    </div>
  );
}

function DetailModal({
  shadowId,
  onClose,
}: {
  shadowId: string;
  onClose: () => void;
}) {
  const [data, setData] = useState<ShadowTradeDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    apiGet<ShadowTradeDetail>(`/api/shadow-trades/${shadowId}`)
      .then((res) => {
        if (!cancelled) setData(res);
      })
      .catch((err) => {
        if (!cancelled) {
          const msg =
            err instanceof ApiError
              ? err.toDescriptiveString()
              : err?.message ?? "Erro desconhecido";
          setError(msg);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [shadowId]);

  // Close on Escape
  useEffect(() => {
    function handleKey(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    window.addEventListener("keydown", handleKey);
    return () => window.removeEventListener("keydown", handleKey);
  }, [onClose]);

  return (
    <div
      onClick={onClose}
      role="presentation"
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(6,7,11,0.65)",
        backdropFilter: "blur(4px)",
        zIndex: 100,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 20,
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="Detalhe do shadow trade"
        style={{
          background: C.surface,
          border: `1px solid ${C.borderStrong}`,
          borderRadius: 12,
          width: "min(720px, 100%)",
          maxHeight: "90vh",
          overflow: "auto",
          boxShadow: "0 24px 64px rgba(0,0,0,0.5)",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            padding: "14px 18px",
            borderBottom: `1px solid ${C.border}`,
            position: "sticky",
            top: 0,
            background: C.surface,
            zIndex: 1,
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <div style={{ fontSize: 14, fontWeight: 600 }}>
              {data ? data.symbol : "Carregando…"}
            </div>
            {data ? <Badge style={statusStyle(data.status)} /> : null}
            {data && outcomeStyle(data.outcome) ? (
              <Badge style={outcomeStyle(data.outcome)!} />
            ) : null}
          </div>
          <button
            onClick={onClose}
            aria-label="Fechar"
            style={{
              background: "transparent",
              border: "none",
              color: C.muted,
              cursor: "pointer",
              padding: 4,
              display: "flex",
            }}
          >
            <X size={18} />
          </button>
        </div>

        <div style={{ padding: 18 }}>
          {error ? (
            <div
              style={{
                color: C.red,
                fontSize: 12,
                display: "flex",
                gap: 8,
                alignItems: "center",
              }}
            >
              <AlertTriangle size={14} /> {error}
            </div>
          ) : loading || !data ? (
            <div style={{ color: C.muted, fontSize: 12 }}>Carregando detalhes…</div>
          ) : (
            <div style={{ display: "grid", gap: 16 }}>
              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: "1fr 1fr",
                  gap: 18,
                }}
              >
                <div>
                  <div
                    style={{
                      fontSize: 11,
                      color: C.muted,
                      letterSpacing: 0.6,
                      textTransform: "uppercase",
                      marginBottom: 4,
                    }}
                  >
                    Trade
                  </div>
                  <DetailRow
                    label="Direção"
                    value={data.direction ?? "—"}
                  />
                  <DetailRow label="Estratégia" value={data.strategy ?? "—"} />
                  <DetailRow
                    label="Aberto em"
                    value={fmtDateTime(data.entry_timestamp ?? data.created_at)}
                  />
                  <DetailRow
                    label="Fechado em"
                    value={fmtDateTime(data.exit_timestamp ?? data.completed_at)}
                  />
                  <DetailRow
                    label="Tempo em posição"
                    value={fmtHolding(data.holding_seconds)}
                  />
                  <DetailRow
                    label="Decision ID"
                    value={data.decision_id ?? "—"}
                  />
                  <DetailRow label="Origem" value={shadowSourceLabel(data.source)} />
                  <DetailRow label="Origem do sinal" value={shadowEntrySignalLabel(data.entry_signal)} />
                  {data.profile_name != null && (
                    <DetailRow
                      label="Profile (Lab)"
                      value={data.profile_name}
                      color={C.purple}
                    />
                  )}
                  {data.ml_probability != null && (
                    <DetailRow
                      label="ML Probability"
                      value={`${(data.ml_probability * 100).toFixed(1)}%`}
                      color={data.ml_probability >= 0.5 ? C.green : C.amber}
                    />
                  )}
                  {data.final_priority_score != null && (
                    <DetailRow
                      label="Priority Score"
                      value={data.final_priority_score.toFixed(3)}
                    />
                  )}
                  {data.profile_version != null && (
                    <DetailRow
                      label="Profile Version"
                      value={fmtDateTime(data.profile_version)}
                    />
                  )}
                  {data.consolidation != null && (
                    <div style={{ marginTop: 12, border: `1px solid ${C.purple}44`, borderRadius: 10, padding: 10, background: `${C.purple}0D` }}>
                      <div style={{ color: C.purple, fontSize: 10, fontWeight: 700, textTransform: "uppercase", letterSpacing: 0.5 }}>
                        Consolidação de profiles · {data.consolidation.rule_version}
                      </div>
                      <div style={{ marginTop: 7, display: "grid", gap: 6 }}>
                        {data.consolidation.candidates.map((candidate) => (
                          <div key={`${candidate.rank}-${candidate.profile_id ?? candidate.profile_name}`} style={{ fontSize: 11, color: candidate.rank === 1 ? C.text : C.muted }}>
                            <strong>#{candidate.rank} {candidate.profile_name ?? candidate.profile_id ?? "Profile"}</strong>
                            {candidate.rank === 1 ? " · principal" : " · associado"}
                            {candidate.rejection_stage ? ` · ${candidate.rejection_stage}` : ""}
                            {candidate.rejection_reasons ? (
                              <div style={{ marginTop: 2, color: C.dim, overflowWrap: "anywhere" }}>
                                {JSON.stringify(candidate.rejection_reasons)}
                              </div>
                            ) : null}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>

                <div>
                  <div
                    style={{
                      fontSize: 11,
                      color: C.muted,
                      letterSpacing: 0.6,
                      textTransform: "uppercase",
                      marginBottom: 4,
                    }}
                  >
                    Preços
                  </div>
                  <DetailRow
                    label="Entrada"
                    value={fmtPrice(data.entry_price)}
                  />
                  <DetailRow
                    label="Take Profit"
                    value={`${fmtPrice(data.tp_price)} (${fmtPct(data.tp_pct)})`}
                    color={C.green}
                  />
                  <DetailRow
                    label="Stop Loss"
                    value={`${fmtPrice(data.sl_price)} (${fmtPct(data.sl_pct)})`}
                    color={C.red}
                  />
                  <DetailRow
                    label="Saída"
                    value={fmtPrice(data.exit_price)}
                  />
                  <DetailRow
                    label="Tamanho"
                    value={fmtUsd(data.amount_usdt)}
                  />
                  <DetailRow
                    label="P&L"
                    value={`${fmtPct(data.pnl_pct)} (${fmtUsd(data.pnl_usdt)})`}
                    color={
                      data.pnl_usdt === null
                        ? undefined
                        : data.pnl_usdt >= 0
                        ? C.green
                        : C.red
                    }
                  />
                </div>
              </div>

              <DecisionAuditBlock data={data} />

              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: "1fr 1fr 1fr",
                  gap: 16,
                }}
              >
                <SnapshotBlock title="Config Snapshot" data={data.config_snapshot} />
                <SnapshotBlock
                  title="Indicadores na ENTRADA"
                  data={data.entry_metrics ?? data.features_snapshot}
                  emptyMessage="Dados de entrada não capturados."
                  filterMacro
                />
                <SnapshotBlock
                  title="Indicadores na SAÍDA"
                  data={data.features_snapshot_exit}
                  emptyMessage={exitSnapshotEmptyMessage(data)}
                  filterMacro
                />
              </div>

              {/*
                Task #316 — Painel comparativo Entry | Exit com deltas.
                Só aparece quando o backend devolve os pares (flag
                ENABLE_EXIT_METRICS_UI=true). União das chaves: catálogo
                dinâmico, ZERO hardcode (runbook §4.1).
              */}
              {data.entry_metrics || data.exit_metrics ? (
                <EntryExitCompareBlock
                  entry={data.entry_metrics}
                  exit={data.exit_metrics}
                  exitEmptyMessage={exitSnapshotEmptyMessage(data)}
                />
              ) : null}

              <div
                style={{
                  fontSize: 10.5,
                  color: C.dim,
                  display: "flex",
                  gap: 12,
                  flexWrap: "wrap",
                  paddingTop: 4,
                }}
              >
                <span>
                  <Clock size={10} style={{ verticalAlign: "middle", marginRight: 4 }} />
                  Última candle processada: {fmtDateTime(data.last_processed_time)}
                </span>
                <span>Atualizado: {fmtDateTime(data.updated_at)}</span>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

// ── profile report table ─────────────────────────────────────────────────────
type ReportSortKey =
  | "priority"
  | "ev_score"
  | "profile_name"
  | "total"
  | "stat_confidence"
  | "win_rate"
  | "delta_win_rate_vs_baseline"
  | "tp_4h_rate"
  | "pnl_total_usdt"
  | "pnl_avg_pct"
  | "avg_holding_win_seconds";

const PRIORITY_COLOR: Record<string, string> = {
  "A+": "#16A66A",
  A: "#22B97A",
  B: "#4C8DFF",
  C: "#F2A33A",
  D: "#E5484D",
  LOW_N: "#5A6075",
  BLOCKED: "#5A6075",
};

function ProfileReportTable({
  rows,
  loading,
  watchlistNames,
}: {
  rows: ProfileReportRow[];
  loading: boolean;
  watchlistNames: Record<string, string>;
}) {
  const [sortKey, setSortKey] = useState<ReportSortKey>("ev_score");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");

  const sorted = useMemo(() => [...rows].sort((a, b) => {
    const av = a[sortKey] ?? (sortDir === "asc" ? Infinity : -Infinity);
    const bv = b[sortKey] ?? (sortDir === "asc" ? Infinity : -Infinity);
    if (typeof av === "string" && typeof bv === "string") {
      return sortDir === "asc" ? av.localeCompare(bv) : bv.localeCompare(av);
    }
    return sortDir === "asc"
      ? Number(av) - Number(bv)
      : Number(bv) - Number(av);
  }), [rows, sortKey, sortDir]);

  const handleSort = (key: ReportSortKey) => {
    if (sortKey === key) {
      setSortDir((direction) => direction === "asc" ? "desc" : "asc");
    } else {
      setSortKey(key);
      setSortDir(key === "profile_name" || key === "priority" || key === "stat_confidence" ? "asc" : "desc");
    }
  };

  const SortBtn = ({ col }: { col: ReportSortKey }) => {
    const active = sortKey === col;
    return (
      <button
        aria-label={`Ordenar por ${col}`}
        onClick={() => handleSort(col)}
        style={{ background: "transparent", border: "none", cursor: "pointer", padding: "0 2px", color: active ? C.blue : C.dim, verticalAlign: "middle", lineHeight: 0 }}
      >
        {active && sortDir === "asc" ? <ChevronUp size={12} /> : <ChevronDown size={12} style={{ opacity: active ? 1 : 0.35 }} />}
      </button>
    );
  };

  const thStyle: React.CSSProperties = {
    padding: "7px 10px",
    fontSize: 11,
    color: C.muted,
    fontWeight: 500,
    textAlign: "left",
    whiteSpace: "nowrap",
    borderBottom: `1px solid ${C.border}`,
    background: C.elevated,
  };
  const tdStyle: React.CSSProperties = {
    padding: "7px 10px",
    fontSize: 12,
    borderBottom: `1px solid ${C.border}`,
    color: C.text,
  };

  if (loading) return <div style={{ padding: 24, textAlign: "center", color: C.muted, fontSize: 12 }}>Carregando relatório...</div>;
  if (rows.length === 0) return <div style={{ padding: 24, textAlign: "center", color: C.muted, fontSize: 12 }}>Nenhum perfil encontrado.</div>;

  return (
    <div style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 8, overflow: "auto" }}>
      <table style={{ minWidth: 1500, width: "100%", borderCollapse: "collapse" }}>
        <thead>
          <tr>
            <th style={{ ...thStyle, textAlign: "center" }}>Prioridade <SortBtn col="priority" /></th>
            <th
              style={{ ...thStyle, textAlign: "right" }}
              title="EV Score: + P&L médio + Win Rate + confiança estatística + TP 4h + P&L total - holding - baixa amostra - P&L negativo"
            >EV Score <SortBtn col="ev_score" /></th>
            <th style={{ ...thStyle, minWidth: 150 }}>Perfil <SortBtn col="profile_name" /></th>
            <th style={{ ...thStyle, minWidth: 120 }}>Watchlist</th>
            <th style={{ ...thStyle, textAlign: "right" }}>Total <SortBtn col="total" /></th>
            <th style={{ ...thStyle, textAlign: "center" }}>Confiança <SortBtn col="stat_confidence" /></th>
            <th style={{ ...thStyle, textAlign: "right" }}>Win Rate <SortBtn col="win_rate" /></th>
            <th style={{ ...thStyle, textAlign: "right" }}>Delta vs Baseline <SortBtn col="delta_win_rate_vs_baseline" /></th>
            <th style={{ ...thStyle, textAlign: "right" }}>TP 4h <SortBtn col="tp_4h_rate" /></th>
            <th style={{ ...thStyle, textAlign: "right" }}>P&amp;L Médio <SortBtn col="pnl_avg_pct" /></th>
            <th style={{ ...thStyle, textAlign: "right" }}>P&amp;L Total <SortBtn col="pnl_total_usdt" /></th>
            <th style={{ ...thStyle, textAlign: "right" }}>Holding (WIN) <SortBtn col="avg_holding_win_seconds" /></th>
            <th style={{ ...thStyle, textAlign: "center" }}>Classe</th>
            <th style={{ ...thStyle, minWidth: 260 }}>Motivo</th>
          </tr>
        </thead>
        <tbody>
          {sorted.map((row, index) => {
            const priorityColor = PRIORITY_COLOR[row.priority] ?? C.muted;
            const classKey = row.operational_class === "LOW_N" ? "LOW_SAMPLE" : row.operational_class === "EMPTY" ? "NO_TRADES" : row.operational_class;
            const classMeta = CLASS_META[classKey as ProfileClass] ?? CLASS_META.NO_TRADES;
            const watchlist = row.watchlist_name ?? watchlistNames[row.profile_id] ?? "—";
            return (
              <tr key={`${row.profile_id}:${row.watchlist_id ?? "none"}`} style={{ background: index % 2 === 0 ? "transparent" : `${C.elevated}66`, opacity: row.total === 0 ? 0.7 : 1 }}>
                <td style={{ ...tdStyle, textAlign: "center" }}><span style={{ color: priorityColor, border: `1px solid ${priorityColor}66`, borderRadius: 4, padding: "2px 7px", fontWeight: 700 }}>{row.priority}</span></td>
                <td style={{ ...tdStyle, textAlign: "right", color: row.ev_score >= 60 ? C.green : row.ev_score >= 30 ? C.amber : C.red, fontWeight: 700 }} title={JSON.stringify(row.score_components)}>{row.ev_score.toFixed(2)}</td>
                <td style={{ ...tdStyle, maxWidth: 220, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={row.profile_name}>{row.profile_name}</td>
                <td style={{ ...tdStyle, maxWidth: 180, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", color: C.muted }} title={watchlist}>{watchlist}</td>
                <td style={{ ...tdStyle, textAlign: "right" }}>{row.total || "—"}</td>
                <td style={{ ...tdStyle, textAlign: "center", color: row.stat_confidence === "HIGH" ? C.green : row.stat_confidence === "MEDIUM" ? C.blue : C.muted }}>{row.stat_confidence}</td>
                <td style={{ ...tdStyle, textAlign: "right" }}>{row.win_rate == null ? "—" : `${(row.win_rate * 100).toFixed(1)}%`}</td>
                <td style={{ ...tdStyle, textAlign: "right" }} title={`Delta P&L: ${row.delta_pnl_vs_baseline >= 0 ? "+" : ""}${row.delta_pnl_vs_baseline.toFixed(3)} pp`}>
                  {`${row.delta_win_rate_vs_baseline >= 0 ? "+" : ""}${(row.delta_win_rate_vs_baseline * 100).toFixed(1)} pp`}
                </td>
                <td style={{ ...tdStyle, textAlign: "right" }}>{row.tp_4h_rate == null ? "—" : `${(row.tp_4h_rate * 100).toFixed(1)}%`}</td>
                <td style={{ ...tdStyle, textAlign: "right", color: (row.pnl_avg_pct ?? 0) > 0 ? C.green : (row.pnl_avg_pct ?? 0) < 0 ? C.red : C.muted }}>{fmtPct(row.pnl_avg_pct)}</td>
                <td style={{ ...tdStyle, textAlign: "right", color: row.pnl_total_usdt > 0 ? C.green : row.pnl_total_usdt < 0 ? C.red : C.muted }}>{fmtUsd(row.pnl_total_usdt)}</td>
                <td style={{ ...tdStyle, textAlign: "right", color: C.muted }}>{fmtHolding(row.avg_holding_win_seconds)}</td>
                <td style={{ ...tdStyle, textAlign: "center" }}><span style={{ color: classMeta.color, border: `1px solid ${classMeta.color}55`, borderRadius: 4, padding: "1px 6px", whiteSpace: "nowrap" }}>{classMeta.label}</span></td>
                <td style={{ ...tdStyle, maxWidth: 360, color: C.muted, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={row.priority_reason}>{row.priority_reason}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
// ── data hooks ───────────────────────────────────────────────────────────────
// Backend limitation: `status` accepts PENDING|RUNNING|COMPLETED|ERROR.
// Outcome filters still use the bounded client-side strategy below.
const MAX_LOCAL_FETCH = 200; // = _MAX_PAGE_SIZE em backend/app/api/shadow_trades.py
const CLIENT_PAGE_SIZE = 50;

type SourceTab = "L3" | "L3_REJECTED" | "L1_SPECTRUM";

function buildBaseQuery(
  filter: FilterState,
  overrides: { status?: string; page?: number; page_size?: number } = {},
  source?: SourceTab,
  profileId?: string | null,
  approvedOrigin: ApprovedOrigin = "all",
): string {
  const params = new URLSearchParams();
  if (overrides.status) params.set("status", overrides.status);
  if (filter.symbol.trim()) params.set("symbol", filter.symbol.trim());
  const minDateUtc = displayDateTimeToUtcIso(filter.minDate);
  const maxDateUtc = displayDateTimeToUtcIso(filter.maxDate);
  if (minDateUtc) params.set("min_date", minDateUtc);
  if (maxDateUtc) params.set("max_date", maxDateUtc);
  // A aba continua sendo a autoridade da lane mesmo quando um profile é
  // selecionado. Isso permite ao backend localizar o profile também entre os
  // associados de uma consolidação sem misturar fontes.
  applyShadowSourceFilter(params, source, approvedOrigin);
  applyShadowEntrySignalFilter(params, filter.entrySignal);
  if (profileId) params.set("profile_id", profileId);
  params.set("page", String(overrides.page ?? filter.page));
  params.set("page_size", String(overrides.page_size ?? filter.pageSize));
  return params.toString();
}

function buildSummaryQuery(filter: FilterState, source?: SourceTab, profileId?: string | null, approvedOrigin: ApprovedOrigin = "all"): string {
  const params = new URLSearchParams();
  if (filter.symbol.trim()) params.set("symbol", filter.symbol.trim());
  const minDateUtc = displayDateTimeToUtcIso(filter.minDate);
  const maxDateUtc = displayDateTimeToUtcIso(filter.maxDate);
  if (minDateUtc) params.set("min_date", minDateUtc);
  if (maxDateUtc) params.set("max_date", maxDateUtc);
  applyShadowSourceFilter(params, source, approvedOrigin);
  applyShadowEntrySignalFilter(params, filter.entrySignal);
  if (profileId) params.set("profile_id", profileId);
  return params.toString();
}

// ── page ─────────────────────────────────────────────────────────────────────
export default function ShadowPortfolioPage() {
  const router = useRouter();
  const [filter, setFilter] = useState<FilterState>(DEFAULT_FILTER);
  const [list, setList] = useState<ShadowTradeListResponse | null>(null);
  const [summary, setSummary] = useState<ShadowTradeSummary | null>(null);
  const [loadingList, setLoadingList] = useState(false);
  const [loadingSummary, setLoadingSummary] = useState(false);
  const [errorList, setErrorList] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [sourceTab, setSourceTab] = useState<SourceTab>("L3");
  const [approvedOrigin, setApprovedOrigin] = useState<ApprovedOrigin>("all");
  const approvedSources = approvedOrigin === "all" ? "L3,L3_CONSOLIDATED" : approvedOrigin;
  const [captureSource, setCaptureSource] = useState<string | null>(null);
  useEffect(() => {
    apiGet<{ approved_source: string }>("/shadow-trades/source-policy")
      .then(data => setCaptureSource(data.approved_source)).catch(() => setCaptureSource(null));
  }, [tick]);
  const [profiles, setProfiles] = useState<ProfileItem[]>([]);
  const [watchlistNames, setWatchlistNames] = useState<Record<string, string>>({});
  const [selectedProfileId, setSelectedProfileId] = useState<string | null>(null);
  const [mainTab, setMainTab] = useState<"trades" | "report" | "detailed-report" | "profile-performance">("trades");

  useEffect(() => {
    if (window.location.hash !== "#detailed-report") return;
    const timer = window.setTimeout(() => setMainTab("detailed-report"), 0);
    return () => window.clearTimeout(timer);
  }, []);
  const [profileReport, setProfileReport] = useState<ProfileReportRow[]>([]);
  const [loadingReport, setLoadingReport] = useState(false);

  const profileEvScores = useMemo(() => {
    const scores: Record<string, number> = {};
    for (const row of profileReport) {
      if (Number.isFinite(row.ev_score) && (scores[row.profile_id] == null || row.ev_score > scores[row.profile_id])) {
        scores[row.profile_id] = row.ev_score;
      }
    }
    return scores;
  }, [profileReport]);

  // Fetch profiles for profile selector (Profile Intelligence candidates)
  useEffect(() => {
    apiGet<{ items?: ProfileItem[]; profiles?: ProfileItem[] } | ProfileItem[]>("/api/profiles/")
      .then((res) => {
        let items: ProfileItem[] = [];
        if (Array.isArray(res)) {
          items = res;
        } else if (res && typeof res === "object") {
          items = (res as { items?: ProfileItem[]; profiles?: ProfileItem[] }).items
            ?? (res as { profiles?: ProfileItem[] }).profiles
            ?? [];
        }
        setProfiles(items.filter((p) => p.is_active));
      })
      .catch(() => {
        // Silently fail — profile selector is optional
        setProfiles([]);
      });
  }, []);

  // Profile Intelligence creates an exclusive L3 watchlist for each shadow
  // candidate. Keep that association visible in the selector and report.
  useEffect(() => {
    apiGet<{ candidates?: ProfileIntelligenceCandidate[] }>(
      "/api/profile-intelligence/autopilot/candidates?limit=100",
    )
      .then((res) => {
        const names: Record<string, string> = {};
        for (const candidate of res.candidates ?? []) {
          if (candidate.profile_id && candidate.watchlist_name) {
            names[candidate.profile_id] = candidate.watchlist_name;
          }
        }
        setWatchlistNames(names);
      })
      .catch(() => setWatchlistNames({}));
  }, []);

  useEffect(() => {
    setLoadingReport(true);
    apiGet<ProfileReportRow[]>(`/api/shadow-trades/profile-report?order_by=ev_score&direction=desc&sources=${encodeURIComponent(approvedSources)}`)
      .then(setProfileReport)
      .catch(() => setProfileReport([]))
      .finally(() => setLoadingReport(false));
  }, [tick, approvedSources]);

  const refreshGeneration = useRef(0);
  const [refreshSeconds, setRefreshSeconds] = useState<number | null>(null);
  useEffect(() => {
    apiGet<{ data: { ui_refresh_seconds: number } }>("/config/shadow_l3_exit_policy")
      .then(res => setRefreshSeconds(res.data.ui_refresh_seconds))
      .catch(() => setErrorList("Não foi possível carregar a cadência de atualização."));
  }, []);
  const refreshPortfolio = useCallback(async () => {
    const generation = ++refreshGeneration.current;
    setLoadingList(true); setLoadingSummary(true);
    const override = filter.status === "ALL" ? {} : {
      status: filter.status === "OPEN" ? "OPEN" : "COMPLETED", page: 1, page_size: MAX_LOCAL_FETCH,
    };
    const qs = buildBaseQuery(filter, override, sourceTab, selectedProfileId, approvedOrigin);
    const summaryQs = buildSummaryQuery(filter, sourceTab, selectedProfileId, approvedOrigin);
    try {
      const [nextList, nextSummary] = await Promise.all([
        apiGet<ShadowTradeListResponse>(`/api/shadow-trades?${qs}`),
        apiGet<ShadowTradeSummary>(`/api/shadow-trades/summary?${summaryQs}`),
      ]);
      if (generation !== refreshGeneration.current) return;
      setList(nextList); setSummary(nextSummary); setErrorList(null);
    } catch (err) {
      if (generation === refreshGeneration.current) setErrorList(err instanceof Error ? err.message : "Falha ao atualizar portfólio");
    } finally {
      if (generation === refreshGeneration.current) { setLoadingList(false); setLoadingSummary(false); }
    }
  }, [filter, sourceTab, selectedProfileId, approvedOrigin]);
  useEffect(() => {
    void refreshPortfolio();
    const visibleRefresh = () => { if (!document.hidden) void refreshPortfolio(); };
    const timer = refreshSeconds ? window.setInterval(visibleRefresh, refreshSeconds * 1000) : undefined;
    document.addEventListener("visibilitychange", visibleRefresh);
    return () => { ++refreshGeneration.current; window.clearInterval(timer); document.removeEventListener("visibilitychange", visibleRefresh); };
  }, [refreshPortfolio, refreshSeconds, tick]);

  const snapshotItems = useMemo(() => Array.isArray(list?.items) ? list.items : [], [list]);

  // Quando status != ALL, paginamos client-side sobre o conjunto local
  // (já filtrado/agregado em fetchList). Ao mudar de aba zeramos a página.
  const filteredAll = useMemo(() => {
    if (!list) return [];
    if (filter.status === "ALL") return snapshotItems;
    if (filter.status === "OPEN") {
      // fetchList já mergeou PENDING+RUNNING e ordenou desc.
      return snapshotItems;
    }
    // TP_HIT/SL_HIT/TIMEOUT — snapshotItems aqui é a janela COMPLETED.
    return snapshotItems.filter((it) => it.outcome === filter.status);
  }, [list, snapshotItems, filter.status]);

  const isClientPaginated = filter.status !== "ALL";
  const clientTotal = filteredAll.length;
  const clientPageStart = (filter.page - 1) * CLIENT_PAGE_SIZE;
  const displayItems = isClientPaginated
    ? filteredAll.slice(clientPageStart, clientPageStart + CLIENT_PAGE_SIZE)
    : filteredAll;

  // O fetch local é capado em MAX_LOCAL_FETCH para cada base de status.
  // Se a janela bate o teto, sinalizamos pro usuário que pode haver mais.
  const fetchedAtCap =
    isClientPaginated && list
      ? (filter.status === "OPEN"
          ? list.total >= MAX_LOCAL_FETCH
          : (list.total ?? 0) >= MAX_LOCAL_FETCH)
      : false;

  return (
    <div
      style={{
        background: C.bg,
        minHeight: "100vh",
        padding: "20px 24px 40px",
        color: C.text,
      }}
    >
      <div style={{ maxWidth: 1400, margin: "0 auto", display: "grid", gap: 16 }}>
        <div>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
          <h1
            style={{
              fontSize: 20,
              fontWeight: 600,
              margin: 0,
              letterSpacing: 0.2,
            }}
          >
            Shadow Portfolio
          </h1>
          {mainTab !== "detailed-report" && (
            <button
              type="button"
              onClick={() => setMainTab("detailed-report")}
              title="Materialize uma amostra canônica antes de criar a análise"
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 7,
                minHeight: 32,
                padding: "0 12px",
                border: `1px solid ${C.blue}`,
                borderRadius: 7,
                background: "rgba(79,123,247,0.14)",
                color: "#cbd7ff",
                cursor: "pointer",
                fontSize: 12,
                fontWeight: 600,
              }}
            >
              <Sparkles size={14} aria-hidden="true" />
              Preparar análise por IA
            </button>
          )}
          </div>
          <div style={{ display: "flex", gap: 6, marginTop: 10 }}>
            {(
              [
                { key: "trades" as const, label: "Shadow Trades" },
                { key: "report" as const, label: "Relatório Executivo" },
                { key: "detailed-report" as const, label: "Relatório Detalhado" },
                { key: "profile-performance" as const, label: "Performance Profiles" },
              ]
            ).map(({ key, label }) => {
              const active = mainTab === key;
              return (
                <button
                  key={key}
                  onClick={() => setMainTab(key)}
                  style={{
                    background: active ? C.blue : C.elevated,
                    color: active ? "#fff" : C.muted,
                    border: `1px solid ${active ? C.blue : C.border}`,
                    borderRadius: 6,
                    padding: "5px 16px",
                    fontSize: 12,
                    cursor: "pointer",
                    fontWeight: active ? 600 : 400,
                  }}
                >
                  {label}
                </button>
              );
            })}
          </div>
          {mainTab === "trades" && (
          <p
            style={{
              fontSize: 12,
              color: C.muted,
              margin: "8px 0 0",
              maxWidth: 720,
            }}
          >
            {sourceTab === "L3" ? (
              <>
                Novas simulações: {captureSource ? shadowSourceLabel(captureSource) : "fonte não confirmada"}.
                {approvedOrigin === "all" && " Indicadores incluem o histórico anterior e a nova origem; use o filtro de origem para separar."}
              </>
            ) : sourceTab === "L3_REJECTED" ? (
              <>
                Trades simulados para ativos <code>BLOCK</code> — o que teria
                acontecido se os rejeitados pela L3 tivessem sido operados.
                Usado para medir a qualidade do filtro.
              </>
            ) : (
              <>
                Captures do espectro bruto L1 — exatamente o dataset que o ML
                considera. Sem filtro de score ou regras L3. Win rate esperado ~25%.
              </>
            )}
          </p>
          )}
          {mainTab === "trades" && profiles.length > 0 && (
            <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 12 }}>
              <span style={{ fontSize: 11, color: C.muted, whiteSpace: "nowrap" }}>
                Profile / Watchlist:
              </span>
              <select
                value={selectedProfileId ?? ""}
                onChange={(e) => {
                  setSelectedProfileId(e.target.value || null);
                  setFilter({ ...DEFAULT_FILTER });
                }}
                style={{
                  background: C.elevated,
                  color: C.text,
                  border: `1px solid ${C.border}`,
                  borderRadius: 6,
                  padding: "4px 10px",
                  fontSize: 11.5,
                  cursor: "pointer",
                  outline: "none",
                }}
              >
                <option value="">Todos os profiles</option>
                {profiles.map((p) => (
                  <option key={p.id} value={p.id}>
                    {`${p.name}${watchlistNames[p.id] ? ` — ${watchlistNames[p.id]}` : ""} — EV ${
                      profileEvScores[p.id] != null ? profileEvScores[p.id].toFixed(2) : "—"
                    }`}
                  </option>
                ))}
              </select>
              {selectedProfileId && (
                <button
                  onClick={() => {
                    setSelectedProfileId(null);
                    setFilter({ ...DEFAULT_FILTER });
                  }}
                  style={{
                    background: "transparent",
                    border: `1px solid ${C.border}`,
                    color: C.muted,
                    borderRadius: 4,
                    padding: "3px 8px",
                    fontSize: 10.5,
                    cursor: "pointer",
                  }}
                >
                  Limpar
                </button>
              )}
            </div>
          )}
          {mainTab === "trades" && (
          <div style={{ display: "flex", gap: 6, marginTop: 12 }}>
            {(
              [
                { key: "L3",           label: "Aprovados (L3)",    color: C.blue   },
                { key: "L3_REJECTED",  label: "Rejeitados (L3)",   color: C.amber  },
                { key: "L1_SPECTRUM",  label: "Dataset ML (L1)",   color: C.blue   },
              ] as { key: SourceTab; label: string; color: string }[]
            ).map(({ key, label, color }) => {
              const active = sourceTab === key;
              return (
                <button
                  key={key}
                  onClick={() => {
                    setSourceTab(key);
                    setFilter({ ...DEFAULT_FILTER });
                  }}
                  style={{
                    background: active ? color : C.elevated,
                    color: active ? "#fff" : C.muted,
                    border: `1px solid ${active ? color : C.border}`,
                    borderRadius: 6,
                    padding: "5px 14px",
                    fontSize: 11.5,
                    cursor: "pointer",
                    fontWeight: active ? 600 : 400,
                    letterSpacing: 0.3,
                  }}
                >
                  {label}
                </button>
              );
            })}
          </div>
          )}
        </div>

            {(mainTab === "report" || mainTab === "profile-performance" || (mainTab === "trades" && sourceTab === "L3")) && <label style={{ color: C.muted, fontSize: 12 }}>Origem dos trades: <select
              aria-label="Origem dos trades" value={approvedOrigin}
              onChange={event => { setApprovedOrigin(event.target.value as ApprovedOrigin); setFilter({ ...filter, page: 1 }); }}
              style={{ background: C.elevated, color: C.text, padding: 6, borderRadius: 6 }}>
              <option value="all">Todas — histórico e Consolidado</option>
              <option value="L3_CONSOLIDATED">L3 Consolidado → Aprovados</option>
              <option value="L3">L3 — origem anterior</option>
            </select></label>}

        {mainTab === "trades" ? (
          <>
            <FilterBar
              filter={filter}
              onChange={setFilter}
              onRefresh={() => setTick((t) => t + 1)}
              loading={loadingList || loadingSummary}
            />

            <SummaryCards data={summary} loading={loadingSummary} />

            {fetchedAtCap ? (
              <div
                style={{
                  fontSize: 11,
                  color: C.amber,
                  padding: "8px 12px",
                  background: `${C.amber}11`,
                  border: `1px solid ${C.amber}33`,
                  borderRadius: 6,
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                }}
              >
                <AlertTriangle size={12} />
                Mostrando os {MAX_LOCAL_FETCH} itens mais recentes desse filtro.
                Use intervalo de datas ou filtro de símbolo para ver mais.
              </div>
            ) : null}

            <TradeTable
              items={displayItems}
              loading={loadingList}
              error={errorList}
              profileEvScores={profileEvScores}
              onRowClick={(trade) => {
                if (
                  trade.status === "COMPLETED" &&
                  (trade.outcome === "TP_HIT" || trade.outcome === "SL_HIT")
                ) {
                  router.push(`/dashboard/shadow-portfolio/${trade.id}`);
                  return;
                }
                setSelectedId(trade.id);
              }}
            />

            {list ? (
              isClientPaginated ? (
                <Pagination
                  page={filter.page}
                  pageSize={CLIENT_PAGE_SIZE}
                  total={clientTotal}
                  onChange={(page) => setFilter({ ...filter, page })}
                />
              ) : (
                <Pagination
                  page={list.page}
                  pageSize={list.page_size}
                  total={list.total}
                  onChange={(page) => setFilter({ ...filter, page })}
                />
              )
            ) : null}
          </>
        ) : mainTab === "report" ? (
          <ProfileReportTable
            rows={profileReport}
            loading={loadingReport}
            watchlistNames={watchlistNames}
          />
        ) : mainTab === "detailed-report" ? (
          <DetailedReportWorkspace />
        ) : (
          <ProfilePerformanceDashboard sources={approvedSources} />
        )}
      </div>

      {selectedId ? (
        <DetailModal shadowId={selectedId} onClose={() => setSelectedId(null)} />
      ) : null}
    </div>
  );
}
