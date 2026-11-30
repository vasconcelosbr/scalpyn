# Watchlist score breakdown

L3 Watchlist Approved, Rejected and Awaiting Data rows expose a collapsible Score Breakdown. Its evidence belongs to the exact persisted decision supplying the displayed score.

The deterministic scorer freezes configured comparisons, observed operands, source/status/timestamp, earned points and denominator while it evaluates each rule. Missing and unmatched positive-point rules remain in the denominator. Non-positive rules retain their existing ignored behavior. Confidence remains metadata; this feature does not change scoring, gates or profile settings.

`score_provenance.calculation` is written with decision metrics. The profile display projection reads that frozen JSON and never rebuilds historical explanations from the current score matrix or live indicators. Missing historical evidence is labeled explicitly. If the frozen technical subtotal differs from the recorded/displayed score, the panel identifies that difference instead of claiming the table explains an unavailable adjustment.

Validation covers exact score reconciliation, comparison operands, unavailable/zero values, immutable snapshots, unchanged pipeline totals, all profile display states, expand/collapse and historical missing evidence.
