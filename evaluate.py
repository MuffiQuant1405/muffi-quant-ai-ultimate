
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.2 - EVALUATION ENGINE
Gate.io USDT Perpetual Futures
SIGNAL ONLY - NO REAL ORDERS

- Re-evaluates legacy records missing confirmation metadata.
- Processes old records even when absent from signals.csv.
- Deduplicates identical signals with different historical IDs.
- Uses closed 5m candles only.
- Stops at the first missing candle.
- Conservative SL-first handling inside an ambiguous candle.
- Does not invent fills or realized PnL.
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

VERSION = "V6.2"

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

session = requests.Session()
session.headers.update({
    "Accept": "application/json",
    "User-Agent": "MUFFI-QUANT-V6.2",
})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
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


def ensure_data_dir():
    os.makedirs("data", exist_ok=True)


def read_csv(path):
    if not os.path.exists(path):
        return []

    with open(
        path,
        "r",
        newline="",
        encoding="utf-8-sig"
    ) as file:
        return list(csv.DictReader(file))


def write_csv(path, rows):
    temp_path = path + ".tmp"

    with open(
        temp_path,
        "w",
        newline="",
        encoding="utf-8"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=FIELDS,
            extrasaction="ignore",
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
    """
    Stable identity independent of historical signal_id.
    Used to prevent duplicate records from being counted twice.
    """

    try:
        created = parse_timestamp(row.get("created_at"))
    except Exception:
        created = str(row.get("created_at", "")).strip()

    values = []

    for key in (
        "entry",
        "stop_loss",
        "sl",
        "tp1",
        "tp2",
        "tp3",
    ):
        value = number(row.get(key))

        if value is None:
            values.append("")
        else:
            values.append(format(value, ".12g"))

    return (
        created,
        str(row.get("symbol", "")).strip().upper(),
        str(row.get("side", "")).strip().upper(),
        tuple(values),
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
        raise ValueError("Missing or invalid prices")

    if side == "LONG":
        if not stop < entry < tp1 < tp2 < tp3:
            raise ValueError("Invalid LONG price structure")

    else:
        if not tp3 < tp2 < tp1 < entry < stop:
            raise ValueError("Invalid SHORT price structure")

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


def parse_candle(item):
    try:
        if not isinstance(item, dict):
            return None

        timestamp = int(item["t"])
        open_price = float(item["o"])
        high = float(item["h"])
        low = float(item["l"])
        close = float(item["c"])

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
    if start_ts > end_ts:
        return [], None

    all_candles = []
    chunk_seconds = CHUNK_HOURS * 3600
    cursor = start_ts

    while cursor <= end_ts:

        chunk_end = min(
            cursor + chunk_seconds - TF,
            end_ts,
        )

        params = {
            "contract": symbol,
            "interval": INTERVAL,
            "from": cursor,
            "to": chunk_end,
        }

        payload = None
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

        for item in payload:
            candle = parse_candle(item)

            if candle is not None:
                if start_ts <= candle["t"] <= end_ts:
                    all_candles.append(candle)

        cursor = chunk_end + TF

    unique = {
        candle["t"]: candle
        for candle in all_candles
    }

    return sorted(
        unique.values(),
        key=lambda item: item["t"],
    ), None


def continuous_prefix(candles, start_ts, end_ts):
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


def evaluate_one(row, previous=None):
    previous = previous or {}
    result = dict(row)

    sid = str(
        row.get("signal_id") or signal_identifier(row)
    )

    result["signal_id"] = sid
    result["evaluation_version"] = VERSION

    try:
        info = validate_signal(row)

    except Exception as exc:
        result.update(
            data_status="INVALID_SIGNAL",
            history_status="INVALID_SIGNAL",
            outcome="INVALID",
            evaluated_at=utc_iso(),
        )

        logging.error(
            "Invalid signal %s: %s",
            sid,
            exc,
        )

        return result

    old_outcome = str(
        previous.get("outcome", "")
    ).upper()

    old_final = old_outcome in FINAL_STATES

    has_proof = (
        bool(previous.get("outcome_candle_ts"))
        and str(
            previous.get("outcome_data_status", "")
        ).upper() == "OK"
    )

    # Keep a result only when its confirmation proof exists.
    if old_final and has_proof:
        merged = dict(previous)
        merged["signal_id"] = sid
        merged["evaluation_version"] = VERSION
        return merged

    now_ts = int(time.time())

    last_closed_ts = (
        now_ts // TF
    ) * TF - TF

    first_candle_ts = (
        info["created_ts"] // TF
    ) * TF + TF

    # Legacy final results without proof are rebuilt from the beginning.
    if not (old_final and not has_proof):

        previous_cursor = int(
            number(previous.get("last_checked_ts")) or 0
        )

        if previous_cursor > 0:
            first_candle_ts = max(
                first_candle_ts,
                previous_cursor + TF,
            )

    max_age_ts = (
        info["created_ts"]
        + MAX_AGE_HOURS * 3600
    )

    end_ts = min(
        last_closed_ts,
        max_age_ts,
    )

    result.update(
        entry=info["entry"],
        stop_loss=info["stop"],
        tp1=info["tp1"],
        tp2=info["tp2"],
        tp3=info["tp3"],
    )

    if first_candle_ts > end_ts:
        result.update(
            data_status="WAITING_FOR_CLOSED_CANDLE",
            history_status="WAITING",
            evaluated_at=utc_iso(),
        )
        return result

    candles, error = fetch_candles(
        info["symbol"],
        first_candle_ts,
        end_ts,
    )

    if error:
        result.update(
            data_status=error,
            history_status=error,
            evaluated_at=utc_iso(),
        )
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

    previous_cursor = int(
        number(previous.get("last_checked_ts")) or 0
    )

    result["last_checked_ts"] = (
        int(prefix[-1]["t"])
        if prefix
        else previous_cursor
    )

    checked = int(
        number(previous.get("candles_checked")) or 0
    )

    if old_final and not has_proof:
        checked = 0

    checked += len(prefix)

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

    if old_final and not has_proof:
        mfe = 0.0
        mae = 0.0

    mfe = max(0.0, mfe or 0.0)
    mae = max(0.0, mae or 0.0)

    if old_final and not has_proof:
        tp1_hit = False
        tp2_hit = False
        tp3_hit = False
        stop_hit = False
        outcome = "OPEN"
    else:
        tp1_hit = truth(previous.get("tp1_hit"))
        tp2_hit = truth(previous.get("tp2_hit"))
        tp3_hit = truth(previous.get("tp3_hit"))
        stop_hit = truth(previous.get("stop_hit"))
        outcome = old_outcome or "OPEN"

    outcome_ts = (
        previous.get("outcome_candle_ts", "")
        if has_proof else ""
    )

    outcome_time = (
        previous.get("outcome_confirmed_at", "")
        if has_proof else ""
    )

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

            stop_touched = low <= info["stop"]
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

            stop_touched = high >= info["stop"]
            hit1 = low <= info["tp1"]
            hit2 = low <= info["tp2"]
            hit3 = low <= info["tp3"]

        mfe = max(mfe, favorable, 0.0)
        mae = max(mae, adverse, 0.0)

        # Conservative rule: SL first if SL and target
        # are both inside the same OHLC candle.
        if stop_touched:

            stop_hit = True

            if tp2_hit or hit2:
                outcome = "SL_AFTER_TP2"

            elif tp1_hit or hit1:
                outcome = "SL_AFTER_TP1"

            else:
                outcome = "SL"

            outcome_ts = candle["t"]

            outcome_time = datetime.fromtimestamp(
                candle["t"],
                timezone.utc,
            ).isoformat()

            break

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
                timezone.utc,
            ).isoformat()

            break

    if outcome in COUNTED_OUTCOMES:
        outcome_status = "OK"
        data_status = "OK"

    else:
        outcome_status = ""
        data_status = (
            "OK" if gap is None
            else f"DATA_GAP:{gap}"
        )

    # Expiration is valid only when history is continuous
    # through the full evaluation age boundary.
    if (
        outcome == "OPEN"
        and gap is None
        and last_closed_ts >= max_age_ts
    ):

        outcome = "EXPIRED"
        outcome_status = "OK"

        outcome_ts = (
            int(prefix[-1]["t"])
            if prefix else ""
        )

        outcome_time = (
            datetime.fromtimestamp(
                outcome_ts,
                timezone.utc,
            ).isoformat()
            if outcome_ts else ""
        )

    result.update(
        tp1_hit=tp1_hit,
        tp2_hit=tp2_hit,
        tp3_hit=tp3_hit,
        stop_hit=stop_hit,
        outcome=outcome,
        mfe_r=round(mfe, 5),
        mae_r=round(mae, 5),
        max_favorable_r=round(mfe, 5),
        max_adverse_r=round(mae, 5),
        realized_r="",
        candles_checked=checked,
        evaluated_at=utc_iso(),
        data_status=data_status,
        outcome_data_status=outcome_status,
        outcome_candle_ts=outcome_ts,
        outcome_confirmed_at=outcome_time,
        evaluation_version=VERSION,
    )

    return result


def build_learning(rows):

    completed = [
        row for row in rows
        if row.get("outcome") in COUNTED_OUTCOMES
        and row.get("outcome_data_status") == "OK"
    ]

    counts = Counter(
        row.get("outcome", "")
        for row in rows
    )

    sides = defaultdict(Counter)
    symbols = defaultdict(Counter)

    for row in completed:
        sides[row.get("side", "UNKNOWN")][
            row["outcome"]
        ] += 1

        symbols[row.get("symbol", "UNKNOWN")][
            row["outcome"]
        ] += 1

    total = len(completed)

    tp3_count = sum(
        row["outcome"] == "TP3"
        for row in completed
    )

    return {
        "version": VERSION,
        "generated_at": utc_iso(),
        "mode": "SIGNAL_ONLY",
        "real_orders_enabled": False,
        "automatic_parameter_changes": False,
        "total_records": len(rows),
        "verified_completed": total,
        "tp3_successes": tp3_count,
        "tp3_rate_pct": (
            round(100 * tp3_count / total, 2)
            if total else None
        ),
        "outcomes": dict(counts),
        "verified_final_outcomes_only": True,
        "realized_profitability_available": False,
        "warning": (
            "Candle-touch outcomes are not actual fills or net "
            "profitability. Fees, slippage, funding and intrabar "
            "sequence are unavailable."
        ),
        "by_symbol": {
            key: dict(value)
            for key, value in symbols.items()
        },
        "by_side": {
            key: dict(value)
            for key, value in sides.items()
        },
    }


def main():

    ensure_data_dir()

    signals = read_csv(SIGNALS_FILE)
    old_rows = read_csv(RESULTS_FILE)

    if not signals and not old_rows:
        logging.warning("No signals or historical results found.")
        return

    old_by_id = {}
    old_by_fingerprint = {}

    for old in old_rows:

        sid = str(
            old.get("signal_id", "")
        ).strip()

        if sid:
            old_by_id[sid] = old

        fingerprint = signal_fingerprint(old)

        # Prefer an old row with explicit confirmation proof.
        existing = old_by_fingerprint.get(fingerprint)

        if existing is None:
            old_by_fingerprint[fingerprint] = old

        else:
            existing_proof = (
                existing.get("outcome_data_status") == "OK"
                and bool(existing.get("outcome_candle_ts"))
            )

            new_proof = (
                old.get("outcome_data_status") == "OK"
                and bool(old.get("outcome_candle_ts"))
            )

            if new_proof and not existing_proof:
                old_by_fingerprint[fingerprint] = old

    output = {}
    processed_fingerprints = set()
    processed_ids = set()

    # First process current signals, matching old records by ID
    # or by their actual signal parameters.
    for signal in signals:

        sid = str(
            signal.get("signal_id")
            or signal_identifier(signal)
        )

        fingerprint = signal_fingerprint(signal)

        if fingerprint in processed_fingerprints:
            logging.warning(
                "Duplicate current signal ignored: %s",
                sid,
            )
            continue

        processed_fingerprints.add(fingerprint)
        processed_ids.add(sid)

        signal["signal_id"] = sid

        previous = old_by_id.get(sid)

        if previous is None:
            previous = old_by_fingerprint.get(fingerprint)

        try:
            output[sid] = evaluate_one(
                signal,
                previous,
            )

        except Exception:
            logging.exception(
                "Evaluation error for current signal %s",
                sid,
            )

            fallback = dict(previous or signal)

            fallback.update(
                signal_id=sid,
                data_status="INTERNAL_ERROR",
                history_status="INTERNAL_ERROR",
                evaluated_at=utc_iso(),
                evaluation_version=VERSION,
            )

            output[sid] = fallback

    # Critical V6.2 repair:
    # Old records not present in signals.csv are also re-evaluated.
    # They are no longer copied forward with empty confirmation data.
    for old in old_rows:

        old_id = str(
            old.get("signal_id", "")
        ).strip()

        if not old_id or old_id in processed_ids:
            continue

        fingerprint = signal_fingerprint(old)

        if fingerprint in processed_fingerprints:
            logging.info(
                "Legacy duplicate skipped: %s",
                old_id,
            )
            continue

        processed_fingerprints.add(fingerprint)
        processed_ids.add(old_id)

        try:
            output[old_id] = evaluate_one(
                old,
                old,
            )

        except Exception:
            logging.exception(
                "Legacy re-evaluation error: %s",
                old_id,
            )

            fallback = dict(old)

            fallback.update(
                data_status="INTERNAL_ERROR",
                history_status="INTERNAL_ERROR",
                evaluated_at=utc_iso(),
                evaluation_version=VERSION,
            )

            output[old_id] = fallback

    rows = list(output.values())

    write_csv(
        RESULTS_FILE,
        rows,
    )

    learning = build_learning(rows)

    temp_learning = LEARNING_FILE + ".tmp"

    with open(
        temp_learning,
        "w",
        encoding="utf-8",
    ) as file:

        json.dump(
            learning,
            file,
            ensure_ascii=False,
            indent=2,
        )

    os.replace(
        temp_learning,
        LEARNING_FILE,
    )

    verified = sum(
        row.get("outcome") in COUNTED_OUTCOMES
        and row.get("outcome_data_status") == "OK"
        for row in rows
    )

    unverified_final = sum(
        row.get("outcome") in COUNTED_OUTCOMES
        and row.get("outcome_data_status") != "OK"
        for row in rows
    )

    open_count = sum(
        row.get("outcome") == "OPEN"
        for row in rows
    )

    logging.info("====================================")
    logging.info("MUFFI QUANT %s COMPLETE", VERSION)
    logging.info("Unique records: %d", len(rows))
    logging.info("Verified outcomes: %d", verified)
    logging.info("Unverified final outcomes: %d", unverified_final)
    logging.info("Open outcomes: %d", open_count)
    logging.info("TP3 rate: %s", learning["tp3_rate_pct"])
    logging.info("Real orders: DISABLED")
    logging.info("Automatic parameter changes: DISABLED")
    logging.info("====================================")


if __name__ == "__main__":
    main()
