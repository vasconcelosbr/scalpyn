import assert from "node:assert/strict";
import test from "node:test";
import { STRATEGY_PROFILE_INDICATOR_MAP } from "./indicatorCatalog";

import {
  isProfileComparisonCondition,
  withProfileCalculationIdentities,
  withProfileProducerIdentities,
  normalizeProfileRuleCondition,
  prepareProfileBlockRuleIdentities,
  prepareProfileEntryTriggerIdentities,
  prepareProfileFilterIdentities,
  prepareProfileSignalIdentities,
  profileConditionManualUpdates,
  profileConditionPrimaryIndicator,
  profileSourcePoliciesForEditor,
  serializeProfileEditorConfig,
  serializeProfileRuleCondition,
  updateProfileRuleCondition,
  withoutProfileFeatureIdentity,
} from "./profileConditionState";

const SOURCE_POLICIES = {
  ohlcv: {
    allowed_source_providers: ["gate.io"],
    provider_policy_id: "spot_gate_closed_ohlcv_v1",
    max_age_seconds: 360,
    candle_policy: "CLOSED_ONLY",
  },
  live_trade_flow: {
    allowed_source_providers: ["gate_trades_ws_spot"],
    provider_policy_id: "spot_gate_trade_flow_v1",
    max_age_seconds: 30,
    window_seconds: 60,
  },
  live_order_book: {
    allowed_source_providers: ["gate_orderbook_ws_spot"],
    provider_policy_id: "spot_gate_order_book_v1",
    max_age_seconds: 15,
    snapshot: true,
  },
  decision_context: {
    allowed_source_providers: ["market_metadata", "robust_score"],
    provider_policy_id: "spot_decision_context_v1",
    max_age_seconds: 90,
  },
};

const IDS = [
  "adx_acceleration", "adx_slope_3", "macd_hist_slope_3", "macd_hist_slope_5",
  "rsi_slope_3", "entry_exhaustion_score", "rsi_6", "breakout_distance_pct",
];

test("indicator condition round trip preserves contractual and provenance metadata", () => {
  for (const indicator of IDS) {
    const input = {
      id: `condition_${indicator}`,
      type: "threshold",
      indicator,
      operator: ">=",
      value: 1.25,
      min: -1,
      max: 2,
      period: indicator === "rsi_6" ? 6 : 3,
      timeframe: "5m",
      required: true,
      enabled: true,
      reference_window: indicator === "breakout_distance_pct" ? "15m" : undefined,
      source: "ohlcv",
      source_provider: "binance",
      provider_policy: "primary_only",
      max_age_seconds: 420,
      custom_contract_marker: { immutable: true },
    };
    const state = normalizeProfileRuleCondition(input, "fallback");
    assert.deepEqual(serializeProfileRuleCondition(state), input);
  }
});

test("UI edits replace only explicitly changed fields", () => {
  const original = normalizeProfileRuleCondition({
    id: "c1", type: "threshold", indicator: "adx_slope_3", operator: "<=",
    value: 0, source: "ohlcv", provider_policy: "primary_only", required: true,
  });
  const edited = updateProfileRuleCondition(original, { value: -0.1 });
  assert.equal(edited.value, -0.1);
  assert.equal(edited.indicator, "adx_slope_3");
  assert.equal(edited.source, "ohlcv");
  assert.equal(edited.provider_policy, "primary_only");
  assert.equal(edited.required, true);
});

test("normalization does not rewrite existing boolean or between values", () => {
  const booleanCondition = normalizeProfileRuleCondition({
    id: "b1", type: "boolean", indicator: "di_trend", operator: "is_false", value: true,
  });
  const betweenCondition = normalizeProfileRuleCondition({
    id: "r1", type: "threshold", indicator: "rsi", operator: "between", value: 42, min: 30, max: 60,
  });
  assert.equal(booleanCondition.value, true);
  assert.equal(betweenCondition.value, 42);
});

test("comparison round trip preserves both indicator operands and compatibility field", () => {
  const input = {
    id: "cmp1",
    type: "comparison",
    field: "ema21",
    left: "ema21",
    operator: ">",
    right: "ema50",
    timeframe: "1h",
    period: 21,
    required: true,
  };

  const state = normalizeProfileRuleCondition(input, "fallback");

  assert.equal(isProfileComparisonCondition(state), true);
  assert.equal(profileConditionPrimaryIndicator(state), "ema21");
  assert.deepEqual(serializeProfileRuleCondition(state), input);
  assert.equal("value" in state, false);
});

test("loaded editor identity is not persisted and missing boolean value stays missing", () => {
  const state = normalizeProfileRuleCondition({
    type: "boolean",
    indicator: "ema9_gt_ema21",
    operator: "is_false",
  }, "cond_loaded_block_0_0");

  assert.equal(state.id, "cond_loaded_block_0_0");
  assert.equal("value" in state, false);
  assert.deepEqual(serializeProfileRuleCondition(state), {
    type: "boolean",
    indicator: "ema9_gt_ema21",
    operator: "is_false",
  });
});

test("new and persisted condition identities remain stable", () => {
  const created = normalizeProfileRuleCondition({
    id: "cond_1788904023177",
    type: "threshold",
    indicator: "rsi",
    operator: ">",
    value: 60,
  });
  const persisted = normalizeProfileRuleCondition({
    id: "contract-rule-1",
    type: "threshold",
    indicator: "adx",
    operator: ">=",
    value: 20,
  });

  assert.equal(serializeProfileRuleCondition(created).id, "cond_1788904023177");
  assert.equal(serializeProfileRuleCondition(persisted).id, "contract-rule-1");
});

