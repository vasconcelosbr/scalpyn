import type { IChartApi, ISeriesApi, LogicalRange } from 'lightweight-charts';

type PriceSeries = Pick<ISeriesApi<'Candlestick'>, 'dataByIndex'>;
export type CandleTimeRange = { from: number; to: number } | null;

// MTF_SAFE_VISIBLE_RANGE: the library's time-range conversion asserts when a
// shared timeline is replaced before its previous base index is reconciled.
// Resolve logical bounds against actual candle rows, which may be absent.
export function candleTimeRange(range: LogicalRange | null, series: PriceSeries): CandleTimeRange {
  if (!range || !Number.isFinite(range.from) || !Number.isFinite(range.to) || range.from > range.to) return null;
  // MismatchDirection.NearestRight / NearestLeft (public library enum values).
  const first = series.dataByIndex(Math.floor(range.from), 1);
  const last = series.dataByIndex(Math.ceil(range.to), -1);
  if (typeof first?.time !== 'number' || typeof last?.time !== 'number'
      || !Number.isFinite(first.time) || !Number.isFinite(last.time) || first.time > last.time) return null;
  return { from: first.time, to: last.time };
}

export function observeCandleRange(chart: IChartApi, series: PriceSeries, onRange: (range: CandleTimeRange) => void) {
  const scale = chart.timeScale();
  let pending: number | null = null;
  let active = true;
  const schedule = () => {
    if (!active || pending !== null) return;
    pending = requestAnimationFrame(() => {
      pending = null;
      if (active) onRange(candleTimeRange(scale.getVisibleLogicalRange(), series));
    });
  };
  // Defer sampling until all series have finished their synchronous updates.
  scale.subscribeVisibleLogicalRangeChange(schedule);
  schedule();
  return () => {
    active = false;
    scale.unsubscribeVisibleLogicalRangeChange(schedule);
    if (pending !== null) cancelAnimationFrame(pending);
  };
}

export function initialCandleRange(count: number, visibleCount: number | undefined) {
  if (!Number.isInteger(count) || count <= 0) return null;
  const size = visibleCount != null && Number.isFinite(visibleCount) && visibleCount > 0 ? visibleCount : count;
  return { from: Math.max(0, count - size), to: count - 1 };
}
