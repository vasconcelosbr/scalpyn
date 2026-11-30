# MTF to Shadow delivery

New current ARMED/TRIGGERED observations in the L3 Consolidated history insert a
`shadow_observation_jobs` request in the same transaction. No historical backfill
runs in the migration. The observation publisher never creates a trade inline.

The capture task and recovery dispatcher use the existing `structural` queue,
independent of `structural_compute` and `mtf_history`. The restricted recovery
beat includes delivery only in its existing M5/Shadow opt-in. Real exchange
writes remain blocked by `RECOVERY_OBSERVATION_ONLY`.

The consumer locks its pending request, revalidates current membership, frozen
MTF configuration and score, and calls the normal Shadow writer. The existing
user/symbol lock and database uniqueness constraints protect overlapping delivery
and monitor fallback. Trade creation and request completion commit together.
Expired/superseded observations cannot create backdated entries. Current quote,
ATR, indicator evidence and saved exit policy remain mandatory as before.

A new profile decision ID does not invalidate an observation when its score,
score gates, matrix, profile and watchlist identities are unchanged and both
readings remain valid. The original score deadline is never extended. The entry
snapshot keeps the decision consumed by MTF; the newer approval ID is recorded
separately. Value, rule, approval or configuration changes still fail closed.

Inspect `shadow_observation_jobs.status`, `reason`, `attempts`, `shadow_id`, and
`processed_at`, plus `SHADOW_OBSERVATION_RESULT` logs. Missing quotes/indicators
retry within the original deadline. Active approved operations are skipped and
remain unchanged. Jobs follow the existing observation retention by FK cascade.

Delivery-only environment controls (not trading thresholds):
- `SHADOW_OBSERVATION_DISPATCH_SECONDS`: recovery beat cadence (default 30).
- `SHADOW_OBSERVATION_DISPATCH_LEASE_SECONDS`: lost publication lease (default
  120, minimum 120 to cover the capture task hard timeout).
- `SHADOW_OBSERVATION_DISPATCH_BATCH_SIZE`: pending claim limit (default 100).
- `SHADOW_OBSERVATION_RETRY_SECONDS`: transient failure delay (default 30).

Rollout: migrate API first; verify revision/table; deploy general consumer,
compute fallback, MTF producer and beat from the same main commit. Verify jobs
created by normal new observations, entry snapshots and duplicate constraints.
Do not trigger production captures manually or alter saved trading rules to
manufacture an acceptance case.
