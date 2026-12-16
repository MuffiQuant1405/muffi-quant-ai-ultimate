
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.3.2 - EVALUATION ENGINE
Gate.io USDT Perpetual Futures
SIGNAL ONLY - NO REAL ORDERS

Safety:
- Closed 5m candles only.
- Gate.io candle timestamp is candle OPEN time.
- SL has priority when SL and TP are touched in the same candle.
- SL_AFTER_TP1/2 requires TP confirmation in an earlier candle.
- Missing candles stop evaluation; no gap is silently skipped.
- Previous evaluation data is preserved during API errors.
- Confirmed final outcomes are immutable.
- Legacy unverified final outcomes are rebuilt.
- Historical signals absent from signals.csv are retained.
- Duplicate fingerprints are processed once.
- No real orders, no fabricated fills, no automatic parameter changes.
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


# ============================================================
# CONFIGURATION
# ============================================================

VERSION = "V6.3.2"

API = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"
INTERVAL = "5m"
TF = 300

SIGNALS_FILE = "data/signals.csv"
RESULTS_FILE = "data/evaluation_results.csv"
LEARNING_FILE = "data/learning.json"

MAX_AGE_HOURS = 168

# 24 hours = 288 candles on the 5m timeframe.
# Gate.io allows up to 2000 candles per request.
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

COUNTED_OUTCOMES = {
    "TP3",
    "SL",
    "SL_AFTER_TP1",
    "SL_AFTER_TP2",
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
    "max_favorable_r",
    "max_adverse_r",
    "realized_r",
    "evaluated_at",
    "last_checked_ts",
    "candles_checked",
    "data_status",
    "history_status",
    "history_gap_ts",
    "outcome_data_status",
    "outcome_confirmed_at",
    "outcome_candle_ts",
    "evaluation_version",
]

EVALUATION_FIELDS = [
    "tp1_hit",
    "tp2_hit",
    "tp3_hit",
    "stop_hit",
    "outcome",
    "mfe_r",
    "mae_r",
    "max_favorable_r",
    "max_adverse_r",
    "realized_r",
    "evaluated_at",
    "last_checked_ts",
    "candles_checked",
    "data_status",
    "history_status",
    "history_gap_ts",
    "outcome_data_status",
    "outcome_confirmed_at",
    "outcome_candle_ts",
    "evaluation_version",
]

session = requests.Session()

session.headers.update({
    "Accept": "application/json",
    "User-Agent": "MUFFI-QUANT-V6.3.2",
})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)


# ============================================================
# BASIC HELPERS
# ============================================================

def utc_now():
    return datetime.now(timezone.utc)


def utc_iso():
    return utc_now().isoformat()


def number(value):
    try:
        result = float(value)

        if result != result:
            return None

        if abs(result) == float("inf"):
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


def ensure_data_dir():
    os.makedirs("data", exist_ok=True)


# ============================================================
# CSV SAFETY
# ============================================================

def read_csv(path):
    if not os.path.exists(path):
        return []

    with open(
        path,
        "r",
        newline="",
        encoding="utf-8-sig"
    ) as file:

        reader = csv.DictReader(file)

        if not reader.fieldnames:
            raise ValueError(
                "CSV file has no header: " + path
            )

        return list(reader)


def write_csv(path, rows):
    """
    Preserve standard columns and any additional columns
    already present in historical records.
    """

    extra_fields = set()

    for row in rows:
        extra_fields.update(row.keys())

    fieldnames = list(FIELDS)

    for field in sorted(extra_fields):
        if field not in fieldnames:
            fieldnames.append(field)

    temp_path = path + ".tmp"

    with open(
        temp_path,
        "w",
        newline="",
        encoding="utf-8"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=fieldnames,
            extrasaction="ignore"
        )

        writer.writeheader()

        for row in rows:
            writer.writerow({
                field: row.get(field, "")
                for field in fieldnames
            })

    os.replace(temp_path, path)


# ============================================================
# SIGNAL IDENTITY AND VALIDATION
# ============================================================

def signal_identifier(row):
    raw = "|".join(
        str(row.get(key, ""))
        for key in (
            "created_at",
            "symbol",
            "side",
            "entry",
            "stop_loss",
            "sl",
            "tp1",
            "tp2",
            "tp3",
        )
    )

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:24]


