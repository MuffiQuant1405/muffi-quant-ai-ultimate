
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.0
CHRONOLOGICAL VALIDATION ENGINE

Signal-only research.
No real orders.
No automatic strategy selection.
No automatic parameter changes.

Input:
    data/evaluation_results.csv

Output:
    data/v60_validation_report.json

Validation:
    - Strict chronological split
    - Same-timestamp groups stay together
    - Expired and incomplete records excluded
    - Duplicate IDs audited
    - Hypothetical A/B/C gross-R comparison
    - Bootstrap confidence interval
    - Three chronological test segments
    - Conservative approval gates
"""

import os
import csv
import json
import math
import random
import logging

from datetime import datetime, timezone
from collections import Counter


# ==================================================
# CONFIG
# ==================================================

INPUT_FILE = "data/evaluation_results.csv"
OUTPUT_FILE = "data/v60_validation_report.json"

VERSION = "V6.0"

TRAIN_RATIO = 0.70

MIN_TOTAL_SAMPLES = 40
MIN_TRAIN_SAMPLES = 25
MIN_TEST_SAMPLES = 30

BOOTSTRAP_ITERATIONS = 3000
BOOTSTRAP_SEED = 14062026

VALID_OUTCOMES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# ==================================================
# HELPERS
# ==================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def read_csv(path):
    if not os.path.exists(path):
        return []

    with open(
        path,
        "r",
        encoding="utf-8-sig",
        newline=""
    ) as f:
        return list(csv.DictReader(f))


def write_json(path, data):
    temp = path + ".tmp"

    with open(temp, "w", encoding="utf-8") as f:
        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
            allow_nan=False
        )

    os.replace(temp, path)


def safe_float(value):
    try:
        if value is None or str(value).strip() == "":
            return None

        result = float(value)

        if not math.isfinite(result):
            return None

        return result

    except (ValueError, TypeError):
        return None


def parse_timestamp(value):

    if not value:
        return None

    try:
        dt = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if dt.tzinfo is None:
            return None

        return dt.timestamp()

    except (ValueError, TypeError):
        return None


def outcome_of(row):
    return str(
        row.get("outcome", "")
    ).strip().upper()


def record_id(row):
    return str(
        row.get("signal_id", "")
    ).strip()


# ==================================================
# HYPOTHETICAL MODEL RETURNS
# ==================================================

def model_returns(outcome):

    if outcome == "TP3":
        return {
            "A": 1.75,
            "B": 2.00,
            "C": 3.00,
        }

    if outcome == "SL_AFTER_TP2":
        return {
            "A": 0.75,
            "B": 0.50,
            "C": -1.00,
        }

    if outcome == "SL_AFTER_TP1":
        return {
            "A": 0.00,
            "B": 0.50,
            "C": -1.00,
        }

    if outcome == "SL":
        return {
            "A": -1.00,
            "B": -1.00,
            "C": -1.00,
        }

    return None


# ==================================================
# RECORD VALIDATION
# ==================================================

def validate_record(row):

    outcome = outcome_of(row)

    if outcome not in VALID_OUTCOMES:
        return False, "UNRESOLVED_OR_UNSUPPORTED_OUTCOME"

    status = str(
        row.get("data_status", "OK")
    ).strip().upper()

    if status != "OK":
        return False, "INCOMPLETE_OR_UNTRUSTED_DATA"

    side = str(
        row.get("side", "")
    ).strip().upper()

    if side not in ("LONG", "SHORT"):
        return False, "INVALID_SIDE"

    timestamp = parse_timestamp(
        row.get("created_at")
    )

    if timestamp is None:
        return False, "INVALID_TIMESTAMP"

    entry = safe_float(row.get("entry"))

    stop = safe_float(
        row.get("stop_loss", row.get("sl"))
    )

    tp1 = safe_float(row.get("tp1"))
    tp2 = safe_float(row.get("tp2"))
    tp3 = safe_float(row.get("tp3"))

    if None in (entry, stop, tp1, tp2, tp3):
        return False, "INVALID_PRICES"

    if min(entry, stop, tp1, tp2, tp3) <= 0:
        return False, "NON_POSITIVE_PRICES"

    if side == "LONG":
        valid_structure = (
            stop < entry < tp1 < tp2 < tp3
        )
    else:
        valid_structure = (
            tp3 < tp2 < tp1 < entry < stop
        )

    if not valid_structure:
        return False, "INVALID_PRICE_STRUCTURE"

    score = safe_float(row.get("score"))

    if score is None or not 0 <= score <= 100:
        return False, "INVALID_SCORE"

    return True, "VALID"


# ==================================================
# DUPLICATE AUDIT
# ==================================================

def load_records(rows):

    valid = []
    rejected = Counter()

    seen = {}

    duplicate_count = 0
    conflicting_duplicates = []

    for row in rows:

        sid = record_id(row)

        if not sid:
            rejected["MISSING_SIGNAL_ID"] += 1
            continue

        outcome = outcome_of(row)

        if sid in seen:

            duplicate_count += 1

            previous_outcome = seen[sid]

            if previous_outcome != outcome:
                conflicting_duplicates.append({
                    "signal_id": sid,
                    "first_outcome": previous_outcome,
                    "duplicate_outcome": outcome,
                })

            rejected["DUPLICATE_ID"] += 1
            continue

        seen[sid] = outcome

        is_valid, reason = validate_record(row)

        if not is_valid:
            rejected[reason] += 1
            continue

        timestamp = parse_timestamp(
            row.get("created_at")
        )

        valid.append({
            "signal_id": sid,
            "timestamp": timestamp,
            "created_at": row.get("created_at"),
            "outcome": outcome,
            "side": str(row.get("side", "")).upper(),
            "returns": model_returns(outcome),
        })

    valid.sort(
        key=lambda x: (
            x["timestamp"],
            x["signal_id"]
        )
    )

    return valid, {
        "rejected": dict(rejected),
        "duplicate_count": duplicate_count,
        "conflicting_duplicates": conflicting_duplicates,
    }


# ==================================================
# CHRONOLOGICAL SPLIT
# ==================================================

def chronological_split(records):

    """
    Keeps every record with the same timestamp
    in the same partition.
    """

    if len(records) < 2:
        return [], []

    target = int(len(records) * TRAIN_RATIO)

    target = max(1, min(target, len(records) - 1))

    boundary_time = records[target]["timestamp"]

    train = [
        row for row in records
        if row["timestamp"] < boundary_time
    ]

    test = [
        row for row in records
        if row["timestamp"] >= boundary_time
    ]

    if not train or not test:
        return [], []

    return train, test


# ==================================================
# METRICS
# ==================================================

def profit_factor(values):

    gains = sum(
        x for x in values if x > 0
    )

    losses = abs(sum(
        x for x in values if x < 0
    ))

    if losses == 0:
        return None if gains > 0 else 0.0

    return round(gains / losses, 4)


def max_drawdown(values):

    equity = 0.0
    peak = 0.0
    maximum = 0.0

    for value in values:

        equity += value
        peak = max(peak, equity)

        maximum = max(
            maximum,
            peak - equity
        )

    return round(maximum, 4)


def max_losing_streak(values):

    current = 0
    maximum = 0

    for value in values:

        if value < 0:
            current += 1
            maximum = max(maximum, current)
        else:
            current = 0

    return maximum


def calculate_metrics(values):

    n = len(values)

    if n == 0:
        return {
            "samples": 0,
            "average_gross_r": None,
            "total_gross_r": None,
            "positive": 0,
            "negative": 0,
            "breakeven": 0,
            "positive_rate_pct": None,
            "profit_factor": None,
            "max_drawdown_r": None,
            "max_losing_streak": None,
        }

    positive = sum(x > 0 for x in values)
    negative = sum(x < 0 for x in values)
    breakeven = sum(x == 0 for x in values)

    return {
        "samples": n,
        "average_gross_r": round(
            sum(values) / n,
            5
        ),
        "total_gross_r": round(
            sum(values),
            5
        ),
        "positive": positive,
        "negative": negative,
        "breakeven": breakeven,
        "positive_rate_pct": round(
            positive / n * 100,
            2
        ),
        "profit_factor": profit_factor(values),
        "max_drawdown_r": max_drawdown(values),
        "max_losing_streak": max_losing_streak(values),
    }


# ==================================================
# BOOTSTRAP CONFIDENCE INTERVAL
# ==================================================

def bootstrap_interval(values):

    n = len(values)

    if n < 2:
        return {
            "lower_95": None,
            "upper_95": None,
            "iterations": 0,
        }

    rng = random.Random(BOOTSTRAP_SEED)

    means = []

    for _ in range(BOOTSTRAP_ITERATIONS):

        sample = [
            values[rng.randrange(n)]
            for _ in range(n)
        ]

        means.append(
            sum(sample) / n
        )

    means.sort()

    lower_index = int(
        0.025 * (len(means) - 1)
    )

    upper_index = int(
        0.975 * (len(means) - 1)
    )

    return {
        "lower_95": round(
            means[lower_index],
            5
        ),
        "upper_95": round(
            means[upper_index],
            5
        ),
        "iterations": BOOTSTRAP_ITERATIONS,
        "method": "I_I_D_BOOTSTRAP",
        "warning": (
            "Does not fully account for temporal dependence "
            "or overlapping signals."
        ),
    }


# ==================================================
# CHRONOLOGICAL SEGMENTS
# ==================================================

def segment_metrics(values):

    if not values:
        return {
            "samples": 0,
            "average_gross_r": None,
        }

    return {
        "samples": len(values),
        "average_gross_r": round(
            sum(values) / len(values),
            5
        ),
    }


def three_segments(values):

    n = len(values)

    if n < 3:
        return {
            "status": "INSUFFICIENT_DATA",
            "segments": [],
            "positive_segments": 0,
        }

    first = n // 3
    second = (2 * n) // 3

    parts = [
        values[:first],
        values[first:second],
        values[second:],
    ]

    results = [
        segment_metrics(part)
        for part in parts
    ]

    positive_count = sum(
        1 for part in results
        if (
            part["average_gross_r"] is not None
            and part["average_gross_r"] > 0
        )
    )

    return {
        "status": "DESCRIPTIVE_ONLY",
        "segments": results,
        "positive_segments": positive_count,
    }


# ==================================================
# MODEL VALIDATION
# ==================================================

def validate_model(model, train, test):

    train_values = [
        row["returns"][model]
        for row in train
    ]

    test_values = [
        row["returns"][model]
        for row in test
    ]

    train_metrics = calculate_metrics(train_values)
    test_metrics = calculate_metrics(test_values)

    confidence = bootstrap_interval(test_values)

    segments = three_segments(test_values)

    checks = {
        "minimum_total_samples": (
            len(train) + len(test)
            >= MIN_TOTAL_SAMPLES
        ),
        "minimum_training_samples": (
            len(train) >= MIN_TRAIN_SAMPLES
        ),
        "minimum_test_samples": (
            len(test) >= MIN_TEST_SAMPLES
        ),
        "positive_test_average": (
            test_metrics["average_gross_r"] is not None
            and test_metrics["average_gross_r"] > 0
        ),
        "positive_confidence_lower_bound": (
            confidence["lower_95"] is not None
            and confidence["lower_95"] > 0
        ),
        "positive_in_at_least_two_segments": (
            segments["positive_segments"] >= 2
        ),
    }

    approved = all(checks.values())

    return {
        "training": train_metrics,
        "out_of_sample_test": test_metrics,
        "bootstrap_confidence_interval": confidence,
        "chronological_test_segments": segments,
        "approval_checks": checks,
        "approved": approved,
        "status": (
            "APPROVAL_GATES_PASSED"
            if approved
            else "NOT_APPROVED"
        ),
    }


# ==================================================
# MAIN
# ==================================================

def main():

    os.makedirs("data", exist_ok=True)

    source_rows = read_csv(INPUT_FILE)

    records, audit = load_records(
        source_rows
    )

    train, test = chronological_split(
        records
    )

    if not train or not test:

        report = {
            "version": VERSION,
            "generated_at": now_iso(),
            "status": "INSUFFICIENT_DATA",
            "total_valid_records": len(records),
            "authorization": {
                "real_orders_enabled": False,
                "automatic_parameter_changes": False,
                "scanner_changes_authorized": False,
            },
            "audit": audit,
        }

        write_json(
            OUTPUT_FILE,
            report
        )

        logging.warning(
            "Not enough data for chronological split."
        )

        return

    model_results = {}

    for model in ("A", "B", "C"):

        model_results[model] = validate_model(
            model,
            train,
            test
        )

    approved_models = [
        model
        for model, result in model_results.items()
        if result["approved"]
    ]

    if approved_models:
        overall_status = "VALIDATION_GATES_PASSED"
    else:
        overall_status = "INSUFFICIENT_OR_FAILED_VALIDATION"

    report = {
        "version": VERSION,
        "generated_at": now_iso(),

        "mode": "HYPOTHETICAL_CHRONOLOGICAL_VALIDATION",

        "status": overall_status,

        "dataset": {
            "source": INPUT_FILE,
            "input_records": len(source_rows),
            "valid_records": len(records),
            "training_records": len(train),
            "test_records": len(test),
            "training_ratio": TRAIN_RATIO,
            "training_start": (
                train[0]["created_at"]
                if train else None
            ),
            "training_end": (
                train[-1]["created_at"]
                if train else None
            ),
            "test_start": (
                test[0]["created_at"]
                if test else None
            ),
            "test_end": (
                test[-1]["created_at"]
                if test else None
            ),
            "same_timestamp_groups_kept_together": True,
        },

        "minimum_requirements": {
            "total_samples": MIN_TOTAL_SAMPLES,
            "training_samples": MIN_TRAIN_SAMPLES,
            "test_samples": MIN_TEST_SAMPLES,
        },

        "audit": audit,

        "models": model_results,

        "approved_models": approved_models,

        "authorization": {
            "real_orders_enabled": False,
            "automatic_strategy_selection": False,
            "automatic_parameter_changes": False,
            "scanner_changes_authorized": False,
            "live_trading_approved": False,
        },

        "limitations": [
            "All returns are hypothetical gross R estimates.",
            "No actual exchange fills are available.",
            "Fees, slippage and funding are excluded.",
            "Model B assumes breakeven protection after TP1.",
            "Intrabar execution order is unknown.",
            "Bootstrap assumes independent observations.",
            "Overlapping signals may create dependence.",
            "A passing result is not proof of future profitability.",
            "This validator does not authorize live trading.",
        ],
    }

    write_json(
        OUTPUT_FILE,
        report
    )

    logging.info(
        "MUFFI QUANT V6.0 validation completed"
    )

    logging.info(
        "Valid records: %s",
        len(records)
    )

    logging.info(
        "Training: %s | Test: %s",
        len(train),
        len(test)
    )

    logging.info(
        "Status: %s",
        overall_status
    )

    logging.info(
        "Approved models: %s",
        approved_models
    )


if __name__ == "__main__":
    main()
