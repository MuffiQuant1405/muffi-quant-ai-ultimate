
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5.3
Advanced Statistical Learning Engine

- Reads signals.csv and evaluation_results.csv
- Restores signal metadata
- Analyzes side, score, class, volume, funding and open interest
- Calculates MFE / MAE statistics
- Creates advanced_analysis.json

SAFETY:
- Signal analysis only
- No exchange orders
- No automatic parameter changes
"""

import csv
import json
import os
from datetime import datetime, timezone
from collections import defaultdict

BASE_DIR = "data"

SIGNALS_FILE = os.path.join(BASE_DIR, "signals.csv")
RESULTS_FILE = os.path.join(BASE_DIR, "evaluation_results.csv")
OUTPUT_FILE = os.path.join(BASE_DIR, "advanced_analysis.json")

FINAL_OUTCOMES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
    "SL_AFTER_TP3",
    "EXPIRED",
}


def read_csv(path):
    if not os.path.exists(path):
        print("WARNING: Missing file:", path)
        return []

    with open(path, "r", encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def clean(value):
    return str(value or "").strip()


def number(value):
    try:
        if value is None or clean(value) == "":
            return None

        result = float(value)

        if result != result:
            return None

        if abs(result) == float("inf"):
            return None

        return result

    except (ValueError, TypeError):
        return None


def signal_key(row):
    return (
        clean(row.get("created_at")),
        clean(row.get("symbol")).upper(),
        clean(row.get("side")).upper(),
        clean(row.get("entry")),
    )


def is_true(value):
    return clean(value).lower() in {
        "1", "true", "yes", "y"
    }


def score_bucket(value):
    if value is None:
        return "UNKNOWN"
    if value < 60:
        return "BELOW_60"
    if value < 70:
        return "60_69"
    if value < 80:
        return "70_79"
    return "80_PLUS"


def volume_bucket(value):
    if value is None:
        return "UNKNOWN"
    if value < 0.8:
        return "LOW"
    if value <= 1.2:
        return "NORMAL"
    return "HIGH"


def funding_bucket(value):
    if value is None:
        return "UNKNOWN"
    if value < -0.0001:
        return "NEGATIVE"
    if value > 0.0001:
        return "POSITIVE"
    return "NEUTRAL"


def reliability(samples):
    if samples < 8:
        return "LOW_SAMPLE"
    if samples < 20:
        return "PRELIMINARY"
    return "MORE_DATA_AVAILABLE"


def group_stats(rows):
    total = len(rows)

    if total == 0:
        return {
            "samples": 0,
            "reliability": "NO_DATA"
        }

    tp1 = sum(is_true(r.get("tp1_hit")) for r in rows)
    tp2 = sum(is_true(r.get("tp2_hit")) for r in rows)
    tp3 = sum(is_true(r.get("tp3_hit")) for r in rows)

    outcomes = defaultdict(int)

    for row in rows:
        outcome = clean(row.get("outcome")).upper() or "UNKNOWN"
        outcomes[outcome] += 1

    mfe_values = [
        number(r.get("max_favorable_r"))
        for r in rows
    ]

    mae_values = [
        number(r.get("max_adverse_r"))
        for r in rows
    ]

    mfe_values = [x for x in mfe_values if x is not None]
    mae_values = [x for x in mae_values if x is not None]

    return {
        "samples": total,
        "reliability": reliability(total),

        "tp1_hits": tp1,
        "tp2_hits": tp2,
        "tp3_hits": tp3,

        "tp1_rate_pct": round(tp1 / total * 100, 2),
        "tp2_rate_pct": round(tp2 / total * 100, 2),
        "tp3_rate_pct": round(tp3 / total * 100, 2),

        "outcomes": dict(outcomes),

        "average_mfe_r": (
            round(sum(mfe_values) / len(mfe_values), 4)
            if mfe_values else None
        ),

        "average_mae_r": (
            round(sum(mae_values) / len(mae_values), 4)
            if mae_values else None
        ),
    }


def build_groups(rows, key_function):
    groups = defaultdict(list)

    for row in rows:
        key = str(key_function(row))
        groups[key].append(row)

    return {
        key: group_stats(value)
        for key, value in sorted(groups.items())
    }


def tercile_thresholds(values):
    values = sorted(values)

    if len(values) < 3:
        return None, None

    low = values[len(values) // 3]
    high = values[(2 * len(values)) // 3]

    return low, high


def restore_metadata(result, signal):
    row = dict(signal)
    row.update(result)

    aliases = {
        "signal_class": (
            "signal_class",
            "class",
            "signal_type",
        ),
        "score": (
            "score",
            "signal_score",
            "confidence_score",
        ),
        "volume_ratio": (
            "volume_ratio",
        ),
        "funding_rate": (
            "funding_rate",
        ),
        "open_interest_usd": (
            "open_interest_usd",
            "open_interest",
        ),
        "change_24h": (
            "change_24h",
        ),
        "risk_pct": (
            "risk_pct",
        ),
    }

    for target, names in aliases.items():

        if clean(result.get(target)):
            continue

        for name in names:
            if clean(signal.get(name)):
                row[target] = signal[name]
                break

    return row


def main():

    os.makedirs(BASE_DIR, exist_ok=True)

    signals = read_csv(SIGNALS_FILE)
    results = read_csv(RESULTS_FILE)

    print("================================")
    print("MUFFI QUANT V5.3")
    print("ADVANCED ANALYSIS ENGINE")
    print("================================")

    print("Signals loaded:", len(signals))
    print("Evaluation rows:", len(results))

    signal_lookup = {}

    for signal in signals:
        signal_lookup[signal_key(signal)] = signal

    completed = []
    unmatched = 0

    for result in results:

        outcome = clean(result.get("outcome")).upper()

        if outcome not in FINAL_OUTCOMES:
            continue

        key = signal_key(result)
        signal = signal_lookup.get(key)

        if signal is None:
            unmatched += 1
            signal = {}

        row = restore_metadata(result, signal)

        completed.append(row)

    def get_score(row):
        return number(row.get("score"))

    def get_volume(row):
        return number(row.get("volume_ratio"))

    def get_funding(row):
        return number(row.get("funding_rate"))

    def get_oi(row):
        return number(row.get("open_interest_usd"))

    oi_values = [
        get_oi(row)
        for row in completed
        if get_oi(row) is not None
    ]

    oi_low, oi_high = tercile_thresholds(oi_values)

    def oi_bucket(row):

        value = get_oi(row)

        if value is None:
            return "UNKNOWN"

        if oi_low is None:
            return "INSUFFICIENT_DATA"

        if value <= oi_low:
            return "LOW"

        if value <= oi_high:
            return "MID"

        return "HIGH"

    for row in completed:

        row["_score_bucket"] = score_bucket(get_score(row))

        row["_volume_bucket"] = volume_bucket(get_volume(row))

        row["_funding_bucket"] = funding_bucket(get_funding(row))

        row["_oi_bucket"] = oi_bucket(row)

        side = clean(row.get("side")).upper() or "UNKNOWN"

        row["_side_score"] = (
            side + "_" + row["_score_bucket"]
        )

        row["_class"] = (
            clean(
                row.get("signal_class")
                or row.get("class")
            ).upper()
            or "UNKNOWN"
        )

    report = {

        "version": "V5.3",

        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "total_completed": len(completed),

        "open_or_unfinished_excluded": (
            len(results) - len(completed)
        ),

        "signals_metadata_unmatched": unmatched,

        "automatic_parameter_changes": False,

        "real_orders_enabled": False,

        "overall": group_stats(completed),

        "performance_by_side": build_groups(
            completed,
            lambda r: clean(r.get("side")).upper() or "UNKNOWN"
        ),

        "performance_by_score": build_groups(
            completed,
            lambda r: r["_score_bucket"]
        ),

        "performance_by_side_and_score": build_groups(
            completed,
            lambda r: r["_side_score"]
        ),

        "performance_by_class": build_groups(
            completed,
            lambda r: r["_class"]
        ),

        "performance_by_volume": build_groups(
            completed,
            lambda r: r["_volume_bucket"]
        ),

        "performance_by_funding": build_groups(
            completed,
            lambda r: r["_funding_bucket"]
        ),

        "performance_by_open_interest": build_groups(
            completed,
            lambda r: r["_oi_bucket"]
        ),

        "performance_by_symbol": build_groups(
            completed,
            lambda r: clean(r.get("symbol")).upper() or "UNKNOWN"
        ),

        "data_coverage": {

            "score": sum(
                get_score(r) is not None
                for r in completed
            ),

            "volume_ratio": sum(
                get_volume(r) is not None
                for r in completed
            ),

            "funding_rate": sum(
                get_funding(r) is not None
                for r in completed
            ),

            "open_interest_usd": sum(
                get_oi(r) is not None
                for r in completed
            ),

            "mfe": sum(
                number(r.get("max_favorable_r")) is not None
                for r in completed
            ),

            "mae": sum(
                number(r.get("max_adverse_r")) is not None
                for r in completed
            ),
        },

        "interpretation_rules": [

            "TP rates measure target touches, not realized profitability.",

            "SL_AFTER_TP1 means TP1 was touched before stop.",

            "MFE and MAE are candle-based estimates.",

            "Groups below 8 samples have low statistical reliability.",

            "No automatic parameter changes are made.",

            "No real exchange orders are submitted.",
        ],
    }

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

    print("--------------------------------")
    print("ANALYSIS COMPLETE")
    print("--------------------------------")

    print("Completed signals:", len(completed))
    print("Metadata unmatched:", unmatched)

    print(
        "Score coverage:",
        report["data_coverage"]["score"]
    )

    print(
        "Volume coverage:",
        report["data_coverage"]["volume_ratio"]
    )

    print(
        "Funding coverage:",
        report["data_coverage"]["funding_rate"]
    )

    print(
        "Open Interest coverage:",
        report["data_coverage"]["open_interest_usd"]
    )

    print("Output:", OUTPUT_FILE)

    print("Automatic learning changes: DISABLED")
    print("Real orders: DISABLED")

    print("--------------------------------")


if __name__ == "__main__":
    main()