def signal_fingerprint(row):
    try:
        created = parse_timestamp(
            row.get("created_at")
        )
    except Exception:
        created = str(
            row.get("created_at", "")
        ).strip()

    prices = []

    for key in (
        "entry",
        "stop_loss",
        "sl",
        "tp1",
        "tp2",
        "tp3",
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
        tuple(prices),
    )


def validate_signal(row):
    symbol = str(
        row.get("symbol", "")
    ).strip()

    side = str(
        row.get("side", "")
    ).strip().upper()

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

    prices = (entry, stop, tp1, tp2, tp3)

    if any(
        value is None or value <= 0
        for value in prices
    ):
        raise ValueError("Missing or invalid prices")

    if side == "LONG":
        if not stop < entry < tp1 < tp2 < tp3:
            raise ValueError(
                "Invalid LONG price structure"
            )

    else:
        if not tp3 < tp2 < tp1 < entry < stop:
            raise ValueError(
                "Invalid SHORT price structure"
            )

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
        "created_ts": created_ts,
    }


# ============================================================
# GATE.IO CANDLE PARSING
# ============================================================

def parse_candle(item):
    try:
        if not isinstance(item, dict):
            return None

        timestamp = int(item["t"])

        op = float(item["o"])
        high = float(item["h"])
        low = float(item["l"])
        close = float(item["c"])

        if timestamp <= 0:
            return None

        if min(op, high, low, close) <= 0:
            return None

        if high < low:
            return None

        if high < max(op, close):
            return None

        if low > min(op, close):
            return None

        if timestamp % TF != 0:
            return None

        return {
            "t": timestamp,
            "o": op,
            "h": high,
            "l": low,
            "c": close,
        }

    except (
        KeyError,
        TypeError,
        ValueError,
    ):
        return None


# ============================================================
# GATE.IO CANDLE FETCHING
# ============================================================

def fetch_candles(symbol, start_ts, end_ts):
    """
    Fetch candles in small time chunks.

    IMPORTANT:
    Gate.io rejects using limit together with from/to.
    This function uses from/to only.

    Empty candle ranges are returned as empty data and
    detected later by continuous_prefix().
    """

    if start_ts > end_ts:
        return [], None

    all_candles = []

    chunk_seconds = CHUNK_HOURS * 3600

    cursor = int(start_ts)
    end_ts = int(end_ts)

    while cursor <= end_ts:

        chunk_end = min(
            cursor + chunk_seconds - TF,
            end_ts
        )

        params = {
            "contract": symbol,
            "interval": INTERVAL,
            "from": cursor,
            "to": chunk_end,
        }

        payload = None
        last_error = "No response"

        for attempt in range(MAX_RETRIES):

            try:
                response = session.get(
                    f"{API}/futures/{SETTLE}/candlesticks",
                    params=params,
                    timeout=REQUEST_TIMEOUT,
                )

                if response.status_code == 429:
                    last_error = "HTTP 429 rate limited"

                    time.sleep(2 ** attempt)
                    continue

                response.raise_for_status()

                payload = response.json()
                break

            except Exception as exc:
                last_error = str(exc)

                time.sleep(1 + attempt)

        if payload is None:
            return None, (
                f"API_ERROR at {cursor}: {last_error}"
            )

        if not isinstance(payload, list):
            return None, "INVALID_API_RESPONSE"

        if len(payload) > 2000:
            return None, "API_RETURNED_TOO_MANY_CANDLES"

        if payload:
            parsed_count = 0

            for item in payload:
                candle = parse_candle(item)

                if candle is None:
                    continue

                if start_ts <= candle["t"] <= end_ts:
                    all_candles.append(candle)
                    parsed_count += 1

            if parsed_count == 0:
                return None, "INVALID_CANDLE_FORMAT"

        cursor = chunk_end + TF

        time.sleep(0.10)

    unique = {
        candle["t"]: candle
        for candle in all_candles
    }

    result = sorted(
        unique.values(),
        key=lambda item: item["t"]
    )

    return result, None


# ============================================================
# CANDLE CONTINUITY
# ============================================================

def continuous_prefix(candles, start_ts, end_ts):
    """
    Return only the uninterrupted candle sequence.

    The first missing 5m candle ends the usable history.
    """

    if start_ts > end_ts:
        return [], None

    by_time = {
        candle["t"]: candle
        for candle in candles
    }

    result = []
    timestamp = start_ts

    while timestamp <= end_ts:

        candle = by_time.get(timestamp)

        if candle is None:
            return result, timestamp

        result.append(candle)

        timestamp += TF

    return result, None


