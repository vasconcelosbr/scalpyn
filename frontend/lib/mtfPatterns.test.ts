import test from "node:test";
import assert from "node:assert/strict";
import {
  compatibleSnapshot,
  currentProbability,
  type PatternSnapshot,
} from "./mtfPatterns";
const snapshot = {
  identity: { symbol: "BTC_USDT", timeframe: "5m" },
  freshness: { valid_until: 100 },
  estimate: { status: "READY", probability: 0.6 },
} as PatternSnapshot;
test("only the exact selected asset and timeframe can supply an overlay", () => {
  assert.equal(compatibleSnapshot(snapshot, "BTC_USDT", "5m"), true);
  assert.equal(compatibleSnapshot(snapshot, "LTC_USDT", "5m"), false);
  assert.equal(compatibleSnapshot(snapshot, "BTC_USDT", "15m"), false);
});
test("no percentage survives expiry, absent model or failed calibration", () => {
  assert.equal(currentProbability(snapshot, 99), 0.6);
  assert.equal(currentProbability(snapshot, 100), null);
  for (const status of [
    "UNCALIBRATED",
    "REJECTED",
    "SUSPENDED",
    "INSUFFICIENT_SAMPLE",
    "OUT_OF_DISTRIBUTION",
  ])
    assert.equal(
      currentProbability(
        { ...snapshot, estimate: { ...snapshot.estimate, status } },
        99,
      ),
      null,
    );
  assert.equal(
    currentProbability(
      { ...snapshot, estimate: { ...snapshot.estimate, probability: null } },
      99,
    ),
    null,
  );
});
