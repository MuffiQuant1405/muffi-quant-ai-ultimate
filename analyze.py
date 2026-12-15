
import os
import csv
import json
import math
from datetime import datetime, timezone
from collections import defaultdict, Counter

# =========================================================
# MUFFI QUANT V5.3
# ADVANCED HISTORICAL ANALYSIS ENGINE
# SIGNAL ONLY - NO LIVE TRADING
# =========================================================

VERSION = "V5.3"
DATA_DIR = "data"

SIGNALS_FILE = os.path.join(DATA_DIR, "signals.csv")
RESULTS_FILE = os.path.join(DATA_DIR, "evaluation_results.csv")
OUTPUT_FILE = os.path.join(DATA_DIR, "advanced_analysis.json")


def read_csv(path):
    if not os.path.exists(path):
        return []

    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    except Exception as e:
        print("CSV READ ERROR:", path, str(e))
        return []


def clean(value):
    if value is None:
        return ""
    return str(value).strip()


def number(value):
    try:
        if value is None:
            return None

        value = str(value).strip().replace(",", "").replace("%", "")

        if value.lower() in ("", "none", "null", "nan", "n/a"):
            return None

        result = float(value)

        if not math.isfinite(result):
            return None

        return result

    except Exception:
        return None


def first_value(row, names):
    lowered = {str(k).lower(): v for k, v in row.items()}

    for name in names:
        value = lowered.get(name.lower())

        if clean(value):
            return value

    return None


def normalize_side(row):
    value = clean(first_value(row, [
        "side", "direction", "signal", "position"
    ])).upper()

    if "LONG" in value or value == "BUY":
        return "LONG"

    if "SHORT" in value or value == "SELL":
        return "SHORT"

    return "UNKNOWN"


def normalize_outcome(row):
    value = clean(first_value(row, [
        "final_result", "outcome", "result",
        "status", "final_status"
    ])).upper()

    if not value:
        return "UNKNOWN"

    if "TP3" in value:
        return "TP3"

    if "TP2" in value:
        return "TP2"

    if "TP1" in value:
        return "TP1"

    if "SL" in value or "STOP" in value:
        return "SL"

    if "EXPIRE" in value:
        return "EXPIRED"

    if "OPEN" in value or "PENDING" in value:
        return "OPEN"

    return value


def score_bucket(value):
    n = number(value)

    if n is None:
        return "UNKNOWN"

    if n < 50:
        return "BELOW_50"
    if n < 60:
        return "50_59"
    if n < 70:
        return "60_69"
    if n < 80:
        return "70_79"
    if n < 90:
        return "80_89"

    return "90_PLUS"


def volume_bucket(value):
    n = number(value)

    if n is None:
        return "UNKNOWN"
    if n < 0.8:
        return "LOW"
    if n < 1.2:
        return "NORMAL"
    if n < 2:
        return "HIGH"

    return "VERY_HIGH"


def funding_bucket(value):
    n = number(value)

    if n is None:
        return "UNKNOWN"
    if n < -0.0005:
        return "NEGATIVE"
    if n > 0.0005:
        return "POSITIVE"

    return "NEUTRAL"


def make_key(row):
    symbol = clean(first_value(row, [
        "symbol", "ticker", "coin"
    ])).upper()

    side = normalize_side(row)

    created = clean(first_value(row, [
        "created_at", "timestamp", "time", "date"
    ]))

    entry = number(first_value(row, [
        "entry", "entry_price", "price"
    ]))

    if entry is None:
        entry_text = ""
    else:
        entry_text = f"{entry:.8f}"

    if not symbol and not created:
        return None

    return (
        symbol,
        side,
        created,
        entry_text
    )


def group_statistics(rows):
    total = len(rows)

    if total == 0:
        return {
            "total": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "tp1_rate_pct": None,
            "tp2_rate_pct": None,
            "tp3_rate_pct": None
        }

    outcomes = [normalize_outcome(r) for r in rows]

    wins = sum(
        1 for x in outcomes
        if x in ("TP1", "TP2", "TP3")
    )

    losses = sum(
        1 for x in outcomes
        if x == "SL"
    )

    tp1 = sum(1 for x in outcomes if x in ("TP1", "TP2", "TP3"))
    tp2 = sum(1 for x in outcomes if x in ("TP2", "TP3"))
    tp3 = sum(1 for x in outcomes if x == "TP3")

    resolved = wins + losses

    def pct(a, b):
        return round(a / b * 100, 2) if b else None

    return {
        "total": total,
        "resolved": resolved,
        "wins": wins,
        "losses": losses,
        "open_or_other": total - resolved,
        "win_rate_pct": pct(wins, resolved),
        "tp1_rate_pct": pct(tp1, total),
        "tp2_rate_pct": pct(tp2, total),
        "tp3_rate_pct": pct(tp3, total)
    }


def build_group(rows, field_function):
    groups = defaultdict(list)

    for row in rows:
        key = field_function(row)
        groups[str(key)].append(row)

    output = {}

    for key, items in sorted(groups.items()):
        output[key] = group_statistics(items)

    return output


def group_by_side(rows):
    return build_group(rows, normalize_side)


def group_by_symbol(rows):
    return build_group(
        rows,
        lambda r: clean(first_value(
            r, ["symbol", "ticker", "coin"]
        )).upper() or "UNKNOWN"
    )


def group_by_score(rows):
    return build_group(
        rows,
        lambda r: score_bucket(first_value(
            r, ["score", "confidence", "signal_score"]
        ))
    )


def group_by_volume(rows):
    return build_group(
        rows,
        lambda r: volume_bucket(first_value(
            r, ["volume_ratio", "volume", "vol_ratio"]
        ))
    )


