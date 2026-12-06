"""Purged chronological neighbor forecasts, separate sigmoid calibration and held-out gates."""

import numpy as np
from sklearn.linear_model import LogisticRegression
from .similarity import fit_scaler, predict
from app.services.profile_runtime_config import canonical_hash


def sigmoid(x):
    return 1 / (1 + np.exp(-np.clip(x, -700, 700)))


def logit(p):
    # Floating point guard, not a strategy threshold.
    eps = np.finfo(float).eps
    return np.log(np.clip(p, eps, 1 - eps) / (1 - np.clip(p, eps, 1 - eps)))


def metrics(y, p, baseline, bins):
    y = np.asarray(y)
    p = np.asarray(p)
    baseline = np.asarray(baseline)
    groups = np.minimum((p * bins).astype(int), bins - 1)
    reliability = [
        dict(
            bin=k,
            n=int(np.sum(groups == k)),
            predicted=float(np.mean(p[groups == k])),
            observed=float(np.mean(y[groups == k])),
        )
        for k in range(bins)
        if np.any(groups == k)
    ]
    eps = np.finfo(float).eps
    p = np.clip(p, eps, 1 - eps)
    return dict(
        n=len(y),
        successes=int(np.sum(y)),
        brier=float(np.mean((p - y) ** 2)),
        baseline_brier=float(np.mean((baseline - y) ** 2)),
        log_loss=float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))),
        calibration_error=float(
            sum(r["n"] * abs(r["predicted"] - r["observed"]) for r in reliability)
            / len(y)
        ),
        reliability=reliability,
    )


def block_indices(n, size, rng):
    starts = rng.integers(0, n, size=int(np.ceil(n / size)))
    return np.concatenate([(np.arange(s, s + size) % n) for s in starts])[:n]


def _fit(x, y, policy):
    if min(sum(y), len(y) - sum(y)) < policy.min_class_events:
        return None
    model = LogisticRegression(
        C=policy.calibration_regularization, random_state=policy.seed
    )
    model.fit(logit(np.asarray(x)).reshape(-1, 1), y)
    return [float(model.intercept_[0]), float(model.coef_[0, 0])]


def technical_baseline(query, training, config):
    """Predeclared simple baseline: empirical rate in the same closed MTF regime."""
    base = sum(e["outcome"]["success"] for e in training) / len(training)
    same = [e for e in training if e["blocks"]["context"] == query["blocks"]["context"]]
    return (
        sum(e["outcome"]["success"] for e in same)
        + config.baseline_prior_strength * base
    ) / (len(same) + config.baseline_prior_strength)


