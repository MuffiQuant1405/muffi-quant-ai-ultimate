
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5.6
HISTORICAL EXIT MODEL SIMULATOR

Research only. No live orders.
Reads:
  data/evaluation_results.csv

Writes:
  data/exit_model_analysis.json

Models:
A) 50% TP1, 25% TP2, 25% TP3
B) 50% TP1, 50% TP3 runner with breakeven stop after TP1
C) 100% position held to TP3 or original SL

Assumptions:
TP1 = +1R, TP2 = +2R, TP3 = +3R
Original stop = -1R
Fees, slippage and funding are excluded.
"""

import csv
import json
import os
from datetime import datetime, timezone
from collections import defaultdict

INPUT_FILE = "data/evaluation_results.csv"
OUTPUT_FILE = "data/exit_model_analysis.json"

VERSION = "V5.6"

RESOLVED = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
}

MODELS = {
    "A_STAGED_50_25_25": {
        "description": "50% TP1, 25% TP2, 25% TP3",
    },
    "B_TP1_HALF_BE_RUNNER": {
        "description": "50% TP1, 50% runner to TP3 with breakeven stop",
    },
    "C_FULL_POSITION_TP3": {
        "description": "100% position held to TP3 or original stop",
    },
}


def number(value, default=0.0):
    try:
        if value is None or str(value).strip() == "":
            return default
        return float(value)
    except (ValueError, TypeError):
        return default


def normalize(value):
    return str(value or "").strip().upper()


def score_band(score):
    if score < 70:
        return "60_69"
    if score < 80:
        return "70_79"
    if score < 90:
        return "80_89"
    return "90_PLUS"


def volume_band(ratio):
    # Diagnostic bands; not an automatic scanner rule.
    if ratio < 0.8:
        return "LOW"
    if ratio < 1.5:
        return "NORMAL"
    if ratio < 3.0:
        return "HIGH"
    return "VERY_HIGH"


def model_returns(outcome):
    """
    Return simulated R for each exit model.
    Only terminal outcomes are accepted.
    """

    if outcome == "TP3":
        return {
            "A_STAGED_50_25_25": 1.75,
            "B_TP1_HALF_BE_RUNNER": 2.00,
            "C_FULL_POSITION_TP3": 3.00,
        }

    if outcome == "SL_AFTER_TP2":
        return {
            "A_STAGED_50_25_25": 0.75,
            "B_TP1_HALF_BE_RUNNER": 0.50,
            "C_FULL_POSITION_TP3": -1.00,
        }

    if outcome == "SL_AFTER_TP1":
        return {
            "A_STAGED_50_25_25": 0.00,
            "B_TP1_HALF_BE_RUNNER": 0.50,
            "C_FULL_POSITION_TP3": -1.00,
        }

    if outcome == "SL":
        return {
            "A_STAGED_50_25_25": -1.00,
            "B_TP1_HALF_BE_RUNNER": -1.00,
            "C_FULL_POSITION_TP3": -1.00,
        }

    return None


def summarize(values):
    if not values:
        return {
            "samples": 0,
            "wins": 0,
            "losses": 0,
            "breakeven": 0,
            "win_rate_pct": None,
            "average_r": None,
            "total_r": 0.0,
            "profit_factor": None,
        }

    wins = [x for x in values if x > 0]
    losses = [x for x in values if x < 0]
    breakeven = [x for x in values if x == 0]

    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))

    profit_factor = None
    if gross_loss > 0:
        profit_factor = round(gross_profit / gross_loss, 4)
    elif gross_profit > 0:
        profit_factor = "NO_LOSSES"

    return {
        "samples": len(values),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(breakeven),
        "win_rate_pct": round(
            len(wins) / len(values) * 100, 2
        ),
        "average_r": round(sum(values) / len(values), 4),
        "total_r": round(sum(values), 4),
        "profit_factor": profit_factor,
    }


def add_group(groups, key, model, result):
    groups[key][model].append(result)


def main():
    if not os.path.exists(INPUT_FILE):
        raise FileNotFoundError(
            f"Missing input file: {INPUT_FILE}"
        )

    rows = []

    with open(INPUT_FILE, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        required = {
            "signal_id",
            "side",
            "score",
            "volume_ratio",
            "outcome",
        }

        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(
                "Missing required CSV columns: "
                + ", ".join(sorted(missing))
            )

        for row in reader:
            rows.append(row)

    overall = defaultdict(list)
    by_side = defaultdict(lambda: defaultdict(list))
    by_score = defaultdict(lambda: defaultdict(list))
    by_volume = defaultdict(lambda: defaultdict(list))
    by_context = defaultdict(lambda: defaultdict(list))

    skipped = defaultdict(int)
    used_ids = set()
    duplicate_ids = 0

    for row in rows:
        signal_id = str(row.get("signal_id", "")).strip()

        if signal_id:
            if signal_id in used_ids:
                duplicate_ids += 1
                continue
            used_ids.add(signal_id)

        outcome = normalize(row.get("outcome"))

        if outcome not in RESOLVED:
            skipped[outcome or "EMPTY_OUTCOME"] += 1
            continue

        returns = model_returns(outcome)
        if returns is None:
            skipped["UNSUPPORTED_OUTCOME"] += 1
            continue

        side = normalize(row.get("side")) or "UNKNOWN"
        score = number(row.get("score"))
        ratio = number(row.get("volume_ratio"))

        score_group = score_band(score)
        volume_group = volume_band(ratio)

        for model, result in returns.items():
            overall[model].append(result)
            by_side[side][model].append(result)
            by_score[score_group][model].append(result)
            by_volume[volume_group][model].append(result)

            context = f"{side}|{score_group}|{volume_group}"
            by_context[context][model].append(result)

    def format_groups(source):
        output = {}

        for group, models in source.items():
            output[group] = {
                model: summarize(values)
                for model, values in models.items()
            }

        return output

    report = {
        "version": VERSION,
        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "input_file": INPUT_FILE,
        "total_csv_rows": len(rows),
        "resolved_samples": len(overall.get(
            "A_STAGED_50_25_25", []
        )),
        "skipped_rows_by_outcome": dict(skipped),
        "duplicate_signal_ids_skipped": duplicate_ids,

        "assumptions": {
            "tp1_r": 1.0,
            "tp2_r": 2.0,
            "tp3_r": 3.0,
            "original_stop_r": -1.0,
            "fees_included": False,
            "slippage_included": False,
            "funding_included": False,
            "intracandle_sequence_known": False,
            "volume_bands_are_diagnostic_only": True,
        },

        "models": {
            model: {
                **MODELS[model],
                "results": summarize(values),
            }
            for model, values in overall.items()
        },

        "by_side": format_groups(by_side),
        "by_score": format_groups(by_score),
        "by_volume": format_groups(by_volume),
        "by_context": format_groups(by_context),

        "learning_status": "ADVISORY_ONLY",
        "automatic_parameter_changes": False,
        "scanner_changes_authorized": False,
        "live_orders_enabled": False,

        "warning": (
            "Simulated R results are conditional on the stated "
            "exit assumptions. They are not actual fills or "
            "net trading profits. Fees, slippage and funding "
            "are excluded. Candle-level execution order is "
            "not available in the input CSV."
        ),
    }

    os.makedirs("data", exist_ok=True)

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("=" * 55)
    print("MUFFI QUANT V5.6 EXIT MODEL")
    print("=" * 55)
    print(f"CSV rows: {len(rows)}")
    print(
        "Resolved samples:",
        report["resolved_samples"]
    )

    for model, data in report["models"].items():
        result = data["results"]
        print()
        print(model)
        print("Samples:", result["samples"])
        print("Win rate:", result["win_rate_pct"])
        print("Average R:", result["average_r"])
        print("Total R:", result["total_r"])
        print("Profit factor:", result["profit_factor"])

    print()
    print("Report saved:", OUTPUT_FILE)
    print("No scanner changes.")
    print("No live orders.")


if __name__ == "__main__":
    main()