def group_by_funding(rows):
    return build_group(
        rows,
        lambda r: funding_bucket(first_value(
            r, ["funding_rate", "funding"]
        ))
    )


def group_by_class(rows):
    return build_group(
        rows,
        lambda r: clean(first_value(
            r, ["market_class", "signal_class", "class", "trend"]
        )).upper() or "UNKNOWN"
    )


def group_by_side_score(rows):
    return build_group(
        rows,
        lambda r: normalize_side(r) + "_" + score_bucket(
            first_value(r, ["score", "confidence", "signal_score"])
        )
    )


def calculate_excursion(rows):
    mfe_values = []
    mae_values = []

    for row in rows:
        mfe = number(first_value(row, [
            "mfe", "mfe_pct", "max_favorable_excursion"
        ]))

        mae = number(first_value(row, [
            "mae", "mae_pct", "max_adverse_excursion"
        ]))

        if mfe is not None:
            mfe_values.append(mfe)

        if mae is not None:
            mae_values.append(mae)

    def average(values):
        return round(sum(values) / len(values), 4) if values else None

    return {
        "mfe_samples": len(mfe_values),
        "average_mfe": average(mfe_values),
        "mae_samples": len(mae_values),
        "average_mae": average(mae_values)
    }


def calculate_data_quality(signals, results):
    return {
        "signals_rows": len(signals),
        "results_rows": len(results),
        "signals_file_exists": os.path.exists(SIGNALS_FILE),
        "results_file_exists": os.path.exists(RESULTS_FILE),
        "signals_columns": list(signals[0].keys()) if signals else [],
        "results_columns": list(results[0].keys()) if results else []
    }


def match_results(signals, results):
    result_map = {}

    for result in results:
        key = make_key(result)

        if key:
            result_map[key] = result

    matched = []
    unmatched = 0

    for signal in signals:
        key = make_key(signal)

        if key and key in result_map:
            merged = dict(signal)
            merged.update(result_map[key])
            matched.append(merged)
        else:
            unmatched += 1

    # If result rows already contain all signal information,
    # use them directly as the primary analysis dataset.
    if results:
        return results, {
            "matched_signals": len(matched),
            "unmatched_signals": unmatched,
            "analysis_source": "evaluation_results"
        }

    return signals, {
        "matched_signals": 0,
        "unmatched_signals": len(signals),
        "analysis_source": "signals_only"
    }


def build_learning_insights(report):
    insights = []

    sides = report.get("by_side", {})

    for side, stats in sides.items():
        rate = stats.get("win_rate_pct")

        if rate is not None and stats.get("resolved", 0) >= 10:
            if rate < 40:
                insights.append({
                    "type": "WARNING",
                    "area": side,
                    "message": "Historical win rate is weak. Review this direction's filters."
                })

            elif rate >= 60:
                insights.append({
                    "type": "POSITIVE",
                    "area": side,
                    "message": "Historical performance is relatively strong. Continue monitoring."
                })

    scores = report.get("by_score", {})

    for bucket, stats in scores.items():
        rate = stats.get("win_rate_pct")

        if rate is not None and stats.get("resolved", 0) >= 10:
            if rate < 40:
                insights.append({
                    "type": "WARNING",
                    "area": "SCORE_" + bucket,
                    "message": "This score range has weak historical performance."
                })

    if report["summary"]["resolved_signals"] < 20:
        insights.append({
            "type": "LOW_SAMPLE",
            "area": "DATA",
            "message": "Sample size is too small for reliable conclusions."
        })

    if not insights:
        insights.append({
            "type": "INFO",
            "area": "GENERAL",
            "message": "Collect more evaluated signals before drawing conclusions."
        })

    return insights


def main():
    os.makedirs(DATA_DIR, exist_ok=True)

    signals = read_csv(SIGNALS_FILE)
    results = read_csv(RESULTS_FILE)

    rows, matching_info = match_results(signals, results)

    all_stats = group_statistics(rows)

    outcomes = Counter(normalize_outcome(r) for r in rows)

    resolved = sum(
        1 for r in rows
        if normalize_outcome(r) in ("TP1", "TP2", "TP3", "SL")
    )

    report = {
        "version": VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),

        "summary": {
            "total_signals": len(signals),
            "total_evaluated": len(results),
            "analysis_rows": len(rows),
            "resolved_signals": resolved,
            "outcomes": dict(outcomes),
            **all_stats
        },

        "matching": matching_info,

        "by_side": group_by_side(rows),
        "by_symbol": group_by_symbol(rows),
        "by_score": group_by_score(rows),
        "by_side_and_score": group_by_side_score(rows),
        "by_volume": group_by_volume(rows),
        "by_funding": group_by_funding(rows),
        "by_market_class": group_by_class(rows),

        "excursion_analysis": calculate_excursion(rows),

        "data_quality": calculate_data_quality(
            signals, results
        ),

        "learning_insights": []
    }

    report["learning_insights"] = build_learning_insights(report)

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2
        )

    print("=" * 55)
    print("MUFFI QUANT V5.3 ADVANCED ANALYSIS")
    print("=" * 55)
    print("Signals:", len(signals))
    print("Evaluated:", len(results))
    print("Analyzed:", len(rows))
    print("Resolved:", resolved)
    print("Win rate:", report["summary"].get("win_rate_pct"))
    print("TP1 rate:", report["summary"].get("tp1_rate_pct"))
    print("TP2 rate:", report["summary"].get("tp2_rate_pct"))
    print("TP3 rate:", report["summary"].get("tp3_rate_pct"))
    print("Insights:", len(report["learning_insights"]))
    print("Output:", OUTPUT_FILE)
    print("=" * 55)


if __name__ == "__main__":
    main()
