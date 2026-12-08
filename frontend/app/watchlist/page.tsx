'use client';

import Link from 'next/link';
import { diagnosticHref } from '@/lib/watchlistDiagnostic';

import { useState, useEffect, useCallback, useRef, Fragment } from 'react';
import { WatchlistTable } from '@/components/watchlist/WatchlistTable';
import {
  WatchlistDecisionTable,
  type RejectedAssetItem,
  type IndicatorColumnSpec,
  type SocialScoreSummary,
} from '@/components/watchlist/RejectedAssetTable';
import { apiFetch } from '@/lib/api';
import { useWebSocket, getCurrentUserId } from '@/hooks/useWebSocket';
import { formatDateTime } from '@/lib/datetime';
import {
  Plus,
  RefreshCw,
  Trash2,
  ChevronDown,
  Settings,
  Layers,
  Zap,
  BookOpen,
  ArrowLeftRight,
  Clock,
  Crown,
  GitMerge,
  LockKeyhole,
  Users,
} from 'lucide-react';

// ── Types ─────────────────────────────────────────────────────────────────────

interface Profile {
  id: string;
  name: string;
  description?: string;
  is_active?: boolean;
  profile_role?: string | null;
  config?: {
    filters?:        { conditions?: unknown[] };
    signals?:        { conditions?: unknown[] };
    entry_triggers?: { conditions?: unknown[] };
    scoring?:        { weights?: Record<string, number> };
    block_rules?:    { blocks?: Array<{ enabled?: boolean }> };
  };
}

// ── Types ─────────────────────────────────────────────────────────────────────

interface PipelineWatchlist {
  id: string;
  name: string;
  level: string;
  market_mode?: string;  // 'spot' | 'futures'
  source_pool_id: string | null;
  source_watchlist_id: string | null;
  profile_id: string | null;
  profile_name?: string | null;
  auto_refresh: boolean;
  filters_json: {
    min_alpha_score?: number;
    [key: string]: unknown;
  };
  last_scanned_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  asset_count: number;
  ev_score?: number | null;
  stat_confidence?: string | null;
  priority?: string | null;
  priority_reason?: string | null;
  performance_priority_order?: number | null;
  completed_trades?: number | null;
  win_rate?: number | null;
  avg_pnl_pct?: number | null;
}

interface L3ConsolidatedAsset {
  asset_id: string;
  watchlist_id: string;
  symbol: string;
  direction: string | null;
  profile_id: string | null;
  profile_name: string | null;
  alpha_score: number | null;
  current_price: number | null;
  refreshed_at: string | null;
  candidate_count: number;
  candidate_profile_ids: string[];
  candidate_profile_names: string[];
  status: 'approved' | 'awaiting_data';
  data_reasons: string[];
  executable: false;
  execution_authority: false;
  mtf?: {
    status: 'WAIT' | 'ARMED' | 'TRIGGERED' | 'NO_TRADE' | null;
    data_state: 'current' | 'pending' | 'stale';
    observed_at: string | null;
    valid_until: string | null;
    reason_codes: string[];
  };
}

interface L3ConsolidatedResponse {
  items: L3ConsolidatedAsset[];
  armed_items: L3ConsolidatedAsset[];
  armed_count: number;
  signal_items?: L3ConsolidatedAsset[];
  triggered_count?: number;
  awaiting_data_items: L3ConsolidatedAsset[];
  total: number;
  awaiting_data_count: number;
  semantic: 'PROFILE_DISPLAY_DATA_SEPARATION';
  execution_authority: false;
  as_of: string;
}

type WatchlistDetailTab = 'approved' | 'rejected' | 'awaiting_data';

interface Pool {
  id: string;
  name: string;
}

// ── Helpers ───────────────────────────────────────────────────────────────────

const LEVEL_COLORS: Record<string, string> = {
  POOL: 'bg-[#3A3117] text-[#FBBF24] border border-[#D97706]/35',
  'POOL FUTURO': 'bg-[#2D1A3A] text-[#E879F9] border border-[#A855F7]/35',
  L1: 'bg-[#1A2744] text-[#60A5FA] border border-[#2563EB]/40',
  L2: 'bg-[#1A3A2A] text-[#34D399] border border-[#059669]/40',
  L3: 'bg-[#3A1A2A] text-[#F472B6] border border-[#DB2777]/40',
  custom: 'bg-[#1E1E28] text-[#94A3B8] border border-[#334155]/40',
};

const WATCHLIST_LEVEL_OPTIONS = [
  { value: 'POOL', label: 'POOL — Universe filter' },
  { value: 'L1', label: 'L1 — All pool assets' },
  { value: 'L2', label: 'L2 — Score filtered' },
  { value: 'L3', label: 'L3 — Signal + score' },
  { value: 'custom', label: 'Custom' },
] as const;

function resolveWatchlistLevel(
  wl: Partial<Pick<PipelineWatchlist, 'level' | 'source_pool_id' | 'profile_id' | 'market_mode'>> | undefined,
  profiles: Profile[],
) {
  const normalized = (wl?.level || '').toUpperCase();
  if (['POOL', 'L1', 'L2', 'L3'].includes(normalized)) {
    // POOL-level futures watchlists use a distinct label so operators can
    // immediately distinguish the spot universe (POOL) from the futures
    // universe (POOL FUTURO) without relying on the secondary FUTURES badge.
    if (normalized === 'POOL' && wl?.market_mode === 'futures') return 'POOL FUTURO';
    return normalized;
  }
  const profile = profiles.find((item) => item.id === wl?.profile_id);
  const filterConditions = profile?.config?.filters?.conditions ?? [];
  return wl?.source_pool_id && filterConditions.length > 0 ? 'POOL' : 'custom';
}

