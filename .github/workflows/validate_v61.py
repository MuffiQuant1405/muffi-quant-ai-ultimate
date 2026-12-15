
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.1 - CHRONOLOGICAL VALIDATOR

Signal-only validation.
No real orders.
No automatic parameter changes.

Important:
Model A/B/C are hypothetical gross-R scenarios.
They are NOT actual trading profit or loss.
"""

import csv
import json
import os
import random

from datetime import datetime, timezone
from collections import Counter

VERSION = "V6.1"

INPUT_FILE = "data/evaluation_results.csv"
OUTPUT_FILE = "data/v61_validation_report.json"

MIN_TOTAL_SAMPLES = 40
MIN_TRAIN_SAMPLES = 25
MIN_TEST_SAMPLES = 30

BOOTSTRAP_ITERATIONS = 3000
RANDOM_SEED = 20261216

VALID_OUTCOMES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2"
}

MODEL_RETURNS = {
    "A": {
        "TP3": 1.75,
        "SL": -1.0,
        "SL_AFTER_TP1": 0.0,
        "SL_AFTER_TP2": 0.75
    },
    "B": {
        "TP3": 2.0,
        "SL": -1.0,
        "SL_AFTER_TP1": 0.5,
        "SL_AFTER_TP2": 0.5
    },
    "C": {
        "TP3": 3.0,
        "SL": -1.0,
        "SL_AFTER_TP1": -1.0,
        "SL_AFTER_TP2": -1.0
    }
}


def parse_time(value):
    if not value:
        return None

    try:
        dt = datetime.fromisoformat(
            str(value).strip().replace("Z", "+00:00")
        )

        if dt.tzinfo is None:
            return None

        return dt.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


def number(value):
    try:
        result = float(value)

        if not (-float("inf") < result < float("inf")):
            return None

        return result

    except (TypeError, ValueError):
        return None


def validate(row):

    signal_id = str(
        row.get("signal_id") or row.get("id") or ""
    ).strip()

    if not signal_id:
        return False, "MISSING_SIGNAL_ID"

    outcome = str(
        row.get("outcome", "")
    ).strip().upper()

    if outcome not in VALID_OUTCOMES:
        return False, "NOT_FINAL_OUTCOME"

    if str(
        row.get("outcome_data_status", "")
    ).strip().upper() != "OK":
        return False, "OUTCOME_NOT_CONFIRMED"

    outcome_ts = number(
        row.get("outcome_candle_ts")
    )

    if outcome_ts is None or outcome_ts <= 0:
        return False, "MISSING_OUTCOME_CANDLE"

    confirmed = parse_time(
        row.get("outcome_confirmed_at")
    )

    created = parse_time(
        row.get("created_at")
    )

    if confirmed is None:
        return False, "INVALID_CONFIRMATION_TIME"

    if created is None:
        return False, "INVALID_CREATED_AT"

    if confirmed < created:
        return False, "OUTCOME_BEFORE_SIGNAL"

    side = str(
        row.get("side", "")
    ).strip().upper()

    if side not in ("LONG", "SHORT"):
        return False, "INVALID_SIDE"

    entry = number(row.get("entry"))

    stop = number(
        row.get("stop_loss") or row.get("sl")
    )

    if (
        entry is None
        or stop is None
        or entry <= 0
        or stop <= 0
    ):
        return False, "INVALID_PRICES"

    if side == "LONG" and stop >= entry:
        return False, "INVALID_LONG_STOP"

    if side == "SHORT" and stop <= entry:
        return False, "INVALID_SHORT_STOP"

    score = number(row.get("score"))

    if score is None or not 0 <= score <= 100:
        return False, "INVALID_SCORE"

    if int(outcome_ts) % 300 != 0:
        return False, "CANDLE_NOT_ALIGNED"

    if abs(
        confirmed.timestamp() - outcome_ts
    ) > 600:
        return False, "CONFIRMATION_TIME_MISMATCH"

    return True, "OK"


def load_records():

    if not os.path.exists(INPUT_FILE):
        raise FileNotFoundError(
            f"Missing input file: {INPUT_FILE}"
        )

    accepted = []
    rejected = Counter()
    seen = {}

    with open(
        INPUT_FILE,
        "r",
        newline="",
        encoding="utf-8-sig"
    ) as file:

        reader = csv.DictReader(file)

        for row in reader:

            signal_id = str(
                row.get("signal_id") or row.get("id") or ""
            ).strip()

            valid, reason = validate(row)

            if not valid:
                rejected[reason] += 1
                continue

            outcome = row["outcome"].strip().upper()

            if signal_id in seen:

                if seen[signal_id] == outcome:
                    rejected["DUPLICATE"] += 1
                else:
                    rejected["CONFLICTING_DUPLICATE"] += 1

                continue

            seen[signal_id] = outcome

            row["_created"] = parse_time(
                row["created_at"]
            )

            row["_outcome"] = outcome
            row["_id"] = signal_id

            accepted.append(row)

    accepted.sort(
        key=lambda item: (
            item["_created"],
            item["_id"]
        )
    )

    return accepted, dict(rejected)


def chronological_split(records):

    if len(records) < 2:
        return records, []

    cut = int(len(records) * 0.70)

    while (
        0 < cut < len(records)
        and records[cut]["_created"]
        == records[cut - 1]["_created"]
    ):
        cut += 1

    if cut >= len(records):
        cut = int(len(records) * 0.70)

        while (
            cut > 0
            and records[cut]["_created"]
            == records[cut - 1]["_created"]
        ):
            cut -= 1

    return records[:cut], records[cut:]


def bootstrap_confidence_interval(values):

    if not values:
        return None

    rng = random.Random(RANDOM_SEED)
    sample_count = len(values)
    means = []

    for _ in range(BOOTSTRAP_ITERATIONS):

        sampled = [
            values[rng.randrange(sample_count)]
            for _ in range(sample_count)
        ]

        means.append(
            sum(sampled) / sample_count
        )

    means.sort()

    lower_index = int(
        0.025 * len(means)
    )

    upper_index = min(
        int(0.975 * len(means)),
        len(means) - 1
    )

    return {
        "lower": round(means[lower_index], 4),
        "upper": round(means[upper_index], 4)
    }


def calculate_metrics(records, model):

    values = [
        MODEL_RETURNS[model][record["_outcome"]]
        for record in records
    ]

    if not values:
        return {
            "samples": 0,
            "average_r": None,
            "total_r": None,
            "positive": 0,
            "negative": 0,
            "breakeven": 0,
            "positive_rate_pct": None,
            "profit_factor": None,
            "ci_95": None
        }

    gains = sum(
        value for value in values if value > 0
    )

    losses = abs(
        sum(value for value in values if value < 0)
    )

    return {
        "samples": len(values),

        "average_r": round(
            sum(values) / len(values), 4
        ),

        "total_r": round(
            sum(values), 4
        ),

        "positive": sum(
            value > 0 for value in values
        ),

        "negative": sum(
            value < 0 for value in values
        ),

        "breakeven": sum(
            value == 0 for value in values
        ),

        "positive_rate_pct": round(
            100 * sum(value > 0 for value in values)
            / len(values), 2
        ),

        "profit_factor": (
            round(gains / losses, 4)
            if losses else None
        ),

        "ci_95": bootstrap_confidence_interval(values)
    }


def calculate_segments(records, model):

    count = len(records)
    result = []

    for index in range(3):

        part = records[
            index * count // 3:
            (index + 1) * count // 3
        ]

        if not part:
            continue

        values = [
            MODEL_RETURNS[model][record["_outcome"]]
            for record in part
        ]

        result.append({
            "segment": index + 1,
            "samples": len(values),

            "average_r": round(
                sum(values) / len(values), 4
            ),

            "positive": sum(
                value > 0 for value in values
            ),

            "negative": sum(
                value < 0 for value in values
            )
        })

    return result


def main():

    os.makedirs("data", exist_ok=True)

    records, rejected = load_records()

    train, test = chronological_split(records)

    enough_total = len(records) >= MIN_TOTAL_SAMPLES
    enough_train = len(train) >= MIN_TRAIN_SAMPLES
    enough_test = len(test) >= MIN_TEST_SAMPLES

    report = {
        "version": VERSION,

        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "validation_type":
            "CHRONOLOGICAL_OUT_OF_SAMPLE",

        "total_valid_samples": len(records),

        "train_samples": len(train),

        "test_samples": len(test),

        "rejected_records": rejected,

        "outcome_counts": dict(
            Counter(
                record["_outcome"]
                for record in records
            )
        ),

        "models": {},

        "segments": {},

        "checks": {
            "minimum_total_samples": enough_total,
            "minimum_train_samples": enough_train,
            "minimum_test_samples": enough_test
        },

        "approved": False,

        "approval_status":
            "INSUFFICIENT_OUT_OF_SAMPLE_DATA",

        "live_trading_authorized": False,

        "automatic_parameter_changes_authorized": False,

        "limitations": [
            "A/B/C are hypothetical gross-R models, not actual PnL.",
            "Fees, slippage, funding and exchange fills are excluded.",
            "OHLC candles do not reveal intrabar price sequence.",
            "Overlapping signals may not be independent.",
            "No live trading or automatic parameter changes are authorized."
        ]
    }

    if not records:
        report["approval_status"] = "NO_VALIDATED_SAMPLES"

    for model in MODEL_RETURNS:

        train_metrics = calculate_metrics(train, model)
        test_metrics = calculate_metrics(test, model)
        segment_metrics = calculate_segments(test, model)

        positive_segments = sum(
            segment["average_r"] > 0
            for segment in segment_metrics
        )

        confidence = test_metrics["ci_95"]

        lower_bound = (
            confidence["lower"]
            if confidence else None
        )

        checks = {
            "positive_test_average": (
                test_metrics["average_r"] is not None
                and test_metrics["average_r"] > 0
            ),

            "positive_test_ci_lower": (
                lower_bound is not None
                and lower_bound > 0
            ),

            "positive_in_at_least_two_segments": (
                positive_segments >= 2
            )
        }

        approved = (
            enough_total
            and enough_train
            and enough_test
            and all(checks.values())
        )

        report["models"][model] = {
            "train": train_metrics,
            "test": test_metrics,
            "checks": checks,
            "positive_test_segments": positive_segments,
            "approved": approved
        }

        report["segments"][model] = segment_metrics

    approved_models = [
        model
        for model, result in report["models"].items()
        if result["approved"]
    ]

    if approved_models:
        report["approved"] = True
        report["approval_status"] = "RESEARCH_VALIDATION_PASSED"
        report["approved_models"] = approved_models

    elif enough_total and enough_train and enough_test:
        report["approval_status"] = "VALIDATION_FAILED"

    with open(
        OUTPUT_FILE,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            report,
            file,
            indent=2,
            ensure_ascii=False
        )

    print("MUFFI QUANT V6.1 VALIDATION")
    print("Valid:", len(records))
    print("Train:", len(train))
    print("Test:", len(test))
    print("Rejected:", rejected)
    print("Status:", report["approval_status"])

    for model, result in report["models"].items():
        print(
            model,
            "test_avg_R=",
            result["test"]["average_r"],
            "samples=",
            result["test"]["samples"],
            "approved=",
            result["approved"]
        )

    print("Saved:", OUTPUT_FILE)


if __name__ == "__main__":
    main()