# ============================================================
# PREVIOUS EVALUATION PRESERVATION
# ============================================================

def merge_previous_fields(row, previous):
    """
    Current signal data has priority.

    Missing evaluation fields are restored from the
    previous evaluation record.
    """

    result = dict(row)
    previous = previous or {}

    for field in EVALUATION_FIELDS:

        current_value = result.get(field)

        if (
            current_value is None
            or str(current_value).strip() == ""
        ):

            old_value = previous.get(field)

            if (
                old_value is not None
                and str(old_value).strip() != ""
            ):
                result[field] = old_value

    return result


def confirmed_proof(row):
    outcome = str(
        row.get("outcome", "")
    ).upper()

    candle_ts = number(
        row.get("outcome_candle_ts")
    )

    return (
        outcome in FINAL_STATES
        and candle_ts is not None
        and candle_ts > 0
        and str(
            row.get("outcome_data_status", "")
        ).upper() == "OK"
    )


# ============================================================
# MAIN EVALUATION ENGINE
# ============================================================

def evaluate_one(row, previous=None):
    previous = previous or {}

    result = merge_previous_fields(
        row,
        previous
    )

    sid = str(
        row.get("signal_id")
        or signal_identifier(row)
    )

    result["signal_id"] = sid
    result["evaluation_version"] = VERSION

    try:
        info = validate_signal(row)

    except Exception as exc:

        result.update({
            "data_status": "INVALID_SIGNAL",
            "history_status": "INVALID_SIGNAL",
            "outcome": "INVALID",
            "evaluated_at": utc_iso(),
        })

        logging.error(
            "Invalid signal %s: %s",
            sid,
            exc
        )

        return result

    old_outcome = str(
        previous.get("outcome", "")
    ).upper()

    old_final = old_outcome in FINAL_STATES

    has_proof = confirmed_proof(previous)

    # Confirmed final outcomes are immutable.
    if old_final and has_proof:

        merged = dict(previous)

        merged.update({
            "signal_id": sid,
            "evaluation_version": VERSION,
        })

        return merged

    # Legacy final outcome without proof:
    # rebuild from original signal time.
    legacy_rebuild = old_final and not has_proof

    now_ts = int(time.time())

    # Latest fully closed 5m candle.
    last_closed_open_ts = (
        (now_ts // TF) * TF - TF
    )

    # First candle opening at or after signal creation.
    first_candle_ts = (
        (info["created_ts"] + TF - 1) // TF
    ) * TF

    previous_cursor = int(
        number(previous.get("last_checked_ts")) or 0
    )

    if not legacy_rebuild and previous_cursor > 0:

        first_candle_ts = max(
            first_candle_ts,
            previous_cursor + TF
        )

    max_age_ts = (
        info["created_ts"]
        + MAX_AGE_HOURS * 3600
    )

    # Last candle whose CLOSE does not exceed max age.
    max_age_candle_open_ts = (
        (max_age_ts - TF) // TF
    ) * TF

    end_ts = min(
        last_closed_open_ts,
        max_age_candle_open_ts
    )

    result.update({
        "entry": info["entry"],
        "stop_loss": info["stop"],
        "tp1": info["tp1"],
        "tp2": info["tp2"],
        "tp3": info["tp3"],
    })

    if legacy_rebuild:

        result.update({
            "outcome": "OPEN",
            "tp1_hit": False,
            "tp2_hit": False,
            "tp3_hit": False,
            "stop_hit": False,
            "mfe_r": 0,
            "mae_r": 0,
            "max_favorable_r": 0,
            "max_adverse_r": 0,
            "realized_r": "",
            "outcome_data_status": "",
            "outcome_candle_ts": "",
            "outcome_confirmed_at": "",
            "last_checked_ts": "",
            "candles_checked": 0,
            "history_gap_ts": "",
        })

    if first_candle_ts > end_ts:

        result.update({
            "data_status": "WAITING_FOR_CLOSED_CANDLE",
            "history_status": "WAITING",
            "evaluated_at": utc_iso(),
        })

        return result

    candles, error = fetch_candles(
        info["symbol"],
        first_candle_ts,
        end_ts,
    )

    if error:

        # Preserve previous evaluation progress.
        result.update({
            "data_status": error,
            "history_status": error,
            "evaluated_at": utc_iso(),
        })

        return result

    prefix, gap = continuous_prefix(
        candles,
        first_candle_ts,
        end_ts,
    )

    result["history_status"] = (
        "OK" if gap is None else "DATA_GAP"
    )

    result["history_gap_ts"] = gap or ""

    cursor_before = int(
        number(previous.get("last_checked_ts")) or 0
    )

    result["last_checked_ts"] = (
        int(prefix[-1]["t"])
        if prefix
        else cursor_before
    )

    if legacy_rebuild:
        checked = 0
    else:
        checked = int(
            number(previous.get("candles_checked")) or 0
        )

    checked += len(prefix)

    if legacy_rebuild:

        mfe = 0.0
        mae = 0.0

        tp1_hit = False
        tp2_hit = False
        tp3_hit = False
        stop_hit = False

        outcome = "OPEN"

    else:

        mfe = number(previous.get("mfe_r"))

        if mfe is None:
            mfe = number(
                previous.get("max_favorable_r")
            )

        mae = number(previous.get("mae_r"))

        if mae is None:
            mae = number(
                previous.get("max_adverse_r")
            )

        mfe = max(0.0, mfe or 0.0)
        mae = max(0.0, mae or 0.0)

        tp1_hit = truth(
            previous.get("tp1_hit")
        )

        tp2_hit = truth(
            previous.get("tp2_hit")
        )

        tp3_hit = truth(
            previous.get("tp3_hit")
        )

        stop_hit = truth(
            previous.get("stop_hit")
        )

        outcome = (
            old_outcome
            if old_outcome not in FINAL_STATES
            else "OPEN"
        )

    outcome_ts = ""
    outcome_time = ""

    if (
        not legacy_rebuild
        and previous.get("outcome_candle_ts")
    ):

        outcome_ts = previous.get(
            "outcome_candle_ts",
            ""
        )

        outcome_time = previous.get(
            "outcome_confirmed_at",
            ""
        )

    # ========================================================
    # CANDLE-BY-CANDLE EVALUATION
    # ========================================================

    for candle in prefix:

        high = candle["h"]
        low = candle["l"]

        if info["side"] == "LONG":

            favorable = (
                high - info["entry"]
            ) / info["risk"]

            adverse = (
                info["entry"] - low
            ) / info["risk"]

            stop_touched = (
                low <= info["stop"]
            )

            hit1 = high >= info["tp1"]
            hit2 = high >= info["tp2"]
            hit3 = high >= info["tp3"]

        else:

            favorable = (
                info["entry"] - low
            ) / info["risk"]

            adverse = (
                high - info["entry"]
            ) / info["risk"]

            stop_touched = (
                high >= info["stop"]
            )

            hit1 = low <= info["tp1"]
            hit2 = low <= info["tp2"]
            hit3 = low <= info["tp3"]

        mfe = max(
            mfe,
            favorable,
            0.0
        )

        mae = max(
            mae,
            adverse,
            0.0
        )

        # ----------------------------------------------------
        # SL-FIRST RULE
        # ----------------------------------------------------

        # Targets touched in this same candle are NOT credited
        # if the stop loss is also touched.
        #
        # Only targets confirmed in earlier candles count.

        if stop_touched:

            stop_hit = True

            if tp2_hit:
                outcome = "SL_AFTER_TP2"

            elif tp1_hit:
                outcome = "SL_AFTER_TP1"

            else:
                outcome = "SL"

            outcome_ts = candle["t"]

            outcome_time = datetime.fromtimestamp(
                candle["t"],
                timezone.utc
            ).isoformat()

            break

        # ----------------------------------------------------
        # TARGET CONFIRMATION
        # ----------------------------------------------------

        if hit1:
            tp1_hit = True

        if hit2:
            tp1_hit = True
            tp2_hit = True

        if hit3:

            tp1_hit = True
            tp2_hit = True
            tp3_hit = True

            outcome = "TP3"

            outcome_ts = candle["t"]

            outcome_time = datetime.fromtimestamp(
                candle["t"],
                timezone.utc
            ).isoformat()

            break

    # ========================================================
    # OUTCOME DATA STATUS
    # ========================================================

    if outcome in COUNTED_OUTCOMES:

        outcome_status = "OK"
        data_status = "OK"

    else:

        outcome_status = ""

        data_status = (
            "OK"
            if gap is None
            else f"DATA_GAP:{gap}"
        )

    # ========================================================
    # EXPIRATION
    # ========================================================

    # Expire only after continuous data reaches the complete
    # 7-day boundary. Do not use a candle closing after expiry.

    if (
        outcome == "OPEN"
        and gap is None
        and end_ts == max_age_candle_open_ts
        and last_closed_open_ts >= max_age_candle_open_ts
        and prefix
        and prefix[-1]["t"] == max_age_candle_open_ts
    ):

        outcome = "EXPIRED"

        outcome_status = "OK"

        outcome_ts = int(
            prefix[-1]["t"]
        )

        outcome_time = datetime.fromtimestamp(
            outcome_ts,
            timezone.utc
        ).isoformat()

    # ========================================================
    # SAVE RESULT
    # ========================================================

    result.update({
        "tp1_hit": tp1_hit,
        "tp2_hit": tp2_hit,
        "tp3_hit": tp3_hit,
        "stop_hit": stop_hit,

        "outcome": outcome,

        "mfe_r": round(mfe, 5),
        "mae_r": round(mae, 5),

        "max_favorable_r": round(mfe, 5),
        "max_adverse_r": round(mae, 5),

        # No real trade fills are available.
        "realized_r": "",

        "candles_checked": checked,
        "evaluated_at": utc_iso(),

        "data_status": data_status,
        "outcome_data_status": outcome_status,

        "outcome_candle_ts": outcome_ts,
        "outcome_confirmed_at": outcome_time,

        "evaluation_version": VERSION,
    })

    return result


# ============================================================
# LEARNING / STATISTICS
# ============================================================

def build_learning(rows):

    verified = [
        row
        for row in rows
        if (
            str(row.get("outcome", "")).upper()
            in COUNTED_OUTCOMES
            and confirmed_proof(row)
        )
    ]

    verified_counts = Counter(
        row.get("outcome", "")
        for row in verified
    )

    sides = defaultdict(Counter)
    symbols = defaultdict(Counter)
    models = defaultdict(Counter)

    for row in verified:

        outcome = row["outcome"]

        sides[
            row.get("side", "UNKNOWN")
        ][outcome] += 1

        symbols[
            row.get("symbol", "UNKNOWN")
        ][outcome] += 1

        models[
            row.get("model", "UNKNOWN")
        ][outcome] += 1

    total = len(verified)

    tp3_count = sum(
        row["outcome"] == "TP3"
        for row in verified
    )

    unverified_final = sum(
        (
            str(row.get("outcome", "")).upper()
            in COUNTED_OUTCOMES
        )
        and not confirmed_proof(row)
        for row in rows
    )

    expired_count = sum(
        str(row.get("outcome", "")).upper() == "EXPIRED"
        and confirmed_proof(row)
        for row in rows
    )

    open_count = sum(
        str(row.get("outcome", "")).upper() == "OPEN"
        for row in rows
    )

    return {
        "version": VERSION,
        "generated_at": utc_iso(),

        "mode": "SIGNAL_ONLY",

        "real_orders_enabled": False,
        "automatic_parameter_changes": False,

        "total_records": len(rows),

        "verified_completed": total,
        "unverified_final_outcomes_excluded": (
            unverified_final
        ),

        "open_outcomes": open_count,
        "verified_expired": expired_count,

        "tp3_successes": tp3_count,

        "tp3_rate_pct": (
            round(100 * tp3_count / total, 2)
            if total
            else None
        ),

        "verified_outcomes": dict(
            verified_counts
        ),

        "by_symbol": {
            key: dict(value)
            for key, value in symbols.items()
        },

        "by_side": {
            key: dict(value)
            for key, value in sides.items()
        },

        "by_model": {
            key: dict(value)
            for key, value in models.items()
        },

        "verified_final_outcomes_only": True,

        "realized_profitability_available": False,

        "scanner_learning_connected": False,

        "warning": (
            "Candle-touch outcomes are not actual fills "
            "or net profitability. Fees, slippage, funding "
            "and intrabar sequence are unavailable."
        ),
    }


# ============================================================
# MAIN
# ============================================================

def main():

    ensure_data_dir()

    signals = read_csv(SIGNALS_FILE)
    old_rows = read_csv(RESULTS_FILE)

    if not signals and not old_rows:

        logging.warning(
            "No signals or historical results found."
        )

        return

    old_by_id = {}
    old_by_fingerprint = {}

    # --------------------------------------------------------
    # INDEX HISTORICAL RESULTS
    # --------------------------------------------------------

    for old in old_rows:

        sid = str(
            old.get("signal_id", "")
        ).strip()

        if sid:
            old_by_id[sid] = old

        fingerprint = signal_fingerprint(old)

        existing = old_by_fingerprint.get(
            fingerprint
        )

        if (
            existing is None
            or (
                confirmed_proof(old)
                and not confirmed_proof(existing)
            )
        ):

            old_by_fingerprint[fingerprint] = old

    output = {}

    processed_fingerprints = set()
    processed_ids = set()

    # --------------------------------------------------------
    # PROCESS CURRENT SIGNALS
    # --------------------------------------------------------

    for signal in signals:

        sid = str(
            signal.get("signal_id")
            or signal_identifier(signal)
        )

        fingerprint = signal_fingerprint(
            signal
        )

        if fingerprint in processed_fingerprints:

            logging.warning(
                "Duplicate current signal ignored: %s",
                sid
            )

            continue

        processed_fingerprints.add(
            fingerprint
        )

        processed_ids.add(sid)

        signal["signal_id"] = sid

        previous = old_by_id.get(sid)

        if previous is None:

            previous = old_by_fingerprint.get(
                fingerprint
            )

        try:

            output[sid] = evaluate_one(
                signal,
                previous
            )

        except Exception:

            logging.exception(
                "Evaluation error for current signal %s",
                sid
            )

            fallback = merge_previous_fields(
                signal,
                previous
            )

            fallback.update({
                "signal_id": sid,
                "data_status": "INTERNAL_ERROR",
                "history_status": "INTERNAL_ERROR",
                "evaluated_at": utc_iso(),
                "evaluation_version": VERSION,
            })

            output[sid] = fallback

    # --------------------------------------------------------
    # PROCESS HISTORICAL SIGNALS
    # --------------------------------------------------------

    for old in old_rows:

        old_id = str(
            old.get("signal_id", "")
        ).strip()

        if not old_id:
            continue

        if old_id in processed_ids:
            continue

        fingerprint = signal_fingerprint(old)

        if fingerprint in processed_fingerprints:

            logging.info(
                "Legacy duplicate skipped: %s",
                old_id
            )

            continue

        processed_fingerprints.add(
            fingerprint
        )

        processed_ids.add(old_id)

        try:

            output[old_id] = evaluate_one(
                old,
                old
            )

        except Exception:

            logging.exception(
                "Legacy re-evaluation error: %s",
                old_id
            )

            fallback = dict(old)

            fallback.update({
                "data_status": "INTERNAL_ERROR",
                "history_status": "INTERNAL_ERROR",
                "evaluated_at": utc_iso(),
                "evaluation_version": VERSION,
            })

            output[old_id] = fallback

    # --------------------------------------------------------
    # WRITE RESULTS
    # --------------------------------------------------------

    rows = list(output.values())

    write_csv(
        RESULTS_FILE,
        rows
    )

    # --------------------------------------------------------
    # WRITE LEARNING JSON
    # --------------------------------------------------------

    learning = build_learning(rows)

    temp_learning = LEARNING_FILE + ".tmp"

    with open(
        temp_learning,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            learning,
            file,
            ensure_ascii=False,
            indent=2
        )

    os.replace(
        temp_learning,
        LEARNING_FILE
    )

    # --------------------------------------------------------
    # FINAL REPORT
    # --------------------------------------------------------

    verified = sum(
        (
            str(row.get("outcome", "")).upper()
            in COUNTED_OUTCOMES
        )
        and confirmed_proof(row)
        for row in rows
    )

    unverified_final = sum(
        (
            str(row.get("outcome", "")).upper()
            in COUNTED_OUTCOMES
        )
        and not confirmed_proof(row)
        for row in rows
    )

    open_count = sum(
        str(row.get("outcome", "")).upper() == "OPEN"
        for row in rows
    )

    logging.info("====================================")

    logging.info(
        "MUFFI QUANT %s COMPLETE",
        VERSION
    )

    logging.info(
        "Unique records: %d",
        len(rows)
    )

    logging.info(
        "Verified outcomes: %d",
        verified
    )

    logging.info(
        "Unverified final outcomes: %d",
        unverified_final
    )

    logging.info(
        "Open outcomes: %d",
        open_count
    )

    logging.info(
        "TP3 rate: %s",
        learning["tp3_rate_pct"]
    )

    logging.info(
        "Real orders: DISABLED"
    )

    logging.info(
        "Automatic parameter changes: DISABLED"
    )

    logging.info("====================================")


if __name__ == "__main__":
    main()
