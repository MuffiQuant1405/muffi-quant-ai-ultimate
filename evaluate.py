
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5.2 - HISTORICAL BACKFILL & ADAPTIVE DATA ENGINE

Gate.io USDT Futures
Signal only - NO REAL ORDERS

Features:
- Incremental 5m candle evaluation
- Historical MFE / MAE backfill
- Recovery of score and signal class from signals.csv
- TP / SL outcome tracking
- Performance by symbol, side, class and score
- Persistent learning statistics
- Safe preservation of finalized historical outcomes
- No automatic parameter changes
"""

import os
import csv
import json
import time
import hashlib
import logging
import requests

from datetime import datetime, timezone, timedelta
from collections import Counter, defaultdict


# =====================================================
# CONFIGURATION
# =====================================================

BASE_URL = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"
INTERVAL = "5m"

CANDLE_SECONDS = 300
CHUNK_HOURS = 24
MAX_AGE_HOURS = 168

REQUEST_TIMEOUT = 20
MAX_RETRIES = 3

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"
LEARNING_FILE = "data/learning.json"

MIN_ANALYSIS_SAMPLES = 100

FIELDS = [
    "signal_id",
    "created_at",
    "symbol",
    "side",
    "model",
    "signal_class",
    "score",
    "reasons",
    "risk_pct",
    "volume_ratio",
    "change_24h",
    "funding_rate",
    "open_interest_usd",
    "entry",
    "stop_loss",
    "tp1",
    "tp2",
    "tp3",
    "tp1_hit",
    "tp2_hit",
    "tp3_hit",
    "stop_hit",
    "outcome",
    "max_favorable_r",
    "max_adverse_r",
    "realized_r",
    "evaluated_at",
    "last_checked_ts",
    "candles_checked"
]

FINAL_STATES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
    "EXPIRED"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

session = requests.Session()
session.headers.update({
    "Accept": "application/json",
    "User-Agent": "MUFFI-QUANT-V5.2"
})


# =====================================================
# HELPERS
# =====================================================

def now_utc():
    return datetime.now(timezone.utc)


def parse_time(value):
    value = str(value).strip()

    if value.endswith("Z"):
        value = value[:-1] + "+00:00"

    dt = datetime.fromisoformat(value)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(timezone.utc)


def to_float(value, default=None):
    try:
        result = float(value)

        if result != result:
            return default

        return result

    except (TypeError, ValueError):
        return default


def floor_candle(timestamp):
    return (
        int(timestamp) // CANDLE_SECONDS
    ) * CANDLE_SECONDS


def ceil_next_candle(timestamp):
    return (
        (int(timestamp) // CANDLE_SECONDS) + 1
    ) * CANDLE_SECONDS


def make_signal_id(row):
    raw = "|".join([
        str(row.get("created_at", "")),
        str(row.get("symbol", "")),
        str(row.get("side", "")),
        str(row.get("entry", "")),
        str(row.get("stop_loss", "")),
        str(row.get("tp1", "")),
        str(row.get("tp2", "")),
        str(row.get("tp3", ""))
    ])

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:20]


def read_csv(path):
    if not os.path.exists(path):
        return []

    with open(
        path,
        "r",
        newline="",
        encoding="utf-8-sig"
    ) as f:
        return list(csv.DictReader(f))


def save_csv(path, rows):
    temp = path + ".tmp"

    with open(
        temp,
        "w",
        newline="",
        encoding="utf-8"
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=FIELDS
        )

        writer.writeheader()

        for row in rows:
            writer.writerow({
                key: row.get(key, "")
                for key in FIELDS
            })

    os.replace(temp, path)


def save_learning(data):
    temp = LEARNING_FILE + ".tmp"

    with open(
        temp,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            data,
            f,
            indent=2,
            ensure_ascii=False
        )

    os.replace(temp, LEARNING_FILE)


def ensure_files():
    os.makedirs("data", exist_ok=True)

    if not os.path.exists(RESULTS_FILE):
        save_csv(RESULTS_FILE, [])

    if not os.path.exists(LEARNING_FILE):
        save_learning({
            "version": "V5.2",
            "total_evaluated": 0,
            "learning_status": "COLLECTING_DATA",
            "automatic_parameter_changes": False
        })


def score_band(value):
    score = to_float(value)

    if score is None:
        return "UNKNOWN"

    if score < 60:
        return "BELOW_60"

    if score < 70:
        return "60_69"

    if score < 80:
        return "70_79"

    return "80_PLUS"


def first_value(row, names):
    for name in names:
        value = row.get(name)

        if value is not None and str(value).strip() != "":
            return value

    return ""


def enrich_signal(signal, previous=None):
    """
    Recover metadata from the original signal.
    Existing non-empty signal metadata has priority.
    """

    result = dict(signal)

    aliases = {
        "model": ["model"],
        "signal_class": [
            "signal_class",
            "class",
            "signal_type"
        ],
        "score": [
            "score",
            "signal_score",
            "confidence_score"
        ],
        "reasons": [
            "reasons",
            "reason"
        ],
        "risk_pct": ["risk_pct"],
        "volume_ratio": ["volume_ratio"],
        "change_24h": ["change_24h"],
        "funding_rate": ["funding_rate"],
        "open_interest_usd": [
            "open_interest_usd",
            "open_interest"
        ]
    }

    for target, sources in aliases.items():

        value = first_value(signal, sources)

        if value == "" and previous:
            value = previous.get(target, "")

        result[target] = value

    return result


# =====================================================
# GATE.IO CANDLE DOWNLOAD
# =====================================================

def fetch_candles(contract, start_ts, end_ts):

    if start_ts >= end_ts:
        return []

    url = (
        BASE_URL
        + "/futures/"
        + SETTLE
        + "/candlesticks"
    )

    all_candles = []
    cursor = int(start_ts)

    chunk_seconds = CHUNK_HOURS * 3600

    while cursor < end_ts:

        chunk_end = min(
            cursor + chunk_seconds,
            int(end_ts)
        )

        params = {
            "contract": contract,
            "interval": INTERVAL,
            "from": cursor,
            "to": chunk_end
        }

        success = False

        for attempt in range(MAX_RETRIES):

            try:
                response = session.get(
                    url,
                    params=params,
                    timeout=REQUEST_TIMEOUT
                )

                response.raise_for_status()

                data = response.json()

                if not isinstance(data, list):
                    raise ValueError(
                        "Unexpected candle response"
                    )

                all_candles.extend(data)
                success = True
                break

            except Exception as exc:

                logging.warning(
                    "%s attempt %s failed: %s",
                    contract,
                    attempt + 1,
                    exc
                )

                time.sleep(
                    1.5 * (attempt + 1)
                )

        if not success:
            return None

        cursor = chunk_end
        time.sleep(0.15)

    unique = {}

    for candle in all_candles:

        try:
            timestamp = int(candle["t"])

            if start_ts <= timestamp < end_ts:

                unique[timestamp] = {
                    "time": timestamp,
                    "high": float(candle["h"]),
                    "low": float(candle["l"]),
                    "close": float(candle["c"])
                }

        except (
            KeyError,
            TypeError,
            ValueError
        ):
            continue

    return [
        unique[t]
        for t in sorted(unique)
    ]


# =====================================================
# CURSOR
# =====================================================

def get_start_cursor(signal, previous, created):

    initial = ceil_next_candle(
        created.timestamp()
    )

    if previous:

        stored = to_float(
            previous.get("last_checked_ts")
        )

        if stored is not None and stored > 0:

            return max(
                initial,
                int(stored) + CANDLE_SECONDS
            )

        old_evaluated = previous.get(
            "evaluated_at"
        )

        if old_evaluated:

            try:
                old_ts = floor_candle(
                    parse_time(
                        old_evaluated
                    ).timestamp()
                )

                return max(
                    initial,
                    old_ts - CANDLE_SECONDS
                )

            except Exception:
                pass

    return initial


def needs_backfill(previous, signal):
    """
    Finalized old records are revisited only if
    their historical metrics or metadata are missing.
    """

    if not previous:
        return False

    missing_metrics = (
        to_float(previous.get("max_favorable_r")) is None
        or to_float(previous.get("max_adverse_r")) is None
    )

    missing_metadata = any(
        str(previous.get(field, "")).strip() == ""
        and str(signal.get(field, "")).strip() != ""
        for field in [
            "model",
            "signal_class",
            "score",
            "reasons"
        ]
    )

    return missing_metrics or missing_metadata


# =====================================================
# SIGNAL EVALUATION
# =====================================================

def evaluate_with_candles(
    signal,
    previous,
    candles,
    current_time,
    preserve_final=False
):

    created = parse_time(
        signal["created_at"]
    )

    side = str(
        signal["side"]
    ).strip().upper()

    symbol = str(
        signal["symbol"]
    ).strip()

    entry = to_float(signal.get("entry"))
    stop = to_float(signal.get("stop_loss"))

    tp1 = to_float(signal.get("tp1"))
    tp2 = to_float(signal.get("tp2"))
    tp3 = to_float(signal.get("tp3"))

    if not all(
        x is not None and x > 0
        for x in [
            entry,
            stop,
            tp1,
            tp2,
            tp3
        ]
    ):
        raise ValueError("Invalid signal prices")

    if side not in ("LONG", "SHORT"):
        raise ValueError("Invalid signal side")

    if side == "LONG":

        if not stop < entry < tp1 <= tp2 <= tp3:
            raise ValueError("Invalid LONG levels")

    else:

        if not stop > entry > tp1 >= tp2 >= tp3:
            raise ValueError("Invalid SHORT levels")

    risk = abs(entry - stop)

    if risk <= 0:
        raise ValueError("Invalid risk distance")

    final_previous = (
        previous
        and previous.get("outcome") in FINAL_STATES
    )

    # For historical backfill, calculate excursions
    # from the beginning instead of using old partial
    # cursor values.

    if preserve_final and final_previous:

        tp1_hit = False
        tp2_hit = False
        tp3_hit = False
        stop_hit = False

        outcome = "OPEN"

        checked_before = 0
        last_checked = 0

        mfe = 0.0
        mae = 0.0

    else:

        tp1_hit = (
            previous.get("tp1_hit") == "true"
            if previous else False
        )

        tp2_hit = (
            previous.get("tp2_hit") == "true"
            if previous else False
        )

        tp3_hit = (
            previous.get("tp3_hit") == "true"
            if previous else False
        )

        stop_hit = (
            previous.get("stop_hit") == "true"
            if previous else False
        )

        outcome = (
            previous.get("outcome", "OPEN")
            if previous else "OPEN"
        )

        checked_before = int(
            to_float(
                previous.get("candles_checked")
            ) or 0
        ) if previous else 0

        last_checked = int(
            to_float(
                previous.get("last_checked_ts")
            ) or 0
        ) if previous else 0

        mfe = to_float(
            previous.get("max_favorable_r"),
            0.0
        ) if previous else 0.0

        mae = to_float(
            previous.get("max_adverse_r"),
            0.0
        ) if previous else 0.0

    checked_now = 0

    for candle in candles:

        high = candle["high"]
        low = candle["low"]

        checked_now += 1
        last_checked = candle["time"]

        if side == "LONG":

            favorable = (high - entry) / risk
            adverse = (entry - low) / risk

            sl_touched = low <= stop
            hit1 = high >= tp1
            hit2 = high >= tp2
            hit3 = high >= tp3

        else:

            favorable = (entry - low) / risk
            adverse = (high - entry) / risk

            sl_touched = high >= stop
            hit1 = low <= tp1
            hit2 = low <= tp2
            hit3 = low <= tp3

        mfe = max(mfe, favorable, 0.0)
        mae = max(mae, adverse, 0.0)

        # Conservative same-candle rule:
        # SL has priority over TP.

        if sl_touched:

            stop_hit = True

            if tp2_hit:
                outcome = "SL_AFTER_TP2"

            elif tp1_hit:
                outcome = "SL_AFTER_TP1"

            else:
                outcome = "SL"

            break

        if hit1:
            tp1_hit = True

        if hit2:
            tp2_hit = True
            tp1_hit = True

        if hit3:

            tp3_hit = True
            tp2_hit = True
            tp1_hit = True

            outcome = "TP3"
            break

    if outcome == "OPEN":

        age = current_time - created

        if age >= timedelta(hours=MAX_AGE_HOURS):
            outcome = "EXPIRED"

    # Preserve previously finalized outcome and hit flags
    # during historical metric backfill.

    if preserve_final and final_previous:

        outcome = previous.get("outcome", outcome)

        tp1_hit = previous.get("tp1_hit") == "true"
        tp2_hit = previous.get("tp2_hit") == "true"
        tp3_hit = previous.get("tp3_hit") == "true"
        stop_hit = previous.get("stop_hit") == "true"

    metadata = enrich_signal(signal, previous)

    result = {
        "signal_id": make_signal_id(signal),
        "created_at": signal["created_at"],
        "symbol": symbol,
        "side": side,

        "model": metadata.get("model", ""),
        "signal_class": metadata.get("signal_class", ""),
        "score": metadata.get("score", ""),
        "reasons": metadata.get("reasons", ""),

        "risk_pct": metadata.get("risk_pct", ""),
        "volume_ratio": metadata.get("volume_ratio", ""),
        "change_24h": metadata.get("change_24h", ""),
        "funding_rate": metadata.get("funding_rate", ""),
        "open_interest_usd": metadata.get(
            "open_interest_usd", ""
        ),

        "entry": entry,
        "stop_loss": stop,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,

        "tp1_hit": str(tp1_hit).lower(),
        "tp2_hit": str(tp2_hit).lower(),
        "tp3_hit": str(tp3_hit).lower(),
        "stop_hit": str(stop_hit).lower(),

        "outcome": outcome,

        "max_favorable_r": round(mfe, 4),
        "max_adverse_r": round(mae, 4),

        # Realized PnL is not estimated without
        # a defined partial-exit model.
        "realized_r": (
            previous.get("realized_r", "")
            if previous else ""
        ),

        "evaluated_at": current_time.isoformat(),
        "last_checked_ts": last_checked,

        "candles_checked": (
            checked_before + checked_now
        )
    }

    return result


# =====================================================
# GROUP ANALYSIS
# =====================================================

def group_statistics(rows, key_function):

    groups = defaultdict(list)

    for row in rows:
        key = key_function(row)
        groups[str(key)].append(row)

    output = {}

    for key, items in groups.items():

        total = len(items)

        if total == 0:
            continue

        outcomes = Counter(
            row.get("outcome", "")
            for row in items
        )

        tp1 = sum(
            row.get("tp1_hit") == "true"
            for row in items
        )

        tp2 = sum(
            row.get("tp2_hit") == "true"
            for row in items
        )

        tp3 = sum(
            row.get("tp3_hit") == "true"
            for row in items
        )

        stops = sum(
            row.get("stop_hit") == "true"
            for row in items
        )

        mfe_values = [
            to_float(row.get("max_favorable_r"))
            for row in items
        ]

        mae_values = [
            to_float(row.get("max_adverse_r"))
            for row in items
        ]

        mfe_values = [
            x for x in mfe_values
            if x is not None
        ]

        mae_values = [
            x for x in mae_values
            if x is not None
        ]

        output[key] = {
            "samples": total,

            "tp1_hits": tp1,
            "tp2_hits": tp2,
            "tp3_hits": tp3,
            "stop_hits": stops,

            "tp1_rate_pct": round(
                tp1 / total * 100, 2
            ),

            "tp2_rate_pct": round(
                tp2 / total * 100, 2
            ),

            "tp3_rate_pct": round(
                tp3 / total * 100, 2
            ),

            "outcomes": dict(outcomes),

            "average_mfe_r": (
                round(
                    sum(mfe_values) / len(mfe_values),
                    4
                )
                if mfe_values else None
            ),

            "average_mae_r": (
                round(
                    sum(mae_values) / len(mae_values),
                    4
                )
                if mae_values else None
            )
        }

    return output


# =====================================================
# LEARNING ENGINE
# =====================================================

def update_learning(results):

    completed = [
        row for row in results
        if row.get("outcome") in FINAL_STATES
    ]

    open_signals = [
        row for row in results
        if row.get("outcome") == "OPEN"
    ]

    total = len(completed)

    tp1 = sum(
        row.get("tp1_hit") == "true"
        for row in completed
    )

    tp2 = sum(
        row.get("tp2_hit") == "true"
        for row in completed
    )

    tp3 = sum(
        row.get("tp3_hit") == "true"
        for row in completed
    )

    stops = sum(
        row.get("stop_hit") == "true"
        for row in completed
    )

    expired = sum(
        row.get("outcome") == "EXPIRED"
        for row in completed
    )

    stats = {
        "version": "V5.2",

        "total_evaluated": total,
        "open_signals": len(open_signals),

        "tp1_hits": tp1,
        "tp2_hits": tp2,
        "tp3_hits": tp3,
        "stop_hits": stops,
        "expired": expired,

        "tp1_rate_pct": (
            round(tp1 / total * 100, 2)
            if total else 0
        ),

        "tp2_rate_pct": (
            round(tp2 / total * 100, 2)
            if total else 0
        ),

        "tp3_rate_pct": (
            round(tp3 / total * 100, 2)
            if total else 0
        ),

        "outcome_counts": dict(
            Counter(
                row.get("outcome", "")
                for row in completed
            )
        ),

        "performance_by_symbol": group_statistics(
            completed,
            lambda r: r.get("symbol", "UNKNOWN")
        ),

        "performance_by_side": group_statistics(
            completed,
            lambda r: r.get("side", "UNKNOWN")
        ),

        "performance_by_class": group_statistics(
            completed,
            lambda r: (
                r.get("signal_class", "").strip()
                or "UNKNOWN"
            )
        ),

        "performance_by_score": group_statistics(
            completed,
            lambda r: score_band(r.get("score"))
        ),

        "mfe_available_samples": sum(
            to_float(row.get("max_favorable_r")) is not None
            for row in completed
        ),

        "mae_available_samples": sum(
            to_float(row.get("max_adverse_r")) is not None
            for row in completed
        ),

        "learning_status": (
            "COLLECTING_DATA"
            if total < MIN_ANALYSIS_SAMPLES
            else "READY_FOR_ANALYSIS"
        ),

        "automatic_parameter_changes": False,

        "last_updated": now_utc().isoformat()
    }

    save_learning(stats)

    return stats


# =====================================================
# MAIN
# =====================================================

def main():

    ensure_files()

    signals = read_csv(SIGNALS_FILE)
    old_results = read_csv(RESULTS_FILE)

    results = {
        row["signal_id"]: row
        for row in old_results
        if row.get("signal_id")
    }

    current_time = now_utc()

    end_ts = floor_candle(
        current_time.timestamp()
    )

    pending = []

    for original_signal in signals:

        if str(
            original_signal.get("status", "")
        ).strip().upper() != "SENT":
            continue

        sid = make_signal_id(original_signal)

        previous = results.get(sid)

        signal = enrich_signal(
            original_signal,
            previous
        )

        is_final = (
            previous
            and previous.get("outcome") in FINAL_STATES
        )

        backfill = (
            is_final
            and needs_backfill(previous, signal)
        )

        if is_final and not backfill:
            continue

        try:

            created = parse_time(
                signal["created_at"]
            )

            if backfill:
                # Re-download historical candles from
                # signal creation for missing MFE / MAE.
                start = ceil_next_candle(
                    created.timestamp()
                )
            else:
                start = get_start_cursor(
                    signal,
                    previous,
                    created
                )

            if start < end_ts:

                pending.append({
                    "signal": signal,
                    "previous": previous,
                    "signal_id": sid,
                    "start": start,
                    "backfill": backfill
                })

            else:

                if (
                    current_time - created
                    >= timedelta(hours=MAX_AGE_HOURS)
                ):

                    if previous:

                        updated = dict(previous)
                        updated["outcome"] = "EXPIRED"
                        updated["evaluated_at"] = (
                            current_time.isoformat()
                        )

                        results[sid] = updated

                    else:

                        results[sid] = evaluate_with_candles(
                            signal,
                            None,
                            [],
                            current_time
                        )

                elif not previous:

                    results[sid] = evaluate_with_candles(
                        signal,
                        None,
                        [],
                        current_time
                    )

        except Exception as exc:

            logging.error(
                "Invalid signal %s: %s",
                original_signal.get("symbol"),
                exc
            )

    grouped = defaultdict(list)

    for item in pending:

        grouped[
            str(
                item["signal"]["symbol"]
            ).strip()
        ].append(item)

    new_count = 0
    updated_count = 0
    backfilled_count = 0
    errors = 0

    for contract, items in grouped.items():

        earliest = min(
            item["start"]
            for item in items
        )

        candles = fetch_candles(
            contract,
            earliest,
            end_ts
        )

        if candles is None:

            errors += len(items)

            logging.error(
                "Skipping %s: candle download failed",
                contract
            )

            continue

        for item in items:

            signal = item["signal"]
            previous = item["previous"]

            try:

                relevant = [
                    candle
                    for candle in candles
                    if candle["time"] >= item["start"]
                ]

                result = evaluate_with_candles(
                    signal,
                    previous,
                    relevant,
                    current_time,
                    preserve_final=item["backfill"]
                )

                results[item["signal_id"]] = result

                if item["backfill"]:
                    backfilled_count += 1

                elif previous:
                    updated_count += 1

                else:
                    new_count += 1

                logging.info(
                    "%s %s => %s | MFE=%sR | MAE=%sR | Backfill=%s",
                    result["symbol"],
                    result["side"],
                    result["outcome"],
                    result["max_favorable_r"],
                    result["max_adverse_r"],
                    item["backfill"]
                )

            except Exception as exc:

                errors += 1

                logging.exception(
                    "Evaluation failed for %s: %s",
                    contract,
                    exc
                )

    final_results = list(results.values())

    save_csv(
        RESULTS_FILE,
        final_results
    )

    stats = update_learning(
        final_results
    )

    logging.info("================================")
    logging.info("MUFFI QUANT V5.2")
    logging.info("New results: %s", new_count)
    logging.info("Updated results: %s", updated_count)
    logging.info("Historical backfills: %s", backfilled_count)
    logging.info("Errors: %s", errors)

    logging.info(
        "Completed: %s",
        stats["total_evaluated"]
    )

    logging.info(
        "Open: %s",
        stats["open_signals"]
    )

    logging.info(
        "MFE available: %s",
        stats["mfe_available_samples"]
    )

    logging.info(
        "MAE available: %s",
        stats["mae_available_samples"]
    )

    logging.info(
        "Learning: %s",
        stats["learning_status"]
    )

    logging.info(
        "Automatic changes: DISABLED"
    )

    logging.info("================================")


if __name__ == "__main__":
    main()
