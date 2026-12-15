
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5.4 - ADAPTIVE LEARNING ANALYZER

Signal-only research system.
No exchange orders.
No automatic scanner parameter changes.

Input:
    data/signals.csv
    data/evaluation_results.csv

Output:
    data/advanced_analysis.json
    data/adaptive_profile.json
"""

import csv
import json
import math
import os
from collections import defaultdict
from datetime import datetime, timezone


VERSION = "V5.4"

DATA_DIR = "data"
SIGNALS_FILE = os.path.join(DATA_DIR, "signals.csv")
RESULTS_FILE = os.path.join(DATA_DIR, "evaluation_results.csv")
ANALYSIS_FILE = os.path.join(DATA_DIR, "advanced_analysis.json")
PROFILE_FILE = os.path.join(DATA_DIR, "adaptive_profile.json")

MIN_CONTEXT_SAMPLES = 8
PRIOR_STRENGTH = 8
MAX_SCORE_ADJUSTMENT = 8


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def read_csv(path):
    if not os.path.exists(path):
        print(f"[WARN] Missing file: {path}")
        return []

    try:
        with open(path, "r", newline="", encoding="utf-8-sig") as file:
            return list(csv.DictReader(file))
    except Exception as exc:
        print(f"[ERROR] Cannot read {path}: {exc}")
        return []


def write_json(path, data):
    temporary = path + ".tmp"

    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)

    os.replace(temporary, path)


def number(value):
    try:
        if value is None or str(value).strip() == "":
            return None

        result = float(value)

        if not math.isfinite(result):
            return None

        return result

    except (ValueError, TypeError):
        return None


def truth(value):
    return str(value).strip().lower() in {
        "1", "true", "yes", "y", "hit"
    }


def first_number(row, names):
    for name in names:
        value = number(row.get(name))

        if value is not None:
            return value

    return None


def get_outcome(row):
    outcome = str(row.get("outcome", "")).strip().upper()

    if outcome in {"SL", "STOP", "STOP_LOSS", "LOSS"}:
        return "SL"

    if outcome in {"TP3", "TAKE_PROFIT_3"}:
        return "TP3"

    if outcome in {"TP2", "TAKE_PROFIT_2"}:
        return "TP2"

    if outcome in {"TP1", "TAKE_PROFIT_1", "WIN"}:
        return "TP1"

    if outcome in {"OPEN", "PENDING", "ACTIVE"}:
        return "OPEN"

    if truth(row.get("stop_hit")):
        return "SL"

    if truth(row.get("tp3_hit")):
        return "TP3"

    if truth(row.get("tp2_hit")):
        return "TP2"

    if truth(row.get("tp1_hit")):
        return "TP1"

    return "OPEN"


def score_bucket(value):
    score = number(value)

    if score is None:
        return "UNKNOWN"

    if score < 60:
        return "UNDER_60"

    if score < 70:
        return "60_69"

    if score < 80:
        return "70_79"

    if score < 90:
        return "80_89"

    return "90_PLUS"


def volume_bucket(value):
    value = str(value or "").strip().upper()

    if value in {"VERY_HIGH", "VERY HIGH"}:
        return "VERY_HIGH"

    if value == "HIGH":
        return "HIGH"

    if value == "LOW":
        return "LOW"

    if value == "NORMAL":
        return "NORMAL"

    ratio = number(value)

    if ratio is None:
        return "UNKNOWN"

    if ratio >= 2.5:
        return "VERY_HIGH"

    if ratio >= 1.5:
        return "HIGH"

    if ratio < 0.8:
        return "LOW"

    return "NORMAL"


def get_volume(row):
    label = (
        row.get("volume_class")
        or row.get("volume_category")
    )

    if label:
        return volume_bucket(label)

    ratio = number(row.get("volume_ratio"))

    return volume_bucket(ratio)


def get_r(row):
    return first_number(
        row,
        [
            "realized_r",
            "realised_r",
            "profit_r",
            "result_r"
        ]
    )


def get_mfe(row):
    return first_number(
        row,
        [
            "max_favorable_r",
            "mfe_r",
            "mfe",
            "mfe_pct",
            "max_favorable_excursion"
        ]
    )


def get_mae(row):
    return first_number(
        row,
        [
            "max_adverse_r",
            "mae_r",
            "mae",
            "mae_pct",
            "max_adverse_excursion"
        ]
    )


def summarize(rows):
    resolved = [
        row for row in rows
        if row["outcome"] != "OPEN"
    ]

    wins = [
        row for row in resolved
        if row["outcome"] in {"TP1", "TP2", "TP3"}
    ]

    losses = [
        row for row in resolved
        if row["outcome"] == "SL"
    ]

    result = {
        "total": len(rows),
        "resolved": len(resolved),
        "open": len(rows) - len(resolved),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": None,
        "tp1_count": sum(row["tp1_hit"] for row in rows),
        "tp2_count": sum(row["tp2_hit"] for row in rows),
        "tp3_count": sum(row["tp3_hit"] for row in rows)
    }

    if resolved:
        result["win_rate"] = round(
            len(wins) / len(resolved) * 100, 2
        )

    result["tp1_rate"] = (
        round(result["tp1_count"] / len(rows) * 100, 2)
        if rows else None
    )

    result["tp2_rate"] = (
        round(result["tp2_count"] / len(rows) * 100, 2)
        if rows else None
    )

    result["tp3_rate"] = (
        round(result["tp3_count"] / len(rows) * 100, 2)
        if rows else None
    )

    r_values = [
        row["realized_r"]
        for row in resolved
        if row["realized_r"] is not None
    ]

    result["r_samples"] = len(r_values)

    if r_values:
        result["average_realized_r"] = round(
            sum(r_values) / len(r_values), 4
        )

        result["total_realized_r"] = round(
            sum(r_values), 4
        )

        positive = [value for value in r_values if value > 0]
        negative = [value for value in r_values if value < 0]

        gross_profit = sum(positive)
        gross_loss = abs(sum(negative))

        result["profit_factor"] = (
            round(gross_profit / gross_loss, 4)
            if gross_loss > 0 else None
        )

        result["average_win_r"] = (
            round(sum(positive) / len(positive), 4)
            if positive else None
        )

        result["average_loss_r"] = (
            round(sum(negative) / len(negative), 4)
            if negative else None
        )

    else:
        result["average_realized_r"] = None
        result["total_realized_r"] = None
        result["profit_factor"] = None
        result["average_win_r"] = None
        result["average_loss_r"] = None

    mfe_values = [
        row["mfe"]
        for row in rows
        if row["mfe"] is not None
    ]

    mae_values = [
        row["mae"]
        for row in rows
        if row["mae"] is not None
    ]

    result["mfe_samples"] = len(mfe_values)
    result["mae_samples"] = len(mae_values)

    result["average_mfe_r"] = (
        round(sum(mfe_values) / len(mfe_values), 4)
        if mfe_values else None
    )

    result["average_mae_r"] = (
        round(sum(mae_values) / len(mae_values), 4)
        if mae_values else None
    )

    return result


def group_stats(rows, key_function):
    groups = defaultdict(list)

    for row in rows:
        key = str(key_function(row))
        groups[key].append(row)

    output = {}

    for key, group in sorted(groups.items()):
        output[key] = summarize(group)

    return output


def prepare_rows(results):
    prepared = []

    for row in results:
        side = str(
            row.get("side", "UNKNOWN")
        ).strip().upper()

        if side not in {"LONG", "SHORT"}:
            side = "UNKNOWN"

        outcome = get_outcome(row)

        signal_class = (
            row.get("signal_class")
            or row.get("class")
            or "UNKNOWN"
        )

        prepared.append({
            "symbol": str(
                row.get("symbol", "UNKNOWN")
            ).strip().upper(),

            "side": side,

            "score": number(row.get("score")),

            "score_bucket": score_bucket(
                row.get("score")
            ),

            "volume": get_volume(row),

            "funding_rate": number(
                row.get("funding_rate")
            ),

            "open_interest_usd": number(
                row.get("open_interest_usd")
            ),

            "outcome": outcome,

            "tp1_hit": truth(row.get("tp1_hit")),
            "tp2_hit": truth(row.get("tp2_hit")),
            "tp3_hit": truth(row.get("tp3_hit")),
            "stop_hit": truth(row.get("stop_hit")),

            "realized_r": get_r(row),
            "mfe": get_mfe(row),
            "mae": get_mae(row),

            "signal_class": str(
                signal_class
            ).strip().upper()
        })

    return prepared


def adaptive_profile(rows):
    resolved = [
        row for row in rows
        if row["outcome"] != "OPEN"
    ]

    global_stats = summarize(resolved)

    global_rate = (
        global_stats["wins"] / global_stats["resolved"]
        if global_stats["resolved"] else 0.5
    )

    contexts = defaultdict(list)

    for row in resolved:
        contexts[
            f"SIDE:{row['side']}"
        ].append(row)

        contexts[
            f"SIDE_SCORE:{row['side']}:{row['score_bucket']}"
        ].append(row)

        contexts[
            f"SIDE_SCORE_VOLUME:{row['side']}:{row['score_bucket']}:{row['volume']}"
        ].append(row)

    profile = {
        "version": VERSION,
        "generated_at": now_utc(),

        "method": "Bayesian-smoothed historical win-rate adjustment",

        "minimum_context_samples": MIN_CONTEXT_SAMPLES,
        "prior_strength": PRIOR_STRENGTH,

        "global_resolved_samples": global_stats["resolved"],

        "global_win_rate": round(
            global_rate * 100, 2
        ),

        "contexts": {},
        "rules": [],

        "limitations": [
            "Historical outcomes do not guarantee future performance.",
            "Small samples are not used to create score adjustments.",
            "Score adjustment is advisory until separately validated.",
            "Win rate is not the same as net account profitability.",
            "No automatic scanner parameter changes are performed."
        ]
    }

    for key, group in sorted(contexts.items()):
        stats = summarize(group)

        sample_count = stats["resolved"]

        context_rate = (
            stats["wins"] / sample_count
            if sample_count else global_rate
        )

        smoothed_rate = (
            (
                stats["wins"]
                + PRIOR_STRENGTH * global_rate
            )
            / (
                sample_count + PRIOR_STRENGTH
            )
        ) if sample_count else global_rate

        raw_adjustment = (
            smoothed_rate - global_rate
        ) * 20

        adjustment = max(
            -MAX_SCORE_ADJUSTMENT,
            min(MAX_SCORE_ADJUSTMENT, raw_adjustment)
        )

        usable = sample_count >= MIN_CONTEXT_SAMPLES

        item = {
            "samples": sample_count,
            "wins": stats["wins"],
            "losses": stats["losses"],

            "observed_win_rate": round(
                context_rate * 100, 2
            ),

            "smoothed_win_rate": round(
                smoothed_rate * 100, 2
            ),

            "score_adjustment": (
                round(adjustment, 2)
                if usable else 0
            ),

            "usable_for_future_scoring": usable
        }

        profile["contexts"][key] = item

        if usable:
            if smoothed_rate > global_rate + 0.05:
                direction = "POSITIVE"

            elif smoothed_rate < global_rate - 0.05:
                direction = "NEGATIVE"

            else:
                direction = "NEUTRAL"

            profile["rules"].append({
                "context": key,
                "direction": direction,
                "score_adjustment": item["score_adjustment"],
                "samples": sample_count,
                "smoothed_win_rate": item["smoothed_win_rate"]
            })

    return profile


def build_insights(profile):
    insights = []

    for key, item in profile["contexts"].items():
        if not item["usable_for_future_scoring"]:
            continue

        if item["score_adjustment"] >= 2:
            insights.append({
                "type": "POSITIVE",
                "context": key,

                "message": (
                    f"{key} has a stronger smoothed historical "
                    f"win rate ({item['smoothed_win_rate']}%) "
                    f"across {item['samples']} resolved signals."
                )
            })

        elif item["score_adjustment"] <= -2:
            insights.append({
                "type": "WARNING",
                "context": key,

                "message": (
                    f"{key} has a weaker smoothed historical "
                    f"win rate ({item['smoothed_win_rate']}%) "
                    f"across {item['samples']} resolved signals."
                )
            })

    if not insights:
        insights.append({
            "type": "INFO",

            "message": (
                "Not enough resolved samples in any context "
                "to create reliable adaptive scoring rules yet."
            )
        })

    return insights


def main():
    os.makedirs(DATA_DIR, exist_ok=True)

    print("=" * 50)
    print(f"MUFFI QUANT {VERSION}")
    print("ADAPTIVE LEARNING ANALYZER")
    print("=" * 50)

    signals = read_csv(SIGNALS_FILE)
    results = read_csv(RESULTS_FILE)

    rows = prepare_rows(results)

    overall = summarize(rows)

    profile = adaptive_profile(rows)

    insights = build_insights(profile)

    analysis = {
        "version": VERSION,
        "generated_at": now_utc(),

        "summary": {
            "total_signals": len(signals),
            "total_evaluated": len(results),
            "analysis_rows": len(rows),

            "resolved_signals": overall["resolved"],

            "outcomes": {
                "SL": overall["losses"],
                "TP1": overall["tp1_count"],
                "TP2": overall["tp2_count"],
                "TP3": overall["tp3_count"],
                "OPEN": overall["open"]
            },

            "wins": overall["wins"],
            "losses": overall["losses"],
            "open_signals": overall["open"],

            "win_rate_pct": overall["win_rate"],

            "tp1_rate_pct": overall["tp1_rate"],
            "tp2_rate_pct": overall["tp2_rate"],
            "tp3_rate_pct": overall["tp3_rate"],

            "average_realized_r": overall["average_realized_r"],
            "total_realized_r": overall["total_realized_r"],
            "profit_factor": overall["profit_factor"],

            "average_win_r": overall["average_win_r"],
            "average_loss_r": overall["average_loss_r"],

            "r_samples": overall["r_samples"],

            "mfe_samples": overall["mfe_samples"],
            "mae_samples": overall["mae_samples"],

            "average_mfe_r": overall["average_mfe_r"],
            "average_mae_r": overall["average_mae_r"]
        },

        "by_side": group_stats(
            rows,
            lambda row: row["side"]
        ),

        "by_symbol": group_stats(
            rows,
            lambda row: row["symbol"]
        ),

        "by_score": group_stats(
            rows,
            lambda row: row["score_bucket"]
        ),

        "by_side_score": group_stats(
            rows,
            lambda row: (
                f"{row['side']}_{row['score_bucket']}"
            )
        ),

        "by_volume": group_stats(
            rows,
            lambda row: row["volume"]
        ),

        "by_signal_class": group_stats(
            rows,
            lambda row: row["signal_class"]
        ),

        "learning_insights": insights,

        "adaptive_learning": {
            "enabled": True,
            "mode": "ADVISORY_ONLY",
            "automatic_scanner_changes": False,
            "automatic_trading": False,
            "profile_file": PROFILE_FILE,
            "rules_created": len(profile["rules"]),
            "minimum_context_samples": MIN_CONTEXT_SAMPLES
        },

        "data_quality": {
            "signals_file_found": os.path.exists(SIGNALS_FILE),
            "results_file_found": os.path.exists(RESULTS_FILE),

            "signals_columns": (
                list(signals[0].keys())
                if signals else []
            ),

            "results_columns": (
                list(results[0].keys())
                if results else []
            ),

            "mfe_field": "max_favorable_r",
            "mae_field": "max_adverse_r",

            "notes": [
                "MFE and MAE use the actual R fields when available.",
                "Missing excursion values remain null.",
                "Only resolved signals count toward win rate.",
                "TP hit rates use all evaluated signals as denominator."
            ]
        }
    }

    write_json(ANALYSIS_FILE, analysis)
    write_json(PROFILE_FILE, profile)

    print("")
    print("ANALYSIS COMPLETE")
    print(f"Signals: {len(signals)}")
    print(f"Evaluated: {len(results)}")
    print(f"Resolved: {overall['resolved']}")
    print(f"Wins: {overall['wins']}")
    print(f"Losses: {overall['losses']}")
    print(f"Open: {overall['open']}")
    print(f"Win rate: {overall['win_rate']}%")
    print(f"MFE samples: {overall['mfe_samples']}")
    print(f"MAE samples: {overall['mae_samples']}")
    print(f"Adaptive rules: {len(profile['rules'])}")
    print("")
    print(f"Saved: {ANALYSIS_FILE}")
    print(f"Saved: {PROFILE_FILE}")
    print("=" * 50)


if __name__ == "__main__":
    main()
