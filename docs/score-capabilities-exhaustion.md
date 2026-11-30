# Score capabilities and entry exhaustion

`GET /api/config/score/catalog` is the authenticated capability contract used by
the score editor, import validation and **Export Scoring**. It describes types,
operators, units, value domains, producer configuration, calculation identities,
source restrictions and reference windows. Examples are separate from the empty
`import_template`; importing the catalogue itself is rejected. **Export JSON**
retains the current matrix and the independent exhaustion configuration.

`config_profiles.config_type=score`, key `entry_exhaustion`, owns the per-user
index. The default composition reproduces `calculate_legacy_entry_exhaustion`;
the range component uses the producer's configured ATR period but averages
high-low ranges, not Wilder true range. The original function remains unchanged
for old records. Classification bands and all composition parameters are editable.

Enabled components produce normalized values. Continuous components clip and
scale their configured bounds; condition components sum matched points and clip
to the index scale. The final value is their weighted mean. Missing or stale
sources make the index unavailable. The explicit legacy-neutral fallback applies
only to invalid candle operands, never to missing history or expired data.
Derived scores cannot become exhaustion inputs, preventing circular dependencies.

The runtime batches closed-candle reads by timeframe and market, and obtains
indicator candidates from the governed provider. Different periods/parameters
require an existing matching producer identity: this editor does not silently
reconfigure the shared collector. Live flow/book indicators require their real
sources. Candle timestamps retain the existing M5 close-clock freshness semantics.

The pipeline overlays the index only in its user-owned evaluation, replacing
legacy candidates in block and L3 provenance resolution. Shared indicator rows
are never overwritten. A failed score-configuration read aborts that evaluation;
it cannot substitute another exhaustion composition. Existing profile thresholds
and required entry conditions remain unchanged.

Decision and watchlist snapshots store configuration, hash, operands, source
clocks, contributions and classification. Shadow freezes the same object both
in its capture input and economic configuration snapshot; deferred capture uses
that frozen object even after decision retention. Historical records are not
rewritten. Experimental `exhaustion_risk_score` remains observational and separate.

`POST /api/config/score/exhaustion/preview` compares saved and draft compositions
in a read-only repeatable-read database transaction at one cutoff. It neither
saves configuration nor creates entries. Missing sources are reported explicitly.

Legacy imports without the new key preserve the saved exhaustion configuration.
An unchanged pre-existing rule incompatible with the new catalogue is preserved
and identified in the editor; new or edited rules must pass type validation.
For example, `macd_signal` is textual, while `macd_signal_line` is numeric.

Release migration: read the current authenticated score configuration, add only
the catalogue's default exhaustion (using the governed producer period), PUT via
ConfigService, and verify read-back, cache invalidation and next-cycle snapshots.
Do not replace matrix IDs, weights, thresholds, profile conditions or old trades.
