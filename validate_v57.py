
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5.7
STRICT CHRONOLOGICAL OUT-OF-SAMPLE VALIDATION

Research only.
NO REAL ORDERS.
NO AUTOMATIC SCANNER CHANGES.

Input:
data/evaluation_results.csv

Output:
data/v57_validation_report.json

Method:
- Chronological 70/30 train-test split
- Strategy selection on training data only
- Out-of-sample evaluation on unseen later data
- Bootstrap confidence interval
- Drawdown and losing-streak analysis
- Strict approval gates
"""

import csv
import json
import os
import math
import random

from datetime import datetime, timezone
from collections import Counter


VERSION = "V5.7"

INPUT_FILE = "data/evaluation_results.csv"
OUTPUT_FILE = "data/v57_validation_report.json"

TRAIN_RATIO = 0.70

MIN_TOTAL_SAMPLES = 40
MIN_TRAIN_SAMPLES = 25
MIN_TEST_SAMPLES_FOR_REPORT = 10
MIN_TEST_SAMPLES_FOR_APPROVAL = 30

BOOTSTRAP_ITERATIONS = 5000
BOOTSTRAP_SEED = 20261215

CONFIDENCE_LEVEL = 0.95

STRATEGIES = ("A", "B", "C")

OUTCOME_MAP = {
    "TP3": {
        "A": 1.75,
        "B": 2.00,
        "C": 3.00
    },
    "SL_AFTER_TP2": {
        "A": 0.75,
        "B": 0.50,
        "C": -1.00
    },
    "SL_AFTER_TP1": {
        "A": 0.00,
        "B": 0.50,
        "C": -1.00
    },
    "SL": {
        "A": -1.00,
        "B": -1.00,
        "C": -1.00
    }
}


def parse_time(value):
    value = str(value or "").strip()

    if not value:
        raise ValueError("Missing created_at timestamp.")

    if value.endswith("Z"):
        value = value[:-1] + "+00:00"

    result = datetime.fromisoformat(value)

    if result.tzinfo is None:
        raise ValueError(
            "Timestamp has no timezone: " + value
        )

    return result.astimezone(timezone.utc)


def safe_float(value):
    try:
        result = float(value)

        if not math.isfinite(result):
            raise ValueError("Non-finite numeric value")

        return result

    except (TypeError, ValueError):
        raise ValueError(
            "Invalid numeric value: " + str(value)
        )


def load_records():
    if not os.path.exists(INPUT_FILE):
        raise FileNotFoundError(INPUT_FILE)

    records = []
    seen = set()
    skipped = Counter()

    required = {
        "signal_id",
        "created_at",
        "side",
        "score",
        "volume_ratio",
        "outcome"
    }

    with open(
        INPUT_FILE,
        "r",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        reader = csv.DictReader(file)

        missing = required - set(reader.fieldnames or [])

        if missing:
            raise ValueError(
                "Missing columns: "
                + ", ".join(sorted(missing))
            )

        for row in reader:

            signal_id = str(
                row.get("signal_id", "")
            ).strip()

            if not signal_id:
                skipped["missing_id"] += 1
                continue

            if signal_id in seen:
                skipped["duplicate_id"] += 1
                continue

            seen.add(signal_id)

            outcome = str(
                row.get("outcome", "")
            ).strip().upper()

            if outcome not in OUTCOME_MAP:
                skipped["unresolved_or_unsupported"] += 1
                continue

            try:
                created_at = parse_time(
                    row.get("created_at")
                )

                score = safe_float(row.get("score"))
                volume = safe_float(
                    row.get("volume_ratio")
                )

            except ValueError as error:
                raise ValueError(
                    f"Invalid row {signal_id}: {error}"
                )

            records.append({
                "signal_id": signal_id,
                "created_at": created_at.isoformat(),
                "timestamp": created_at.timestamp(),
                "side": str(
                    row.get("side", "UNKNOWN")
                ).strip().upper(),
                "score": score,
                "volume_ratio": volume,
                "outcome": outcome,
                "r": dict(OUTCOME_MAP[outcome])
            })

    records.sort(
        key=lambda item: (
            item["timestamp"],
            item["signal_id"]
        )
    )

    return records, dict(skipped)


def mean(values):
    if not values:
        return None

    return sum(values) / len(values)


def percentile(values, percentile_value):
    if not values:
        return None

    ordered = sorted(values)

    position = (
        len(ordered) - 1
    ) * percentile_value

    lower = int(math.floor(position))
    upper = int(math.ceil(position))

    if lower == upper:
        return ordered[lower]

    weight = position - lower

    return (
        ordered[lower] * (1 - weight)
        + ordered[upper] * weight
    )


def bootstrap_ci(values):
    if len(values) < 2:
        return {
            "lower": None,
            "upper": None,
            "iterations": 0
        }

    rng = random.Random(BOOTSTRAP_SEED)

    samples = []
    size = len(values)

    for _ in range(BOOTSTRAP_ITERATIONS):

        draw = [
            values[rng.randrange(size)]
            for _ in range(size)
        ]

        samples.append(mean(draw))

    alpha = 1 - CONFIDENCE_LEVEL

    return {
        "lower": round(
            percentile(samples, alpha / 2), 4
        ),
        "upper": round(
            percentile(samples, 1 - alpha / 2), 4
        ),
        "iterations": BOOTSTRAP_ITERATIONS,
        "confidence_level": CONFIDENCE_LEVEL
    }


def calculate_drawdown(values):
    equity = 0.0
    peak = 0.0
    maximum_drawdown = 0.0

    for value in values:

        equity += value
        peak = max(peak, equity)

        drawdown = peak - equity

        maximum_drawdown = max(
            maximum_drawdown,
            drawdown
        )

    return round(maximum_drawdown, 4)


def maximum_losing_streak(values):
    current = 0
    maximum = 0

    for value in values:

        if value < 0:
            current += 1
            maximum = max(maximum, current)
        else:
            current = 0

    return maximum


def profit_factor(values):
    gross_profit = sum(
        value for value in values if value > 0
    )

    gross_loss = abs(sum(
        value for value in values if value < 0
    ))

    if gross_loss == 0:
        if gross_profit > 0:
            return None

        return 0.0

    return round(gross_profit / gross_loss, 4)


def metrics(values):

    if not values:
        return {
            "sample_size": 0,
            "average_r": None,
            "total_r": 0,
            "positive_count": 0,
            "negative_count": 0,
            "breakeven_count": 0,
            "positive_rate_pct": None,
            "profit_factor": None,
            "max_drawdown_r": None,
            "max_losing_streak": 0,
            "bootstrap_95_ci": {
                "lower": None,
                "upper": None,
                "iterations": 0
            }
        }

    positive = sum(
        1 for value in values if value > 0
    )

    negative = sum(
        1 for value in values if value < 0
    )

    breakeven = sum(
        1 for value in values if value == 0
    )

    return {
        "sample_size": len(values),

        "average_r": round(
            mean(values), 4
        ),

        "total_r": round(
            sum(values), 4
        ),

        "positive_count": positive,
        "negative_count": negative,
        "breakeven_count": breakeven,

        "positive_rate_pct": round(
            positive / len(values) * 100, 2
        ),

        "profit_factor": profit_factor(values),

        "max_drawdown_r": calculate_drawdown(
            values
        ),

        "max_losing_streak": maximum_losing_streak(
            values
        ),

        "bootstrap_95_ci": bootstrap_ci(values)
    }


def select_strategy(training_records):

    averages = {}

    for strategy in STRATEGIES:

        values = [
            item["r"][strategy]
            for item in training_records
        ]

        averages[strategy] = mean(values)

    selected = max(
        STRATEGIES,
        key=lambda strategy: averages[strategy]
    )

    return selected, {
        key: round(value, 4)
        for key, value in averages.items()
    }


def test_segments(values):
    if not values:
        return []

    segments = []

    for index in range(3):

        start = index * len(values) // 3
        end = (index + 1) * len(values) // 3

        part = values[start:end]

        if not part:
            continue

        segments.append({
            "segment": index + 1,
            "sample_size": len(part),
            "average_r": round(mean(part), 4),
            "positive_average": mean(part) > 0
        })

    return segments


def main():

    records, skipped = load_records()

    total = len(records)

    if total < MIN_TOTAL_SAMPLES:
        raise ValueError(
            f"Only {total} resolved samples. "
            f"At least {MIN_TOTAL_SAMPLES} are required."
        )

    split_index = int(total * TRAIN_RATIO)

    training = records[:split_index]
    testing = records[split_index:]

    if len(training) < MIN_TRAIN_SAMPLES:
        raise ValueError(
            "Insufficient training samples."
        )

    if len(testing) < MIN_TEST_SAMPLES_FOR_REPORT:
        raise ValueError(
            "Insufficient chronological test samples."
        )

    selected, training_averages = select_strategy(
        training
    )

    test_values = [
        item["r"][selected]
        for item in testing
    ]

    test_metrics = metrics(test_values)

    all_test_strategies = {}

    for strategy in STRATEGIES:

        values = [
            item["r"][strategy]
            for item in testing
        ]

        all_test_strategies[strategy] = metrics(
            values
        )

    segments = test_segments(test_values)

    positive_segments = sum(
        1 for segment in segments
        if segment["positive_average"]
    )

    ci_lower = test_metrics[
        "bootstrap_95_ci"
    ]["lower"]

    approval_checks = {
        "minimum_test_sample_30": (
            len(testing) >= MIN_TEST_SAMPLES_FOR_APPROVAL
        ),

        "positive_test_average": (
            test_metrics["average_r"] is not None
            and test_metrics["average_r"] > 0
        ),

        "positive_confidence_lower_bound": (
            ci_lower is not None
            and ci_lower > 0
        ),

        "positive_in_at_least_two_time_segments": (
            positive_segments >= 2
        )
    }

    approved = all(approval_checks.values())

    if approved:
        status = "OUT_OF_SAMPLE_VALIDATION_PASSED"
        decision = (
            "Research validation passed. "
            "This does not authorize live trading."
        )

    elif len(testing) < MIN_TEST_SAMPLES_FOR_APPROVAL:
        status = "INSUFFICIENT_OUT_OF_SAMPLE_DATA"
        decision = (
            "Not enough unseen samples for approval."
        )

    else:
        status = "NOT_VALIDATED"
        decision = (
            "One or more strict validation checks failed."
        )

    outcome_counts = dict(
        Counter(item["outcome"] for item in records)
    )

    report = {

        "version": VERSION,

        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "mode": "STRICT_CHRONOLOGICAL_OUT_OF_SAMPLE",

        "input_file": INPUT_FILE,
        "output_file": OUTPUT_FILE,

        "safety": {
            "real_orders_enabled": False,
            "automatic_parameter_changes": False,
            "scanner_changes_authorized": False,
            "live_trading_authorized": False
        },

        "data_summary": {
            "resolved_samples": total,
            "training_samples": len(training),
            "unseen_test_samples": len(testing),
            "training_ratio": TRAIN_RATIO,
            "test_ratio": round(
                len(testing) / total, 4
            ),
            "skipped_rows": skipped,
            "outcome_counts": outcome_counts,
            "first_signal": records[0]["created_at"],
            "last_signal": records[-1]["created_at"],
            "training_last_signal": training[-1]["created_at"],
            "test_first_signal": testing[0]["created_at"]
        },

        "strategy_selection": {
            "selected_using_training_only": selected,
            "training_average_r": training_averages,
            "selection_rule": (
                "Highest average gross R on training data only."
            )
        },

        "out_of_sample": {
            "selected_strategy": selected,
            "selected_strategy_metrics": test_metrics,
            "all_strategy_metrics": all_test_strategies,
            "chronological_segments": segments,
            "positive_segments": positive_segments
        },

        "approval": {
            "status": status,
            "approved": approved,
            "decision": decision,
            "checks": approval_checks
        },

        "assumptions": {
            "TP1_R": 1.0,
            "TP2_R": 2.0,
            "TP3_R": 3.0,
            "original_SL_R": -1.0,
            "fees_included": False,
            "slippage_included": False,
            "funding_included": False,
            "intrabar_sequence_available": False,
            "strategy_B_breakeven_after_TP1": True
        },

        "limitations": [
            "All returns are hypothetical gross R.",
            "No real order fills are available.",
            "Fees, slippage and funding are excluded.",
            "Exact intrabar execution sequence is unavailable.",
            "Bootstrap confidence intervals do not remove data bias.",
            "Historical performance does not guarantee future results.",
            "A passed research test is not permission for live trading."
        ],

        "learning_status": "ADVISORY_ONLY"
    }

    os.makedirs("data", exist_ok=True)

    with open(
        OUTPUT_FILE,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            report,
            file,
            ensure_ascii=False,
            indent=2
        )

    print("========================================")
    print("MUFFI QUANT V5.7 STRICT VALIDATION")
    print("========================================")

    print("Resolved samples:", total)
    print("Training samples:", len(training))
    print("Unseen test samples:", len(testing))

    print("Selected strategy:", selected)
    print("Training averages:", training_averages)

    print(
        "Out-of-sample average R:",
        test_metrics["average_r"]
    )

    print(
        "95% confidence interval:",
        test_metrics["bootstrap_95_ci"]
    )

    print("Maximum drawdown R:", test_metrics["max_drawdown_r"])
    print("Maximum losing streak:", test_metrics["max_losing_streak"])

    print("VALIDATION STATUS:", status)
    print("APPROVED:", approved)

    print("Report:", OUTPUT_FILE)
    print("No real orders.")
    print("No automatic scanner changes.")

    print("========================================")


if __name__ == "__main__":
    main()