def train(index, study, duration, now):
    policy = study.validation
    empty = dict(
        status="UNCALIBRATED",
        probability=None,
        reasons=["VALIDATION_POLICY_REQUIRED"],
        operational_effect=False,
    )
    if not policy or not study.outcome:
        return empty
    all_entries = [
        e
        for e in index["entries"]
        if e.get("blocks") and e.get("outcome", {}).get("success") is not None
    ]
    entries = []
    for e in sorted(all_entries, key=lambda x: x["start"]):
        if not entries or e["start"] >= entries[-1]["outcome"]["end"]:
            entries.append(e)
    required = (
        policy.min_train + policy.min_calibration + policy.min_test * policy.min_folds
    )
    if len(entries) < required:
        return {
            **empty,
            "status": "INSUFFICIENT_SAMPLE",
            "reasons": ["TEMPORALLY_INDEPENDENT_EVENTS_REQUIRED"],
            "available_events": len(entries),
            "required_events": required,
        }
    folds = []
    last = None
    embargo = policy.embargo_candles * duration
    for test_end in range(
        policy.min_train + policy.min_calibration + policy.min_test,
        len(entries) + 1,
        policy.min_test,
    ):
        # Each fold calibrates anew on an earlier block; final held-out outcomes never fit the artifact.
        test = entries[test_end - policy.min_test : test_end]
        before = [
            e
            for e in entries[: test_end - policy.min_test]
            if e["outcome"]["end"] + embargo <= test[0]["start"]
        ]
        if len(before) < policy.min_train + policy.min_calibration:
            continue
        calibration = before[-policy.min_calibration :]
        training = [
            e
            for e in before[: -policy.min_calibration]
            if e["outcome"]["end"] + embargo <= calibration[0]["start"]
        ]
        if len(training) < policy.min_train:
            continue
        scaler = fit_scaler(training)

        def forecasts(group):
            values = []
            for e in group:
                p, b, n = predict(e, training, scaler, study.similarity)
                if p is not None and n >= policy.min_effective_neighbors:
                    values.append((e, p, b))
            return values

        cal = forecasts(calibration)
        tests = forecasts(test)
        if len(cal) < policy.min_calibration or len(tests) < policy.min_test:
            continue
        x = [r[1] for r in cal]
        y = [r[0]["outcome"]["success"] for r in cal]
        coeff = _fit(x, y, policy)
        if coeff is None:
            continue
        probabilities = sigmoid(
            coeff[0] + coeff[1] * logit(np.array([r[1] for r in tests]))
        )
        targets = np.array([r[0]["outcome"]["success"] for r in tests])
        base = np.array([r[2] for r in tests])
        technical = np.array(
            [technical_baseline(r[0], training, study.similarity) for r in tests]
        )
        report = metrics(targets, probabilities, base, policy.calibration_bins)
        report["technical_brier"] = float(np.mean((technical - targets) ** 2))
        # Diagnostic ablation only; never select/tune features on these held-out labels.
        ablations = {}
        for omitted in study.similarity.weights:
            weights = {**study.similarity.weights, omitted: 0}
            if not sum(weights.values()):
                continue
            variant = study.similarity.model_copy(update={"weights": weights})
            cx = [predict(r[0], training, scaler, variant)[0] for r in cal]
            tx = [predict(r[0], training, scaler, variant)[0] for r in tests]
            if any(p is None for p in cx + tx):
                ablations[omitted] = {"status": "INSUFFICIENT_NEIGHBORS"}
                continue
            coef = _fit(cx, y, policy)
            if coef is None:
                continue
            predicted = sigmoid(coef[0] + coef[1] * logit(np.array(tx)))
            ablations[omitted] = metrics(
                targets, predicted, base, policy.calibration_bins
            )
        report["ablations"] = ablations
        regimes = {}
        for regime in sorted({tuple(r[0]["blocks"]["context"]) for r in tests}):
            ids = [
                i
                for i, r in enumerate(tests)
                if tuple(r[0]["blocks"]["context"]) == regime
            ]
            regimes[str(regime)] = metrics(
                targets[ids], probabilities[ids], base[ids], policy.calibration_bins
            )
        report["regimes"] = regimes
        report.update(
            train_end=training[-1]["outcome"]["end"],
            calibration_start=calibration[0]["start"],
            calibration_end=calibration[-1]["outcome"]["end"],
            test_start=test[0]["start"],
            test_end=test[-1]["outcome"]["end"],
            coverage=len(tests) / len(test),
            calibration_n=len(cal),
        )
        rng = np.random.default_rng(policy.seed)
        improvements = []
        technical_improvements = []
        for _ in range(policy.bootstrap_replicates):
            ids = block_indices(len(tests), policy.bootstrap_block_events, rng)
            improvements.append(
                float(
                    np.mean(
                        (base[ids] - targets[ids]) ** 2
                        - (probabilities[ids] - targets[ids]) ** 2
                    )
                )
            )
            technical_improvements.append(
                float(
                    np.mean(
                        (technical[ids] - targets[ids]) ** 2
                        - (probabilities[ids] - targets[ids]) ** 2
                    )
                )
            )
        alpha = (1 - policy.confidence_level) / 2
        report["improvement_interval"] = np.quantile(
            improvements, [alpha, 1 - alpha]
        ).tolist()
        report["technical_improvement_interval"] = np.quantile(
            technical_improvements, [alpha, 1 - alpha]
        ).tolist()
        folds.append(report)
        last = dict(coefficients=coeff, scaler=scaler, training=training, cal=cal)
    reasons = []
    if len(folds) < policy.min_folds:
        reasons.append("INSUFFICIENT_WALK_FORWARD_FOLDS")
    for f in folds:
        if min(f["successes"], f["n"] - f["successes"]) < policy.min_class_events:
            reasons.append("INSUFFICIENT_TEST_CLASSES")
        if f["brier"] > policy.max_brier:
            reasons.append("BRIER_LIMIT")
        if f["log_loss"] > policy.max_log_loss:
            reasons.append("LOG_LOSS_LIMIT")
        if f["calibration_error"] > policy.max_calibration_error:
            reasons.append("CALIBRATION_ERROR_LIMIT")
        if f["coverage"] < policy.min_coverage:
            reasons.append("COVERAGE_LIMIT")
        if f["improvement_interval"][0] <= policy.min_brier_improvement:
            reasons.append("BASELINE_IMPROVEMENT_UNPROVEN")
        if f["technical_improvement_interval"][0] <= policy.min_brier_improvement:
            reasons.append("TECHNICAL_BASELINE_IMPROVEMENT_UNPROVEN")
    outcomes = [
        e.get("outcome", {})
        for e in index["entries"]
        if e.get("outcome", {}).get("end", now + 1) <= now
    ]
    if (
        not outcomes
        or sum(o.get("state") == "INCOMPLETE" for o in outcomes) / len(outcomes)
        > policy.max_incomplete_fraction
    ):
        reasons.append("INCOMPLETE_COVERAGE")
    if (
        outcomes
        and sum(o.get("state") == "AMBIGUOUS" for o in outcomes) / len(outcomes)
        > policy.max_ambiguity_fraction
    ):
        reasons.append("AMBIGUITY_LIMIT")
    validated_regimes = []
    if folds:
        for regime, report in folds[-1]["regimes"].items():
            if (
                report["n"] >= policy.min_test
                and min(report["successes"], report["n"] - report["successes"])
                >= policy.min_class_events
                and report["brier"] <= policy.max_brier
                and report["log_loss"] <= policy.max_log_loss
                and report["calibration_error"] <= policy.max_calibration_error
            ):
                validated_regimes.append(regime)
    if not validated_regimes:
        reasons.append("NO_VALIDATED_REGIMES")
    artifact = dict(
        validated_regimes=validated_regimes,
        status="REJECTED" if reasons else "APPROVED",
        probability=None,
        reasons=sorted(set(reasons)),
        folds=folds,
        policy=policy.model_dump(),
        study_hash=canonical_hash(study.model_dump()),
        data_hash=index["data_hash"],
        trained_at=now,
        operational_effect=False,
    )
    if last:
        rng = np.random.default_rng(policy.seed)
        coeffs = []
        cal = last.pop("cal")
        x = np.array([r[1] for r in cal])
        y = np.array([r[0]["outcome"]["success"] for r in cal])
        for _ in range(policy.bootstrap_replicates):
            ids = block_indices(len(cal), policy.bootstrap_block_events, rng)
            coef = _fit(x[ids], y[ids], policy)
            if coef:
                coeffs.append(coef)
        artifact.update(
            last, bootstrap_coefficients=coeffs, validation_end=folds[-1]["test_end"]
        )
        if len(coeffs) < policy.bootstrap_replicates:
            artifact.update(
                status="REJECTED",
                reasons=sorted(
                    set(artifact["reasons"] + ["BOOTSTRAP_CLASS_INSTABILITY"])
                ),
            )
    return artifact


