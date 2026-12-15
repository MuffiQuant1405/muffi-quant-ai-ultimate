
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.0 - EXIT MODEL ENGINE

SIGNAL ONLY
NO REAL ORDERS
NO AUTOMATIC STRATEGY SELECTION

Compares three hypothetical exit models using
terminal outcomes from evaluation_results.csv.

IMPORTANT:
These are modeled gross R estimates, not actual fills.
"""

import os
import csv
import json
import math
import logging
from datetime import datetime, timezone
from collections import Counter, defaultdict


# ==================================================
# CONFIG
# ==================================================

INPUT_FILE = "data/evaluation_results.csv"
OUTPUT_FILE = "data/exit_model_analysis.json"

VERSION = "V6.0"

VALID_OUTCOMES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
}

MIN_SAMPLES_FOR_DESCRIPTIVE_COMPARISON = 20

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

    with open(path, "r", encoding="utf-8-sig", newline="") as f:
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

    except (TypeError, ValueError):
        return None


def normalized_outcome(value):
    return str(value or "").strip().upper()


def signal_id(row):
    return str(row.get("signal_id", "")).strip()


# ==================================================
# DATA VALIDATION
# ==================================================

def validate_record(row):

    outcome = normalized_outcome(
        row.get("outcome")
    )

    if outcome not in VALID_OUTCOMES:
        return False, "UNSUPPORTED_OUTCOME"

    status = str(
        row.get("data_status", "OK")
    ).strip().upper()

    if status not in ("", "OK"):
        return False, "INCOMPLETE_OR_UNTRUSTED_DATA"

    side = str(row.get("side", "")).strip().upper()

    if side not in ("LONG", "SHORT"):
        return False, "INVALID_SIDE"

    entry = safe_float(row.get("entry"))
    stop = safe_float(
        row.get("stop_loss", row.get("sl"))
    )

    tp1 = safe_float(row.get("tp1"))
    tp2 = safe_float(row.get("tp2"))
    tp3 = safe_float(row.get("tp3"))

    if None in (entry, stop, tp1, tp2, tp3):
        return False, "INVALID_PRICE"

    if min(entry, stop, tp1, tp2, tp3) <= 0:
        return False, "NON_POSITIVE_PRICE"

    if side == "LONG":
        valid = stop < entry < tp1 < tp2 < tp3
    else:
        valid = tp3 < tp2 < tp1 < entry < stop

    if not valid:
        return False, "INVALID_PRICE_STRUCTURE"

    risk = abs(entry - stop)

    if risk <= 0:
        return False, "INVALID_RISK"

    return True, "VALID"


# ==================================================
# HYPOTHETICAL EXIT MODELS
# ==================================================

def model_returns(outcome):

    """
    Returns modeled gross R for three hypothetical models.

    A:
      50% TP1
      25% TP2
      25% TP3

    B:
      50% TP1
      50% runner
      Runner assumed protected at breakeven after TP1.

    C:
      100% held until TP3 or original stop.

    These assumptions are not proof of actual execution.
    """

    if outcome == "TP3":
        return {
            "A": 1.75,
            "B": 2.00,
            "C": 3.00,
        }

    if outcome == "SL":
        return {
            "A": -1.00,
            "B": -1.00,
            "C": -1.00,
        }

    if outcome == "SL_AFTER_TP1":
        return {
            "A": 0.00,
            "B": 0.50,
            "C": -1.00,
        }

    if outcome == "SL_AFTER_TP2":
        return {
            "A": 0.75,
            "B": 0.50,
            "C": -1.00,
        }

    return None


# ==================================================
# STATISTICS
# ==================================================

def calculate_max_drawdown(values):

    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0

    for value in values:
        equity += value
        peak = max(peak, equity)

        drawdown = peak - equity
        max_drawdown = max(
            max_drawdown,
            drawdown
        )

    return round(max_drawdown, 4)


def calculate_max_losing_streak(values):

    current = 0
    maximum = 0

    for value in values:

        if value < 0:
            current += 1
            maximum = max(maximum, current)
        else:
            current = 0

    return maximum


def calculate_profit_factor(values):

    gross_profit = sum(
        value for value in values
        if value > 0
    )

    gross_loss = abs(sum(
        value for value in values
        if value < 0
    ))

    if gross_loss == 0:
        if gross_profit > 0:
            return None

        return 0.0

    return round(
        gross_profit / gross_loss,
        4
    )


def calculate_model_stats(values):

    total = len(values)

    if total == 0:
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

    positive = sum(v > 0 for v in values)
    negative = sum(v < 0 for v in values)
    breakeven = sum(v == 0 for v in values)

    return {
        "samples": total,
        "average_gross_r": round(
            sum(values) / total,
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
            positive / total * 100,
            2
        ),
        "profit_factor": calculate_profit_factor(
            values
        ),
        "max_drawdown_r": calculate_max_drawdown(
            values
        ),
        "max_losing_streak": calculate_max_losing_streak(
            values
        ),
    }


# ==================================================
# GROUP ANALYSIS
# ==================================================

def grouped_analysis(records, group_key):

    groups = defaultdict(list)

    for record in records:
        groups[group_key(record)].append(record)

    report = {}

    for key, group in sorted(groups.items()):

        report[key] = {
            "samples": len(group),
            "models": {},
        }

        for model in ("A", "B", "C"):

            values = [
                record["returns"][model]
                for record in group
            ]

            report[key]["models"][model] = (
                calculate_model_stats(values)
            )

    return report


# ==================================================
# MAIN
# ==================================================

def main():

    os.makedirs("data", exist_ok=True)

    source_rows = read_csv(INPUT_FILE)

    records = []

    rejected = Counter()
    seen_ids = set()
    duplicate_ids = []

    for row in source_rows:

        sid = signal_id(row)

        if sid:

            if sid in seen_ids:
                duplicate_ids.append(sid)
                rejected["DUPLICATE_ID"] += 1
                continue

            seen_ids.add(sid)

        valid, reason = validate_record(row)

        if not valid:
            rejected[reason] += 1
            continue

        outcome = normalized_outcome(
            row.get("outcome")
        )

        returns = model_returns(outcome)

        if returns is None:
            rejected["UNSUPPORTED_OUTCOME"] += 1
            continue

        records.append({
            "signal_id": sid,
            "created_at": row.get("created_at", ""),
            "symbol": row.get("symbol", "UNKNOWN"),
            "side": row.get("side", "UNKNOWN"),
            "outcome": outcome,
            "score": safe_float(row.get("score")),
            "volume_band": (
                row.get("volume_band")
                or row.get("volume_class")
                or "UNKNOWN"
            ),
            "returns": returns,
        })

    # Sort chronologically for drawdown calculations.
    records.sort(
        key=lambda r: (
            r["created_at"],
            r["signal_id"]
        )
    )

    # ---------------- GLOBAL ----------------

    global_models = {}

    for model in ("A", "B", "C"):

        values = [
            record["returns"][model]
            for record in records
        ]

        global_models[model] = calculate_model_stats(
            values
        )

    # ---------------- GROUPS ----------------

    by_side = grouped_analysis(
        records,
        lambda r: r["side"]
    )

    by_symbol = grouped_analysis(
        records,
        lambda r: r["symbol"]
    )

    by_volume = grouped_analysis(
        records,
        lambda r: str(r["volume_band"]).upper()
    )

    by_score_band = grouped_analysis(
        records,
        lambda r: (
            "UNKNOWN"
            if r["score"] is None
            else (
                "BELOW_60" if r["score"] < 60
                else "60_69" if r["score"] < 70
                else "70_79" if r["score"] < 80
                else "80_89" if r["score"] < 90
                else "90_PLUS"
            )
        )
    )

    # ---------------- OUTCOMES ----------------

    outcome_counts = Counter(
        record["outcome"]
        for record in records
    )

    # ---------------- COMPARISON ----------------

    if len(records) < MIN_SAMPLES_FOR_DESCRIPTIVE_COMPARISON:
        comparison_status = "INSUFFICIENT_SAMPLES"
    else:
        comparison_status = "DESCRIPTIVE_ONLY"

    # No automatic winner is declared.
    # Historical mean R does not establish future profitability.

    report = {
        "version": VERSION,
        "generated_at": now_iso(),

        "mode": "HYPOTHETICAL_GROSS_R_SIMULATION",

        "real_orders_enabled": False,
        "automatic_strategy_selection": False,
        "automatic_parameter_changes": False,
        "scanner_changes_authorized": False,

        "summary": {
            "input_records": len(source_rows),
            "valid_resolved_records": len(records),
            "rejected_records": dict(rejected),
            "duplicate_ids": len(duplicate_ids),
            "outcome_counts": dict(outcome_counts),
        },

        "comparison_status": comparison_status,

        "models": global_models,

        "by_side": by_side,
        "by_symbol": by_symbol,
        "by_volume": by_volume,
        "by_score_band": by_score_band,

        "assumptions": {
            "tp1": "1R",
            "tp2": "2R",
            "tp3": "3R",
            "original_stop": "-1R",
            "fees_included": False,
            "slippage_included": False,
            "funding_included": False,
            "actual_fill_prices_available": False,
            "exact_intrabar_sequence_available": False,
            "model_b_runner_breakeven_is_assumed": True,
        },

        "limitations": [
            "All model returns are hypothetical gross R estimates.",
            "Terminal candle outcomes do not establish actual fill prices.",
            "Model A assumes partial fills at each target.",
            "Model B assumes breakeven protection after TP1.",
            "Model C assumes the entire position remains open until TP3 or SL.",
            "No fees, slippage or funding are deducted.",
            "Overlapping signals may make observations dependent.",
            "Historical averages do not guarantee future results.",
            "No model is approved for live trading.",
        ],

        "authorization": {
            "signal_only": True,
            "live_trading": False,
            "exchange_orders": False,
            "automatic_model_changes": False,
        },
    }

    write_json(
        OUTPUT_FILE,
        report
    )

    logging.info(
        "MUFFI QUANT V6.0 exit analysis completed"
    )

    logging.info(
        "Valid records: %s",
        len(records)
    )

    logging.info(
        "Comparison status: %s",
        comparison_status
    )

    for model, stats in global_models.items():
        logging.info(
            "Model %s | Samples=%s | Average R=%s",
            model,
            stats["samples"],
            stats["average_gross_r"]
        )


if __name__ == "__main__":
    main()
