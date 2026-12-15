
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5 - SMART OUTCOME EVALUATOR
Gate.io USDT Futures | Signal Only
No real orders are submitted.
"""

import os
import csv
import json
import time
import hashlib
import logging
import requests

from datetime import datetime, timezone, timedelta
from collections import defaultdict

# =====================================================
# CONFIGURATION
# =====================================================

BASE_URL = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"
INTERVAL = "5m"
CANDLE_SECONDS = 300

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"
LEARNING_FILE = "data/learning.json"

MAX_AGE_HOURS = 168
CHUNK_HOURS = 24
REQUEST_TIMEOUT = 20
MAX_RETRIES = 3

FIELDS = [
    "signal_id",
    "created_at",
    "symbol",
    "side",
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
    "evaluated_at",
    "last_checked_ts",
    "candles_checked"
]

FINAL_STATES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
    "SL_AFTER_TP3",
    "EXPIRED"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

session = requests.Session()
session.headers.update({
    "Accept": "application/json",
    "User-Agent": "MUFFI-QUANT-V5"
})


# =====================================================
# TIME AND FILE HELPERS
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


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def floor_candle(timestamp):
    return (int(timestamp) // CANDLE_SECONDS) * CANDLE_SECONDS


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
        json.dump(data, f, indent=2)

    os.replace(temp, LEARNING_FILE)


def ensure_files():
    os.makedirs("data", exist_ok=True)

    if not os.path.exists(RESULTS_FILE):
        save_csv(RESULTS_FILE, [])

    if not os.path.exists(LEARNING_FILE):
        save_learning({
            "version": "V5",
            "total_evaluated": 0,
            "tp1_hits": 0,
            "tp2_hits": 0,
            "tp3_hits": 0,
            "stop_hits": 0,
            "expired": 0,
            "learning_status": "COLLECTING_DATA",
            "automatic_parameter_changes": False,
            "last_updated": None
        })


# =====================================================
# GATE.IO CANDLE DOWNLOAD
# =====================================================

def fetch_candles(contract, start_ts, end_ts):
    """
    Download only the required time range.
    Requests are split into 24-hour chunks.
    Failed chunks return None; they are not treated
    as empty market data.
    """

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
                    "%s request attempt %s failed: %s",
                    contract,
                    attempt + 1,
                    exc
                )
                time.sleep(1.5 * (attempt + 1))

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

        except (KeyError, TypeError, ValueError):
            continue

    return [
        unique[t]
        for t in sorted(unique)
    ]


# =====================================================
# SIGNAL CURSOR
# =====================================================

def get_start_cursor(signal, previous, created):
    """
    Resume from the last checked candle.
    For older evaluator records without a cursor,
    recheck one candle to avoid missing a boundary.
    """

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

        old_evaluated = previous.get("evaluated_at")

        if old_evaluated:
            try:
                old_ts = floor_candle(
                    parse_time(old_evaluated).timestamp()
                )

                return max(
                    initial,
                    old_ts - CANDLE_SECONDS
                )
            except Exception:
                pass

    return initial


# =====================================================
# SIGNAL EVALUATION
# =====================================================

def evaluate_with_candles(
    signal,
    previous,
    candles,
    current_time
):
    created = parse_time(signal["created_at"])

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
        for x in [entry, stop, tp1, tp2, tp3]
    ):
        raise ValueError("Invalid signal prices")

    if side not in ("LONG", "SHORT"):
        raise ValueError("Invalid signal side")

    if side == "LONG":
        if not stop < entry < tp1 <= tp2 <= tp3:
            raise ValueError("Invalid LONG price levels")
    else:
        if not stop > entry > tp1 >= tp2 >= tp3:
            raise ValueError("Invalid SHORT price levels")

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

    checked_now = 0
    last_checked = (
        int(to_float(previous.get("last_checked_ts")) or 0)
        if previous else 0
    )

    for candle in candles:
        high = candle["high"]
        low = candle["low"]

        checked_now += 1
        last_checked = candle["time"]

        if side == "LONG":
            sl_touched = low <= stop
            hit1 = high >= tp1
            hit2 = high >= tp2
            hit3 = high >= tp3
        else:
            sl_touched = high >= stop
            hit1 = low <= tp1
            hit2 = low <= tp2
            hit3 = low <= tp3

        # Conservative handling:
        # SL takes priority if SL and TP occur
        # inside the same 5-minute candle.
        if sl_touched:
            stop_hit = True

            if tp3_hit:
                outcome = "SL_AFTER_TP3"
            elif tp2_hit:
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

    return {
        "signal_id": make_signal_id(signal),
        "created_at": signal["created_at"],
        "symbol": symbol,
        "side": side,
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
        "evaluated_at": current_time.isoformat(),
        "last_checked_ts": last_checked,
        "candles_checked": checked_before + checked_now
    }


# =====================================================
# LEARNING STATISTICS
# =====================================================

def update_learning(results):
    completed = [
        row for row in results
        if row.get("outcome") in FINAL_STATES
    ]

    stats = {
        "version": "V5",
        "total_evaluated": len(completed),

        "tp1_hits": sum(
            row.get("tp1_hit") == "true"
            for row in completed
        ),

        "tp2_hits": sum(
            row.get("tp2_hit") == "true"
            for row in completed
        ),

        "tp3_hits": sum(
            row.get("tp3_hit") == "true"
            for row in completed
        ),

        "stop_hits": sum(
            row.get("stop_hit") == "true"
            for row in completed
        ),

        "expired": sum(
            row.get("outcome") == "EXPIRED"
            for row in completed
        ),

        "learning_status": (
            "COLLECTING_DATA"
            if len(completed) < 100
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

    for signal in signals:
        if str(
            signal.get("status", "")
        ).strip().upper() != "SENT":
            continue

        sid = make_signal_id(signal)
        previous = results.get(sid)

        if previous and previous.get("outcome") in FINAL_STATES:
            continue

        try:
            created = parse_time(signal["created_at"])

            if current_time - created >= timedelta(
                hours=MAX_AGE_HOURS
            ):
                # Older unresolved signals still need
                # their remaining candles evaluated.
                pass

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
                    "start": start
                })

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
                signal.get("symbol"),
                exc
            )

    # Group pending signals by contract.
    # Each contract is downloaded once per run.
    grouped = defaultdict(list)

    for item in pending:
        grouped[
            str(item["signal"]["symbol"]).strip()
        ].append(item)

    new_count = 0
    updated_count = 0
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
                "Skipping %s because candle download failed",
                contract
            )
            continue

        for item in items:
            signal = item["signal"]
            previous = item["previous"]

            try:
                relevant = [
                    candle for candle in candles
                    if candle["time"] >= item["start"]
                ]

                result = evaluate_with_candles(
                    signal,
                    previous,
                    relevant,
                    current_time
                )

                results[item["signal_id"]] = result

                if previous:
                    updated_count += 1
                else:
                    new_count += 1

                logging.info(
                    "%s %s => %s",
                    result["symbol"],
                    result["side"],
                    result["outcome"]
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

    stats = update_learning(final_results)

    logging.info("================================")
    logging.info("MUFFI QUANT V5 EVALUATOR")
    logging.info("New results: %s", new_count)
    logging.info("Updated results: %s", updated_count)
    logging.info("Errors: %s", errors)
    logging.info(
        "Completed: %s",
        stats["total_evaluated"]
    )
    logging.info("TP1: %s", stats["tp1_hits"])
    logging.info("TP2: %s", stats["tp2_hits"])
    logging.info("TP3: %s", stats["tp3_hits"])
    logging.info("SL: %s", stats["stop_hits"])
    logging.info(
        "Learning: %s",
        stats["learning_status"]
    )
    logging.info("================================")


if __name__ == "__main__":
    main()
