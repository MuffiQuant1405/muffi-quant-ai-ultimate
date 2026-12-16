#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.3 - EVALUATION ENGINE
Gate.io USDT Perpetual Futures
SIGNAL ONLY - NO REAL ORDERS

- Closed 5m candles only.
- SL-first handling for ambiguous candles.
- Same-candle targets are never credited before SL.
- Preserves previous data on API errors.
- Stops at the first missing candle.
- Rebuilds legacy outcomes without proof.
- No fabricated fills or realized PnL.
- No automatic parameter changes.
"""

import os
import csv
import json
import time
import hashlib
import logging
from datetime import datetime, timezone
from collections import Counter, defaultdict

import requests

VERSION = "V6.3"

API = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"
INTERVAL = "5m"
TF = 300

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"
LEARNING_FILE = "data/learning.json"

MAX_AGE_HOURS = 168
CHUNK_HOURS = 24
REQUEST_TIMEOUT = 20
MAX_RETRIES = 4

FINAL_STATES = {
    "TP3", "SL", "SL_AFTER_TP1",
    "SL_AFTER_TP2", "EXPIRED"
}

COUNTED_OUTCOMES = {
    "TP3", "SL", "SL_AFTER_TP1", "SL_AFTER_TP2"
}

FIELDS = [
    "signal_id", "created_at", "symbol", "side",
    "model", "class", "score", "reasons",
    "entry", "stop_loss", "tp1", "tp2", "tp3",
    "tp1_hit", "tp2_hit", "tp3_hit", "stop_hit",
    "outcome", "mfe_r", "mae_r",
    "max_favorable_r", "max_adverse_r", "realized_r",
    "evaluated_at", "last_checked_ts",
    "candles_checked", "data_status",
    "history_status", "history_gap_ts",
    "outcome_data_status", "outcome_confirmed_at",
    "outcome_candle_ts", "evaluation_version"
]

session = requests.Session()
session.headers.update({
    "Accept": "application/json",
    "User-Agent": "MUFFI-QUANT-V6.3"
})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


def utc_now():
    return datetime.now(timezone.utc)


def utc_iso():
    return utc_now().isoformat()


def number(value):
    try:
        result = float(value)
        if result != result or abs(result) == float("inf"):
            return None
        return result
    except (TypeError, ValueError):
        return None


def truth(value):
    return str(value).strip().lower() in {
        "1", "true", "yes", "y"
    }


def parse_timestamp(value):
    if not value:
        raise ValueError("Missing timestamp")

    dt = datetime.fromisoformat(
        str(value).strip().replace("Z", "+00:00")
    )

    if dt.tzinfo is None:
        raise ValueError("Timestamp must include timezone")

    return int(dt.timestamp())


def ceil_to_candle(timestamp):
    return ((int(timestamp) + TF - 1) // TF) * TF


def floor_to_candle(timestamp):
    return (int(timestamp) // TF) * TF


def ensure_data_dir():
    os.makedirs("data", exist_ok=True)


def read_csv(path):
    if not os.path.exists(path):
        return []

    with open(
        path, "r", newline="", encoding="utf-8-sig"
    ) as file:
        return list(csv.DictReader(file))


def write_csv(path, rows):
    temp_path = path + ".tmp"

    with open(
        temp_path, "w", newline="", encoding="utf-8"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=FIELDS,
            extrasaction="ignore"
        )

        writer.writeheader()

        for row in rows:
            writer.writerow({
                field: row.get(field, "")
                for field in FIELDS
            })

    os.replace(temp_path, path)


def signal_identifier(row):
    raw = "|".join(
        str(row.get(key, ""))
        for key in (
            "created_at", "symbol", "side",
            "entry", "stop_loss", "sl",
            "tp1", "tp2", "tp3"
        )
    )

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:24]


def signal_fingerprint(row):
    try:
        created = parse_timestamp(row.get("created_at"))
    except Exception:
        created = str(row.get("created_at", "")).strip()

    prices = []

    for key in (
        "entry", "stop_loss", "sl",
        "tp1", "tp2", "tp3"
    ):
        value = number(row.get(key))
        prices.append(
            "" if value is None
            else format(value, ".12g")
        )

    return (
        created,
        str(row.get("symbol", "")).strip().upper(),
        str(row.get("side", "")).strip().upper(),
        tuple(prices)
    )


def validate_signal(row):
    symbol = str(row.get("symbol", "")).strip()
    side = str(row.get("side", "")).strip().upper()

    entry = number(row.get("entry"))
    stop = number(
        row.get("stop_loss") or row.get("sl")
    )

    tp1 = number(row.get("tp1"))
    tp2 = number(row.get("tp2"))
    tp3 = number(row.get("tp3"))

    if not symbol:
        raise ValueError("Missing symbol")

    if side not in ("LONG", "SHORT"):
        raise ValueError("Invalid side")

    if any(
        value is None or value <= 0
        for value in (entry, stop, tp1, tp2, tp3)
    ):
        raise ValueError("Invalid prices")

    if side == "LONG":
        if not stop < entry < tp1 < tp2 < tp3:
            raise ValueError("Invalid LONG structure")
    else:
        if not tp3 < tp2 < tp1 < entry < stop:
            raise ValueError("Invalid SHORT structure")

    created_ts = parse_timestamp(
        row.get("created_at")
    )

    return {
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "risk": abs(entry - stop),
        "created_ts": created_ts
    }
