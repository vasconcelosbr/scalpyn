import type { Asset, ProfileScore } from '@/components/mtf/types';

export function profileScoreValue(score?: ProfileScore | null, now = Date.now()): number | null {
  if (score?.source !== 'profile_score_v1' || !score.available || score.total == null || !Number.isFinite(score.total)) return null;
  const expires = Date.parse(score.valid_until ?? '');
  return Number.isFinite(expires) && now < expires ? score.total : null;
}

export function assetProfileScore(asset: Asset): ProfileScore | undefined {
  return asset.profile_score ?? (asset.mtf?.score.source === 'profile_score_v1' ? asset.mtf.score : undefined);
}
