import type { MTFConfig } from '../components/mtf/types';
import type { StudyConfig } from './mtfPatterns';
const durations: Record<string,number> = {'1m':60,'5m':300,'15m':900,'1h':3600,'4h':14400,'1d':86400};
// One elapsed hour is the user's study contract, not a trading threshold.
export function oneHourOutcome(sizing:MTFConfig['stop_sizing'], timeframe:string):StudyConfig['outcome'] {
  const seconds=durations[timeframe];
  if(!seconds || 3600%seconds || !sizing?.enabled || !Number.isFinite(sizing.target_pct) || !Number.isFinite(sizing.gross_rr) || sizing.target_pct<=0 || sizing.gross_rr<=0)return null;
  return {target_pct:sizing.target_pct,stop_pct:sizing.target_pct/sizing.gross_rr,horizon_candles:3600/seconds,horizon_seconds:3600};
}