def estimate(query, artifact, study, now):
    result = dict(
        status="UNCALIBRATED",
        probability=None,
        uncertainty=None,
        reasons=["APPROVED_MODEL_REQUIRED"],
    )
    if artifact and artifact.get("status") != "APPROVED":
        return {
            **result,
            "status": artifact.get("status", "UNCALIBRATED"),
            "reasons": artifact.get("reasons", result["reasons"]),
        }
    if (
        not artifact
        or artifact.get("status") != "APPROVED"
        or not query
        or not query.get("blocks")
    ):
        return result
    policy = study.validation
    if not policy or artifact["study_hash"] != canonical_hash(study.model_dump()):
        return {**result, "reasons": ["STUDY_CHANGED"]}
    if (
        now < artifact["trained_at"]
        or now - artifact["trained_at"] > policy.max_model_age_days * 86400
        or query["start"] <= artifact["validation_end"]
    ):
        return {**result, "status": "EXPIRED", "reasons": ["MODEL_NOT_VALID_AT_CUTOFF"]}
    if str(tuple(query["blocks"]["context"])) not in artifact.get(
        "validated_regimes", []
    ):
        return {
            **result,
            "status": "OUT_OF_DISTRIBUTION",
            "reasons": ["REGIME_NOT_VALIDATED"],
        }
    for key, value in query["blocks"].items():
        standardized = np.abs(
            (np.asarray(value) - np.asarray(artifact["scaler"][key]["mean"]))
            / np.asarray(artifact["scaler"][key]["scale"])
        )
        if float(np.max(standardized)) > policy.max_standardized_shift:
            return {
                **result,
                "status": "OUT_OF_DISTRIBUTION",
                "reasons": ["FEATURE_SHIFT:" + key],
            }
    p, base, n = predict(
        query, artifact["training"], artifact["scaler"], study.similarity
    )
    if p is None or n < policy.min_effective_neighbors:
        return {
            **result,
            "status": "INSUFFICIENT_SAMPLE",
            "reasons": ["EFFECTIVE_NEIGHBORS_REQUIRED"],
        }
    a, b = artifact["coefficients"]
    prob = float(sigmoid(a + b * logit(p)))
    samples = [
        float(sigmoid(a + b * logit(p))) for a, b in artifact["bootstrap_coefficients"]
    ]
    alpha = (1 - policy.confidence_level) / 2
    low, high = np.quantile(samples, [alpha, 1 - alpha]).tolist()
    return dict(
        status="READY",
        probability=prob,
        baseline=base,
        effective_n=n,
        reasons=[],
        uncertainty=dict(
            low=low,
            high=high,
            level=policy.confidence_level,
            method="BLOCK_BOOTSTRAP_CALIBRATION_CONDITIONAL_ON_TRAINING_INDEX",
        ),
        ambiguity_policy="CONSERVATIVE_NOT_SUCCESS",
        costs_included=False,
    )