test("profile save removes only editor identities across every execution section", () => {
  const config = {
    filters: { conditions: [{ id: "cond_loaded_filter_0", field: "rsi", operator: ">", value: 50 }] },
    signals: { conditions: [{ id: "canonical-signal", field: "adx", operator: ">", value: 20 }] },
    block_rules: {
      blocks: [{
        id: "block_loaded_0",
        name: "legacy block",
        conditions: [{
          id: "cond_loaded_block_0_0",
          type: "boolean",
          indicator: "ema9_gt_ema21",
          operator: "is_false",
        }],
      }],
    },
    entry_triggers: {
      conditions: [{ id: "cond_1788904023177", indicator: "volume_spike", operator: ">=", value: 1 }],
    },
  };

  assert.deepEqual(serializeProfileEditorConfig(config), {
    filters: { conditions: [{ field: "rsi", operator: ">", value: 50 }] },
    signals: { conditions: [{ id: "canonical-signal", field: "adx", operator: ">", value: 20 }] },
    block_rules: {
      blocks: [{
        name: "legacy block",
        conditions: [{
          type: "boolean",
          indicator: "ema9_gt_ema21",
          operator: "is_false",
        }],
      }],
    },
    entry_triggers: {
      conditions: [{ id: "cond_1788904023177", indicator: "volume_spike", operator: ">=", value: 1 }],
    },
  });
});

test("manual filter edits do not inject score metadata", () => {
  assert.deepEqual(
    profileConditionManualUpdates({ value: 800001 }, false),
    { value: 800001 },
  );
  assert.deepEqual(
    profileConditionManualUpdates({ value: 800001 }, true),
    { value: 800001, rule_id: undefined, points: 0, category: undefined },
  );
});

test("changing an Entry Trigger feature drops stale identity but keeps its timeframe choice", () => {
  const condition = withoutProfileFeatureIdentity({
    id: "entry-1", indicator: "macd_histogram", operator: ">", value: 0,
    source: "ohlcv", source_provider: "gate.io", provider_policy_id: "ohlcv-v1",
    max_age_seconds: 360, timeframe: "15m", candle_policy: "CLOSED_ONLY",
    period: 8, parameters: { fast: 8, slow: 21, signal: 5 },
    resolved_operands: { left: { indicator: "macd_histogram" } },
  });

  assert.equal(condition.timeframe, "15m");
  assert.equal("source" in condition, false);
  assert.equal("source_provider" in condition, false);
  assert.equal("provider_policy_id" in condition, false);
  assert.equal("period" in condition, false);
  assert.equal("parameters" in condition, false);
  assert.equal("resolved_operands" in condition, false);
});

