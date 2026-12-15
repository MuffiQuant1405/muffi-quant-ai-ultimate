
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.0
ADAPTIVE ANALYSIS ENGINE

SIGNAL ONLY
NO REAL ORDERS
NO AUTOMATIC PARAMETER CHANGES

Inputs:
    data/signals.csv
    data/evaluation_results.csv

Outputs:
    data/advanced_analysis.json
    data/adaptive_profile.json
"""

import os
import csv
import json
import math
import hashlib
import logging
from datetime import datetime, timezone
from collections import Counter, defaultdict


# ==================================================
# CONFIG
# ==================================================

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"

ANALYSIS_FILE = "data/advanced_analysis.json"
PROFILE_FILE = "data/adaptive_profile.json"

VERSION = "V6.0"

VALID_OUTCOMES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
}

EXCLUDED_OUTCOMES = {
    "OPEN",
    "EXPIRED",
    "INVALID",
    "ERROR",
    "",
}

PRIOR_ALPHA = 2.0
PRIOR_BETA = 3.0

MIN_GLOBAL_SAMPLES = 30
MIN_CONTEXT_SAMPLES = 20

TRAINING_WARNING_SAMPLES = 50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# ==================================================
# HELPERS
# ==================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ensure_dir():
    os.makedirs("data", exist_ok=True)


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


def safe_timestamp(value):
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


def signal_id(row):
    existing = str(row.get("signal_id", "")).strip()

    if existing:
        return existing

    raw = "|".join([
        str(row.get("created_at", "")),
        str(row.get("symbol", "")),
        str(row.get("side", "")),
        str(row.get("entry", "")),
        str(row.get("stop_loss", row.get("sl", ""))),
        str(row.get("tp1", "")),
        str(row.get("tp2", "")),
        str(row.get("tp3", "")),
    ])

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:24]


def normalized_side(value):
    side = str(value or "").strip().upper()

    if side in ("LONG", "SHORT"):
        return side

    return "UNKNOWN"


def normalized_outcome(value):
    return str(value or "").strip().upper()


# ==================================================
# SCORE AND VOLUME GROUPS
# ==================================================

def score_band(value):
    score = safe_float(value)

    if score is None:
        return "UNKNOWN"

    if score < 60:
        return "BELOW_60"

    if score < 70:
        return "60_69"

    if score < 80:
        return "70_79"

    if score < 90:
        return "80_89"

    return "90_PLUS"


def volume_band(row):
    """
    Uses an existing categorical volume label when available.
    Does not invent a volume classification from missing data.
    """

    candidates = [
        row.get("volume_band"),
        row.get("volume_class"),
        row.get("volume_category"),
    ]

    for value in candidates:
        if value:
            label = str(value).strip().upper()

            aliases = {
                "VERY HIGH": "VERY_HIGH",
                "VERY-HIGH": "VERY_HIGH",
                "NORMAL": "NORMAL",
                "LOW": "LOW",
                "HIGH": "HIGH",
                "VERY_HIGH": "VERY_HIGH",
            }

            return aliases.get(label, label[:30])

    return "UNKNOWN"


# ==================================================
# DATA QUALITY AND DUPLICATES
# ==================================================

def merge_records(signal_rows, result_rows):

    signals = {}
    results = {}

    duplicate_signals = []
    duplicate_results = []
    conflicting_results = []

    for row in signal_rows:
        sid = signal_id(row)

        if sid in signals:
            duplicate_signals.append(sid)
            continue

        copy = dict(row)
        copy["signal_id"] = sid
        signals[sid] = copy

    for row in result_rows:
        sid = signal_id(row)

        if sid in results:
            duplicate_results.append(sid)

            old = results[sid]

            old_outcome = normalized_outcome(
                old.get("outcome")
            )
            new_outcome = normalized_outcome(
                row.get("outcome")
            )

            if old_outcome != new_outcome:
                conflicting_results.append({
                    "signal_id": sid,
                    "first_outcome": old_outcome,
                    "duplicate_outcome": new_outcome,
                })

            continue

        copy = dict(row)
        copy["signal_id"] = sid
        results[sid] = copy

    merged = []

    for sid, result in results.items():

        source = signals.get(sid, {})

        combined = dict(source)
        combined.update(result)
        combined["signal_id"] = sid

        merged.append(combined)

    return (
        merged,
        {
            "duplicate_signal_ids": len(duplicate_signals),
            "duplicate_result_ids": len(duplicate_results),
            "conflicting_duplicate_results": conflicting_results,
            "signals_without_evaluation": len(
                set(signals) - set(results)
            ),
            "evaluations_without_source_signal": len(
                set(results) - set(signals)
            ),
        }
    )


# ==================================================
# DATA VALIDATION
# ==================================================

def validate_record(row):

    outcome = normalized_outcome(
        row.get("outcome")
    )

    if outcome not in VALID_OUTCOMES:
        return False, "NOT_COMPLETED"

    if str(row.get("data_status", "OK")).startswith("DATA_GAP"):
        return False, "INCOMPLETE_HISTORY"

    if str(row.get("data_status", "OK")) not in (
        "OK",
        "",
    ):
        return False, "UNTRUSTED_DATA_STATUS"

    side = normalized_side(row.get("side"))

    if side == "UNKNOWN":
        return False, "INVALID_SIDE"

    score = safe_float(row.get("score"))

    if score is None or not 0 <= score <= 100:
        return False, "INVALID_SCORE"

    entry = safe_float(row.get("entry"))
    stop = safe_float(
        row.get("stop_loss", row.get("sl"))
    )

    if entry is None or stop is None:
        return False, "INVALID_PRICES"

    if entry <= 0 or stop <= 0 or entry == stop:
        return False, "INVALID_PRICES"

    timestamp = safe_timestamp(
        row.get("created_at")
    )

    if timestamp is None:
        return False, "INVALID_TIMESTAMP"

    return True, "VALID"


# ==================================================
# STATISTICS
# ==================================================

def wilson_interval(wins, total, z=1.96):

    if total <= 0:
        return None, None

    p = wins / total

    denominator = 1 + z * z / total

    center = (
        p + z * z / (2 * total)
    ) / denominator

    margin = (
        z * math.sqrt(
            (p * (1 - p) / total)
            + z * z / (4 * total * total)
        )
        / denominator
    )

    return (
        round(max(0.0, center - margin), 5),
        round(min(1.0, center + margin), 5),
    )


def calculate_stats(rows):

    total = len(rows)

    wins = sum(
        1 for row in rows
        if normalized_outcome(row.get("outcome")) == "TP3"
    )

    losses = total - wins

    raw_rate = wins / total if total else None

    alpha = PRIOR_ALPHA + wins
    beta = PRIOR_BETA + losses

    bayesian_rate = alpha / (alpha + beta)

    lower, upper = wilson_interval(wins, total)

    return {
        "samples": total,
        "tp3_successes": wins,
        "non_tp3_outcomes": losses,
        "raw_tp3_rate_pct": (
            round(raw_rate * 100, 2)
            if raw_rate is not None else None
        ),
        "bayesian_tp3_rate_pct": round(
            bayesian_rate * 100, 2
        ),
        "wilson_95_lower_pct": (
            round(lower * 100, 2)
            if lower is not None else None
        ),
        "wilson_95_upper_pct": (
            round(upper * 100, 2)
            if upper is not None else None
        ),
        "prior": {
            "alpha": PRIOR_ALPHA,
            "beta": PRIOR_BETA,
        },
    }


# ==================================================
# GROUP ANALYSIS
# ==================================================

def group_analysis(rows, key_function):

    groups = defaultdict(list)

    for row in rows:
        key = key_function(row)
        groups[key].append(row)

    output = {}

    for key, group in sorted(groups.items()):

        stats = calculate_stats(group)

        if stats["samples"] < MIN_CONTEXT_SAMPLES:
            status = "INSUFFICIENT_SAMPLES"

        elif stats["bayesian_tp3_rate_pct"] >= 55:
            status = "PROMISING_CONTEXT"

        elif stats["bayesian_tp3_rate_pct"] <= 35:
            status = "WEAK_CONTEXT"

        else:
            status = "NEUTRAL_CONTEXT"

        stats["status"] = status

        output[key] = stats

    return output


# ==================================================
# CHRONOLOGICAL ANALYSIS
# ==================================================

def chronological_analysis(rows):

    ordered = sorted(
        rows,
        key=lambda x: (
            safe_timestamp(x.get("created_at")) or 0,
            x.get("signal_id", "")
        )
    )

    if len(ordered) < 10:
        return {
            "status": "INSUFFICIENT_DATA",
            "samples": len(ordered),
        }

    split = int(len(ordered) * 0.70)

    training = ordered[:split]
    recent = ordered[split:]

    return {
        "status": "DESCRIPTIVE_ONLY",
        "method": "CHRONOLOGICAL_70_30",
        "training": calculate_stats(training),
        "recent_unseen_period": calculate_stats(recent),
        "warning": (
            "This is a descriptive time split, not proof "
            "of independent strategy profitability."
        ),
    }


# ==================================================
# MAIN ANALYSIS
# ==================================================

def main():

    ensure_dir()

    signal_rows = read_csv(SIGNALS_FILE)
    result_rows = read_csv(RESULTS_FILE)

    (
        merged,
        duplicate_report
    ) = merge_records(
        signal_rows,
        result_rows
    )

    valid_rows = []
    rejected = Counter()

    for row in merged:

        valid, reason = validate_record(row)

        if valid:
            valid_rows.append(row)
        else:
            rejected[reason] += 1

    outcomes = Counter(
        normalized_outcome(row.get("outcome"))
        for row in merged
    )

    # ---------------- GLOBAL ----------------

    global_stats = calculate_stats(valid_rows)

    if len(valid_rows) < MIN_GLOBAL_SAMPLES:
        global_status = "INSUFFICIENT_GLOBAL_SAMPLES"
    else:
        global_status = "ANALYSIS_AVAILABLE_NOT_APPROVED"

    # ---------------- GROUPS ----------------

    by_side = group_analysis(
        valid_rows,
        lambda r: normalized_side(r.get("side"))
    )

    by_score = group_analysis(
        valid_rows,
        lambda r: score_band(r.get("score"))
    )

    by_volume = group_analysis(
        valid_rows,
        lambda r: volume_band(r)
    )

    by_context = group_analysis(
        valid_rows,
        lambda r: (
            normalized_side(r.get("side"))
            + "|"
            + score_band(r.get("score"))
            + "|"
            + volume_band(r)
        )
    )

    # ---------------- RECENT DATA ----------------

    recent_report = chronological_analysis(
        valid_rows
    )

    # ---------------- DATA QUALITY ----------------

    data_quality = {
        "input_signals": len(signal_rows),
        "input_evaluations": len(result_rows),
        "merged_records": len(merged),
        "valid_completed_records": len(valid_rows),
        "rejected_records": dict(rejected),
        "outcome_counts": dict(outcomes),
        "duplicates": duplicate_report,
        "expired_excluded": True,
        "open_excluded": True,
        "incomplete_history_excluded": True,
    }

    # ---------------- ANALYSIS REPORT ----------------

    analysis = {
        "version": VERSION,
        "generated_at": now_iso(),
        "mode": "ADVISORY_ANALYSIS_ONLY",
        "real_orders_enabled": False,
        "automatic_parameter_changes": False,
        "scanner_changes_authorized": False,
        "global_status": global_status,
        "global": global_stats,
        "by_side": by_side,
        "by_score_band": by_score,
        "by_volume_band": by_volume,
        "by_combined_context": by_context,
        "chronological_analysis": recent_report,
        "data_quality": data_quality,
        "limitations": [
            "TP3 is a candle-touch outcome, not proof of a real fill.",
            "Fees, slippage and funding are not included.",
            "Intrabar price sequence is not fully known.",
            "Expired signals are not classified as wins or losses.",
            "Small groups are not reliable evidence.",
            "Bayesian estimates are descriptive, not guaranteed probabilities.",
            "No automatic scanner changes are permitted.",
        ],
    }

    # ---------------- ADAPTIVE PROFILE ----------------

    eligible_contexts = {}

    for key, stats in by_context.items():

        if stats["samples"] < MIN_CONTEXT_SAMPLES:
            continue

        if stats["status"] not in (
            "PROMISING_CONTEXT",
            "WEAK_CONTEXT",
        ):
            continue

        eligible_contexts[key] = {
            "samples": stats["samples"],
            "bayesian_tp3_rate_pct": (
                stats["bayesian_tp3_rate_pct"]
            ),
            "status": stats["status"],
            "wilson_95_lower_pct": (
                stats["wilson_95_lower_pct"]
            ),
            "wilson_95_upper_pct": (
                stats["wilson_95_upper_pct"]
            ),
        }

    profile = {
        "version": VERSION,
        "generated_at": now_iso(),
        "learning_status": (
            "ADVISORY_ANALYSIS_READY"
            if len(valid_rows) >= MIN_GLOBAL_SAMPLES
            else "INSUFFICIENT_DATA"
        ),
        "global_samples": len(valid_rows),
        "global_tp3_rate_pct": (
            global_stats["raw_tp3_rate_pct"]
        ),
        "minimum_global_samples": MIN_GLOBAL_SAMPLES,
        "minimum_context_samples": MIN_CONTEXT_SAMPLES,
        "eligible_contexts": eligible_contexts,
        "automatic_parameter_changes": False,
        "scanner_changes_authorized": False,
        "real_orders_enabled": False,
        "recommendation": (
            "Collect more validated observations. "
            "Do not modify scanner filters from this report alone."
        ),
    }

    # ---------------- SAVE ----------------

    write_json(ANALYSIS_FILE, analysis)
    write_json(PROFILE_FILE, profile)

    logging.info("MUFFI QUANT V6.0 analysis completed")
    logging.info("Valid completed records: %s", len(valid_rows))
    logging.info("Global TP3 rate: %s", global_stats["raw_tp3_rate_pct"])
    logging.info("Global status: %s", global_status)
    logging.info("Eligible contexts: %s", len(eligible_contexts))


if __name__ == "__main__":
    main()
