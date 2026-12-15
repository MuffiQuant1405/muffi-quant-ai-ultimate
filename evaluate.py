#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.0 - EVALUATION ENGINE
Gate.io USDT Perpetual Futures
SIGNAL ONLY - NO REAL ORDERS

Core protections:
- Closed 5m candles only
- No fabricated results when candle history is incomplete
- Detect missing candles and stop at the last continuous candle
- Conservative SL-first handling when TP and SL occur in one candle
- Preserve existing signal records
- EXPIRED is not counted as a win or loss
- No automatic parameter changes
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


# ---------------- CONFIG ----------------

API = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"
INTERVAL = "5m"
TF_SECONDS = 300

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"
LEARNING_FILE = "data/learning.json"

MAX_AGE_HOURS = 168
CHUNK_HOURS = 24
REQUEST_TIMEOUT = 20
MAX_RETRIES = 4

FINAL_STATES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
    "EXPIRED",
}

FIELDS = [
    "signal_id",
    "created_at",
    "symbol",
    "side",
    "model",
    "class",
    "score",
    "reasons",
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
    "mfe_r",
    "mae_r",
    "realized_r",
    "evaluated_at",
    "last_checked_ts",
    "candles_checked",
    "data_status",
]

HEADERS = {
    "Accept": "application/json",
    "User-Agent": "MUFFI-QUANT-V6"
}

session = requests.Session()
session.headers.update(HEADERS)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# ---------------- BASIC HELPERS ----------------

def utc_now():
    return datetime.now(timezone.utc)


def utc_iso():
    return utc_now().isoformat()


def parse_timestamp(value):
    if not value:
        raise ValueError("Missing timestamp")

    value = str(value).strip()

    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"Invalid timestamp: {value}")

    if dt.tzinfo is None:
        raise ValueError("Timestamp must include timezone")

    return int(dt.timestamp())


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


def ensure_data_dir():
    os.makedirs("data", exist_ok=True)


def signal_identifier(row):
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
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def get_field(row, *names):
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return value
    return ""


# ---------------- CSV ----------------

