
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V5
Adaptive Learning - Outcome Evaluator
Gate.io USDT Futures
Signal only - No real orders
"""

import os
import csv
import json
import time
import hashlib
import logging
import requests

from datetime import datetime, timezone, timedelta

# =====================================================
# CONFIG
# =====================================================

BASE_URL = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"
LEARNING_FILE = "data/learning.json"

INTERVAL = "5m"
MAX_AGE_HOURS = 168
REQUEST_TIMEOUT = 20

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
    "candles_checked"
]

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
# UTILITIES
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


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def signal_id(row):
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


def ensure_files():
    os.makedirs("data", exist_ok=True)

    if not os.path.exists(RESULTS_FILE):
        with open(
            RESULTS_FILE,
            "w",
            newline="",
            encoding="utf-8"
        ) as f:
            writer = csv.DictWriter(
                f,
                fieldnames=FIELDS
            )
            writer.writeheader()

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
            "last_updated": None
        })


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


def save_learning(data):
    temp = LEARNING_FILE + ".tmp"

    with open(
        temp,
        "w",
        encoding="utf-8"
    ) as f:
        json.dump(data, f, indent=2)

    os.replace(temp, LEARNING_FILE)


def save_results(rows):
    temp = RESULTS_FILE + ".tmp"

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

    os.replace(temp, RESULTS_FILE)


# =====================================================
# GATE.IO CANDLES
# =====================================================

def fetch_candles(contract, start_ts, end_ts):
    url = (
        BASE_URL
        + "/futures/"
        + SETTLE
        + "/candlesticks"
    )

    candles = []
    cursor = start_ts

    while cursor < end_ts:
        chunk_end = min(
            cursor + 12 * 3600,
            end_ts
        )

        params = {
            "contract": contract,
            "interval": INTERVAL,
            "from": int(cursor),
            "to": int(chunk_end)
        }

        try:
            response = session.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT
            )

            response.raise_for_status()

            data = response.json()

            if not isinstance(data, list):
                raise ValueError("Invalid candle response")

            candles.extend(data)

        except Exception as exc:
            logging.error(
                "Candle error %s: %s",
                contract,
                exc
            )
            return None

        cursor = chunk_end
        time.sleep(0.15)

    unique = {}

    for candle in candles:
        try:
            unique[int(candle["t"])] = candle
        except (KeyError, ValueError, TypeError):
            continue

    return [
        unique[t]
        for t in sorted(unique)
    ]


# =====================================================
# EVALUATOR
# =====================================================

def evaluate(signal, current_time):
    created = parse_time(signal["created_at"])

    symbol = str(signal["symbol"]).strip()
    side = str(signal["side"]).strip().upper()

    entry = number(signal.get("entry"))
    stop = number(signal.get("stop_loss"))
    tp1 = number(signal.get("tp1"))
    tp2 = number(signal.get("tp2"))
    tp3 = number(signal.get("tp3"))

    if not all([entry, stop, tp1, tp2, tp3]):
        raise ValueError("Invalid prices")

    if side not in ("LONG", "SHORT"):
        raise ValueError("Invalid side")

    created_ts = int(created.timestamp())

    # Ignore candle containing signal creation.
    start_ts = ((created_ts + 299) // 300) * 300

    now_ts = int(current_time.timestamp())

    # Ignore current unfinished candle.
    end_ts = (now_ts // 300) * 300

    candles = fetch_candles(
        symbol,
        start_ts,
        end_ts
    )

    if candles is None:
        return None

    tp1_hit = False
    tp2_hit = False
    tp3_hit = False
    stop_hit = False

    outcome = "OPEN"
    checked = 0

    for candle in candles:
        high = float(candle["h"])
        low = float(candle["l"])

        checked += 1

        if side == "LONG":
            sl = low <= stop
            hit1 = high >= tp1
            hit2 = high >= tp2
            hit3 = high >= tp3

        else:
            sl = high >= stop
            hit1 = low <= tp1
            hit2 = low <= tp2
            hit3 = low <= tp3

        # Conservative rule:
        # SL has priority inside an ambiguous candle.
        if sl:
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
        if current_time - created >= timedelta(
            hours=MAX_AGE_HOURS
        ):
            outcome = "EXPIRED"

    return {
        "signal_id": signal_id(signal),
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
        "candles_checked": checked
    }


# =====================================================
# LEARNING STATISTICS
# =====================================================

def update_learning(results):
    final_states = {
        "TP3",
        "SL",
        "SL_AFTER_TP1",
        "SL_AFTER_TP2",
        "SL_AFTER_TP3",
        "EXPIRED"
    }

    completed = [
        r for r in results
        if r.get("outcome") in final_states
    ]

    stats = {
        "version": "V5",
        "total_evaluated": len(completed),

        "tp1_hits": sum(
            r.get("tp1_hit") == "true"
            for r in completed
        ),

        "tp2_hits": sum(
            r.get("tp2_hit") == "true"
            for r in completed
        ),

        "tp3_hits": sum(
            r.get("tp3_hit") == "true"
            for r in completed
        ),

        "stop_hits": sum(
            r.get("stop_hit") == "true"
            for r in completed
        ),

        "expired": sum(
            r.get("outcome") == "EXPIRED"
            for r in completed
        ),

        "last_updated": now_utc().isoformat(),

        "learning_status": (
            "COLLECTING_DATA"
            if len(completed) < 100
            else "READY_FOR_ANALYSIS"
        ),

        "automatic_parameter_changes": False
    }

    save_learning(stats)

    return stats


# =====================================================
# MAIN
# =====================================================

def main():
    ensure_files()

    signals = read_csv(SIGNALS_FILE)
    previous = read_csv(RESULTS_FILE)

    results = {
        row["signal_id"]: row
        for row in previous
        if row.get("signal_id")
    }

    final_states = {
        "TP3",
        "SL",
        "SL_AFTER_TP1",
        "SL_AFTER_TP2",
        "SL_AFTER_TP3",
        "EXPIRED"
    }

    current_time = now_utc()

    new_count = 0
    update_count = 0
    errors = 0

    logging.info(
        "Signals loaded: %s",
        len(signals)
    )

    for signal in signals:

        if str(
            signal.get("status", "")
        ).upper() != "SENT":
            continue

        sid = signal_id(signal)

        old = results.get(sid)

        if old and old.get("outcome") in final_states:
            continue

        try:
            result = evaluate(
                signal,
                current_time
            )

            if result is None:
                errors += 1
                continue

            results[sid] = result

            if old:
                update_count += 1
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
                "Evaluation failed: %s",
                exc
            )

    final_results = list(results.values())

    save_results(final_results)

    stats = update_learning(final_results)

    logging.info("==============================")
    logging.info("MUFFI QUANT V5")
    logging.info("New: %s", new_count)
    logging.info("Updated: %s", update_count)
    logging.info("Errors: %s", errors)
    logging.info(
        "Completed: %s",
        stats["total_evaluated"]
    )
    logging.info(
        "TP1: %s",
        stats["tp1_hits"]
    )
    logging.info(
        "TP2: %s",
        stats["tp2_hits"]
    )
    logging.info(
        "TP3: %s",
        stats["tp3_hits"]
    )
    logging.info(
        "SL: %s",
        stats["stop_hits"]
    )
    logging.info(
        "Learning: %s",
        stats["learning_status"]
    )
    logging.info("==============================")


if __name__ == "__main__":
    main()