test("new Entry Trigger receives governed OHLCV identity before save", () => {
  const prepared = prepareProfileEntryTriggerIdentities({
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-new", type: "threshold", indicator: "rsi",
        operator: "between", min: 52, max: 72, required: true, enabled: true,
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  assert.deepEqual(
    prepared.config.entry_triggers.conditions[0],
    {
      id: "entry-new", type: "threshold", indicator: "rsi",
      operator: "between", min: 52, max: 72, required: true, enabled: true,
      source: "ohlcv", source_provider: "gate.io",
      provider_policy_id: "spot_gate_closed_ohlcv_v1",
      max_age_seconds: 360, timeframe: "5m", candle_policy: "CLOSED_ONLY",
      period: 14,
    },
  );
});

test("new Entry Trigger on bb_upper_distance_pct receives period+parameters before save (regression: PERIOD_MISMATCH silently CONTRACT_REJECT-ing PUMP3 candidates)", () => {
  const prepared = prepareProfileEntryTriggerIdentities({
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-bb-upper", type: "threshold", indicator: "bb_upper_distance_pct",
        operator: "between", min: -1, max: 0.3, required: true, enabled: true,
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  assert.deepEqual(
    prepared.config.entry_triggers.conditions[0],
    {
      id: "entry-bb-upper", type: "threshold", indicator: "bb_upper_distance_pct",
      operator: "between", min: -1, max: 0.3, required: true, enabled: true,
      source: "ohlcv", source_provider: "gate.io",
      provider_policy_id: "spot_gate_closed_ohlcv_v1",
      max_age_seconds: 360, timeframe: "5m", candle_policy: "CLOSED_ONLY",
      period: 20, parameters: { deviation: 2.0 },
    },
  );
});

test("new Signal condition receives governed live_trade_flow identity before save (regression: SOURCE_REQUIRED on taker_ratio)", () => {
  const prepared = prepareProfileSignalIdentities({
    default_timeframe: "5m",
    signals: {
      conditions: [{
        id: "signal-taker", type: "threshold", indicator: "taker_ratio",
        operator: ">=", value: 0.6, required: false, enabled: true,
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  assert.deepEqual(
    prepared.config.signals.conditions[0],
    {
      id: "signal-taker", type: "threshold", indicator: "taker_ratio",
      operator: ">=", value: 0.6, required: false, enabled: true,
      source: "live_trade_flow", source_provider: "gate_trades_ws_spot",
      provider_policy_id: "spot_gate_trade_flow_v1",
      max_age_seconds: 30, window_seconds: 60,
    },
  );
});

test("new Filter condition receives governed OHLCV identity before save", () => {
  const prepared = prepareProfileFilterIdentities({
    default_timeframe: "5m",
    filters: {
      conditions: [{
        id: "filter-new", type: "threshold", indicator: "rsi",
        operator: "between", min: 20, max: 80, required: true, enabled: true,
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  assert.deepEqual(
    prepared.config.filters.conditions[0],
    {
      id: "filter-new", type: "threshold", indicator: "rsi",
      operator: "between", min: 20, max: 80, required: true, enabled: true,
      source: "ohlcv", source_provider: "gate.io",
      provider_policy_id: "spot_gate_closed_ohlcv_v1",
      max_age_seconds: 360, timeframe: "5m", candle_policy: "CLOSED_ONLY",
      period: 14,
    },
  );
});

test("comparison Entry Trigger receives an independently resolved identity per operand", () => {
  const prepared = prepareProfileEntryTriggerIdentities({
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-comparison", type: "comparison", left: "price",
        operator: ">", right: "ema9", required: false, enabled: true,
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  const condition = prepared.config.entry_triggers.conditions[0] as Record<string, any>;
  assert.equal(condition.source, "ohlcv");
  assert.equal(condition.timeframe, "5m");
  assert.deepEqual(condition.resolved_operands.left, {
    indicator: "price", source: "ohlcv", source_provider: "gate.io",
    provider_policy_id: "spot_gate_closed_ohlcv_v1", max_age_seconds: 360,
    timeframe: "5m", candle_policy: "CLOSED_ONLY",
  });
  assert.deepEqual(condition.resolved_operands.right, {
    indicator: "ema9", source: "ohlcv", source_provider: "gate.io",
    provider_policy_id: "spot_gate_closed_ohlcv_v1", max_age_seconds: 360,
    timeframe: "5m", candle_policy: "CLOSED_ONLY", period: 9,
  });
});

test("live Entry Trigger identity comes from the configured source policy", () => {
  const prepared = prepareProfileEntryTriggerIdentities({
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-flow", type: "threshold", indicator: "volume_delta",
        operator: ">", value: 0, required: true, enabled: true,
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  assert.deepEqual(
    prepared.config.entry_triggers.conditions[0],
    {
      id: "entry-flow", type: "threshold", indicator: "volume_delta",
      operator: ">", value: 0, required: true, enabled: true,
      source: "live_trade_flow", source_provider: "gate_trades_ws_spot",
      provider_policy_id: "spot_gate_trade_flow_v1", max_age_seconds: 30,
      window_seconds: 60,
    },
  );
});

test("editor reports incomplete governed policies instead of sending an invalid write", () => {
  const prepared = prepareProfileEntryTriggerIdentities({
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-new", type: "threshold", indicator: "rsi",
        operator: ">", value: 50, required: true, enabled: true,
      }],
    },
  }, {});

  assert.deepEqual(prepared.issues, [
    "entry_triggers.conditions[0].source_provider",
    "entry_triggers.conditions[0].provider_policy_id",
    "entry_triggers.conditions[0].max_age_seconds",
    "entry_triggers.conditions[0].candle_policy",
  ]);
});

test("MTF profiles select their layer policies and standard profiles select L3 policies", () => {
  const spotEngine = {
    scanner: {
      l3_v3_provenance_resolver: { source_policies: { decision_context: { provider_policy_id: "standard" } } },
      multilayer_contract: {
        layers: {
          L1: { source_policies: { ohlcv: { provider_policy_id: "l1" } } },
          L2: { source_policies: { ohlcv: { provider_policy_id: "l2" } } },
        },
      },
    },
  };

  assert.equal(
    profileSourcePoliciesForEditor(spotEngine, "MTF_LAYER", "primary_filter").ohlcv?.provider_policy_id,
    "l1",
  );
  assert.equal(
    profileSourcePoliciesForEditor(spotEngine, "MTF_LAYER", "score_engine").ohlcv?.provider_policy_id,
    "l2",
  );
  assert.equal(
    profileSourcePoliciesForEditor(spotEngine, "STANDARD", "acquisition_queue").decision_context?.provider_policy_id,
    "standard",
  );
  assert.deepEqual(
    profileSourcePoliciesForEditor(spotEngine, "MTF_LAYER", "unknown_role"),
    {},
  );
});

test("standard profiles merge resolver policies with the materialized L3 source contract", () => {
  const policies = profileSourcePoliciesForEditor({
    scanner: {
      l3_v3_provenance_resolver: {
        source_policies: {
          decision_context: { provider_policy_id: "resolver-decision" },
        },
      },
      multilayer_contract: {
        layers: {
          L3: {
            source_policies: {
              ohlcv: { provider_policy_id: "layer-ohlcv" },
            },
          },
        },
      },
    },
  }, "STANDARD", "acquisition_queue");

  assert.equal(policies.ohlcv?.provider_policy_id, "layer-ohlcv");
  assert.equal(policies.decision_context?.provider_policy_id, "resolver-decision");
});

test("standard L3 editor uses the materialized L3 policy and its governed validity margin", () => {
  const spotEngine = {
    scanner: {
      l3_v3_provenance_resolver: { enabled: false },
      l3_global_block_range_compiler: {
        source_policies: { ohlcv: { allowed_source_providers: [] } },
      },
      multilayer_contract: {
        layers: {
          L3: {
            default_timeframe: "5m",
            validity_margin_seconds: 741,
            validity_margin_seconds_by_group: { structural: 717, microstructure: 741 },
            source_policies: {
              ohlcv: {
                allowed_source_providers: ["gate.io"],
                provider_policy_id: "spot_gate_closed_ohlcv_v1",
                timeframe: "5m",
                candle_policy: "CLOSED_ONLY",
              },
            },
          },
        },
      },
    },
  };

  const policies = profileSourcePoliciesForEditor(
    spotEngine,
    "STANDARD",
    "acquisition_queue",
  );
  assert.equal(policies.ohlcv?.provider_policy_id, "spot_gate_closed_ohlcv_v1");
  assert.equal(policies.ohlcv?.max_age_seconds, 717);

  const prepared = prepareProfileEntryTriggerIdentities({
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-rsi", type: "threshold", indicator: "rsi",
        operator: ">=", value: 52, required: true, enabled: true,
      }],
    },
  }, policies);
  assert.deepEqual(prepared.issues, []);
  const condition = prepared.config.entry_triggers.conditions[0] as Record<string, any>;
  assert.equal(
    condition.max_age_seconds,
    717,
  );
});

test("editing a legacy profile does not require identity for untouched Entry Triggers", () => {
  const currentConfig = {
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [
        {
          id: "legacy-rsi", type: "threshold", indicator: "rsi",
          operator: ">=", value: 55, required: true, enabled: true,
        },
        {
          id: "legacy-taker", type: "threshold", indicator: "taker_ratio",
          operator: ">=", value: 0.53, required: true, enabled: true,
        },
      ],
    },
  };
  const candidate = {
    ...currentConfig,
    entry_triggers: {
      conditions: [
        { ...currentConfig.entry_triggers.conditions[0], value: 52 },
        currentConfig.entry_triggers.conditions[1],
        {
          id: "entry-new", type: "comparison", left: "price",
          operator: ">", right: "ema9", required: true, enabled: true,
        },
      ],
    },
  };

  const prepared = prepareProfileEntryTriggerIdentities(
    candidate,
    { ohlcv: SOURCE_POLICIES.ohlcv },
    currentConfig,
  );

  assert.deepEqual(prepared.issues, []);
  assert.equal("source" in prepared.config.entry_triggers.conditions[0], false);
  assert.equal("source" in prepared.config.entry_triggers.conditions[1], false);
  const added = prepared.config.entry_triggers.conditions[2] as Record<string, any>;
  assert.equal(added.source, "ohlcv");
  assert.equal(
    added.resolved_operands.right.source_provider,
    "gate.io",
  );
});

test("re-saving an already-governed bb_upper_distance_pct condition backfills the now-defaulted period/parameters (regression: fast-path 'unchanged' match perpetuated a missing period forever)", () => {
  const currentConfig = {
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-bb-upper", type: "threshold", indicator: "bb_upper_distance_pct",
        operator: "between", min: -1, max: 0.3, required: true, enabled: true,
        source: "ohlcv", source_provider: "gate.io",
        provider_policy_id: "spot_gate_closed_ohlcv_v1",
        max_age_seconds: 741, timeframe: "5m", candle_policy: "CLOSED_ONLY",
      }],
    },
  };
  // The user only widened the threshold (as they actually did, v25 -> v26);
  // the identity fields are otherwise untouched, so the fast path would
  // previously have matched and returned this as-is, keeping period missing.
  const candidate = {
    ...currentConfig,
    entry_triggers: {
      conditions: [{ ...currentConfig.entry_triggers.conditions[0], max: 0.8 }],
    },
  };

  const prepared = prepareProfileEntryTriggerIdentities(
    candidate,
    { ohlcv: SOURCE_POLICIES.ohlcv },
    currentConfig,
  );

  assert.deepEqual(prepared.issues, []);
  const resaved = prepared.config.entry_triggers.conditions[0] as Record<string, any>;
  assert.equal(resaved.max, 0.8);
  assert.equal(resaved.period, 20);
  assert.deepEqual(resaved.parameters, { deviation: 2.0 });
});

test("editing a legacy profile does not require identity for untouched Entry Triggers (rsi/taker_ratio stay source-less)", () => {
  // Same legacy fixture as above -- confirms the bb_upper_distance_pct
  // backfill above is scoped to already-governed conditions (carrying
  // `source`) and does not force identity onto genuinely legacy ones.
  const currentConfig = {
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "legacy-rsi", type: "threshold", indicator: "rsi",
        operator: ">=", value: 55, required: true, enabled: true,
      }],
    },
  };
  const candidate = {
    ...currentConfig,
    entry_triggers: {
      conditions: [{ ...currentConfig.entry_triggers.conditions[0], value: 52 }],
    },
  };

  const prepared = prepareProfileEntryTriggerIdentities(
    candidate,
    { ohlcv: SOURCE_POLICIES.ohlcv },
    currentConfig,
  );

  assert.deepEqual(prepared.issues, []);
  assert.equal("source" in prepared.config.entry_triggers.conditions[0], false);
});

test("a newly added live Entry Trigger still fails closed without a configured live policy", () => {
  const prepared = prepareProfileEntryTriggerIdentities({
    default_timeframe: "5m",
    entry_triggers: {
      conditions: [{
        id: "entry-new", type: "threshold", indicator: "volume_delta",
        operator: ">", value: 0, required: true, enabled: true,
      }],
    },
  }, { ohlcv: SOURCE_POLICIES.ohlcv }, { entry_triggers: { conditions: [] } });

  assert.deepEqual(prepared.issues, [
    "entry_triggers.conditions[0].source_provider",
    "entry_triggers.conditions[0].provider_policy_id",
    "entry_triggers.conditions[0].max_age_seconds",
    "entry_triggers.conditions[0].window_seconds",
  ]);
});

test("new Block Rule condition receives governed OHLCV identity before save", () => {
  const prepared = prepareProfileBlockRuleIdentities({
    default_timeframe: "5m",
    block_rules: {
      blocks: [{
        id: "block-new", name: "RSI guard", enabled: true, logic: "AND",
        conditions: [{
          id: "cond-new", type: "threshold", indicator: "rsi",
          operator: ">=", value: 75, period: 14,
        }],
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  assert.deepEqual(
    prepared.config.block_rules.blocks[0].conditions[0],
    {
      id: "cond-new", type: "threshold", indicator: "rsi",
      operator: ">=", value: 75, period: 14,
      source: "ohlcv", source_provider: "gate.io",
      provider_policy_id: "spot_gate_closed_ohlcv_v1",
      max_age_seconds: 360, timeframe: "5m", candle_policy: "CLOSED_ONLY",
    },
  );
});

test("ema9_distance_pct never gets a period backfilled (regression: incorrectly assumed fixedPeriod=9 in #212, reverted)", () => {
  // 2026-09-26: #212 added fixedPeriod: 9 to ema9_distance_pct (and its
  // 5/21/50/200 siblings) in the catalog, assuming its identity worked
  // like bb_upper_distance_pct's (period baked into the indicator name AND
  // tagged onto the live-computed feature). Live evidence proved this
  // wrong: the ACTUAL registry entry for ema9_distance_pct carries
  // "period": null (price_position.py's ema*_distance_pct loop never
  // tags a period onto the emitted feature, unlike _calc_bollinger for
  // bb_*_distance_pct). Declaring fixedPeriod: 9 made conditionIdentity()
  // stamp period: 9 onto the saved condition, creating a NEW mismatch in
  // the opposite direction (condition expects period=9, real feature has
  // period=null) -- confirmed live for PUMP3's new "EMA9" block
  // (CONTRACT_REJECT/PERIOD_MISMATCH immediately after the #212 fix
  // shipped). #212 was reverted; this condition must resolve to no
  // period at all, matching the real feature identity.
  const prepared = prepareProfileBlockRuleIdentities({
    default_timeframe: "5m",
    block_rules: {
      blocks: [{
        id: "block-ema9", name: "EMA9", enabled: true, logic: "AND",
        conditions: [{
          id: "cond-ema9", type: "threshold", indicator: "ema9_distance_pct",
          operator: ">", value: 1, required: true, enabled: true,
        }],
      }],
    },
  }, SOURCE_POLICIES);

  const saved = prepared.config.block_rules.blocks[0].conditions[0] as Record<string, any>;
  assert.equal("period" in saved, false);
});

test("a condition already stuck with the stale period: 9 from #212 gets it cleared on resave (regression)", () => {
  // 2026-09-26: #212 shipped, computed conditionIdentity() once, and
  // PERSISTED period: 9 onto the live PUMP3 "EMA9" block's condition
  // before #213 reverted the catalog entry. Once #213 reverted, the
  // *catalog* is fixed, but the field-materialization fast path
  // (_materializeConditionIdentities) matches this condition against
  // itself by feature key (which includes period) and would otherwise
  // keep returning it AS-IS forever -- and even a full conditionIdentity()
  // pass would leave it at 9 via the `condition.period ?? ...` fallback,
  // since `??` only fills a missing value, never clears a stale one. A
  // resave must actually strip the now-incorrect period, not just "no
  // longer add" one.
  const currentConfig = {
    default_timeframe: "5m",
    block_rules: {
      blocks: [{
        id: "block-ema9", name: "EMA9", enabled: true, logic: "AND",
        conditions: [{
          id: "cond-ema9", type: "threshold", indicator: "ema9_distance_pct",
          value: 1, period: 9, source: "ohlcv", operator: ">",
          timeframe: "5m", candle_policy: "CLOSED_ONLY", max_age_seconds: 741,
          source_provider: "gate.io", provider_policy_id: "spot_gate_closed_ohlcv_v1",
          required: true, enabled: true,
        }],
      }],
    },
  };
  const prepared = prepareProfileBlockRuleIdentities(currentConfig, SOURCE_POLICIES, currentConfig);

  const saved = prepared.config.block_rules.blocks[0].conditions[0] as Record<string, any>;
  assert.equal("period" in saved, false);
});

const CALCULATION_IDENTITY_FIXTURES = [
  { indicator: "macd_histogram", period: 8, parameters: { fast: 8, slow: 21, signal: 5 } },
  { indicator: "macd_hist_slope_3", period: 8, parameters: { fast: 8, slow: 21, signal: 5 } },
  { indicator: "vwap_distance_pct", parameters: { reset: "UTC_DAY" } },
  { indicator: "rsi_slope_3", period: 14 },
  { indicator: "adx_acceleration", period: 14 },
  { indicator: "adx_slope_3", period: 14 },
  { indicator: "di_trend", period: 14 },
  { indicator: "stoch_d", period: 3, parameters: { k: 14, d: 3, smooth: 3 } },
];

test("new and resaved conditions preserve producer calculation metadata across every editor section", () => {
  const prepareBySection = {
    filters: prepareProfileFilterIdentities,
    signals: prepareProfileSignalIdentities,
    entry_triggers: prepareProfileEntryTriggerIdentities,
    block_rules: prepareProfileBlockRuleIdentities,
  };
  for (const [section, prepare] of Object.entries(prepareBySection)) {
    const conditions = CALCULATION_IDENTITY_FIXTURES
      .filter(({ indicator }) => STRATEGY_PROFILE_INDICATOR_MAP.get(indicator)?.sections.some((s) => s === section))
      .map((identity) => ({
        id: `keep-${identity.indicator}`,
        type: identity.indicator === "di_trend" ? "boolean" : "threshold",
        operator: identity.indicator === "di_trend" ? "==" : ">",
        value: identity.indicator === "di_trend" ? true : 1,
        source: "ohlcv", source_provider: "gate.io", timeframe: "5m",
        provider_policy_id: "spot_gate_closed_ohlcv_v1", max_age_seconds: 360,
        candle_policy: "CLOSED_ONLY", required: true, enabled: true, ...identity,
      }));
    const config = {
      default_timeframe: "5m",
      [section]: section === "block_rules"
        ? { blocks: [{ id: "keep", name: "Keep", enabled: true, logic: "AND", conditions }] }
        : { logic: "AND", conditions },
    };
    const original = structuredClone(config);
    for (const current of [undefined, config]) {
      const prepared = prepare(config, SOURCE_POLICIES, current);
      assert.deepEqual(prepared.issues, [], section);
      const saved = serializeProfileEditorConfig(prepared.config) as Record<string, any>;
      const savedConditions = section === "block_rules"
        ? saved.block_rules.blocks[0].conditions : saved[section].conditions;
      assert.deepEqual(savedConditions, conditions, section);
    }
    assert.deepEqual(config, original, "saving must not mutate the loaded config");
  }
});

test("EMA distance cleanup preserves threshold payload and is idempotent for every named period", () => {
  for (const period of [5, 9, 21, 50, 200]) {
    const condition = {
      id: `ema-${period}`, type: "threshold", indicator: `ema${period}_distance_pct`,
      operator: ">", value: 1, period, parameters: { period },
      source: "ohlcv", source_provider: "gate.io", timeframe: "5m",
      provider_policy_id: "spot_gate_closed_ohlcv_v1", max_age_seconds: 741,
      candle_policy: "CLOSED_ONLY", required: true, enabled: true,
    };
    const config = {
      default_timeframe: "5m",
      block_rules: { blocks: [{ name: "EMA guard", logic: "AND", enabled: true, conditions: [condition] }] },
    };
    const prepared = prepareProfileBlockRuleIdentities(config, SOURCE_POLICIES, config);
    const expected: Record<string, any> = { ...condition };
    delete expected.period;
    delete expected.parameters;
    assert.deepEqual(prepared.issues, []);
    assert.deepEqual(prepared.config.block_rules.blocks[0].conditions[0], expected);
    assert.equal(condition.period, period, "input remains unchanged");
    assert.deepEqual(
      prepareProfileBlockRuleIdentities(prepared.config, SOURCE_POLICIES, prepared.config),
      prepared,
    );
  }
});

test("cleaning either EMA comparison operand preserves the other operand's calculation identity", () => {
  const provenance = {
    source: "ohlcv", source_provider: "gate.io", timeframe: "5m",
    provider_policy_id: "spot_gate_closed_ohlcv_v1", max_age_seconds: 360,
    candle_policy: "CLOSED_ONLY",
  };
  const ema = { ...provenance, indicator: "ema9_distance_pct", period: 9, parameters: { period: 9 } };
  const macd = {
    ...provenance, indicator: "macd_histogram", period: 8,
    parameters: { fast: 8, slow: 21, signal: 5 },
  };
  for (const emaSide of ["left", "right"]) {
    const left = emaSide === "left" ? ema : macd;
    const right = emaSide === "right" ? ema : macd;
    const condition = {
      id: `cmp-${emaSide}`, type: "comparison", operator: ">", ...provenance,
      left: left.indicator, right: right.indicator, period: left.period, parameters: left.parameters,
      resolved_operands: { left, right }, required: true,
    };
    const config = {
      default_timeframe: "5m",
      block_rules: { blocks: [{ name: "Compare", logic: "AND", enabled: true, conditions: [condition] }] },
    };
    const original = structuredClone(config);
    const prepared = prepareProfileBlockRuleIdentities(config, SOURCE_POLICIES, config);
    const saved = prepared.config.block_rules.blocks[0].conditions[0] as Record<string, any>;
    assert.deepEqual(prepared.issues, []);
    const expectedEma: Record<string, any> = { ...ema };
    delete expectedEma.period;
    delete expectedEma.parameters;
    assert.deepEqual(saved.resolved_operands[emaSide], expectedEma);
    assert.deepEqual(saved.resolved_operands[emaSide === "left" ? "right" : "left"], macd);
    if (emaSide === "left") {
      assert.equal("period" in saved, false);
      assert.equal("parameters" in saved, false);
    } else {
      assert.equal(saved.period, macd.period);
      assert.deepEqual(saved.parameters, macd.parameters);
    }
    assert.deepEqual(config, original);
    assert.deepEqual(
      prepareProfileBlockRuleIdentities(prepared.config, SOURCE_POLICIES, prepared.config),
      prepared,
    );
  }
});

test("a comparison's left period does not override its right feature period", () => {
  const prepared = prepareProfileBlockRuleIdentities({
    default_timeframe: "5m",
    block_rules: { blocks: [{ name: "EMA cross", logic: "AND", enabled: true, conditions: [{
      id: "ema-cross", type: "comparison", left: "ema21", right: "ema50", period: 21, operator: ">",
    }] }] },
  }, SOURCE_POLICIES);
  const saved = prepared.config.block_rules.blocks[0].conditions[0] as Record<string, any>;
  assert.deepEqual(prepared.issues, []);
  assert.equal(saved.resolved_operands.left.period, 21);
  assert.equal(saved.resolved_operands.right.period, 50);
});

test("comparison Block Rule condition receives an independently resolved identity per operand", () => {
  const prepared = prepareProfileBlockRuleIdentities({
    default_timeframe: "5m",
    block_rules: {
      blocks: [{
        id: "block-cmp", name: "EMA cross", enabled: true, logic: "AND",
        conditions: [{
          id: "cond-cmp", type: "comparison", left: "price",
          operator: "<", right: "ema50",
        }],
      }],
    },
  }, SOURCE_POLICIES);

  assert.deepEqual(prepared.issues, []);
  const condition = prepared.config.block_rules.blocks[0].conditions[0] as Record<string, any>;
  assert.equal(condition.source, "ohlcv");
  assert.equal(condition.timeframe, "5m");
  assert.deepEqual(condition.resolved_operands.left, {
    indicator: "price", source: "ohlcv", source_provider: "gate.io",
    provider_policy_id: "spot_gate_closed_ohlcv_v1", max_age_seconds: 360,
    timeframe: "5m", candle_policy: "CLOSED_ONLY",
  });
});

test("adding new blocks to a legacy L3 profile does not require identity for the untouched blocks", () => {
  // Reproduces the production failure: an L3 profile whose existing blocks
  // predate the source contract (no identity fields at all) gets two brand
  // new blocks appended by a JSON round trip. Only the new blocks' new
  // conditions should receive materialized identity; the untouched legacy
  // ones must stay exactly as they are so the backend's non-regression
  // check (positional for block_rules) still recognizes them as unchanged.
  const legacyBlock = (name: string, indicator: string) => ({
    name, enabled: true, logic: "AND",
    conditions: [{ type: "threshold", indicator, operator: ">=", value: 1 }],
  });
  const currentConfig = {
    default_timeframe: "5m",
    block_rules: {
      blocks: [
        legacyBlock("Spread Guard", "spread_pct"),
        legacyBlock("Volume Guard", "macd_histogram"),
      ],
    },
  };
  const candidate = {
    ...currentConfig,
    block_rules: {
      blocks: [
        ...currentConfig.block_rules.blocks,
        {
          name: "MACD Momentum Decay", enabled: true, logic: "AND",
          conditions: [
            { type: "threshold", indicator: "macd_histogram", operator: ">", value: 0, period: 12 },
            { type: "threshold", indicator: "macd_hist_slope_3", operator: "<", value: 0 },
          ],
        },
      ],
    },
  };

  const prepared = prepareProfileBlockRuleIdentities(
    candidate,
    { ohlcv: SOURCE_POLICIES.ohlcv },
    currentConfig,
  );

  assert.deepEqual(prepared.issues, []);
  // Untouched legacy blocks keep zero identity fields.
  assert.equal("source" in prepared.config.block_rules.blocks[0].conditions[0], false);
  assert.equal("source" in prepared.config.block_rules.blocks[1].conditions[0], false);
  // The brand-new block's conditions are fully identified.
  const newBlockConditions = prepared.config.block_rules.blocks[2].conditions as Record<string, any>[];
  assert.equal(newBlockConditions[0].source, "ohlcv");
  assert.equal(newBlockConditions[0].source_provider, "gate.io");
  assert.equal(newBlockConditions[1].source, "ohlcv");
});

test("a newly added Block Rule condition still fails closed without a configured policy", () => {
  const prepared = prepareProfileBlockRuleIdentities({
    default_timeframe: "5m",
    block_rules: {
      blocks: [{
        name: "New guard", enabled: true, logic: "AND",
        conditions: [{ type: "threshold", indicator: "rsi", operator: ">", value: 50, required: true }],
      }],
    },
  }, {}, { block_rules: { blocks: [] } });

  assert.deepEqual(prepared.issues, [
    "block_rules.blocks[0].conditions[0].source_provider",
    "block_rules.blocks[0].conditions[0].provider_policy_id",
    "block_rules.blocks[0].conditions[0].max_age_seconds",
    "block_rules.blocks[0].conditions[0].candle_policy",
  ]);
});

test("reproduces the live L3_HIGH_VOLUME_PUMP_CHASE_V1 production fix with the real governed policy", () => {
  // Values queried read-only from the live spot_engine config
  // (scanner.multilayer_contract.layers.L3), 2026-09-10.
  const spotEngine = {
    scanner: {
      multilayer_contract: {
        layers: {
          L3: {
            default_timeframe: "5m",
            validity_margin_seconds_by_group: { structural: 717, microstructure: 741 },
            source_policies: {
              ohlcv: {
                allowed_source_providers: ["gate.io"],
                provider_policy_id: "spot_gate_closed_ohlcv_v1",
                timeframe: "5m",
                candle_policy: "CLOSED_ONLY",
              },
            },
          },
        },
      },
    },
  };
  const policies = profileSourcePoliciesForEditor(spotEngine, "STANDARD", "acquisition_queue");

  const currentConfig = {
    default_timeframe: "5m",
    block_rules: {
      blocks: [{
        name: "existing legacy block", enabled: true, logic: "AND",
        conditions: [{ type: "threshold", indicator: "orderbook_depth_usdt", operator: ">=", value: 1 }],
      }],
    },
  };
  const candidate = {
    ...currentConfig,
    block_rules: {
      blocks: [
        ...currentConfig.block_rules.blocks,
        {
          name: "MACD Momentum Decay", enabled: true, logic: "AND", timeframe: "5m",
          conditions: [
            { type: "threshold", indicator: "macd_histogram", operator: ">", value: 0, period: 12 },
            { type: "threshold", indicator: "macd_hist_slope_3", operator: "<", value: 0 },
          ],
        },
        {
          name: "Extensao EMA21 VWAP com perda de velocidade", enabled: true, logic: "AND", timeframe: "5m",
          conditions: [
            { type: "threshold", indicator: "ema21_distance_pct", operator: ">", value: 1.5 },
            { type: "threshold", indicator: "vwap_distance_pct", operator: ">", value: 2.0 },
          ],
        },
      ],
    },
  };

  const prepared = prepareProfileBlockRuleIdentities(candidate, policies, currentConfig);

  assert.deepEqual(prepared.issues, []);
  for (const block of prepared.config.block_rules.blocks.slice(1)) {
    for (const condition of block.conditions as Record<string, any>[]) {
      assert.equal(condition.source, "ohlcv");
      assert.equal(condition.source_provider, "gate.io");
      assert.equal(condition.provider_policy_id, "spot_gate_closed_ohlcv_v1");
      assert.equal(condition.candle_policy, "CLOSED_ONLY");
      assert.equal(condition.max_age_seconds, 717);
    }
  }
});


test("di_trend inherits configured ADX period and preserves true/false and block logic on reopen", () => {
  const policies = withProfileCalculationIdentities(SOURCE_POLICIES, { adx: { period: 17 } });
  for (const wanted of [true, false]) {
    const condition = { id: "di", type: "boolean", indicator: "di_trend", source: "ohlcv", timeframe: "5m", operator: wanted ? "is_true" : "is_false", value: wanted };
    const current = { default_timeframe: "5m", block_rules: { blocks: [{ id: "b", logic: "OR", conditions: [condition] }] } };
    const result = prepareProfileBlockRuleIdentities(current, policies, current);
    assert.deepEqual(result.issues, []);
    const saved = serializeProfileEditorConfig(result.config);
    const reopened = normalizeProfileRuleCondition(saved.block_rules.blocks[0].conditions[0]);
    assert.equal(reopened.period, 17);
    assert.equal(reopened.timeframe, "5m");
    assert.equal(reopened.value, wanted);
    assert.equal(reopened.operator, condition.operator);
    assert.equal(saved.block_rules.blocks[0].logic, "OR");
    assert.equal((condition as Record<string, any>).period, undefined);
  }
  const invalid = { default_timeframe: "5m", block_rules: { blocks: [{conditions: [{indicator: "di_trend", type: "boolean", operator: "is_true", value: true, period: 9}]}]}};
  assert.ok(prepareProfileBlockRuleIdentities(invalid, policies).issues.some(x => x.endsWith("period_incompatible_with_adx")));
  delete (invalid.block_rules.blocks[0].conditions[0] as Record<string, any>).period;
  assert.ok(prepareProfileBlockRuleIdentities(invalid, withProfileCalculationIdentities(SOURCE_POLICIES, {})).issues.some(x => x.endsWith("period")));
});

// The producer catalogue supplies identities; the operator supplies freshness.
test("new liquidity, book and strict RVOL blocks preserve source identity and reopen", () => {
  const policies = withProfileProducerIdentities({
    ...SOURCE_POLICIES,
    decision_context: { allowed_source_providers: ["robust_score", "market_metadata"], provider_policy_id: "spot_decision_context_v1", max_age_seconds: 120 },
    live_order_book: { allowed_source_providers: ["gate"], provider_policy_id: "observed_order_book_v1", snapshot: true, max_age_seconds: 120 },
  }, { indicators: [
    { id: "liquidity_score", profile_identity: { source: "decision_context", source_provider: "robust_score", provider_policy_id: "spot_decision_context_v1" } },
    { id: "orderbook_depth_usdt", profile_identity: { source: "live_order_book", source_provider: "gate", provider_policy_id: "observed_order_book_v1", snapshot: true } },
    { id: "rvol_strict", profile_identity: { source: "ohlcv", period: 27, parameters: { baseline: "previous_candles_excluding_current" } }, calculation: { period: 27, parameters: { baseline: "previous_candles_excluding_current" } } },
  ] });
  const config = { default_timeframe: "5m", block_rules: { blocks: [
    { id: "liquidity", conditions: [{ id: "a", type: "threshold", indicator: "liquidity_score", operator: "<", value: 50 }] },
    { id: "book", conditions: [{ id: "b", type: "threshold", indicator: "orderbook_depth_usdt", operator: "<", value: 20000 }] },
    { id: "rvol", conditions: [{ id: "c", type: "threshold", indicator: "rvol_strict", operator: "<", value: 0.5 }] },
    { id: "psar", conditions: [{ id: "d", type: "threshold", indicator: "psar_trend", operator: "==", value: "bearish" }] },
  ] } };
  const prepared = prepareProfileBlockRuleIdentities(config, policies);
  assert.deepEqual(prepared.issues, []);
  const [liquidity, book, rvol, psar] = prepared.config.block_rules.blocks.map(b => b.conditions[0]) as any[];
  assert.equal(liquidity.source_provider, "robust_score");
  assert.equal(liquidity.max_age_seconds, 120);
  assert.equal(book.source_provider, "gate");
  assert.equal(book.snapshot, true);
  assert.equal(book.timeframe, undefined);
  assert.equal(book.max_age_seconds, 120);
  assert.equal(rvol.period, 27);
  assert.deepEqual(rvol.parameters, { baseline: "previous_candles_excluding_current" });
  assert.equal(rvol.timeframe, "5m");
  assert.equal(psar.value, "bearish");
  assert.deepEqual(prepareProfileBlockRuleIdentities(prepared.config, policies, prepared.config).config, prepared.config);
});
