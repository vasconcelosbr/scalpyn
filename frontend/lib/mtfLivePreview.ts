import type { ChartData, FormingPreview, Candle } from '../components/mtf/types';
import { formingPreviewCurrent } from './mtfTriggerReadiness';

export interface PreviewEvent {
  type: 'preview'; symbol: string; config_hash: string; timeframe: string;
  profile_id?: string | null; profile_hash?: string | null; indicator_hash?: string | null;
  candle: Candle; preview: FormingPreview;
  candles?: Record<string, Candle>;
}

const candleSeconds = {'1m':60, '5m':300, '15m':900, '1h':3600, '4h':14400, '1d':86400};

export function needsPreviewRecovery(data: ChartData | null, now = Date.now()): boolean {
  return !data || data.forming_preview?.delivery !== 'stream'
    || !formingPreviewCurrent(data.forming_preview, data.analysis, now)
    || !matchesTriggerCandle(data, data.forming_preview, now);
}

function matchesTriggerCandle(data: ChartData, preview: FormingPreview, now: number): boolean {
  // MTF_PREVIEW_CANDLE_BOOTSTRAP: progressive REST intentionally omits the
  // preview. Anchor the first event to the canonical chart's open candle.
  const tf = data.analysis.stage_timeframes?.trigger ?? '5m';
  const candle = data.frames[tf]?.candles.at(-1);
  const open = Date.parse(preview.candle_open_at_utc ?? '');
  const close = Date.parse(preview.candle_close_at_utc ?? '');
  const observed = Date.parse(preview.observed_at_utc);
  const expires = Date.parse(preview.valid_until);
  return !!candle && candle.closed === false && preview.version === 'mtf_forming_preview_v1'
    && [open, close, observed, expires].every(Number.isFinite)
    && open === candle.time * 1000 && close === open + candleSeconds[tf] * 1000
    && open <= observed && observed <= now && now < expires && expires <= close;
}

// The live channel cannot replace analysis, status, plans or audio inputs.
export function applyLivePreview(data: ChartData | null, event: PreviewEvent, now = Date.now()): ChartData | null {
  if (!data || event.symbol !== data.symbol || event.config_hash !== data.analysis.config_hash
      || event.preview.symbol !== data.symbol || event.preview.config_hash !== data.analysis.config_hash
      || event.preview.confirmation !== 'CLOSE_ONLY' || event.preview.operational_effect !== false
      || (event.profile_id ?? null) !== (data.analysis.profile_id ?? null)
      || (event.profile_hash ?? null) !== (data.analysis.profile_hash ?? null)
      || (event.indicator_hash ?? null) !== (data.analysis.indicator_identity?.config_hash ?? null)
      || !matchesTriggerCandle(data, event.preview, now)
      || (event.preview.state === 'AVAILABLE' && !formingPreviewCurrent(event.preview, data.analysis, now))
      || !data.frames[event.timeframe] || event.candle.closed !== false) return data;
  const incoming = Date.parse(event.preview.observed_at_utc);
  if (!Number.isFinite(incoming) || incoming < Date.parse(data.forming_preview?.observed_at_utc ?? '')) return data;
  const frame = data.frames[event.timeframe];
  if (event.candle.time !== frame.candles.at(-1)?.time) return data;
  const frames = {...data.frames};
  for (const [tf, candle] of Object.entries(event.candles ?? {[event.timeframe]:event.candle})) {
    const current = frames[tf];
    if (current?.candles.at(-1)?.closed === false && candle.closed === false && candle.time === current.candles.at(-1)?.time)
      frames[tf] = {...current, candles:[...current.candles.slice(0,-1),candle]};
  }
  return {...data, forming_preview: event.preview, frames};
}

export function retainLivePreview(previous: ChartData | null, next: ChartData, now = Date.now()): ChartData {
  if (!previous || previous.symbol !== next.symbol || previous.analysis.config_hash !== next.analysis.config_hash
      || previous.analysis.profile_hash !== next.analysis.profile_hash
      || previous.analysis.profile_id !== next.analysis.profile_id
      || previous.analysis.indicator_identity?.config_hash !== next.analysis.indicator_identity?.config_hash
      || previous.forming_preview?.delivery !== 'stream' || previous.forming_preview.state !== 'AVAILABLE'
      || !formingPreviewCurrent(previous.forming_preview, next.analysis, now)
      || !matchesTriggerCandle(next, previous.forming_preview, now)) return next;
  // A recovery response can finish after a newer stream event, or vice versa.
  // Keep the freshest valid diagnostics, never overwrite them by transport alone.
  if (next.forming_preview && formingPreviewCurrent(next.forming_preview, next.analysis, now)
      && matchesTriggerCandle(next, next.forming_preview, now)
      && Date.parse(next.forming_preview.observed_at_utc) >= Date.parse(previous.forming_preview.observed_at_utc)) return next;
  const frames = {...next.frames};
  for (const [tf, frame] of Object.entries(frames)) {
    const live = previous.frames[tf]?.candles.at(-1);
    if (live?.closed === false && frame.candles.at(-1)?.closed === false && live.time === frame.candles.at(-1)?.time)
      frames[tf] = {...frame, candles: [...frame.candles.slice(0, -1), live]};
  }
  return {...next, frames, forming_preview: previous.forming_preview};
}