def read_csv(path):
    if not os.path.exists(path):
        return []

    with open(path, "r", newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def write_csv(path, rows, fields):
    temp_path = path + ".tmp"

    with open(temp_path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=fields,
            extrasaction="ignore"
        )
        writer.writeheader()

        for row in rows:
            writer.writerow({
                field: row.get(field, "")
                for field in fields
            })

    os.replace(temp_path, path)


# ---------------- GATE.IO DATA ----------------

def parse_candle(item):
    """
    Gate futures candle response:
    t, o, h, l, c
    """

    try:
        if isinstance(item, dict):
            timestamp = int(item["t"])
            high = float(item["h"])
            low = float(item["l"])
            close = float(item["c"])
            open_price = float(item["o"])
        else:
            return None

        if timestamp <= 0:
            return None

        if min(open_price, high, low, close) <= 0:
            return None

        if high < low:
            return None

        if high < max(open_price, close):
            return None

        if low > min(open_price, close):
            return None

        return {
            "t": timestamp,
            "o": open_price,
            "h": high,
            "l": low,
            "c": close,
        }

    except (KeyError, TypeError, ValueError):
        return None


def fetch_candles(symbol, start_ts, end_ts):
    """
    Fetches candles in chunks.
    Returns (candles, error).
    An API failure is never interpreted as an empty market.
    """

    all_candles = []
    chunk_seconds = CHUNK_HOURS * 3600
    cursor = start_ts

    while cursor <= end_ts:
        chunk_end = min(
            cursor + chunk_seconds - TF_SECONDS,
            end_ts
        )

        params = {
            "contract": symbol,
            "interval": INTERVAL,
            "from": cursor,
            "to": chunk_end,
        }

        response_data = None
        last_error = None

        for attempt in range(MAX_RETRIES):
            try:
                response = session.get(
                    f"{API}/futures/{SETTLE}/candlesticks",
                    params=params,
                    timeout=REQUEST_TIMEOUT,
                )

                if response.status_code == 429:
                    time.sleep(2 ** attempt)
                    continue

                response.raise_for_status()
                response_data = response.json()
                break

            except Exception as exc:
                last_error = str(exc)
                time.sleep(1 + attempt)

        if response_data is None:
            return None, (
                f"API_ERROR at {cursor}: {last_error}"
            )

        if not isinstance(response_data, list):
            return None, "INVALID_API_RESPONSE"

        for item in response_data:
            candle = parse_candle(item)
            if candle is not None:
                if start_ts <= candle["t"] <= end_ts:
                    all_candles.append(candle)

        cursor = chunk_end + TF_SECONDS

    unique = {}

    for candle in all_candles:
        unique[candle["t"]] = candle

    return sorted(unique.values(), key=lambda x: x["t"]), None


# ---------------- VALIDATION ----------------

def validate_signal(row):
    symbol = str(row.get("symbol", "")).strip()
    side = str(row.get("side", "")).strip().upper()

    entry = number(row.get("entry"))
    stop = number(get_field(row, "stop_loss", "sl"))
    tp1 = number(row.get("tp1"))
    tp2 = number(row.get("tp2"))
    tp3 = number(row.get("tp3"))

    if not symbol:
        raise ValueError("Missing symbol")

    if side not in ("LONG", "SHORT"):
        raise ValueError("Invalid side")

    if None in (entry, stop, tp1, tp2, tp3):
        raise ValueError("Missing or invalid price")

    if min(entry, stop, tp1, tp2, tp3) <= 0:
        raise ValueError("Prices must be positive")

    if side == "LONG":
        if not stop < entry < tp1 < tp2 < tp3:
            raise ValueError("Invalid LONG price structure")
    else:
        if not tp3 < tp2 < tp1 < entry < stop:
            raise ValueError("Invalid SHORT price structure")

    risk = abs(entry - stop)

    if risk <= 0:
        raise ValueError("Invalid risk distance")

    created_ts = parse_timestamp(row.get("created_at"))

    return {
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "risk": risk,
        "created_ts": created_ts,
    }


def check_continuity(candles, start_ts, end_ts):
    """
    Returns the continuous candles and the first missing timestamp.
    """

    expected = list(range(
        start_ts,
        end_ts + 1,
        TF_SECONDS
    ))

    by_time = {c["t"]: c for c in candles}

    continuous = []

    for timestamp in expected:
        candle = by_time.get(timestamp)

        if candle is None:
            return continuous, timestamp

        continuous.append(candle)

    return continuous, None


# ---------------- EVALUATION ----------------

def evaluate_one(row, previous=None):
    previous = previous or {}

    result = dict(row)

    signal_id = (
        row.get("signal_id")
        or signal_identifier(row)
    )

    result["signal_id"] = signal_id

    try:
        info = validate_signal(row)
    except Exception as exc:
        result["data_status"] = "INVALID_SIGNAL"
        result["outcome"] = "INVALID"
        result["evaluated_at"] = utc_iso()
        logging.error(
            "Invalid signal %s: %s",
            signal_id,
            exc
        )
        return result

    if previous.get("outcome") in FINAL_STATES:
        return dict(previous)

    now_ts = int(time.time())
    last_closed_ts = (
        now_ts // TF_SECONDS
    ) * TF_SECONDS - TF_SECONDS

    first_candle_ts = (
        info["created_ts"] // TF_SECONDS
    ) * TF_SECONDS + TF_SECONDS

    previous_cursor = int(
        number(previous.get("last_checked_ts")) or 0
    )

    if previous_cursor > 0:
        first_candle_ts = max(
            first_candle_ts,
            previous_cursor + TF_SECONDS
        )

    result.update({
        "entry": info["entry"],
        "stop_loss": info["stop"],
        "tp1": info["tp1"],
        "tp2": info["tp2"],
        "tp3": info["tp3"],
    })

    result["tp1_hit"] = truth(previous.get("tp1_hit"))
    result["tp2_hit"] = truth(previous.get("tp2_hit"))
    result["tp3_hit"] = truth(previous.get("tp3_hit"))
    result["stop_hit"] = truth(previous.get("stop_hit"))

    mfe = number(previous.get("mfe_r")) or 0.0
    mae = number(previous.get("mae_r")) or 0.0

    checked = int(
        number(previous.get("candles_checked")) or 0
    )

    if first_candle_ts > last_closed_ts:
        result["data_status"] = "WAITING_FOR_CLOSED_CANDLE"
        result["evaluated_at"] = utc_iso()
        return result

    max_age_ts = (
        info["created_ts"] +
        MAX_AGE_HOURS * 3600
    )

    evaluation_end = min(last_closed_ts, max_age_ts)

    candles, error = fetch_candles(
        info["symbol"],
        first_candle_ts,
        evaluation_end
    )

    if error:
        result["data_status"] = error
        result["evaluated_at"] = utc_iso()
        logging.warning(
            "%s: %s",
            signal_id,
            error
        )
        return result

    continuous, missing_ts = check_continuity(
        candles,
        first_candle_ts,
        evaluation_end
    )

    if missing_ts is not None:
        result["data_status"] = (
            f"DATA_GAP:{missing_ts}"
        )
    else:
        result["data_status"] = "OK"

    side = info["side"]
    entry = info["entry"]
    stop = info["stop"]
    tp1 = info["tp1"]
    tp2 = info["tp2"]
    tp3 = info["tp3"]
    risk = info["risk"]

    tp1_hit = truth(result["tp1_hit"])
    tp2_hit = truth(result["tp2_hit"])
    tp3_hit = truth(result["tp3_hit"])
    stop_hit = truth(result["stop_hit"])

    outcome = str(previous.get("outcome", "OPEN"))

    last_processed = previous_cursor

    for candle in continuous:
        high = candle["h"]
        low = candle["l"]

        if side == "LONG":
            favorable = (high - entry) / risk
            adverse = (entry - low) / risk

            hit_stop = low <= stop
            hit_tp1 = high >= tp1
            hit_tp2 = high >= tp2
            hit_tp3 = high >= tp3

        else:
            favorable = (entry - low) / risk
            adverse = (high - entry) / risk

            hit_stop = high >= stop
            hit_tp1 = low <= tp1
            hit_tp2 = low <= tp2
            hit_tp3 = low <= tp3

        mfe = max(mfe, favorable, 0.0)
        mae = max(mae, adverse, 0.0)

        # Conservative rule:
        # If stop and target occur in the same candle,
        # stop is considered first.

        if hit_stop:
            stop_hit = True

            if tp2_hit:
                outcome = "SL_AFTER_TP2"
            elif tp1_hit:
                outcome = "SL_AFTER_TP1"
            else:
                outcome = "SL"

            last_processed = candle["t"]
            break

        if hit_tp1:
            tp1_hit = True

        if hit_tp2:
            tp1_hit = True
            tp2_hit = True

        if hit_tp3:
            tp1_hit = True
            tp2_hit = True
            tp3_hit = True
            outcome = "TP3"
            last_processed = candle["t"]
            break

        last_processed = candle["t"]

    checked += len(continuous)

    result.update({
        "tp1_hit": tp1_hit,
        "tp2_hit": tp2_hit,
        "tp3_hit": tp3_hit,
        "stop_hit": stop_hit,
        "outcome": outcome,
        "mfe_r": round(mfe, 5),
        "mae_r": round(mae, 5),
        "last_checked_ts": last_processed,
        "candles_checked": checked,
        "evaluated_at": utc_iso(),
    })

    # Expiration only when the entire history up to the
    # expiration boundary has been checked continuously.

    if (
        outcome == "OPEN"
        and result["data_status"] == "OK"
        and last_closed_ts >= max_age_ts
        and last_processed >= (
            max_age_ts // TF_SECONDS
        ) * TF_SECONDS - TF_SECONDS
    ):
        result["outcome"] = "EXPIRED"

    # No realized R is claimed from candle touches.
    # Actual fills, fees and slippage are not available.
    result["realized_r"] = ""

    return result


# ---------------- LEARNING SUMMARY ----------------

def build_learning(results):
    """
    Expired, invalid and open signals are excluded
    from win/loss statistics.
    """

    completed = [
        row for row in results
        if row.get("outcome") in {
            "TP3",
            "SL",
            "SL_AFTER_TP1",
            "SL_AFTER_TP2",
        }
    ]

    counts = Counter(
        row.get("outcome", "")
        for row in results
    )

    by_symbol = defaultdict(
        lambda: Counter()
    )

    by_side = defaultdict(
        lambda: Counter()
    )

    for row in completed:
        outcome = row.get("outcome")
        symbol = row.get("symbol", "UNKNOWN")
        side = row.get("side", "UNKNOWN")

        by_symbol[symbol][outcome] += 1
        by_side[side][outcome] += 1

    total = len(completed)
    wins = counts["TP3"]

    report = {
        "version": "V6.0",
        "generated_at": utc_iso(),
        "mode": "SIGNAL_ONLY",
        "real_orders_enabled": False,
        "automatic_parameter_changes": False,
        "scanner_changes_authorized": False,
        "total_records": len(results),
        "completed_non_expired": total,
        "tp3_successes": wins,
        "tp3_rate_pct": (
            round(100 * wins / total, 2)
            if total else None
        ),
        "outcomes": dict(counts),
        "expired_excluded_from_win_rate": True,
        "realized_profitability_available": False,
        "warning": (
            "TP/SL candle touches are not proof of actual fills. "
            "Fees, slippage, funding and intrabar sequence "
            "are not fully known."
        ),
        "by_symbol": {
            key: dict(value)
            for key, value in by_symbol.items()
        },
        "by_side": {
            key: dict(value)
            for key, value in by_side.items()
        },
    }

    return report


# ---------------- MAIN ----------------

def main():
    ensure_data_dir()

    if not os.path.exists(SIGNALS_FILE):
        logging.warning(
            "No signals file found: %s",
            SIGNALS_FILE
        )
        return

    signals = read_csv(SIGNALS_FILE)
    previous_rows = read_csv(RESULTS_FILE)

    previous_map = {}

    for old in previous_rows:
        old_id = old.get("signal_id")

        if old_id:
            if old_id in previous_map:
                logging.error(
                    "Duplicate result ID detected: %s",
                    old_id
                )
                continue

            previous_map[old_id] = old

    processed = {}
    seen_signal_ids = set()

    for signal in signals:
        signal_id = (
            signal.get("signal_id")
            or signal_identifier(signal)
        )

        if signal_id in seen_signal_ids:
            logging.error(
                "Duplicate input signal ignored: %s",
                signal_id
            )
            continue

        seen_signal_ids.add(signal_id)

        signal["signal_id"] = signal_id

        previous = previous_map.get(signal_id)

        try:
            result = evaluate_one(
                signal,
                previous
            )
        except Exception:
            logging.exception(
                "Unexpected evaluation error: %s",
                signal_id
            )

            result = dict(signal)
            result["signal_id"] = signal_id
            result["data_status"] = "INTERNAL_ERROR"
            result["evaluated_at"] = utc_iso()

            if previous:
                result.update(previous)

        processed[signal_id] = result

    # Preserve old results even if a signal is no longer
    # present in the current signals.csv file.

    for old_id, old_row in previous_map.items():
        if old_id not in processed:
            processed[old_id] = old_row

    final_rows = list(processed.values())

    write_csv(
        RESULTS_FILE,
        final_rows,
        FIELDS
    )

    learning = build_learning(final_rows)

    temp_path = LEARNING_FILE + ".tmp"

    with open(temp_path, "w", encoding="utf-8") as file:
        json.dump(
            learning,
            file,
            ensure_ascii=False,
            indent=2
        )

    os.replace(temp_path, LEARNING_FILE)

    logging.info("MUFFI QUANT V6.0 evaluation completed")
    logging.info(
        "Total records: %s",
        learning["total_records"]
    )
    logging.info(
        "Completed non-expired: %s",
        learning["completed_non_expired"]
    )
    logging.info(
        "TP3 rate: %s",
        learning["tp3_rate_pct"]
    )


if __name__ == "__main__":
    main()
