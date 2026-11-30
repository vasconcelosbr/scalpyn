# Block Rules: producer identities

The profile editor obtains producer identities from the authenticated scoring catalogue. Strict RVOL is an accepted block indicator and uses the canonical producer lookback and the `previous_candles_excluding_current` baseline. Liquidity uses the decision's robust-score component; book depth uses a Gate order-book snapshot carrying `observed_order_book_v1`.

Freshness is displayed and editable per condition. New conditions inherit configured source policies; no freshness threshold is embedded in the catalogue. Existing conditions and profiles are preserved. Book depth is the total quote value of the collected bid and ask levels; it is not a promise of executable depth at an arbitrary slippage percentage.

Explicit book/liquidity conditions resolve exact source evidence before BlockEngine evaluates thresholds. Missing, stale, fallback-provider or mismatched readings remain unavailable. Existing missing-data handling is preserved; this change does not replace missing readings with zero or claim they passed.

Validation includes editor save/reopen, profile API validation of the generated payload, zero/boundary liquidity tests, exact book-source and freshness checks, and strict RVOL candle identity.

When the supplied depth is candle-tagged metadata, a declared Gate book-depth rule requests an actual Gate snapshot. It uses the configured producer depth, the collector concurrency bound and resilient cache, and reuses the fetched observation within the same evaluation. Profiles without this rule incur no additional book requests. A failed request remains unavailable and never borrows a candle timestamp.
