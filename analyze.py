
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5.5
ADVANCED OUTCOME ANALYSIS & ADVISORY LEARNING

Gate.io USDT Futures
Signal only - NO REAL ORDERS

Features:
- Separates TP touches from final outcomes
- Separates SL, SL_AFTER_TP1 and SL_AFTER_TP2
- Performance by side, score, volume and signal class
- Bayesian-smoothed adaptive context analysis
- MFE / MAE analysis
- Preserves advisory-only learning
- No automatic scanner parameter changes
"""

import os
import csv
import json
import math
from datetime import datetime, timezone
from collections import Counter, defaultdict


# =====================================================
# CONFIG
# =====================================================

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"

ANALYSIS_FILE = "data/advanced_analysis.json"
PROFILE_FILE = "data/adaptive_profile.json"

VERSION = "V5.5"

MIN_CONTEXT_SAMPLES = 8
MIN_GLOBAL_SAMPLES = 30

# Bayesian prior: conservative neutral baseline
PRIOR_ALPHA = 2.0
PRIOR_BETA = 3.0

# No automatic changes
AUTO_CHANGES = False


# =====================================================
# HELPERS
# =====================================================

def now_utc():
    return datetime.now(timezone.utc).isoformat()


def number(value, default=None):
    try:
        if value is None or str(value).strip() == "":
            return default

        result = float(value)

        if not math.isfinite(result):
            return default

        return result

    except (ValueError, TypeError):
        return default


def read_csv(path):
    if not os.path.exists(path):
        return []

    with open(path, "r", encoding="utf-8-sig",
              newline="") as file:
        return list(csv.DictReader(file))


def save_json(path, data):
    temp = path + ".tmp"

    with open(temp, "w", encoding="utf-8") as file:
        json.dump(
            data,
            file,
            indent=2,
            ensure_ascii=False
        )

    os.replace(temp, path)


def truth(value):
    return str(value).strip().lower() in (
        "true", "1", "yes"
    )


def band_score(value):
    score = number(value)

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


def band_volume(value):
    ratio = number(value)

    if ratio is None:
        return "UNKNOWN"
    if ratio < 0.8:
        return "LOW"
    if ratio < 1.2:
        return "NORMAL"
    if ratio < 1.8:
        return "HIGH"

    return "VERY_HIGH"


def safe_rate(wins, total):
    if total <= 0:
        return None

    return round(wins / total * 100, 2)


def mean(values):
    valid = [
        x for x in values
        if x is not None
    ]

    if not valid:
        return None

    return round(sum(valid) / len(valid), 4)


def get_outcome(row):
    return str(
        row.get("outcome", "UNKNOWN")
    ).strip().upper()


def is_resolved(row):
    return get_outcome(row) in {
        "TP3",
        "SL",
        "SL_AFTER_TP1",
        "SL_AFTER_TP2",
        "EXPIRED"
    }


def is_terminal_win(row):
    # TP3 is the only full-target terminal success.
    # TP1 / TP2 touches are reported separately.
    return get_outcome(row) == "TP3"


def summarize(rows):

    total = len(rows)

    resolved = [
        row for row in rows
        if is_resolved(row)
    ]

    wins = sum(
        is_terminal_win(row)
        for row in resolved
    )

    outcomes = Counter(
        get_outcome(row)
        for row in rows
    )

    tp1 = sum(
        truth(row.get("tp1_hit"))
        for row in rows
    )

    tp2 = sum(
        truth(row.get("tp2_hit"))
        for row in rows
    )

    tp3 = sum(
        truth(row.get("tp3_hit"))
        for row in rows
    )

    sl_before_tp1 = sum(
        get_outcome(row) == "SL"
        for row in resolved
    )

    sl_after_tp1 = sum(
        get_outcome(row) == "SL_AFTER_TP1"
        for row in resolved
    )

    sl_after_tp2 = sum(
        get_outcome(row) == "SL_AFTER_TP2"
        for row in resolved
    )

    expired = sum(
        get_outcome(row) == "EXPIRED"
        for row in resolved
    )

    mfe = [
        number(row.get("max_favorable_r"))
        for row in rows
    ]

    mae = [
        number(row.get("max_adverse_r"))
        for row in rows
    ]

    realized = [
        number(row.get("realized_r"))
        for row in rows
    ]

    realized = [
        x for x in realized
        if x is not None
    ]

    return {
        "total_signals": total,
        "resolved_signals": len(resolved),
        "open_signals": total - len(resolved),

        "wins_tp3": wins,
        "losses_or_non_tp3": len(resolved) - wins,

        "tp3_terminal_win_rate_pct": safe_rate(
            wins, len(resolved)
        ),

        "tp1_touches": tp1,
        "tp2_touches": tp2,
        "tp3_touches": tp3,

        "tp1_touch_rate_pct": safe_rate(tp1, total),
        "tp2_touch_rate_pct": safe_rate(tp2, total),
        "tp3_touch_rate_pct": safe_rate(tp3, total),

        "sl_before_tp1": sl_before_tp1,
        "sl_after_tp1": sl_after_tp1,
        "sl_after_tp2": sl_after_tp2,
        "expired": expired,

        "outcomes": dict(outcomes),

        "average_mfe_r": mean(mfe),
        "average_mae_r": mean(mae),

        "realized_r_samples": len(realized),
        "average_realized_r": mean(realized),

        "realized_r_note": (
            "Only existing non-empty realized_r values are used. "
            "No hypothetical PnL is invented."
        )
    }


# =====================================================
# GROUP ANALYSIS
# =====================================================

def group_analysis(rows, key_function):

    groups = defaultdict(list)

    for row in rows:
        groups[str(key_function(row))].append(row)

    output = {}

    for key, items in groups.items():
        output[key] = summarize(items)

    return output


# =====================================================
# ADAPTIVE CONTEXT ENGINE
# =====================================================

def bayesian_rate(wins, losses):

    alpha = PRIOR_ALPHA + wins
    beta = PRIOR_BETA + losses

    return alpha / (alpha + beta)


def context_learning(rows):

    resolved = [
        row for row in rows
        if is_resolved(row)
    ]

    groups = defaultdict(list)

    for row in resolved:

        side = str(
            row.get("side", "UNKNOWN")
        ).upper()

        score = band_score(
            row.get("score")
        )

        volume = band_volume(
            row.get("volume_ratio")
        )

        key = f"{side}|{score}|{volume}"

        groups[key].append(row)

    total_wins = sum(
        is_terminal_win(row)
        for row in resolved
    )

    total_losses = len(resolved) - total_wins

    global_rate = bayesian_rate(
        total_wins,
        total_losses
    )

    rules = []

    for key, items in groups.items():

        wins = sum(
            is_terminal_win(row)
            for row in items
        )

        losses = len(items) - wins
        samples = len(items)

        smoothed = bayesian_rate(
            wins,
            losses
        )

        adjustment = (
            smoothed - global_rate
        ) * 100

        if samples < MIN_CONTEXT_SAMPLES:
            status = "INSUFFICIENT_DATA"

        elif adjustment >= 8:
            status = "POSITIVE_CONTEXT"

        elif adjustment <= -8:
            status = "WEAK_CONTEXT"

        else:
            status = "NEUTRAL_CONTEXT"

        rules.append({
            "context": key,
            "samples": samples,
            "tp3_wins": wins,
            "non_tp3_results": losses,

            "raw_tp3_rate_pct": safe_rate(
                wins, samples
            ),

            "bayesian_tp3_rate_pct": round(
                smoothed * 100, 2
            ),

            "global_bayesian_rate_pct": round(
                global_rate * 100, 2
            ),

            "difference_from_global_pct": round(
                adjustment, 2
            ),

            "status": status,

            "action": "ADVISORY_ONLY"
        })

    rules.sort(
        key=lambda item: (
            item["samples"],
            item["difference_from_global_pct"]
        ),
        reverse=True
    )

    return {
        "global_win_rate_pct": round(
            global_rate * 100, 2
        ),

        "global_resolved_samples": len(resolved),

        "rules": rules
    }


# =====================================================
# DATA QUALITY
# =====================================================

def data_quality(rows):

    required = [
        "signal_id",
        "symbol",
        "side",
        "entry",
        "stop_loss",
        "tp1",
        "tp2",
        "tp3",
        "outcome"
    ]

    missing = Counter()

    for row in rows:
        for field in required:
            if str(row.get(field, "")).strip() == "":
                missing[field] += 1

    duplicate_ids = 0
    seen = set()

    for row in rows:
        sid = row.get("signal_id", "")

        if sid and sid in seen:
            duplicate_ids += 1

        if sid:
            seen.add(sid)

    return {
        "rows": len(rows),
        "missing_required_fields": dict(missing),
        "duplicate_signal_ids": duplicate_ids,
        "mfe_samples": sum(
            number(row.get("max_favorable_r")) is not None
            for row in rows
        ),
        "mae_samples": sum(
            number(row.get("max_adverse_r")) is not None
            for row in rows
        ),
        "realized_r_samples": sum(
            number(row.get("realized_r")) is not None
            for row in rows
        )
    }


# =====================================================
# MAIN
# =====================================================

def main():

    os.makedirs("data", exist_ok=True)

    signals = read_csv(SIGNALS_FILE)
    rows = read_csv(RESULTS_FILE)

    # Ignore duplicate result IDs.
    unique = {}

    for row in rows:
        sid = str(row.get("signal_id", "")).strip()

        if sid:
            unique[sid] = row

    rows = list(unique.values())

    overall = summarize(rows)

    resolved = [
        row for row in rows
        if is_resolved(row)
    ]

    by_side = group_analysis(
        rows,
        lambda r: r.get("side", "UNKNOWN").upper()
    )

    by_symbol = group_analysis(
        rows,
        lambda r: r.get("symbol", "UNKNOWN")
    )

    by_score = group_analysis(
        rows,
        lambda r: band_score(r.get("score"))
    )

    by_volume = group_analysis(
        rows,
        lambda r: band_volume(r.get("volume_ratio"))
    )

    by_class = group_analysis(
        rows,
        lambda r: (
            str(r.get("signal_class", "")).strip()
            or "UNKNOWN"
        )
    )

    by_side_score = group_analysis(
        rows,
        lambda r: (
            str(r.get("side", "UNKNOWN")).upper()
            + "|"
            + band_score(r.get("score"))
        )
    )

    learning = context_learning(rows)

    total_resolved = len(resolved)

    if total_resolved < MIN_GLOBAL_SAMPLES:
        learning_status = "COLLECTING_DATA"
    else:
        learning_status = "ADVISORY_ANALYSIS_READY"

    analysis = {
        "version": VERSION,
        "generated_at": now_utc(),

        "summary": overall,

        "by_side": by_side,
        "by_symbol": by_symbol,
        "by_score": by_score,
        "by_volume": by_volume,
        "by_signal_class": by_class,
        "by_side_and_score": by_side_score,

        "learning": {
            "status": learning_status,
            "global_bayesian_tp3_rate_pct":
                learning["global_win_rate_pct"],
            "context_rules": learning["rules"],
            "minimum_context_samples":
                MIN_CONTEXT_SAMPLES,
            "automatic_parameter_changes": False
        },

        "data_quality": data_quality(rows),

        "methodology": {
            "terminal_win_definition": (
                "TP3 is counted as a terminal full-target success."
            ),
            "tp1_tp2_definition": (
                "TP1 and TP2 are touch metrics, not independent wins."
            ),
            "sl_after_tp1": (
                "TP1 was touched before a later stop."
            ),
            "sl_after_tp2": (
                "TP2 was touched before a later stop."
            ),
            "same_candle_rule": (
                "The evaluator gives SL priority if SL and TP "
                "are touched in the same candle."
            ),
            "realized_r": (
                "Not estimated without a defined exit and "
                "partial-position model."
            ),
            "performance_warning": (
                "These are candle-based signal simulations, "
                "not actual fills or guaranteed trading results."
            )
        }
    }

    profile = {
        "version": VERSION,
        "generated_at": now_utc(),

        "total_signals": len(rows),
        "resolved_samples": total_resolved,

        "global_win_rate": round(
            overall["tp3_terminal_win_rate_pct"] or 0,
            2
        ),

        "global_bayesian_win_rate_pct":
            learning["global_win_rate_pct"],

        "learning_status": learning_status,

        "adaptive_rules": learning["rules"],

        "automatic_parameter_changes": AUTO_CHANGES,

        "scanner_changes_authorized": False,

        "note": (
            "Advisory learning only. "
            "No automatic parameter changes or live orders."
        )
    }

    save_json(ANALYSIS_FILE, analysis)
    save_json(PROFILE_FILE, profile)

    print("====================================")
    print("MUFFI QUANT", VERSION)
    print("====================================")

    print("Signals:", len(signals))
    print("Evaluation rows:", len(rows))
    print("Resolved:", total_resolved)
    print("Open:", overall["open_signals"])

    print("TP3 terminal wins:", overall["wins_tp3"])
    print("TP3 rate:", overall["tp3_terminal_win_rate_pct"])

    print("TP1 touches:", overall["tp1_touches"])
    print("TP2 touches:", overall["tp2_touches"])

    print("SL before TP1:", overall["sl_before_tp1"])
    print("SL after TP1:", overall["sl_after_tp1"])
    print("SL after TP2:", overall["sl_after_tp2"])

    print("Average MFE:", overall["average_mfe_r"])
    print("Average MAE:", overall["average_mae_r"])

    print("Realized R samples:", overall["realized_r_samples"])

    print("Adaptive rules:", len(learning["rules"]))
    print("Learning:", learning_status)

    print("Automatic changes: DISABLED")
    print("Live orders: DISABLED")

    print("====================================")
    print("Saved:", ANALYSIS_FILE)
    print("Saved:", PROFILE_FILE)
    print("MUFFI QUANT V5.5 COMPLETE")


if __name__ == "__main__":
    main()