function LevelBadge({ level }: { level: string }) {
  const cls = LEVEL_COLORS[level] ?? LEVEL_COLORS.custom;
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded text-xs font-semibold ${cls}`}>
      {level}
    </span>
  );
}

function fmt(n: number | null, decimals = 2) {
  if (n == null) return '—';
  return n.toLocaleString(undefined, { maximumFractionDigits: decimals });
}

function fmtPrice(n: number | null) {
  if (n == null) return '—';
  if (n >= 1000) return `$${n.toLocaleString(undefined, { maximumFractionDigits: 2 })}`;
  if (n >= 1) return `$${n.toFixed(4)}`;
  return `$${n.toFixed(6)}`;
}

function fmtVol(n: number | null) {
  if (n == null) return '—';
  if (n >= 1_000_000_000) return `$${(n / 1_000_000_000).toFixed(1)}B`;
  if (n >= 1_000_000) return `$${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `$${(n / 1_000).toFixed(1)}K`;
  return `$${n.toFixed(0)}`;
}

function fmtChange(n: number | null) {
  if (n == null) return '—';
  const sign = n >= 0 ? '+' : '';
  return `${sign}${n.toFixed(2)}%`;
}

const WATCHLIST_POLL_MS = 60_000;
// Alpha score is normalized platform-wide to the 0-100 range.
const ALPHA_SCORE_FILTER_RANGE = {
  min: 0,
  max: 100,
  step: 0.1,
} as const;

/** Relative time label (e.g. "2m ago", "1h ago") */
function timeAgo(isoStr: string | null | undefined): string {
  if (!isoStr) return '—';
  const diff = Date.now() - new Date(isoStr).getTime();
  const mins = Math.floor(diff / 60_000);
  if (mins < 1) return 'agora';
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h${mins % 60 > 0 ? `${mins % 60}m` : ''}`;
  return `${Math.floor(hrs / 24)}d`;
}

/** True when last_scanned_at is >10 min old (stale pipeline). */
function isScanStale(isoStr: string | null | undefined): boolean {
  if (!isoStr) return true;
  return Date.now() - new Date(isoStr).getTime() > 10 * 60_000;
}

// ── Indicator Cell ────────────────────────────────────────────────────────────

function IndicatorCell({ value }: { value: number | boolean | string | null | undefined }) {
  if (value === null || value === undefined) {
    return <span className="text-[#4B5563]">—</span>;
  }
  if (typeof value === 'boolean') {
    return value
      ? <span className="text-[#34D399] font-semibold">✓</span>
      : <span className="text-[#F87171]">✗</span>;
  }
  if (typeof value === 'string') {
    // macd_signal: "positive" / "negative"
    if (value === '9>50>200') return (
      <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-[#34D399]/10 text-[#34D399] border border-[#34D399]/20 whitespace-nowrap">
        9›50›200
      </span>
    );
    if (value === '9>50') return (
      <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-yellow-500/10 text-yellow-400 border border-yellow-500/20 whitespace-nowrap">
        9›50
      </span>
    );
    if (value === '9<50<200') return (
      <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-[#F87171]/10 text-[#F87171] border border-[#F87171]/20 whitespace-nowrap">
        9‹ 50‹200
      </span>
    );
    if (value === 'mix') return (
      <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-mono bg-[#1E2433] text-[#64748B] border border-[#334155]/40 whitespace-nowrap">
        mix
      </span>
    );
    if (value === 'positive') return <span className="text-[#34D399] font-semibold">{value}</span>;
    if (value === 'negative') return <span className="text-[#F87171]">{value}</span>;
    return <span className="text-[#94A3B8]">{value}</span>;
  }
  // number
  const abs = Math.abs(value);
  const display = abs >= 1_000_000 ? fmtVol(value) : fmt(value, abs >= 10 ? 1 : 3);
  return <span className="text-[#CBD5E1]">{display}</span>;
}

// ── Create/Edit Modal ─────────────────────────────────────────────────────────

interface ModalProps {
  wl: Partial<PipelineWatchlist> | null;
  pools: Pool[];
  watchlists: PipelineWatchlist[];
  profiles: Profile[];
  onClose: () => void;
  onSave: (data: Partial<PipelineWatchlist>) => Promise<void>;
}

const ROLE_LABEL: Record<string, string> = {
  universe_filter: 'Universe Filter',
  primary_filter: 'Primary Filter',
  score_engine: 'Score Engine',
  acquisition_queue: 'Acquisition Queue',
};

function ProfilePreview({ profile }: { profile: Profile }) {
  const filterCount  = profile.config?.filters?.conditions?.length ?? 0;
  const signalCount  = profile.config?.signals?.conditions?.length ?? 0;
  const triggerCount = profile.config?.entry_triggers?.conditions?.length ?? 0;
  const blockCount   = profile.config?.block_rules?.blocks?.filter((b) => b.enabled)?.length ?? 0;
  const weights      = profile.config?.scoring?.weights ?? {};

  return (
    <div className="mt-2 p-3 rounded-lg bg-[#060A12] border border-[#1E2433] space-y-2.5">
      <div className="flex items-center gap-1.5 text-[10px] font-semibold text-[#4B5563] uppercase tracking-wider">
        <BookOpen size={10} />
        Profile Preview
      </div>

      {/* Rule counts */}
      <div className="flex flex-wrap gap-1.5">
        {filterCount > 0 && (
          <span className="px-1.5 py-0.5 rounded text-[10px] bg-[#0D1F36] text-[#60A5FA] border border-[#1D4ED8]/30">
            {filterCount} filter{filterCount !== 1 ? 's' : ''}
          </span>
        )}
        {signalCount > 0 && (
          <span className="px-1.5 py-0.5 rounded text-[10px] bg-[#0D2B1F] text-[#34D399] border border-[#059669]/30">
            {signalCount} signal{signalCount !== 1 ? 's' : ''}
          </span>
        )}
        {triggerCount > 0 && (
          <span className="px-1.5 py-0.5 rounded text-[10px] bg-[#2D1B00] text-[#FBBF24] border border-[#D97706]/30">
            {triggerCount} trigger{triggerCount !== 1 ? 's' : ''}
          </span>
        )}
        {blockCount > 0 && (
          <span className="px-1.5 py-0.5 rounded text-[10px] bg-[#2A0A0A] text-[#F87171] border border-[#991B1B]/30">
            {blockCount} block rule{blockCount !== 1 ? 's' : ''}
          </span>
        )}
        {filterCount === 0 && signalCount === 0 && triggerCount === 0 && (
          <span className="text-[10px] text-[#334155]">Sem regras configuradas ainda</span>
        )}
      </div>

      {/* Scoring weights */}
      {Object.keys(weights).length > 0 && (
        <div className="space-y-1">
          {Object.entries(weights).map(([cat, w]) => (
            <div key={cat} className="flex items-center gap-2">
              <span className="text-[10px] text-[#4B5563] w-24 capitalize">{cat.replace('_', ' ')}</span>
              <div className="flex-1 h-1 bg-[#1A2035] rounded-full overflow-hidden">
                <div
                  className="h-full bg-[#3B82F6] rounded-full"
                  style={{ width: `${Math.min(100, Number(w))}%` }}
                />
              </div>
              <span className="text-[10px] text-[#64748B] font-mono w-6 text-right">{w}</span>
            </div>
          ))}
        </div>
      )}

      {profile.description && (
        <p className="text-[10px] text-[#4B5563] italic leading-relaxed">{profile.description}</p>
      )}
    </div>
  );
}

function WatchlistModal({ wl, pools, watchlists, profiles, onClose, onSave }: ModalProps) {
  const isNew = !wl?.id;
  const existingFilters = wl?.filters_json || {};
  const [name, setName] = useState(wl?.name ?? '');
  const [level, setLevel] = useState(isNew ? 'custom' : resolveWatchlistLevel(wl, profiles));
  const [marketMode, setMarketMode] = useState<'spot' | 'futures'>(
    wl?.market_mode === 'futures' ? 'futures' : 'spot',
  );
  const [sourcePoolId, setSourcePoolId] = useState(wl?.source_pool_id ?? '');
  const [sourceWatchlistId, setSourceWatchlistId] = useState(wl?.source_watchlist_id ?? '');
  const [profileId, setProfileId] = useState(wl?.profile_id ?? '');
  const [autoRefresh, setAutoRefresh] = useState(wl?.auto_refresh ?? true);
  const [minAlphaScore, setMinAlphaScore] = useState(
    typeof existingFilters.min_alpha_score === 'number' ? existingFilters.min_alpha_score.toString() : '',
  );
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const selectedProfile = profiles.find((p) => p.id === profileId) ?? null;
  const expectedProfileRole: Record<string, string> = {
    POOL: 'universe_filter',
    L1: 'primary_filter',
    L2: 'score_engine',
    L3: 'acquisition_queue',
  };
  const profileOptions = profiles.filter((candidate) => (
    candidate.id === profileId
    || (
      candidate.is_active !== false
      && (!expectedProfileRole[level] || candidate.profile_role === expectedProfileRole[level])
    )
  ));

  function handleLevelChange(newLevel: string) {
    setLevel(newLevel);
    if (newLevel === 'POOL') {
      setSourceWatchlistId('');
    } else if (newLevel === 'L1' || newLevel === 'L2' || newLevel === 'L3') {
      setSourcePoolId('');
    }
  }

  const otherWatchlists = watchlists.filter((w) => w.id !== wl?.id);
  const sourceConfigError = (() => {
    if (level === 'POOL') {
      if (!sourcePoolId) return 'POOL exige Source Pool.';
      if (sourceWatchlistId) return 'POOL não aceita Source Watchlist.';
      return null;
    }
    if (level === 'L1' || level === 'L2' || level === 'L3') {
      if (!sourceWatchlistId) return `${level} exige Source Watchlist.`;
      if (sourcePoolId) return `${level} não aceita Source Pool.`;
      return null;
    }
    return null;
  })();

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (sourceConfigError) {
      setSaveError(sourceConfigError);
      return;
    }
    setSaving(true);
    setSaveError(null);
    try {
      const trimmedMinAlphaScore = minAlphaScore.trim();
      const parsedMinAlphaScore = trimmedMinAlphaScore === '' ? null : Number.parseFloat(trimmedMinAlphaScore);
      if (
        parsedMinAlphaScore !== null &&
        (
          Number.isNaN(parsedMinAlphaScore) ||
          parsedMinAlphaScore < ALPHA_SCORE_FILTER_RANGE.min ||
          parsedMinAlphaScore > ALPHA_SCORE_FILTER_RANGE.max
        )
      ) {
        setSaveError(
          `Minimum Score Filter must be between ${ALPHA_SCORE_FILTER_RANGE.min} and ${ALPHA_SCORE_FILTER_RANGE.max}.`,
        );
        setSaving(false);
        return;
      }
      const nextFilters = { ...existingFilters };
      if (parsedMinAlphaScore === null) {
        delete nextFilters.min_alpha_score;
      } else {
        nextFilters.min_alpha_score = parsedMinAlphaScore;
      }
      await onSave({
        name,
        level,
        market_mode: marketMode,
        source_pool_id: sourcePoolId || null,
        source_watchlist_id: sourceWatchlistId || null,
        profile_id: profileId || null,
        auto_refresh: autoRefresh,
        filters_json: nextFilters,
      });
    } catch (err: unknown) {
      setSaveError(err instanceof Error ? err.message : 'Failed to save watchlist settings. Please try again.');
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm">
      <div className="bg-[#0F1117] border border-[#1E2433] rounded-xl w-full max-w-lg mx-4 shadow-2xl max-h-[90vh] overflow-y-auto">
        <div className="flex items-center justify-between px-6 py-4 border-b border-[#1E2433] sticky top-0 bg-[#0F1117] z-10">
          <h2 className="text-base font-semibold text-[#E2E8F0]">
            {isNew ? 'New Pipeline Watchlist' : 'Edit Watchlist'}
          </h2>
          <button onClick={onClose} className="text-[#94A3B8] hover:text-[#E2E8F0] transition-colors text-xl leading-none">
            ×
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-6 space-y-4">
          {/* Name */}
          <div>
            <label className="block text-xs text-[#64748B] mb-1">Name</label>
            <input
              className="w-full bg-[#0A0B10] border border-[#1E2433] rounded-lg px-3 py-2 text-sm text-[#E2E8F0] focus:outline-none focus:border-[#3B82F6]"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. L2 Ranking"
              required
              data-testid="watchlist-name-input"
            />
          </div>

          {/* Level */}
          <div>
            <label className="block text-xs text-[#64748B] mb-1">Level</label>
            <select
              className="w-full bg-[#0A0B10] border border-[#1E2433] rounded-lg px-3 py-2 text-sm text-[#E2E8F0] focus:outline-none focus:border-[#3B82F6]"
              value={level}
              onChange={(e) => handleLevelChange(e.target.value)}
              data-testid="watchlist-level-select"
            >
              {WATCHLIST_LEVEL_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
          </div>

          {/* Source Pool */}
          <div>
            <label className="block text-xs text-[#64748B] mb-1">Source Pool <span className="text-[#4B5563]">(para POOL)</span></label>
            <select
              className="w-full bg-[#0A0B10] border border-[#1E2433] rounded-lg px-3 py-2 text-sm text-[#E2E8F0] focus:outline-none focus:border-[#3B82F6] disabled:opacity-40 disabled:cursor-not-allowed"
              value={sourcePoolId}
              onChange={(e) => { setSourcePoolId(e.target.value); if (e.target.value) setSourceWatchlistId(''); }}
              disabled={level === 'L1' || level === 'L2' || level === 'L3'}
              data-testid="watchlist-pool-select"
            >
              <option value="">— None —</option>
              {pools.map((p) => (
                <option key={p.id} value={p.id}>{p.name}</option>
              ))}
            </select>
            {(level === 'L1' || level === 'L2' || level === 'L3') && (
              <p className="text-xs text-[#4B5563] mt-1">Source Pool não se aplica para nível L1/L2/L3. Use Source Watchlist abaixo.</p>
            )}
          </div>

          {/* Source Watchlist */}
          <div>
            <label className="block text-xs text-[#64748B] mb-1">Source Watchlist <span className="text-[#4B5563]">(para L1 / L2 / L3)</span></label>
            <select
              className="w-full bg-[#0A0B10] border border-[#1E2433] rounded-lg px-3 py-2 text-sm text-[#E2E8F0] focus:outline-none focus:border-[#3B82F6] disabled:opacity-40 disabled:cursor-not-allowed"
              value={sourceWatchlistId}
              onChange={(e) => { setSourceWatchlistId(e.target.value); if (e.target.value) setSourcePoolId(''); }}
              disabled={level === 'POOL'}
              data-testid="watchlist-source-select"
            >
              <option value="">— None —</option>
              {otherWatchlists.map((w) => (
                <option key={w.id} value={w.id}>[{resolveWatchlistLevel(w, profiles)}] {w.name}</option>
              ))}
            </select>
            {level === 'POOL' && (
              <p className="text-xs text-[#4B5563] mt-1">Source Watchlist não se aplica para nível POOL. Use Source Pool acima.</p>
            )}
          </div>

          {/* ── Profile — central source of truth ── */}
          <div className="border-t border-[#1E2433] pt-4">
            <div className="flex items-center gap-2 mb-1">
              <Zap size={12} className="text-[#FBBF24]" />
              <label className="text-xs font-semibold text-[#94A3B8]">
                Strategy Profile <span className="text-[#F87171] ml-0.5">*</span>
              </label>
            </div>
            <p className="text-[10px] text-[#4B5563] mb-2">
              O Profile é a fonte única de regras — filtros, scoring e sinais são aplicados automaticamente.
            </p>
            <select
              className="w-full bg-[#0A0B10] border border-[#1E2433] rounded-lg px-3 py-2 text-sm text-[#E2E8F0] focus:outline-none focus:border-[#FBBF24]"
              value={profileId}
              onChange={(e) => setProfileId(e.target.value)}
              data-testid="watchlist-profile-select"
            >
              <option value="">— Selecione um Profile —</option>
              {profileOptions.map((p) => (
                <option key={p.id} value={p.id} disabled={p.is_active === false}>
                  {p.name}{p.profile_role ? ` · ${ROLE_LABEL[p.profile_role] ?? p.profile_role}` : ''}{p.is_active === false ? ' · INATIVO (associado)' : ''}
                </option>
              ))}
            </select>

            {/* Profile preview */}
            {selectedProfile && <ProfilePreview profile={selectedProfile} />}

            {profileOptions.length === 0 && (
              <p className="text-[11px] text-[#F87171] mt-1.5">
                Nenhum profile encontrado. Crie um em /profiles antes de configurar a watchlist.
              </p>
            )}
          </div>

          <div>
            <label htmlFor="watchlist-minimum-score-input" className="block text-xs text-[#64748B] mb-1">
              Minimum Score Filter
            </label>
            <input
              id="watchlist-minimum-score-input"
              type="number"
              min={ALPHA_SCORE_FILTER_RANGE.min}
              max={ALPHA_SCORE_FILTER_RANGE.max}
              step={ALPHA_SCORE_FILTER_RANGE.step}
              inputMode="decimal"
              className="w-full bg-[#0A0B10] border border-[#1E2433] rounded-lg px-3 py-2 text-sm text-[#E2E8F0] focus:outline-none focus:border-[#3B82F6]"
              value={minAlphaScore}
              onChange={(e) => setMinAlphaScore(e.target.value)}
              placeholder="Ex: 60.0"
              data-testid="watchlist-minimum-score-input"
              aria-describedby="watchlist-minimum-score-help"
              aria-invalid={!!saveError && saveError.includes('Minimum Score Filter')}
              aria-errormessage={saveError && saveError.includes('Minimum Score Filter') ? 'watchlist-minimum-score-error' : undefined}
            />
            <p id="watchlist-minimum-score-help" className="mt-1 text-[10px] text-[#4B5563]">
              Optional. Leave empty to disable this filter. Valid range: {ALPHA_SCORE_FILTER_RANGE.min} to {ALPHA_SCORE_FILTER_RANGE.max}.
            </p>
          </div>

          {/* ── Futures Mode toggle ── */}
          <div className="border-t border-[#1E2433] pt-4">
            <div className="flex items-center justify-between">
              <div>
                <div className="flex items-center gap-2">
                  <ArrowLeftRight size={12} className="text-[#F472B6]" />
                  <span className="text-xs font-semibold text-[#94A3B8]">Futures Mode</span>
                  {marketMode === 'futures' && (
                    <span className="text-[9px] px-1.5 py-0.5 rounded bg-[#F472B6]/10 text-[#F472B6] border border-[#F472B6]/25">
                      FUTURES
                    </span>
                  )}
                </div>
                <p className="text-[10px] text-[#4B5563] mt-0.5">
                  {marketMode === 'futures'
                    ? 'Score duplo LONG/SHORT independente. Direção restrita ao L3.'
                    : 'Score Alpha padrão (spot). Ative para dual LONG/SHORT scoring.'}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setMarketMode((m) => m === 'futures' ? 'spot' : 'futures')}
                className={`relative w-10 h-5 rounded-full transition-colors ${
                  marketMode === 'futures' ? 'bg-[#F472B6]' : 'bg-[#1E2433]'
                }`}
                aria-label="Toggle Futures Mode"
              >
                <span
                  className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white shadow transition-transform ${
                    marketMode === 'futures' ? 'translate-x-5' : 'translate-x-0'
                  }`}
                />
              </button>
            </div>
          </div>

          <label className="flex items-center gap-2 cursor-pointer">
            <input
              type="checkbox"
              checked={autoRefresh}
              onChange={(e) => setAutoRefresh(e.target.checked)}
              className="rounded border-[#334155] accent-[#3B82F6]"
            />
            <span className="text-sm text-[#94A3B8]">Auto-refresh on load</span>
          </label>

          {saveError && (
            <p
              id={saveError.includes('Minimum Score Filter') ? 'watchlist-minimum-score-error' : undefined}
              className="text-xs text-red-400 bg-red-400/10 border border-red-400/20 rounded-lg px-3 py-2"
            >
              {saveError}
            </p>
          )}
          {!saveError && sourceConfigError && (
            <p className="text-xs text-amber-400 bg-amber-400/10 border border-amber-400/20 rounded-lg px-3 py-2">{sourceConfigError}</p>
          )}

          <div className="flex gap-3 pt-2">
            <button
              type="button"
              onClick={onClose}
              className="flex-1 px-4 py-2 rounded-lg border border-[#1E2433] text-sm text-[#94A3B8] hover:text-[#E2E8F0] hover:border-[#334155] transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={saving || !name.trim() || !!sourceConfigError}
              className="flex-1 px-4 py-2 rounded-lg bg-[#3B82F6] text-sm font-medium text-white hover:bg-[#2563EB] transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              data-testid="watchlist-save-btn"
            >
              {saving ? 'Saving…' : isNew ? 'Create' : 'Save'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

// ── Watchlist Row (with expandable asset table) ───────────────────────────────

interface WatchlistRowProps {
  wl: PipelineWatchlist;
  pools: Pool[];
  allWatchlists: PipelineWatchlist[];
  profiles: Profile[];
  onEdit: (wl: PipelineWatchlist) => void;
  onDelete: (id: string) => void;
  onRefreshed: () => void;
  refreshTick: number;
  liveDirections?: Record<string, string>;
}

// ── Futures Asset Table ──────────────────────────────────────────────────────
interface FuturesComponents {
  liquidity?: number;
  structure_long?: number;
  structure_short?: number;
  momentum_long?: number;
  momentum_short?: number;
  volatility?: number;
  order_flow_long?: number;
  order_flow_short?: number;
}

interface CryptoEVSummary {
  score: number | null;
  state: string;
  n_trades: number;
  n_excluded_unreplayable?: number | null;
  w?: number | null;
  computed_at?: string | null;
}

interface FuturesAsset {
  symbol: string;
  score_long: number | null;
  score_short: number | null;
  confidence_score: number | null;
  // 'LONG' | 'SHORT' | 'NEUTRAL' at L3; null for non-L3 (pre-rating stages)
  futures_direction: 'LONG' | 'SHORT' | 'NEUTRAL' | null;
  entry_long_blocked: boolean;
  entry_short_blocked: boolean;
  // Standard alpha score (base spot score — always present)
  alpha_score?: number | null;
  technical_score?: number | null;
  final_score?: number | null;
  social_score?: SocialScoreSummary | null;
  // Backend returns current_price / price_change_24h (matching _asset_to_dict)
  current_price?: number | null;
  price_change_24h?: number | null;
  // Drilldown data
  futures_components?: FuturesComponents;
  block_reasons_long?: string[];
  block_reasons_short?: string[];
  // ML model outputs — populated when ml_enabled + use_ml_ranking are active
  ml_probability?: number | null;
  ml_final_score?: number | null;
  blocked_by_ml?: boolean | null;
  crypto_ev?: CryptoEVSummary | null;
}

function ScorePill({ value, color }: { value: number | null; color: string }) {
  if (value == null) return <span className="text-[#334155] text-[10px]">—</span>;
  return (
    <div className="flex items-center gap-1.5">
      <div className="w-16 h-1.5 rounded-full bg-[#1A2035] overflow-hidden">
        <div
          className={`h-full rounded-full ${color}`}
          style={{ width: `${Math.min(100, value)}%` }}
        />
      </div>
      <span className="text-[10px] text-[#94A3B8] tabular-nums w-7 text-right">{value.toFixed(0)}</span>
    </div>
  );
}

function FuturesSocialCell({ value }: { value?: SocialScoreSummary | null }) {
  if (!value || value.sentiment_score == null) return <span className="text-[#334155]">—</span>;
  const score = Number(value.sentiment_score);
  const attention = value.attention_score == null ? null : Number(value.attention_score);
  const confidence = value.confidence == null ? null : Number(value.confidence);
  const ageHours = value.age_seconds == null ? null : value.age_seconds / 3600;
  const scoreClass = score >= 60 ? 'text-emerald-400' : score <= 40 ? 'text-red-400' : 'text-amber-400';
  return (
    <div
      className="min-w-[130px]"
      title={`${value.summary ?? ''} | ${value.applied ? 'aplicado' : value.fallback_reason ?? 'observacional'}`}
    >
      <div className="flex items-center gap-1.5">
        <span className={`font-mono text-[10px] font-bold ${scoreClass}`}>S {score.toFixed(0)}</span>
        <span className={`rounded border px-1 py-0.5 text-[8px] ${value.eligible ? 'border-emerald-500/25 text-emerald-400' : 'border-slate-600/30 text-slate-500'}`}>
          {value.applied ? 'LIVE' : value.eligible ? 'FRESH' : 'STALE'}
        </span>
      </div>
      <div className="mt-1 font-mono text-[8px] text-[#64748B]">
        A {attention == null ? '—' : attention.toFixed(0)} · C {confidence == null ? '—' : `${(confidence * 100).toFixed(0)}%`} · {ageHours == null ? '—' : `${ageHours.toFixed(1)}h`}
      </div>
    </div>
  );
}

function cryptoEvClass(state: string | null | undefined): string {
  if (state === 'FAVORABLE') return 'bg-[#34D399]/10 text-[#34D399] border-[#34D399]/20';
  if (state === 'RISKY') return 'bg-[#FBBF24]/10 text-[#FBBF24] border-[#FBBF24]/20';
  if (state === 'AVOID') return 'bg-[#F87171]/10 text-[#F87171] border-[#F87171]/20';
  if (state === 'NEUTRAL') return 'bg-[#1E2433] text-[#94A3B8] border-[#334155]';
  return 'bg-[#0A0C14] text-[#4B5563] border-[#1A2035]';
}

function CryptoEVBadge({ value }: { value?: CryptoEVSummary | null }) {
  if (!value || value.score == null) return <span className="text-[#4B5563]">-</span>;
  const tip = [
    `Crypto EV: ${Number(value.score).toFixed(1)}`,
    value.state ? `state ${value.state}` : null,
    `N=${value.n_trades ?? 0}`,
    value.n_excluded_unreplayable != null ? `unreplayable=${value.n_excluded_unreplayable}` : null,
    value.w != null ? `w=${Number(value.w).toFixed(2)}` : null,
    value.computed_at ? `as of ${value.computed_at}` : null,
  ].filter(Boolean).join(' | ');
  return (
    <span
      className={`text-[10px] font-semibold px-1.5 py-0.5 rounded border tabular-nums ${cryptoEvClass(value.state)}`}
      title={tip}
    >
      {Number(value.score).toFixed(0)}
    </span>
  );
}

const FUTURES_LAYERS = [
  { key: 'L1 Liquidez',    long: 'liquidity',       short: 'liquidity',        max: 20, shared: true  },
  { key: 'L2 Estrutura',   long: 'structure_long',  short: 'structure_short',  max: 25, shared: false },
  { key: 'L3 Momentum',    long: 'momentum_long',   short: 'momentum_short',   max: 30, shared: false },
  { key: 'L4 Volatilidade',long: 'volatility',      short: 'volatility',       max: 10, shared: true  },
  { key: 'L5 Order Flow',  long: 'order_flow_long', short: 'order_flow_short', max: 15, shared: false },
] as const;

function LayerBar({ value, max, color }: { value: number | undefined; max: number; color: string }) {
  if (value == null) return <span className="text-[#334155] text-[10px]">—</span>;
  const pct = Math.min(100, (value / max) * 100);
  return (
    <div className="flex items-center gap-1.5">
      <div className="w-20 h-1.5 rounded-full bg-[#1A2035] overflow-hidden">
        <div className={`h-full rounded-full ${color}`} style={{ width: `${pct}%` }} />
      </div>
      <span className="text-[10px] text-[#94A3B8] tabular-nums w-8 text-right">{value.toFixed(1)}/{max}</span>
    </div>
  );
}

function FuturesDrilldown({ asset }: { asset: FuturesAsset }) {
  const comp = asset.futures_components ?? {};
  const bLong  = asset.block_reasons_long  ?? [];
  const bShort = asset.block_reasons_short ?? [];
  return (
    <div className="bg-[#060810] border-t border-[#1A2035] px-4 py-3">
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {/* Layer breakdown table */}
        <div>
          <p className="text-[10px] font-semibold text-[#4B5563] uppercase tracking-wider mb-2">Score por Layer</p>
          <table className="w-full text-[10px]">
            <thead>
              <tr className="border-b border-[#1A2035]">
                <th className="text-left py-1 pr-2 text-[#334155] font-medium">Layer</th>
                <th className="text-left py-1 pr-2 text-emerald-500/70 font-medium">LONG</th>
                <th className="text-left py-1 text-red-500/70 font-medium">SHORT</th>
              </tr>
            </thead>
            <tbody>
              {FUTURES_LAYERS.map((layer) => {
                const longVal  = comp[layer.long  as keyof FuturesComponents] as number | undefined;
                const shortVal = comp[layer.short as keyof FuturesComponents] as number | undefined;
                return (
                  <tr key={layer.key} className="border-b border-[#0D1118]">
                    <td className="py-1.5 pr-2 text-[#6B7280] whitespace-nowrap">{layer.key}</td>
                    <td className="py-1.5 pr-2">
                      <LayerBar value={longVal}  max={layer.max} color="bg-emerald-500" />
                    </td>
                    <td className="py-1.5">
                      <LayerBar value={shortVal} max={layer.max} color="bg-red-500" />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        {/* Block reasons */}
        <div className="flex flex-col gap-3">
          <div>
            <p className="text-[10px] font-semibold text-[#4B5563] uppercase tracking-wider mb-1.5">Bloqueios de Entrada</p>
            <div className="space-y-2">
              <div>
                <span className={`text-[9px] font-semibold px-1.5 py-0.5 rounded border mr-1.5 ${
                  asset.entry_long_blocked
                    ? 'bg-red-500/10 text-red-400 border-red-500/25'
                    : 'bg-emerald-500/10 text-emerald-400 border-emerald-500/25'
                }`}>
                  {asset.entry_long_blocked ? '🔒 LONG Bloqueado' : '✓ LONG Aberto'}
                </span>
                {bLong.length > 0 && (
                  <ul className="mt-1 space-y-0.5">
                    {bLong.map((r) => (
                      <li key={r} className="text-[9px] text-red-400/80 pl-2 border-l border-red-500/20">
                        {r}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              <div>
                <span className={`text-[9px] font-semibold px-1.5 py-0.5 rounded border mr-1.5 ${
                  asset.entry_short_blocked
                    ? 'bg-red-500/10 text-red-400 border-red-500/25'
                    : 'bg-emerald-500/10 text-emerald-400 border-emerald-500/25'
                }`}>
                  {asset.entry_short_blocked ? '🔒 SHORT Bloqueado' : '✓ SHORT Aberto'}
                </span>
                {bShort.length > 0 && (
                  <ul className="mt-1 space-y-0.5">
                    {bShort.map((r) => (
                      <li key={r} className="text-[9px] text-red-400/80 pl-2 border-l border-red-500/20">
                        {r}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

function FuturesAssetTable({
  watchlistId,
  assets,
  loading,
  hideNeutral,
  onToggleHideNeutral,
}: {
  watchlistId: string;
  assets: FuturesAsset[];
  loading: boolean;
  hideNeutral: boolean;
  onToggleHideNeutral: () => void;
}) {
  const [expandedSymbol, setExpandedSymbol] = useState<string | null>(null);
  // Server already filters when hide_neutral=true; no client-side filtering needed.
  const displayed = assets;

  if (loading) {
    return (
      <div className="px-4 py-6 text-center text-sm text-[#4B5563] flex items-center justify-center gap-2">
        <RefreshCw size={13} className="animate-spin" />
        Carregando scores futures…
      </div>
    );
  }

  return (
    <div>
      {/* controls bar */}
      <div className="flex items-center justify-between px-4 py-2 border-b border-[#1A2035]">
        <span className="text-[10px] text-[#4B5563]">{displayed.length} asset{displayed.length !== 1 ? 's' : ''}</span>
        <button
          type="button"
          onClick={onToggleHideNeutral}
          className={`flex items-center gap-1.5 text-[10px] px-2 py-1 rounded transition-colors ${
            hideNeutral
              ? 'bg-[#F472B6]/10 text-[#F472B6] border border-[#F472B6]/25'
              : 'text-[#4B5563] hover:text-[#94A3B8] border border-[#1E2433]'
          }`}
        >
          <ArrowLeftRight size={9} />
          {hideNeutral ? 'Mostrar Neutros' : 'Ocultar Neutros'}
        </button>
      </div>

      {displayed.length === 0 ? (
        <div className="px-4 py-8 text-center text-sm text-[#4B5563]">
          {hideNeutral ? 'Nenhum asset com direção definida.' : 'Nenhum asset disponível.'}
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-xs min-w-[920px]">
            <thead>
              <tr className="border-b border-[#1A2035] bg-[#060810]">
                <th className="px-3 py-2.5 text-left text-[#4B5563] font-medium w-6"></th>
                <th className="px-3 py-2.5 text-left text-[#4B5563] font-medium">Symbol</th>
                <th className="px-3 py-2.5 text-left text-[#4B5563] font-medium">Direção</th>
                <th className="px-3 py-2.5 text-right text-[#4B5563] font-medium">Base α</th>
                <th className="px-3 py-2.5 text-left text-[#4B5563] font-medium">Social</th>
                <th className="px-3 py-2.5 text-left text-[#4B5563] font-medium min-w-[110px]">Score LONG</th>
                <th className="px-3 py-2.5 text-left text-[#4B5563] font-medium min-w-[110px]">Score SHORT</th>
                <th className="px-3 py-2.5 text-left text-[#4B5563] font-medium min-w-[110px]">Confidence</th>
                <th className="px-3 py-2.5 text-center text-[#4B5563] font-medium">ML</th>
                <th className="px-3 py-2.5 text-center text-[#4B5563] font-medium">EV</th>
                <th className="px-3 py-2.5 text-center text-[#4B5563] font-medium">Entry Long</th>
                <th className="px-3 py-2.5 text-center text-[#4B5563] font-medium">Entry Short</th>
                <th className="px-3 py-2.5 text-right text-[#4B5563] font-medium">Preço</th>
                <th className="px-3 py-2.5 text-right text-[#4B5563] font-medium">24h %</th>
              </tr>
            </thead>
            <tbody>
              {displayed.map((asset) => {
                const dir = asset.futures_direction;
                const isOpen = expandedSymbol === asset.symbol;
                const dirCls = dir === 'LONG'    ? 'bg-emerald-500/10 text-emerald-400 border-emerald-500/25'
                             : dir === 'SHORT'   ? 'bg-red-500/10 text-red-400 border-red-500/25'
                             : dir === 'NEUTRAL' ? 'bg-[#1E2433] text-[#6B7280] border-[#374151]'
                             : 'bg-[#1E2433] text-[#4B5563] border-[#334155]';
                const dirLabel = dir === 'LONG' ? 'LONG'
                               : dir === 'SHORT' ? 'SHORT'
                               : dir === 'NEUTRAL' ? 'NEUTRO'
                               : '—';
                const chg = asset.price_change_24h;
                const chgCls = chg == null ? 'text-[#4B5563]' : chg >= 0 ? 'text-emerald-400' : 'text-red-400';
                return (
                  <Fragment key={asset.symbol}>
                    <tr
                      className="border-b border-[#1A2035]/60 hover:bg-[#0D1118] transition-colors cursor-pointer"
                      onClick={() => setExpandedSymbol(isOpen ? null : asset.symbol)}
                    >
                      <td className="px-3 py-2.5 text-[#334155]">
                        <ChevronDown
                          size={12}
                          className="transition-transform"
                          style={{ transform: isOpen ? 'rotate(0deg)' : 'rotate(-90deg)' }}
                        />
                      </td>
                      <td className="px-3 py-2.5 font-semibold text-[#E2E8F0] tracking-wide"><Link href={diagnosticHref(watchlistId,asset.symbol)} onClick={e => e.stopPropagation()} className="hover:text-blue-300 hover:underline">{asset.symbol}</Link></td>
                      <td className="px-3 py-2.5">
                        <span className={`text-[9px] px-1.5 py-0.5 rounded border font-semibold ${dirCls}`}>
                          {dirLabel}
                        </span>
                      </td>
                      <td className="px-3 py-2.5 text-right tabular-nums text-[#94A3B8]">
                        {asset.alpha_score != null ? asset.alpha_score.toFixed(1) : '—'}
                        {asset.technical_score != null && asset.final_score != null && Math.abs(asset.technical_score - asset.final_score) >= 0.05 && (
                          <div className="font-mono text-[8px] text-[#4B5563]">T {asset.technical_score.toFixed(1)} → F {asset.final_score.toFixed(1)}</div>
                        )}
                      </td>
                      <td className="px-3 py-2.5"><FuturesSocialCell value={asset.social_score} /></td>
                      <td className="px-3 py-2.5"><ScorePill value={asset.score_long}       color="bg-emerald-500" /></td>
                      <td className="px-3 py-2.5"><ScorePill value={asset.score_short}      color="bg-red-500"     /></td>
                      <td className="px-3 py-2.5"><ScorePill value={asset.confidence_score} color="bg-[#F472B6]"   /></td>
                      <td className="px-3 py-2.5 text-center">
                        {asset.ml_probability != null ? (
                          <span
                            className={`text-[10px] font-semibold px-1.5 py-0.5 rounded ${
                              asset.blocked_by_ml
                                ? 'bg-[#F87171]/10 text-[#F87171] border border-[#F87171]/20'
                                : asset.ml_probability >= 0.6
                                ? 'bg-[#34D399]/10 text-[#34D399] border border-[#34D399]/20'
                                : asset.ml_probability >= 0.4
                                ? 'bg-[#FBBF24]/10 text-[#FBBF24] border border-[#FBBF24]/20'
                                : 'bg-[#F87171]/10 text-[#F87171] border border-[#F87171]/20'
                            }`}
                            title={`ML win probability: ${(asset.ml_probability * 100).toFixed(1)}%${asset.blocked_by_ml ? ' (blocked by ML)' : ''}`}
                          >
                            {(asset.ml_probability * 100).toFixed(0)}%
                          </span>
                        ) : (
                          <span className="text-[#4B5563]">—</span>
                        )}
                      </td>
                      <td className="px-3 py-2.5 text-center">
                        <CryptoEVBadge value={asset.crypto_ev} />
                      </td>
                      <td className="px-3 py-2.5 text-center">
                        <span className={`text-[9px] font-medium ${asset.entry_long_blocked ? 'text-red-400' : 'text-emerald-400'}`}>
                          {asset.entry_long_blocked ? '🔒 Bloq.' : '✓ Open'}
                        </span>
                      </td>
                      <td className="px-3 py-2.5 text-center">
                        <span className={`text-[9px] font-medium ${asset.entry_short_blocked ? 'text-red-400' : 'text-emerald-400'}`}>
                          {asset.entry_short_blocked ? '🔒 Bloq.' : '✓ Open'}
                        </span>
                      </td>
                      <td className="px-3 py-2.5 text-right text-[#94A3B8]">
                        {asset.current_price != null ? `$${asset.current_price.toLocaleString(undefined, { maximumFractionDigits: 4 })}` : '—'}
                      </td>
                      <td className={`px-3 py-2.5 text-right tabular-nums ${chgCls}`}>
                        {chg != null ? `${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%` : '—'}
                      </td>
                    </tr>
                    {isOpen && (
                      <tr key={`${asset.symbol}-drilldown`} className="border-b border-[#1A2035]/60">
                        <td colSpan={14} className="p-0">
                          <FuturesDrilldown asset={asset} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function WatchlistRow({ wl, pools, allWatchlists, profiles, onEdit, onDelete, onRefreshed, refreshTick, liveDirections = {} }: WatchlistRowProps) {
  const displayLevel = resolveWatchlistLevel(wl, profiles);
  const isFutures = wl.market_mode === 'futures';
  const profileDisplay = displayLevel === 'L3' && !isFutures;
  const [expanded, setExpanded] = useState(false);
  const [detailTab, setDetailTab] = useState<WatchlistDetailTab>('approved');
  const [approvedItems, setApprovedItems] = useState<RejectedAssetItem[]>([]);
  const [rejectedItems, setRejectedItems] = useState<RejectedAssetItem[]>([]);
  const [awaitingDataItems, setAwaitingDataItems] = useState<RejectedAssetItem[]>([]);
  const [profileStatusLoaded, setProfileStatusLoaded] = useState(false);
  const [approvedCols, setApprovedCols] = useState<IndicatorColumnSpec[]>([]);
  const [rejectedCols, setRejectedCols] = useState<IndicatorColumnSpec[]>([]);
  const [expandedApprovedRow, setExpandedApprovedRow] = useState<string | null>(null);
  const [expandedRejectedRow, setExpandedRejectedRow] = useState<string | null>(null);
  const [futuresAssets, setFuturesAssets] = useState<FuturesAsset[]>([]);
  const [hideNeutral, setHideNeutral] = useState(false);
  const [loadingAssets, setLoadingAssets] = useState(false);
  const [loadingRejected, setLoadingRejected] = useState(false);
  const [assetsError, setAssetsError] = useState<string | null>(null);
  const [rejectedError, setRejectedError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const assetsRequestInFlight = useRef(false);
  const rejectedRequestInFlight = useRef(false);
  const rejectedLoaded = useRef(false);

  const visibleApprovedCount = profileDisplay && profileStatusLoaded ? approvedItems.length : wl.asset_count;

  const sourceName = wl.source_pool_id
    ? pools.find((p) => p.id === wl.source_pool_id)?.name ?? 'Pool'
    : wl.source_watchlist_id
    ? allWatchlists.find((w) => w.id === wl.source_watchlist_id)?.name ?? 'Watchlist'
    : '—';

  const profileName = wl.profile_id
    ? (profiles.find((p) => p.id === wl.profile_id)?.name ?? wl.profile_name ?? 'Profile')
    : null;

  // Profile display reads all three states atomically; execution feeds stay separate.
  const loadApproved = useCallback(async (
    { triggerParentRefresh = false, silent = false, hn = hideNeutral }: {
      triggerParentRefresh?: boolean;
      silent?: boolean;
      hn?: boolean;
    } = {}
  ) => {
    // Drop overlapping refreshes for the same expanded board so polling,
    // manual refresh, and parent-triggered reloads do not race each other.
    if (assetsRequestInFlight.current) return;
    assetsRequestInFlight.current = true;
    if (!silent) { setLoadingAssets(true); setAssetsError(null); }
    try {
      const assetsUrl = profileDisplay ? `/watchlists/${wl.id}/profile-status` : isFutures && hn
        ? `/watchlists/${wl.id}/assets?hide_neutral=true`
        : `/watchlists/${wl.id}/assets`;
      const data = await apiFetch<{
        approved_items: RejectedAssetItem[];
        items?: RejectedAssetItem[];
        awaiting_data_items?: RejectedAssetItem[];
        assets: FuturesAsset[];
        total: number;
        market_mode?: string;
        is_futures?: boolean;
        profile_indicators?: IndicatorColumnSpec[];
      }>(assetsUrl);
      setApprovedItems(data.approved_items ?? []);
      if (profileDisplay) {
        setRejectedItems(data.items ?? []);
        setAwaitingDataItems(data.awaiting_data_items ?? []);
        setProfileStatusLoaded(true);
        setRejectedCols(data.profile_indicators ?? []);
        setRejectedError(null);
        rejectedLoaded.current = true;
      }
      setFuturesAssets(data.assets ?? []);
      setApprovedCols(data.profile_indicators ?? []);
      // A manual refresh can fail briefly while the API deployment is being
      // replaced.  Any later successful read proves recovery and must clear
      // the stale banner even when the read was triggered silently by polling.
      setRefreshError(null);
      setAssetsError(null);
      if (triggerParentRefresh && ((data.approved_items?.length ?? 0) > 0 || (data.assets?.length ?? 0) > 0)) {
        onRefreshed();
      }
    } catch (err: unknown) {
      if (!silent) setAssetsError(err instanceof Error ? err.message : 'Falha ao carregar ativos. Tente novamente.');
    } finally {
      assetsRequestInFlight.current = false;
      if (!silent) setLoadingAssets(false);
    }
  }, [wl.id, isFutures, profileDisplay, hideNeutral, onRefreshed]);

  // loadRejected: fetches /pipeline/rejected lazily — only when Rejected tab is opened.
  const loadRejected = useCallback(async ({ silent = false }: { silent?: boolean } = {}) => {
    if (profileDisplay) { await loadApproved({ silent }); return; }
    if (rejectedRequestInFlight.current) return;
    rejectedRequestInFlight.current = true;
    if (!silent) { setLoadingRejected(true); setRejectedError(null); }
    try {
      const rejected = await apiFetch<{
        items: RejectedAssetItem[];
        profile_indicators?: IndicatorColumnSpec[];
      }>(`/pipeline/rejected?watchlist_id=${wl.id}`);
      setRejectedItems(rejected.items ?? []);
      setRejectedCols(rejected.profile_indicators ?? approvedCols);
      rejectedLoaded.current = true;
      if (!silent) setRejectedError(null);
    } catch (err: unknown) {
      if (!silent) setRejectedError(err instanceof Error ? err.message : 'Falha ao carregar rejeitados. Tente novamente.');
    } finally {
      rejectedRequestInFlight.current = false;
      if (!silent) setLoadingRejected(false);
    }
  }, [wl.id, approvedCols, profileDisplay, loadApproved]);

  useEffect(() => {
    if (expanded) {
      void loadApproved({ triggerParentRefresh: true });
    }
  }, [expanded, loadApproved]);

  useEffect(() => {
    if (expanded && wl.auto_refresh && refreshTick > 0) {
      void loadApproved({ silent: true });
      // Only refresh rejected if it was already loaded (user visited that tab).
      if (rejectedLoaded.current && !profileDisplay) {
        void loadRejected({ silent: true });
      }
    }
  }, [expanded, wl.auto_refresh, refreshTick, loadApproved, loadRejected, profileDisplay]);

  // Re-fetch when hide_neutral toggle changes (server-side filter)
  useEffect(() => {
    if (expanded && isFutures) {
      void loadApproved({ silent: true, hn: hideNeutral });
    }
  }, [hideNeutral]); // eslint-disable-line react-hooks/exhaustive-deps

  async function handleRefresh() {
    setRefreshing(true);
    setRefreshError(null);
    try {
      await apiFetch(`/watchlists/${wl.id}/refresh`, { method: 'POST' });
      rejectedLoaded.current = false;
      await loadApproved({ silent: true });
      if (detailTab !== 'approved' && !profileDisplay) {
        await loadRejected({ silent: true });
      }
      onRefreshed();
    } catch (err: unknown) {
      setRefreshError(err instanceof Error ? err.message : 'Failed to refresh watchlist assets. Check source pool configuration.');
    } finally {
      setRefreshing(false);
    }
  }

  async function handleDelete() {
    if (!confirm(`Delete "${wl.name}"?`)) return;
    setDeleting(true);
    try {
      await apiFetch(`/watchlists/${wl.id}`, { method: 'DELETE' });
      onDelete(wl.id);
    } catch {
      setDeleting(false);
    }
  }

  return (
    <div className="border border-[#1E2433] rounded-xl overflow-hidden bg-[#0A0B10]">
      {/* Header row */}
      <div
        className="flex items-center gap-3 px-4 py-3 cursor-pointer hover:bg-[#0F1117] transition-colors"
        onClick={() => setExpanded((v) => !v)}
      >
        <span className="text-[#4B5563] transition-transform" style={{ transform: expanded ? 'rotate(0)' : 'rotate(-90deg)' }}>
          <ChevronDown size={16} />
        </span>
        <LevelBadge level={displayLevel} />
        <span className="text-sm font-medium text-[#E2E8F0] flex-1">{wl.name}</span>
        {displayLevel === 'L3' && wl.ev_score != null && (
          <span
            className="inline-flex items-center gap-2 text-[10px] text-[#94A3B8]"
            title={wl.priority_reason ?? 'Ranking de performance L3'}
          >
            <span className="rounded border border-[#22B97A]/35 bg-[#22B97A]/10 px-1.5 py-0.5 font-bold text-[#22B97A]">
              {wl.priority ?? '—'}
            </span>
            <span className="font-mono text-[#E2E8F0]">EV {wl.ev_score.toFixed(2)}</span>
            <span>{wl.stat_confidence ?? '—'}</span>
            <span>{wl.avg_pnl_pct == null ? 'P&L —' : `P&L ${wl.avg_pnl_pct >= 0 ? '+' : ''}${wl.avg_pnl_pct.toFixed(2)}%`}</span>
            <span>{wl.win_rate == null ? 'WR —' : `WR ${(wl.win_rate * 100).toFixed(1)}%`}</span>
            <span>N {wl.completed_trades ?? 0}</span>
          </span>
        )}
        {profileName && (
          <span
            className={`inline-flex shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold tabular-nums ${
              visibleApprovedCount > 0
                ? 'border-[#2A3448] bg-[#1E2433] text-[#CBD5E1]'
                : 'border-[#1E2433] bg-[#0F1117] text-[#4B5563]'
            }`}
            title={`${visibleApprovedCount} ativo${visibleApprovedCount !== 1 ? 's' : ''} aprovado${visibleApprovedCount !== 1 ? 's' : ''} neste profile`}
            data-testid={`profile-approved-count-${wl.id}`}
          >
            <Layers size={9} />
            {visibleApprovedCount} ativo{visibleApprovedCount !== 1 ? 's' : ''}
          </span>
        )}
        {isFutures && (
          <span className="inline-flex items-center gap-1 text-[9px] px-1.5 py-0.5 rounded bg-[#F472B6]/10 text-[#F472B6] border border-[#F472B6]/25 font-semibold">
            <ArrowLeftRight size={8} />
            FUTURES
          </span>
        )}
        <span className="text-xs text-[#4B5563]">from {sourceName}</span>
        {/* Freshness indicator */}
        {wl.auto_refresh && (
          <span
            className={`inline-flex items-center gap-1 text-[10px] ${
              isScanStale(wl.last_scanned_at)
                ? 'text-amber-400'
                : 'text-emerald-500'
            }`}
            title={wl.last_scanned_at ? `Last scan: ${formatDateTime(wl.last_scanned_at)}` : 'Never scanned'}
          >
            <Clock size={10} />
            {wl.last_scanned_at ? timeAgo(wl.last_scanned_at) : 'pending'}
          </span>
        )}
        {/* Profile badge */}
        {profileName && (
          <span
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-medium bg-[#1A1A2E] text-[#818CF8] border border-[#4338CA]/30 cursor-pointer hover:border-[#6366F1]/50 transition-colors"
            title="Clique em Edit para trocar o profile"
            onClick={(e) => { e.stopPropagation(); onEdit(wl); }}
            data-testid={`profile-badge-${wl.id}`}
          >
            <Zap size={9} />
            {profileName}
            <ArrowLeftRight size={9} className="text-[#4B5563]" />
          </span>
        )}
        {!profileName && (
          <span
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] text-[#4B5563] border border-dashed border-[#1E2433] cursor-pointer hover:border-[#334155] hover:text-[#64748B] transition-colors"
            onClick={(e) => { e.stopPropagation(); onEdit(wl); }}
            title="Associar profile"
          >
            <Zap size={9} />
            sem profile
          </span>
        )}
        {/* Actions — stop propagation so clicks don't toggle expand */}
        <div className="flex items-center gap-1 ml-2" onClick={(e) => e.stopPropagation()}>
          <button
            onClick={handleRefresh}
            disabled={refreshing}
            title="Refresh pipeline"
            className="p-1.5 rounded hover:bg-[#1E2433] text-[#64748B] hover:text-[#94A3B8] transition-colors disabled:opacity-40"
          >
            <RefreshCw size={14} className={refreshing ? 'animate-spin' : ''} />
          </button>
          <button
            onClick={() => onEdit(wl)}
            title="Edit"
            className="p-1.5 rounded hover:bg-[#1E2433] text-[#64748B] hover:text-[#94A3B8] transition-colors"
          >
            <Settings size={14} />
          </button>
          <button
            onClick={handleDelete}
            disabled={deleting}
            title="Delete"
            className="p-1.5 rounded hover:bg-[#2A1A1A] text-[#64748B] hover:text-[#F87171] transition-colors disabled:opacity-40"
          >
            <Trash2 size={14} />
          </button>
        </div>
      </div>

      {/* Asset table */}
      {expanded && (
        <div className="border-t border-[#1E2433]">
          <div className="flex items-center gap-2 border-b border-[#1E2433] px-4 py-3">
            <button
              type="button"
              aria-pressed={detailTab === 'approved'}
              onClick={() => setDetailTab('approved')}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                detailTab === 'approved'
                  ? 'bg-[#1E2433] text-[#E2E8F0]'
                  : 'text-[#64748B] hover:text-[#94A3B8]'
              }`}
              >
                {isFutures ? 'Assets Futures' : 'Approved'}
              <span className="ml-1 text-[#4B5563]">
                {isFutures ? futuresAssets.length : approvedItems.length}
              </span>
            </button>
            <button
              type="button"
              aria-pressed={detailTab === 'rejected'}
              onClick={() => {
                setDetailTab('rejected');
                if (!rejectedLoaded.current) void loadRejected();
              }}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                detailTab === 'rejected'
                  ? 'bg-[#1E2433] text-[#E2E8F0]'
                  : 'text-[#64748B] hover:text-[#94A3B8]'
              }`}
              >
                Rejected
              <span className="ml-1 text-[#4B5563]">{rejectedItems.length}</span>
            </button>
            {profileDisplay && <button type="button"
              aria-pressed={detailTab === 'awaiting_data'}
              onClick={() => setDetailTab('awaiting_data')}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium ${detailTab === 'awaiting_data' ? 'bg-amber-500/15 text-amber-200' : 'text-[#64748B] hover:text-amber-200'}`}>
              Aguardando dados <span className="ml-1">{awaitingDataItems.length}</span>
            </button>}
          </div>
          {refreshError && (
            <div className="px-4 py-2 text-xs text-red-400 bg-red-400/10">
              Refresh error: {refreshError}
            </div>
          )}
          {(detailTab === 'approved' || profileDisplay) && assetsError ? (
            <div className="px-4 py-5 flex items-center gap-3">
              <span className="text-xs text-red-400 flex-1">{assetsError}</span>
              <button
                onClick={() => loadApproved()}
                className="text-[11px] px-3 py-1.5 rounded-lg border border-red-500/30 text-red-400 hover:bg-red-500/10 transition-colors flex items-center gap-1.5"
              >
                <RefreshCw size={11} />
                Tentar novamente
              </button>
            </div>
          ) : detailTab === 'approved' && isFutures ? (
            <FuturesAssetTable
              watchlistId={wl.id}
              assets={futuresAssets}
              loading={loadingAssets}
              hideNeutral={hideNeutral}
              onToggleHideNeutral={() => setHideNeutral((h) => !h)}
            />
          ) : detailTab === 'approved' && loadingAssets ? (
            <div className="px-4 py-6 text-center text-sm text-[#4B5563] flex items-center justify-center gap-2">
              <RefreshCw size={13} className="animate-spin" />
              Carregando ativos aprovados…
            </div>
          ) : detailTab === 'approved' ? (
            <WatchlistDecisionTable
              watchlistId={wl.id}
              items={approvedItems}
              loading={loadingAssets}
              emptyMessage="Nenhum ativo aprovado para os filtros atuais."
              indicatorCols={approvedCols}
              showScore={displayLevel !== 'L1'}
              expandedRow={expandedApprovedRow}
              onExpandedRowChange={setExpandedApprovedRow}
            />
          ) : rejectedError ? (
            <div className="px-4 py-5 flex items-center gap-3">
              <span className="text-xs text-red-400 flex-1">{rejectedError}</span>
              <button
                onClick={() => loadRejected()}
                className="text-[11px] px-3 py-1.5 rounded-lg border border-red-500/30 text-red-400 hover:bg-red-500/10 transition-colors flex items-center gap-1.5"
              >
                <RefreshCw size={11} />
                Tentar novamente
              </button>
            </div>
          ) : (
            <WatchlistDecisionTable
              watchlistId={wl.id}
              items={detailTab === 'awaiting_data' ? awaitingDataItems : rejectedItems}
              loading={profileDisplay ? loadingAssets : loadingRejected}
              emptyMessage={detailTab === 'awaiting_data' ? 'Nenhum ativo aguardando atualização dos dados.' : 'Nenhum ativo rejeitado pelas regras configuradas.'}
              indicatorCols={rejectedCols}
              showScore={displayLevel !== 'L1'}
              expandedRow={expandedRejectedRow}
              onExpandedRowChange={setExpandedRejectedRow}
            />
          )}
        </div>
      )}
    </div>
  );
}

// ── Pipeline Tab ──────────────────────────────────────────────────────────────

function profileDataReasonLabel(reason: string): string {
  const labels: Record<string, string> = {
    FEATURE_TTL_EXPIRED: 'Indicador desatualizado',
    DATA_UNAVAILABLE: 'Dados indisponíveis',
    EVALUATION_PENDING: 'Aguardando avaliação',
    PROFILE_EVALUATION_OUTDATED: 'Aguardando avaliação do perfil atualizado',
    PROFILE_EVALUATION_INCOMPLETE: 'Avaliação incompleta',
    EVALUATION_TIME_INVALID: 'Horário da avaliação inválido',
    FEATURE_AGE_UNKNOWN: 'Atualidade do indicador não confirmada',
  };
  return labels[reason] ?? 'Aguardando dados válidos';
}

function L3ConsolidatedCard({ refreshTick }: { refreshTick: number }) {
  const [expanded, setExpanded] = useState(false);
  const [data, setData] = useState<L3ConsolidatedResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const requestInFlight = useRef(false);
  const [tab, setTab] = useState<'watchlist' | 'approved' | 'awaiting_data'>('watchlist');

  const load = useCallback(async ({ silent = false }: { silent?: boolean } = {}) => {
    if (requestInFlight.current) return;
    requestInFlight.current = true;
    if (!silent) {
      setLoading(true);
      setError(null);
    }
    try {
      const response = await apiFetch<L3ConsolidatedResponse>('/watchlists/l3-consolidated/profile-status');
      setData(response);
      setError(null);
    } catch (err: unknown) {
      setData(null);
      setError(err instanceof Error ? err.message : 'Falha ao carregar a consolidação L3.');
    } finally {
      requestInFlight.current = false;
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => void load(), 0);
    return () => window.clearTimeout(timer);
  }, [load]);

  useEffect(() => {
    if (refreshTick <= 0) return;
    const timer = window.setTimeout(() => void load({ silent: true }), 0);
    return () => window.clearTimeout(timer);
  }, [refreshTick, load]);

  useEffect(() => {
    const poll = window.setInterval(() => void load({ silent: true }), 5000);
    return () => { window.clearInterval(poll); };
  }, [load]);

  // L3_PROFILE_CONSOLIDATED_DISPLAY: use the same classification as Edit Profile.
  const watchlist = data?.items ?? [];
  const approved = data?.signal_items ?? data?.armed_items ?? [];
  const pending = data?.awaiting_data_items ?? [];
  const items = tab === 'watchlist' ? watchlist : tab === 'approved' ? approved : pending;
  const mtfLabels = { WAIT: 'Aguardar', ARMED: 'Armado', TRIGGERED: 'Gatilho', NO_TRADE: null };

  return (
    <div
      className="relative overflow-hidden rounded-xl border border-[#D6A84B]/35 bg-[#0A0B10] shadow-[0_0_0_1px_rgba(214,168,75,0.04),0_18px_60px_rgba(0,0,0,0.18)]"
      data-testid="l3-consolidated-card"
    >
      <div className="pointer-events-none absolute inset-y-0 left-0 w-px bg-gradient-to-b from-transparent via-[#F2C66D] to-transparent" />
      <div
        className="group flex cursor-pointer items-center gap-3 px-4 py-3 transition-colors hover:bg-[#111217]"
        onClick={() => setExpanded((value) => !value)}
        role="button"
        tabIndex={0}
        aria-expanded={expanded}
        onKeyDown={(event) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            setExpanded((value) => !value);
          }
        }}
      >
        <span
          className="text-[#7D8494] transition-transform"
          style={{ transform: expanded ? 'rotate(0)' : 'rotate(-90deg)' }}
        >
          <ChevronDown size={16} />
        </span>
        <span className="flex h-7 w-7 items-center justify-center rounded-lg border border-[#D6A84B]/30 bg-[#D6A84B]/10 text-[#F2C66D] shadow-[inset_0_0_14px_rgba(214,168,75,0.08)]">
          <Crown size={14} />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <LevelBadge level="L3" />
            <span className="text-sm font-semibold tracking-[0.01em] text-[#F8FAFC]">L3 Consolidado</span>
            <span className="rounded border border-[#D6A84B]/25 bg-[#D6A84B]/8 px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-[0.14em] text-[#D6A84B]">
              Virtual
            </span>
            <span className="inline-flex items-center gap-1 text-[9px] font-semibold uppercase tracking-[0.12em] text-[#64748B]">
              <LockKeyhole size={9} />
              somente leitura
            </span>
          </div>
          <p className="mt-0.5 truncate text-[11px] text-[#64748B]">
            Watchlist aprovada no Edit Profile. Aprovados mostra Armados e Gatilhos do perfil de referência.
          </p>
        </div>
        <span
          className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-[10px] font-semibold tabular-nums ${
            watchlist.length > 0
              ? 'border-[#D6A84B]/30 bg-[#D6A84B]/10 text-[#F2C66D]'
              : 'border-[#1E2433] bg-[#0F1117] text-[#4B5563]'
          }`}
          data-testid="l3-consolidated-count"
        >
          <GitMerge size={10} />
          {loading && !data ? 'carregando' : `${watchlist.length} na Watchlist · ${data?.armed_count ?? 0} armados · ${data?.triggered_count ?? 0} gatilhos · ${pending.length} aguardando dados`}
        </span>
        <div onClick={(event) => event.stopPropagation()}>
          <Link href="/grafico-mtf" className="mr-3 inline-flex rounded-lg border border-blue-500/30 bg-blue-500/10 px-3 py-2 text-xs font-semibold text-blue-300 hover:bg-blue-500/20" onKeyDown={(event) => event.stopPropagation()}>
            Abrir Gráfico MTF ↗
          </Link>
          <button
            type="button"
            onClick={() => void load()}
            disabled={loading}
            title="Atualizar L3 Consolidado"
            aria-label="Atualizar L3 Consolidado"
            className="rounded p-1.5 text-[#64748B] transition-colors hover:bg-[#1E2433] hover:text-[#CBD5E1] disabled:opacity-40"
          >
            <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
          </button>
        </div>
      </div>

      {expanded && (
        <div className="border-t border-[#2A251B]" data-testid="l3-consolidated-assets">
          <div className="flex flex-col gap-2 border-b border-[#1E2433] bg-[#0D0E13] px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex items-center gap-2 text-[11px] text-[#7D8494]">
              <GitMerge size={12} className="text-[#D6A84B]" />
              Watchlist mantém os aprovados no perfil; Aprovados reúne Armados e Gatilhos no MTF. Ordens bloqueadas.
            </div>
          </div>

          <div className="flex gap-2 border-b border-[#1E2433] px-4 py-3" role="tablist" aria-label="Classificação do Consolidado">
            {(['watchlist', 'approved', 'awaiting_data'] as const).map(value => (
              <button key={value} role="tab" aria-selected={tab === value}
                onClick={() => setTab(value)}
                className={`rounded-lg px-3 py-1.5 text-xs ${tab === value ? 'bg-[#1E2433] text-white' : 'text-[#94A3B8]'}`}>
                {value === 'watchlist' ? `Watchlist (${watchlist.length})` : value === 'approved' ? `Aprovados (${approved.length})` : `Aguardando dados (${pending.length})`}
              </button>
            ))}
          </div>

          {error ? (
            <div className="flex items-center gap-3 px-4 py-5">
              <span className="flex-1 text-xs text-red-400">{error}</span>
              <button
                type="button"
                onClick={() => void load()}
                className="flex items-center gap-1.5 rounded-lg border border-red-500/30 px-3 py-1.5 text-[11px] text-red-400 transition-colors hover:bg-red-500/10"
              >
                <RefreshCw size={11} />
                Tentar novamente
              </button>
            </div>
          ) : loading && !data ? (
            <div className="flex items-center justify-center gap-2 px-4 py-8 text-sm text-[#4B5563]">
              <RefreshCw size={13} className="animate-spin" />
              Carregando ativos consolidados…
            </div>
          ) : items.length === 0 ? (
            <div className="px-4 py-9 text-center">
              <Crown size={24} className="mx-auto mb-3 text-[#3A3324]" />
              <p className="text-sm text-[#94A3B8]">{tab === 'watchlist' ? 'Nenhum ativo aprovado no perfil agora.' : tab === 'approved' ? 'Nenhum ativo Armado com avaliação atual agora.' : 'Nenhuma pendência de dados agora.'}</p>
              <p className="mt-1 text-xs text-[#4B5563]">
                {tab === 'awaiting_data' ? 'Dados desatualizados ou indisponíveis ficam em Aguardando dados.' : 'A ausência de uma avaliação MTF atual não remove ativos da Watchlist.'}
              </p>
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[900px] text-left">
                <thead>
                  <tr className="border-b border-[#1E2433] bg-[#090A0E] text-[9px] uppercase tracking-[0.12em] text-[#4B5563]">
                    <th className="px-4 py-2.5 font-semibold">Cripto</th>
                    <th className="px-3 py-2.5 font-semibold">Direção</th>
                    <th className="px-3 py-2.5 font-semibold">Perfil de referência</th>
                    <th className="px-3 py-2.5 font-semibold">Contribuição</th>
                    <th className="px-3 py-2.5 font-semibold">Score</th>
                    <th className="px-3 py-2.5 font-semibold">Condição</th>
                    {tab !== 'awaiting_data' && <th className="px-3 py-2.5 font-semibold">Estado MTF</th>}
                    <th className="px-4 py-2.5 text-right font-semibold">Atualizado</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((asset) => {
                    const contributors = asset.candidate_count;
                    const refreshedAt = asset.refreshed_at ? new Date(asset.refreshed_at) : null;
                    return (
                      <tr
                        key={`${asset.symbol}-${asset.watchlist_id}-${asset.asset_id}`}
                        className="border-b border-[#161B29] text-xs transition-colors last:border-0 hover:bg-[#0F1117]"
                      >
                        <td className="px-4 py-3">
                          <div className="flex items-center gap-2">
                            <span className="flex h-7 w-7 items-center justify-center rounded-full border border-[#D6A84B]/20 bg-[#D6A84B]/8 text-[10px] font-bold text-[#F2C66D]">
                              {asset.symbol.slice(0, 1)}
                            </span>
                            <div>
                              <Link href={diagnosticHref(asset.watchlist_id,asset.symbol)} className="font-mono text-sm font-semibold text-[#E2E8F0] hover:text-blue-300 hover:underline">{asset.symbol}</Link>
                              <div className="text-[9px] uppercase tracking-[0.1em] text-[#4B5563]">
                                {tab !== 'awaiting_data' ? 'aprovado no perfil' : 'avaliação pendente'}
                              </div>
                            </div>
                          </div>
                        </td>
                        <td className="px-3 py-3">
                          <span className="rounded border border-[#22B97A]/25 bg-[#22B97A]/10 px-2 py-1 text-[10px] font-bold text-[#34D399]">
                            {asset.direction ?? '—'}
                          </span>
                        </td>
                        <td className="px-3 py-3">
                          <div className="flex items-center gap-1.5 text-[#CBD5E1]">
                            <Crown size={11} className="text-[#D6A84B]" />
                            <span className="max-w-[220px] truncate" title={asset.profile_name ?? undefined}>
                              {asset.profile_name ?? 'Profile não informado'}
                            </span>
                          </div>
                        </td>
                        <td className="px-3 py-3">
                          <div
                            className="inline-flex items-center gap-2 text-[#94A3B8]"
                            title={asset.candidate_profile_names.join(', ') || undefined}
                          >
                            <span className="inline-flex items-center gap-1">
                              <Users size={11} />
                              {contributors} profile{contributors !== 1 ? 's' : ''}
                            </span>
                          </div>
                        </td>
                        <td className="px-3 py-3 font-mono tabular-nums text-[#E2E8F0]">
                          {typeof asset.alpha_score === 'number' ? asset.alpha_score.toFixed(2) : '—'}
                        </td>
                        <td className="px-3 py-3">
                          <span className={`rounded-full border px-2 py-1 text-[9px] font-bold uppercase tracking-[0.1em] ${tab !== 'awaiting_data' ? 'border-[#22B97A]/25 text-[#34D399]' : 'border-amber-500/25 text-amber-300'}`}>
                            {tab !== 'awaiting_data' ? 'Aprovado no perfil' : 'Aguardando dados'}
                          </span>
                          {asset.data_reasons.length > 0 && (
                            <div className="mt-2 max-w-[280px] text-[10px] text-[#94A3B8]">
                              {asset.data_reasons.map(reason => profileDataReasonLabel(reason)).join(' · ')}
                            </div>
                          )}
                        </td>
                        {tab !== 'awaiting_data' && <td className="px-3 py-3">
                          {asset.mtf?.status !== 'NO_TRADE' && <span className={asset.mtf?.status === 'ARMED' ? 'font-semibold text-blue-300' : 'text-[#94A3B8]'}>
                            {asset.mtf?.status ? mtfLabels[asset.mtf.status] : asset.mtf?.data_state === 'stale' ? 'Avaliação desatualizada' : asset.mtf?.reason_codes.some(r => r.endsWith('_CHANGED')) ? 'Aguardando nova avaliação' : 'Sem avaliação válida'}
                          </span>}
                          {asset.mtf?.observed_at && <div className="mt-1 text-[10px] text-[#64748B]" title={asset.mtf.valid_until ? `Validade MTF: ${formatDateTime(asset.mtf.valid_until)}` : undefined}>
                            {formatDateTime(asset.mtf.observed_at)}
                          </div>}
                        </td>}
                        <td className="px-4 py-3 text-right text-[#64748B]" title={refreshedAt ? formatDateTime(refreshedAt) : undefined}>
                          {asset.refreshed_at ? timeAgo(asset.refreshed_at) : '—'}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
}


function PipelineTab() {
  const [watchlists, setWatchlists] = useState<PipelineWatchlist[]>([]);
  const [pools, setPools] = useState<Pool[]>([]);
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [modalWl, setModalWl] = useState<Partial<PipelineWatchlist> | null>(null);
  const [showModal, setShowModal] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);

  // ── Live level-change highlights (transient, 3s per symbol) ──────────────
  const [liveDirections, setLiveDirections] = useState<Record<string, string>>({});
  const clearTimers = useRef<Record<string, ReturnType<typeof setTimeout>>>({});

  const userId = typeof window !== 'undefined' ? getCurrentUserId() : undefined;
  const { lastMessage } = useWebSocket('alerts', userId);

  useEffect(() => {
    if (!lastMessage || lastMessage.type !== 'level_change') return;
    const { symbol, direction } = lastMessage as { type: string; symbol: string; direction: string };
    if (!symbol || !direction) return;

    // Apply highlight
    setLiveDirections((prev) => ({ ...prev, [symbol]: direction }));

    // Clear after 3 seconds
    if (clearTimers.current[symbol]) clearTimeout(clearTimers.current[symbol]);
    clearTimers.current[symbol] = setTimeout(() => {
      setLiveDirections((prev) => {
        const next = { ...prev };
        delete next[symbol];
        return next;
      });
    }, 3000);
  }, [lastMessage]);

  // Cleanup timers on unmount
  useEffect(() => {
    return () => {
      Object.values(clearTimers.current).forEach(clearTimeout);
    };
  }, []);

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      // Load each endpoint independently so a single failure (e.g. backend
      // schema drift on /watchlists) does not blank out pools and profiles.
      // The previous Promise.all + empty catch hid the original bug.
      const results = await Promise.allSettled([
        apiFetch<{ watchlists: PipelineWatchlist[] }>('/watchlists?order_by=performance_priority'),
        apiFetch<{ pools: Pool[] }>('/pools'),
        apiFetch<{ profiles: Profile[] }>('/profiles'),
      ]);

      const failures: string[] = [];

      const wlRes = results[0];
      if (wlRes.status === 'fulfilled') {
        setWatchlists(wlRes.value.watchlists ?? []);
      } else {
        console.error('Failed to load watchlists:', wlRes.reason);
        failures.push('watchlists');
      }

      const poolRes = results[1];
      if (poolRes.status === 'fulfilled') {
        setPools(poolRes.value.pools ?? []);
      } else {
        console.error('Failed to load pools:', poolRes.reason);
        failures.push('pools');
      }

      const profRes = results[2];
      if (profRes.status === 'fulfilled') {
        setProfiles(profRes.value.profiles ?? []);
      } else {
        console.error('Failed to load profiles:', profRes.reason);
        failures.push('profiles');
      }

      setLoadError(
        failures.length > 0
          ? `Falha ao carregar: ${failures.join(', ')}. Verifique o backend e recarregue a página.`
          : null,
      );
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  const loadSilent = useCallback(() => load(true), [load]);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    const interval = window.setInterval(() => {
      setRefreshTick((tick) => tick + 1);
      void loadSilent();
    }, WATCHLIST_POLL_MS);
    return () => window.clearInterval(interval);
  }, [loadSilent]);

  // Profiles/pools/watchlists only refresh every WATCHLIST_POLL_MS in the
  // background; a profile created on another page/tab just before opening
  // this modal would otherwise be missing from its dropdowns for up to that
  // long. `profiles` is passed down as a prop, so this refresh updates the
  // already-open modal in place once it resolves -- no need to await it.
  function openCreate() { setModalWl({}); setShowModal(true); void loadSilent(); }
  function openEdit(wl: PipelineWatchlist) { setModalWl(wl); setShowModal(true); void loadSilent(); }
  function closeModal() { setShowModal(false); setModalWl(null); }

  async function handleSave(data: Partial<PipelineWatchlist>) {
    if (modalWl?.id) {
      const updated = await apiFetch<PipelineWatchlist>(`/watchlists/${modalWl.id}`, {
        method: 'PUT',
        body: JSON.stringify(data),
      });
      setWatchlists((prev) => prev.map((w) => w.id === updated.id ? updated : w));
    } else {
      const created = await apiFetch<PipelineWatchlist>('/watchlists', {
        method: 'POST',
        body: JSON.stringify(data),
      });
      setWatchlists((prev) => [...prev, created]);
    }
    closeModal();
    await load(true);
  }

  function handleDelete(id: string) {
    setWatchlists((prev) => prev.filter((w) => w.id !== id));
  }

  const byLevel = (level: string) => watchlists.filter((w) => resolveWatchlistLevel(w, profiles) === level);
  const customWls = watchlists.filter((w) => resolveWatchlistLevel(w, profiles) === 'custom');

  return (
    <div className="space-y-6">
      {/* Error banner — surface load failures instead of hiding them */}
      {loadError && (
        <div className="rounded-lg border border-[#7F1D1D] bg-[#1F0A0A] px-4 py-3 text-sm text-[#FCA5A5]">
          {loadError}
        </div>
      )}

      {/* Toolbar */}
      <div className="flex items-center justify-between">
        <p className="text-sm text-[#64748B]">
          {watchlists.length === 0
            ? 'No pipeline watchlists yet. Create one to start filtering assets.'
            : `${watchlists.length} watchlist${watchlists.length !== 1 ? 's' : ''}`}
        </p>
        <button
          onClick={openCreate}
          className="flex items-center gap-2 px-4 py-2 rounded-lg bg-[#3B82F6] text-sm font-medium text-white hover:bg-[#2563EB] transition-colors"
        >
          <Plus size={14} />
          New Watchlist
        </button>
      </div>

      {loading ? (
        <div className="space-y-3">
          {[1, 2, 3].map((i) => (
            <div key={i} className="h-12 rounded-xl bg-[#0F1117] border border-[#1E2433] animate-pulse" />
          ))}
        </div>
      ) : watchlists.length === 0 ? (
        <div className="space-y-6">
          <div>
            <div className="mb-3 flex items-center gap-2">
              <LevelBadge level="L3" />
              <span className="text-xs text-[#4B5563]">visão virtual</span>
            </div>
            <L3ConsolidatedCard refreshTick={refreshTick} />
          </div>
          <div className="rounded-xl border border-dashed border-[#1E2433] py-16 text-center">
            <Layers size={40} className="mx-auto mb-4 text-[#1E2433]" />
            <p className="mb-4 text-sm text-[#4B5563]">Build your institutional asset funnel</p>
            <button
              onClick={openCreate}
              className="rounded-lg bg-[#1E2433] px-6 py-2.5 text-sm text-[#94A3B8] transition-colors hover:bg-[#263048] hover:text-[#E2E8F0]"
            >
              Create first watchlist
            </button>
          </div>
        </div>
      ) : (
        <div className="space-y-6">
          {(['POOL', 'L1', 'L2', 'L3'] as const).map((lvl) => {
            const lvlWls = byLevel(lvl);
            if (lvlWls.length === 0 && lvl !== 'L3') return null;
            const totalAssets = lvlWls.reduce((sum, w) => sum + (w.asset_count ?? 0), 0);
            return (
              <div key={lvl}>
                <div className="flex items-center gap-2 mb-3">
                  <LevelBadge level={lvl} />
                  <span className="text-xs text-[#4B5563]">{lvlWls.length} watchlist{lvlWls.length !== 1 ? 's' : ''}</span>
                  {totalAssets > 0 && (
                    <span
                      className="ml-1 inline-flex items-center gap-1 rounded-full border border-[#2A3448] bg-[#1E2433] px-2 py-0.5 text-xs font-medium text-[#94A3B8] tabular-nums"
                      title={`Total consolidado de ativos aprovados nas ${lvlWls.length} watchlists ${lvl}`}
                    >
                      <Layers size={10} />
                      {totalAssets} ativo{totalAssets !== 1 ? 's' : ''} aprovado{totalAssets !== 1 ? 's' : ''}
                    </span>
                  )}
                </div>
                <div className="space-y-2">
                  {lvl === 'L3' && <L3ConsolidatedCard refreshTick={refreshTick} />}
                  {lvlWls.map((wl) => (
                    <WatchlistRow
                      key={wl.id}
                      wl={wl}
                      pools={pools}
                      allWatchlists={watchlists}
                      profiles={profiles}
                      onEdit={openEdit}
                      onDelete={handleDelete}
                      onRefreshed={loadSilent}
                      refreshTick={refreshTick}
                      liveDirections={liveDirections}
                    />
                  ))}
                </div>
              </div>
            );
          })}
          {customWls.length > 0 && (
            <div>
              <div className="flex items-center gap-2 mb-3">
                <LevelBadge level="custom" />
                <span className="text-xs text-[#4B5563]">{customWls.length} watchlist{customWls.length !== 1 ? 's' : ''}</span>
              </div>
              <div className="space-y-2">
                {customWls.map((wl) => (
                  <WatchlistRow
                    key={wl.id}
                    wl={wl}
                    pools={pools}
                    allWatchlists={watchlists}
                    profiles={profiles}
                    onEdit={openEdit}
                    onDelete={handleDelete}
                    onRefreshed={loadSilent}
                    refreshTick={refreshTick}
                  />
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {showModal && (
        <WatchlistModal
          wl={modalWl}
          pools={pools}
          watchlists={watchlists}
          profiles={profiles}
          onClose={closeModal}
          onSave={handleSave}
        />
      )}
    </div>
  );
}

// ── Page ──────────────────────────────────────────────────────────────────────

type Tab = 'scanner' | 'pipeline';

export default function WatchlistPage() {
  const [activeTab, setActiveTab] = useState<Tab>('scanner');

  return (
    <div className="space-y-6">
      {/* Page header */}
      <div className="flex justify-between items-center">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-[#E2E8F0]">Watchlist</h1>
          <p className="text-[#94A3B8] mt-1 text-sm">
            {activeTab === 'scanner'
              ? 'Real-time Alpha Score rankings and technical indicators.'
              : '4-level institutional asset funnel — Pool → L1 → L2 → L3.'}
          </p>
        </div>
      </div>

      {/* Tabs */}
      <div className="page-tabs">
        <button
          className={`page-tab${activeTab === 'scanner' ? ' active' : ''}`}
          onClick={() => setActiveTab('scanner')}
        >
          Market Scanner
        </button>
        <button
          className={`page-tab${activeTab === 'pipeline' ? ' active' : ''}`}
          onClick={() => setActiveTab('pipeline')}
        >
          Pipeline
        </button>
      </div>

      {/* Tab content */}
      {activeTab === 'scanner' && <WatchlistTable />}
      {activeTab === 'pipeline' && <PipelineTab />}
    </div>
  );
}
