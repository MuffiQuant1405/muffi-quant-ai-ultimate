
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5.6 - HISTORICAL EXIT MODEL
Signal only - NO REAL ORDERS
"""

import csv
import json
import os
from collections import defaultdict
from datetime import datetime, timezone

INPUT_FILE = "data/evaluation_results.csv"
OUTPUT_FILE = "data/exit_model_analysis.json"

VERSION = "V5.6"

OUTCOME_MAP = {
    "TP3": {"A": 1.75, "B": 2.00, "C": 3.00},
    "SL_AFTER_TP2": {"A": 0.75, "B": 0.50, "C": -1.00},
    "SL_AFTER_TP1": {"A": 0.00, "B": 0.50, "C": -1.00},
    "SL": {"A": -1.00, "B": -1.00, "C": -1.00}
}


def number(value, default=0.0):
    try:
        return float(value) if str(value).strip() else default
    except (ValueError, TypeError):
        return default


def score_band(score):
    if score < 60:
        return "BELOW_60"
    if score < 70:
        return "60_69"
    if score < 80:
        return "70_79"
    if score < 90:
        return "80_89"
    return "90_PLUS"


def volume_band(volume):
    if volume < 0.8:
        return "LOW"
    if volume < 1.5:
        return "NORMAL"
    if volume < 3.0:
        return "HIGH"
    return "VERY_HIGH"


def summarize(values):
    if not values:
        return {
            "sample_size": 0,
            "average_r": None,
            "total_r": 0,
            "positive_count": 0,
            "negative_count": 0,
            "profitable_rate_pct": None
        }

    positive = sum(1 for x in values if x > 0)
    negative = sum(1 for x in values if x < 0)

    return {
        "sample_size": len(values),
        "average_r": round(sum(values) / len(values), 4),
        "total_r": round(sum(values), 4),
        "positive_count": positive,
        "negative_count": negative,
        "profitable_rate_pct": round(
            positive / len(values) * 100, 2
        )
    }


def main():
    if not os.path.exists(INPUT_FILE):
        raise FileNotFoundError(
            f"Input file not found: {INPUT_FILE}"
        )

    records = []
    seen_ids = set()
    skipped = 0

    with open(
        INPUT_FILE, "r", encoding="utf-8-sig", newline=""
    ) as file:
        reader = csv.DictReader(file)

        required = {
            "signal_id", "side", "score",
            "volume_ratio", "outcome"
        }

        missing = required - set(reader.fieldnames or [])

        if missing:
            raise ValueError(
                "Missing CSV columns: " + ", ".join(sorted(missing))
            )

        for row in reader:
            signal_id = str(row.get("signal_id", "")).strip()

            if not signal_id or signal_id in seen_ids:
                skipped += 1
                continue

            seen_ids.add(signal_id)

            outcome = str(
                row.get("outcome", "")
            ).strip().upper()

            if outcome not in OUTCOME_MAP:
                skipped += 1
                continue

            records.append({
                "signal_id": signal_id,
                "side": str(row.get("side", "UNKNOWN")).upper(),
                "score_band": score_band(
                    number(row.get("score"))
                ),
                "volume_band": volume_band(
                    number(row.get("volume_ratio"))
                ),
                "outcome": outcome,
                "strategies": OUTCOME_MAP[outcome]
            })

    strategy_results = {}

    for strategy in ("A", "B", "C"):
        strategy_results[strategy] = summarize([
            item["strategies"][strategy]
            for item in records
        ])

    grouped = defaultdict(lambda: defaultdict(
        lambda: defaultdict(list)
    ))

    for item in records:
        dimensions = {
            "side": item["side"],
            "score_band": item["score_band"],
            "volume_band": item["volume_band"],
            "side_score_volume": (
                f'{item["side"]}|'
                f'{item["score_band"]}|'
                f'{item["volume_band"]}'
            )
        }

        for dimension, key in dimensions.items():
            for strategy in ("A", "B", "C"):
                grouped[dimension][key][strategy].append(
                    item["strategies"][strategy]
                )

    group_results = {}

    for dimension, groups in grouped.items():
        group_results[dimension] = {}

        for key, strategies in groups.items():
            group_results[dimension][key] = {
                strategy: summarize(values)
                for strategy, values in strategies.items()
            }

    best_strategy = max(
        strategy_results,
        key=lambda s: (
            strategy_results[s]["average_r"]
            if strategy_results[s]["average_r"] is not None
            else float("-inf")
        )
    ) if records else None

    best_average = (
        strategy_results[best_strategy]["average_r"]
        if best_strategy else None
    )

    report = {
        "version": VERSION,
        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "mode": "HYPOTHETICAL_HISTORICAL_SIMULATION",
        "real_orders_enabled": False,
        "automatic_parameter_changes": False,
        "scanner_changes_authorized": False,

        "input_file": INPUT_FILE,
        "output_file": OUTPUT_FILE,

        "summary": {
            "unique_signals_seen": len(seen_ids),
            "resolved_samples_used": len(records),
            "skipped_rows": skipped,
            "outcomes_used": {
                outcome: sum(
                    1 for item in records
                    if item["outcome"] == outcome
                )
                for outcome in OUTCOME_MAP
            }
        },

        "assumptions": {
            "TP1_R": 1.0,
            "TP2_R": 2.0,
            "TP3_R": 3.0,
            "original_SL_R": -1.0,
            "fees_included": False,
            "slippage_included": False,
            "funding_included": False,
            "intrabar_sequence_available": False
        },

        "strategies": {
            "A": {
                "name": "50% TP1 / 25% TP2 / 25% TP3",
                "results": strategy_results["A"]
            },
            "B": {
                "name": "50% TP1 / 50% runner with breakeven",
                "results": strategy_results["B"]
            },
            "C": {
                "name": "100% held until TP3 or original SL",
                "results": strategy_results["C"]
            }
        },

        "best_historical_average_r": {
            "strategy": best_strategy,
            "average_r": best_average
        },

        "group_analysis": group_results,

        "warnings": [
            "Hypothetical gross R simulation, not actual trading profits.",
            "Fees, slippage and funding are excluded.",
            "Exact intrabar price sequence is unavailable.",
            "Past results do not guarantee future performance.",
            "Small samples are unreliable.",
            "No automatic scanner changes are authorized."
        ],

        "learning_status": "ADVISORY_ONLY"
    }

    os.makedirs("data", exist_ok=True)

    with open(OUTPUT_FILE, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)

    print("====================================")
    print("MUFFI QUANT V5.6 EXIT MODEL")
    print("====================================")
    print("Signals used:", len(records))
    print("Skipped rows:", skipped)

    for strategy, result in strategy_results.items():
        print(
            f"Strategy {strategy}: "
            f"Average R = {result['average_r']}, "
            f"Total R = {result['total_r']}"
        )

    print("Best historical strategy:", best_strategy)
    print("Report saved:", OUTPUT_FILE)


if __name__ == "__main__":
    main()