def monitor(artifact, index, study, now):
    """Only post-approval resolved, non-overlapping windows assess live deterioration."""
    if not artifact or artifact.get("status") != "APPROVED" or not study.validation:
        return None
    policy = study.validation
    events = []
    for e in index["entries"]:
        if (
            e["start"] <= max(artifact["trained_at"], artifact["validation_end"])
            or e.get("outcome", {}).get("success") is None
        ):
            continue
        if e["outcome"]["end"] > now:
            continue
        if not events or e["start"] >= events[-1]["outcome"]["end"]:
            events.append(e)
    events = events[-policy.min_test :]
    rows = [(e, estimate(e, artifact, study, e["end"])) for e in events]
    valid = [(e, p) for e, p in rows if p["probability"] is not None]
    if len(valid) < policy.min_test:
        return dict(status="INSUFFICIENT_MATURED_MONITORING_SAMPLE", n=len(valid))
    report = metrics(
        [e["outcome"]["success"] for e, p in valid],
        [p["probability"] for e, p in valid],
        [p["baseline"] for e, p in valid],
        policy.calibration_bins,
    )
    failed = (
        report["brier"] > policy.max_brier
        or report["log_loss"] > policy.max_log_loss
        or report["calibration_error"] > policy.max_calibration_error
    )
    return dict(status="SUSPENDED" if failed else "PASS", **report)
