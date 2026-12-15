
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MUFFI QUANT V6.0
GATE.IO USDT FUTURES INTELLIGENT SCANNER

SIGNAL ONLY.
NO REAL ORDERS.
NO AUTOMATIC PARAMETER CHANGES.

Features:
- Gate.io USDT perpetual markets
- Top liquid markets by quote turnover
- Closed candles only
- 5m / 15m / 1h / 4h multi-timeframe analysis
- Wilder RSI, ATR and ADX
- EMA trend structure
- MACD momentum
- Volume confirmation
- Breakout confirmation
- Funding and spread filters
- Consistent entry from last closed 5m candle
- Deterministic signal IDs
- Telegram notifications
- Cooldown and duplicate protection
- Thread-safe diagnostics
- CSV and JSON state persistence
"""

import os
import csv
import json
import time
import math
import hashlib
import logging
import threading
import requests

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed


# ============================================================
# CONFIGURATION
# ============================================================

API_BASE = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"

DATA_DIR = "data"

SIGNALS_FILE = os.path.join(DATA_DIR, "signals.csv")
STATE_FILE = os.path.join(DATA_DIR, "scanner_state.json")
DIAGNOSTICS_FILE = os.path.join(DATA_DIR, "scanner_diagnostics.json")

TIMEFRAMES = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
}

CANDLE_LIMIT = {
    "5m": 220,
    "15m": 180,
    "1h": 160,
    "4h": 130,
}

TOP_MARKETS = 35
MIN_TURNOVER_USDT = 500000

MAX_WORKERS = 4
REQUEST_TIMEOUT = 15
REQUEST_RETRIES = 3

COOLDOWN_HOURS = 6

STANDARD_SCORE = 68
ELITE_SCORE = 82

MAX_ATR_PERCENT = 5.0
MAX_RISK_PERCENT = 3.0

ATR_STOP_MULTIPLIER = 1.5
MIN_STOP_PERCENT = 0.30

MAX_SPREAD_PERCENT = 0.20

EXTREME_FUNDING_RATE = 0.001

MIN_CANDLES = 100

MODEL_NAME = "MUFFI_QUANT_V6"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()


# ============================================================
# CSV SCHEMA
# ============================================================

CSV_FIELDS = [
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
    "atr",
    "atr_percent",
    "risk_percent",
    "volume_band",
    "volume_ratio",
    "funding_rate",
    "spread_percent",
    "trend_5m",
    "trend_15m",
    "trend_1h",
    "trend_4h",
    "adx_5m",
    "adx_15m",
    "rsi_5m",
    "rsi_15m",
    "macd_5m",
    "candle_timestamp",
    "data_status",
]


# ============================================================
# LOGGING / THREAD SAFETY
# ============================================================

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)

DIAG_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
CSV_LOCK = threading.Lock()

DIAGNOSTICS = {
    "markets_received": 0,
    "markets_selected": 0,
    "markets_analyzed": 0,
    "signals_created": 0,
    "signals_sent": 0,
    "signals_rejected": 0,
    "api_errors": 0,
    "insufficient_data": 0,
    "cooldown_rejections": 0,
    "score_rejections": 0,
    "spread_rejections": 0,
    "risk_rejections": 0,
    "funding_penalties": 0,
}


def increment_diag(key, amount=1):
    with DIAG_LOCK:
        DIAGNOSTICS[key] = DIAGNOSTICS.get(key, 0) + amount


# ============================================================
# GENERAL HELPERS
# ============================================================

def utc_now():
    return datetime.now(timezone.utc)


def utc_iso(timestamp=None):

    if timestamp is None:
        dt = utc_now()
    else:
        dt = datetime.fromtimestamp(
            float(timestamp),
            tz=timezone.utc
        )

    return dt.isoformat()


def safe_float(value, default=None):

    try:
        result = float(value)

        if not math.isfinite(result):
            return default

        return result

    except (ValueError, TypeError):
        return default


def clamp(value, low, high):
    return max(low, min(high, value))


def ensure_directories():
    os.makedirs(DATA_DIR, exist_ok=True)


# ============================================================
# HTTP
# ============================================================

def api_get(path, params=None):

    url = API_BASE + path

    headers = {
        "Accept": "application/json",
        "User-Agent": "MUFFI-QUANT-V6",
    }

    last_error = None

    for attempt in range(REQUEST_RETRIES):

        try:

            response = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code == 429:
                time.sleep(2 + attempt * 2)
                continue

            response.raise_for_status()

            data = response.json()

            return data

        except Exception as exc:

            last_error = exc

            increment_diag("api_errors")

            time.sleep(1 + attempt)

    raise RuntimeError(
        f"Gate API request failed: {path}: {last_error}"
    )


# ============================================================
# MARKET UNIVERSE
# ============================================================

def get_market_universe():

    tickers = api_get(
        f"/futures/{SETTLE}/tickers"
    )

    if not isinstance(tickers, list):
        raise RuntimeError("Invalid ticker response")

    increment_diag(
        "markets_received",
        len(tickers)
    )

    markets = []

    for ticker in tickers:

        symbol = str(
            ticker.get("contract", "")
        ).upper()

        if not symbol.endswith("_USDT"):
            continue

        last = safe_float(
            ticker.get("last")
        )

        quote_volume = safe_float(
            ticker.get("volume_24h_quote")
        )

        # Compatibility fallback for older responses.
        if quote_volume is None:
            quote_volume = safe_float(
                ticker.get("volume_24h_usd")
            )

        if last is None or last <= 0:
            continue

        if quote_volume is None:
            continue

        if quote_volume < MIN_TURNOVER_USDT:
            continue

        markets.append({
            "symbol": symbol,
            "last": last,
            "quote_volume": quote_volume,
            "funding_rate": safe_float(
                ticker.get("funding_rate"),
                0.0
            ),
            "highest_bid": safe_float(
                ticker.get("highest_bid")
            ),
            "lowest_ask": safe_float(
                ticker.get("lowest_ask")
            ),
        })

    markets.sort(
        key=lambda x: x["quote_volume"],
        reverse=True
    )

    selected = markets[:TOP_MARKETS]

    increment_diag(
        "markets_selected",
        len(selected)
    )

    return selected


# ============================================================
# CANDLE DATA
# ============================================================

def fetch_candles(symbol, interval, limit):

    now_ts = int(time.time())

    timeframe_seconds = TIMEFRAMES[interval]

    raw = api_get(
        f"/futures/{SETTLE}/candlesticks",
        params={
            "contract": symbol,
            "interval": interval,
            "limit": limit,
        }
    )

    if not isinstance(raw, list):
        raise RuntimeError(
            f"Invalid candle response: {symbol} {interval}"
        )

    candles = []

    for item in raw:

        if not isinstance(item, dict):
            continue

        timestamp = safe_float(item.get("t"))
        open_price = safe_float(item.get("o"))
        high_price = safe_float(item.get("h"))
        low_price = safe_float(item.get("l"))
        close_price = safe_float(item.get("c"))

        volume = safe_float(
            item.get("sum")
        )

        if volume is None:
            volume = safe_float(
                item.get("v"),
                0.0
            )

        if None in (
            timestamp,
            open_price,
            high_price,
            low_price,
            close_price,
        ):
            continue

        if min(
            open_price,
            high_price,
            low_price,
            close_price
        ) <= 0:
            continue

        if high_price < low_price:
            continue

        candles.append({
            "t": int(timestamp),
            "o": open_price,
            "h": high_price,
            "l": low_price,
            "c": close_price,
            "v": max(0.0, volume),
        })

    candles.sort(
        key=lambda x: x["t"]
    )

    unique = {}

    for candle in candles:
        unique[candle["t"]] = candle

    candles = list(unique.values())

    # Exclude the currently forming candle.
    candles = [
        candle
        for candle in candles
        if candle["t"] + timeframe_seconds <= now_ts
    ]

    if len(candles) < MIN_CANDLES:
        raise ValueError(
            f"Insufficient closed candles: "
            f"{symbol} {interval}: {len(candles)}"
        )

    return candles


# ============================================================
# INDICATORS
# ============================================================

def ema(values, period):

    if len(values) < period:
        return None

    multiplier = 2.0 / (period + 1.0)

    current = sum(
        values[:period]
    ) / period

    for value in values[period:]:

        current = (
            value * multiplier
            + current * (1.0 - multiplier)
        )

    return current


def rsi_wilder(values, period=14):

    if len(values) < period + 2:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [
        max(change, 0.0)
        for change in changes
    ]

    losses = [
        max(-change, 0.0)
        for change in changes
    ]

    avg_gain = sum(
        gains[:period]
    ) / period

    avg_loss = sum(
        losses[:period]
    ) / period

    for i in range(period, len(gains)):

        avg_gain = (
            avg_gain * (period - 1)
            + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1)
            + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss

    return 100.0 - (
        100.0 / (1.0 + rs)
    )


def true_ranges(candles):

    result = []

    for i in range(1, len(candles)):

        current = candles[i]
        previous = candles[i - 1]

        tr = max(
            current["h"] - current["l"],
            abs(current["h"] - previous["c"]),
            abs(current["l"] - previous["c"]),
        )

        result.append(tr)

    return result


def atr_wilder(candles, period=14):

    ranges = true_ranges(candles)

    if len(ranges) < period:
        return None

    current = sum(
        ranges[:period]
    ) / period

    for value in ranges[period:]:

        current = (
            current * (period - 1)
            + value
        ) / period

    return current


def adx_wilder(candles, period=14):

    if len(candles) < period * 2 + 2:
        return None

    plus_dm = []
    minus_dm = []
    ranges = []

    for i in range(1, len(candles)):

        current = candles[i]
        previous = candles[i - 1]

        up_move = (
            current["h"] - previous["h"]
        )

        down_move = (
            previous["l"] - current["l"]
        )

        plus_dm.append(
            up_move
            if up_move > down_move and up_move > 0
            else 0.0
        )

        minus_dm.append(
            down_move
            if down_move > up_move and down_move > 0
            else 0.0
        )

        ranges.append(
            max(
                current["h"] - current["l"],
                abs(current["h"] - previous["c"]),
                abs(current["l"] - previous["c"]),
            )
        )

    if len(ranges) < period * 2:
        return None

    tr_smooth = sum(ranges[:period])
    plus_smooth = sum(plus_dm[:period])
    minus_smooth = sum(minus_dm[:period])

    dx_values = []

    for i in range(period, len(ranges)):

        if i > period:

            tr_smooth = (
                tr_smooth
                - tr_smooth / period
                + ranges[i]
            )

            plus_smooth = (
                plus_smooth
                - plus_smooth / period
                + plus_dm[i]
            )

            minus_smooth = (
                minus_smooth
                - minus_smooth / period
                + minus_dm[i]
            )

        if tr_smooth <= 0:
            continue

        plus_di = (
            100.0 * plus_smooth / tr_smooth
        )

        minus_di = (
            100.0 * minus_smooth / tr_smooth
        )

        denominator = plus_di + minus_di

        if denominator <= 0:
            dx = 0.0
        else:
            dx = (
                abs(plus_di - minus_di)
                / denominator
            ) * 100.0

        dx_values.append(dx)

    if len(dx_values) < period:
        return None

    adx = sum(
        dx_values[:period]
    ) / period

    for value in dx_values[period:]:

        adx = (
            adx * (period - 1)
            + value
        ) / period

    return adx


def macd_values(values):

    if len(values) < 40:
        return None, None, None

    fast = ema(values, 12)
    slow = ema(values, 26)

    if fast is None or slow is None:
        return None, None, None

    # Build MACD history for a stable signal EMA.
    macd_history = []

    for end in range(30, len(values) + 1):

        subset = values[:end]

        fast_value = ema(subset, 12)
        slow_value = ema(subset, 26)

        if fast_value is not None and slow_value is not None:
            macd_history.append(
                fast_value - slow_value
            )

    if len(macd_history) < 9:
        return None, None, None

    macd_line = macd_history[-1]
    signal_line = ema(macd_history, 9)

    if signal_line is None:
        return None, None, None

    histogram = macd_line - signal_line

    return macd_line, signal_line, histogram


# ============================================================
# TIMEFRAME ANALYSIS
# ============================================================

def analyze_timeframe(candles):

    closes = [
        candle["c"]
        for candle in candles
    ]

    last = candles[-1]

    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    ema200 = ema(closes, 200)

    rsi = rsi_wilder(closes, 14)
    atr = atr_wilder(candles, 14)
    adx = adx_wilder(candles, 14)

    macd_line, macd_signal, macd_hist = (
        macd_values(closes)
    )

    if None in (
        ema20,
        ema50,
        rsi,
        atr,
        adx,
        macd_hist,
    ):
        raise ValueError(
            "Indicator calculation incomplete"
        )

    trend = "NEUTRAL"

    if ema20 > ema50 and last["c"] > ema20:
        trend = "LONG"

    elif ema20 < ema50 and last["c"] < ema20:
        trend = "SHORT"

    if ema200 is not None:

        if trend == "LONG" and last["c"] < ema200:
            trend = "NEUTRAL"

        elif trend == "SHORT" and last["c"] > ema200:
            trend = "NEUTRAL"

    return {
        "close": last["c"],
        "candle_timestamp": last["t"],
        "ema20": ema20,
        "ema50": ema50,
        "ema200": ema200,
        "rsi": rsi,
        "atr": atr,
        "adx": adx,
        "macd": macd_line,
        "macd_signal": macd_signal,
        "macd_hist": macd_hist,
        "trend": trend,
        "candles": candles,
    }


# ============================================================
# VOLUME / BREAKOUT
# ============================================================

def volume_analysis(candles):

    if len(candles) < 25:
        return 0.0, "UNKNOWN"

    volumes = [
        candle["v"]
        for candle in candles
    ]

    current = volumes[-1]

    baseline = sum(
        volumes[-21:-1]
    ) / 20.0

    if baseline <= 0:
        return 0.0, "UNKNOWN"

    ratio = current / baseline

    if ratio < 0.70:
        band = "LOW"

    elif ratio < 1.30:
        band = "NORMAL"

    elif ratio < 2.00:
        band = "HIGH"

    else:
        band = "VERY_HIGH"

    return ratio, band


def breakout_direction(candles, lookback=20):

    if len(candles) < lookback + 2:
        return None

    previous = candles[-lookback - 1:-1]

    highest = max(
        candle["h"]
        for candle in previous
    )

    lowest = min(
        candle["l"]
        for candle in previous
    )

    last = candles[-1]

    if last["c"] > highest:
        return "LONG"

    if last["c"] < lowest:
        return "SHORT"

    return None


# ============================================================
# SPREAD
# ============================================================

def calculate_spread(market):

    bid = market.get("highest_bid")
    ask = market.get("lowest_ask")

    if bid is None or ask is None:
        return None

    if bid <= 0 or ask <= 0 or ask < bid:
        return None

    midpoint = (bid + ask) / 2.0

    if midpoint <= 0:
        return None

    return (
        (ask - bid) / midpoint
    ) * 100.0


# ============================================================
# SCORING
# ============================================================

def score_direction(
    side,
    analyses,
    volume_ratio,
    breakout,
    funding_rate,
):

    score = 0.0
    reasons = []

    def add(points, reason):
        nonlocal score
        score += points
        reasons.append(reason)

    # 4h trend
    if analyses["4h"]["trend"] == side:
        add(15, "4H_TREND_ALIGNMENT")

    elif analyses["4h"]["trend"] != "NEUTRAL":
        add(-8, "4H_COUNTER_TREND")

    # 1h trend
    if analyses["1h"]["trend"] == side:
        add(15, "1H_TREND_ALIGNMENT")

    elif analyses["1h"]["trend"] != "NEUTRAL":
        add(-8, "1H_COUNTER_TREND")

    # 15m trend
    if analyses["15m"]["trend"] == side:
        add(15, "15M_TREND_ALIGNMENT")

    elif analyses["15m"]["trend"] != "NEUTRAL":
        add(-5, "15M_COUNTER_TREND")

    # 5m trend
    if analyses["5m"]["trend"] == side:
        add(8, "5M_TREND_ALIGNMENT")

    # ADX strength
    adx15 = analyses["15m"]["adx"]

    if adx15 >= 25:
        add(10, "15M_ADX_STRONG")

    elif adx15 >= 18:
        add(6, "15M_ADX_MODERATE")

    else:
        add(-4, "15M_ADX_WEAK")

    # MACD momentum
    macd_hist = analyses["5m"]["macd_hist"]

    if side == "LONG" and macd_hist > 0:
        add(8, "5M_MACD_BULLISH")

    elif side == "SHORT" and macd_hist < 0:
        add(8, "5M_MACD_BEARISH")

    else:
        add(-4, "5M_MACD_NOT_ALIGNED")

    # RSI confirmation
    rsi5 = analyses["5m"]["rsi"]
    rsi15 = analyses["15m"]["rsi"]

    if side == "LONG":

        if 52 <= rsi5 <= 70:
            add(6, "5M_RSI_LONG_ZONE")

        elif rsi5 > 78:
            add(-8, "5M_RSI_OVERBOUGHT")

        if 50 <= rsi15 <= 72:
            add(5, "15M_RSI_LONG_CONFIRMATION")

    else:

        if 30 <= rsi5 <= 48:
            add(6, "5M_RSI_SHORT_ZONE")

        elif rsi5 < 22:
            add(-8, "5M_RSI_OVERSOLD")

        if 28 <= rsi15 <= 50:
            add(5, "15M_RSI_SHORT_CONFIRMATION")

    # Volume
    if volume_ratio >= 2.0:
        add(10, "VOLUME_VERY_HIGH")

    elif volume_ratio >= 1.3:
        add(8, "VOLUME_HIGH")

    elif volume_ratio >= 0.9:
        add(3, "VOLUME_NORMAL")

    else:
        add(-5, "VOLUME_LOW")

    # Breakout
    if breakout == side:
        add(8, "BREAKOUT_CONFIRMED")

    # Funding penalty only when funding is strongly
    # against the intended side.
    if side == "LONG" and funding_rate >= EXTREME_FUNDING_RATE:
        add(-6, "EXTREME_POSITIVE_FUNDING")
        increment_diag("funding_penalties")

    elif side == "SHORT" and funding_rate <= -EXTREME_FUNDING_RATE:
        add(-6, "EXTREME_NEGATIVE_FUNDING")
        increment_diag("funding_penalties")

    return round(
        clamp(score, 0, 100),
        2
    ), reasons


# ============================================================
# SIGNAL ID
# ============================================================

def make_signal_id(
    symbol,
    side,
    candle_timestamp,
    entry,
    stop_loss,
):

    raw = "|".join([
        symbol,
        side,
        str(candle_timestamp),
        f"{entry:.12g}",
        f"{stop_loss:.12g}",
    ])

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()[:24]


# ============================================================
# STATE
# ============================================================

def load_state():

    if not os.path.exists(STATE_FILE):
        return {
            "version": "V6.0",
            "last_signals": {},
        }

    try:

        with open(
            STATE_FILE,
            "r",
            encoding="utf-8"
        ) as f:

            data = json.load(f)

        if not isinstance(data, dict):
            raise ValueError("Invalid state")

        if not isinstance(
            data.get("last_signals"),
            dict
        ):
            data["last_signals"] = {}

        return data

    except Exception as exc:

        logging.warning(
            "State file could not be read: %s",
            exc
        )

        return {
            "version": "V6.0",
            "last_signals": {},
        }


def save_state(state):

    temp = STATE_FILE + ".tmp"

    with open(
        temp,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            state,
            f,
            ensure_ascii=False,
            indent=2
        )

    os.replace(
        temp,
        STATE_FILE
    )


def cooldown_active(symbol, side, now_ts):

    key = f"{symbol}|{side}"

    with STATE_LOCK:

        state = load_state()

        previous = safe_float(
            state["last_signals"].get(key),
            0.0
        )

        return (
            now_ts - previous
            < COOLDOWN_HOURS * 3600
        )


def register_signal(symbol, side, timestamp):

    key = f"{symbol}|{side}"

    with STATE_LOCK:

        state = load_state()

        state["last_signals"][key] = timestamp

        state["version"] = "V6.0"

        save_state(state)


# ============================================================
# SIGNAL CREATION
# ============================================================

def build_signal(market):

    symbol = market["symbol"]

    increment_diag("markets_analyzed")

    try:

        candles = {}

        for interval in TIMEFRAMES:

            candles[interval] = fetch_candles(
                symbol,
                interval,
                CANDLE_LIMIT[interval]
            )

        analyses = {
            interval: analyze_timeframe(data)
            for interval, data in candles.items()
        }

        last_5m = candles["5m"][-1]

        entry = last_5m["c"]

        candle_timestamp = last_5m["t"]

        atr = analyses["5m"]["atr"]

        if entry <= 0 or atr <= 0:
            return []

        atr_percent = (
            atr / entry
        ) * 100.0

        if atr_percent > MAX_ATR_PERCENT:
            increment_diag("risk_rejections")
            return []

        volume_ratio, volume_band = volume_analysis(
            candles["5m"]
        )

        breakout = breakout_direction(
            candles["5m"]
        )

        funding_rate = market["funding_rate"]

        spread = calculate_spread(market)

        if spread is not None and spread > MAX_SPREAD_PERCENT:
            increment_diag("spread_rejections")
            return []

        if spread is None:
            # Unknown spread is not treated as zero.
            spread = -1.0

        candidates = []

        for side in ("LONG", "SHORT"):

            score, reasons = score_direction(
                side,
                analyses,
                volume_ratio,
                breakout,
                funding_rate,
            )

            if score < STANDARD_SCORE:
                increment_diag("score_rejections")
                continue

            # Do not issue signals against both sides
            # from the same closed candle.
            candidates.append({
                "side": side,
                "score": score,
                "reasons": reasons,
            })

        if not candidates:
            return []

        candidates.sort(
            key=lambda x: x["score"],
            reverse=True
        )

        best = candidates[0]

        if len(candidates) > 1:

            if (
                candidates[0]["score"]
                - candidates[1]["score"]
                < 12
            ):
                increment_diag("signals_rejected")
                return []

        side = best["side"]
        score = best["score"]

        stop_distance = max(
            atr * ATR_STOP_MULTIPLIER,
            entry * MIN_STOP_PERCENT / 100.0
        )

        risk_percent = (
            stop_distance / entry
        ) * 100.0

        if risk_percent > MAX_RISK_PERCENT:
            increment_diag("risk_rejections")
            return []

        if side == "LONG":

            stop_loss = entry - stop_distance

            tp1 = entry + stop_distance
            tp2 = entry + stop_distance * 2
            tp3 = entry + stop_distance * 3

        else:

            stop_loss = entry + stop_distance

            tp1 = entry - stop_distance
            tp2 = entry - stop_distance * 2
            tp3 = entry - stop_distance * 3

        if min(
            entry,
            stop_loss,
            tp1,
            tp2,
            tp3
        ) <= 0:
            return []

        now_ts = time.time()

        if cooldown_active(
            symbol,
            side,
            now_ts
        ):
            increment_diag("cooldown_rejections")
            return []

        signal_class = (
            "ELITE"
            if score >= ELITE_SCORE
            else "STANDARD"
        )

        signal_id = make_signal_id(
            symbol,
            side,
            candle_timestamp,
            entry,
            stop_loss,
        )

        signal = {
            "signal_id": signal_id,

            # Candle close time, not the live ticker time.
            "created_at": utc_iso(
                candle_timestamp + 300
            ),

            "symbol": symbol,
            "side": side,
            "model": MODEL_NAME,
            "class": signal_class,
            "score": score,

            "reasons": "|".join(
                best["reasons"]
            ),

            "entry": round(entry, 12),
            "stop_loss": round(stop_loss, 12),
            "tp1": round(tp1, 12),
            "tp2": round(tp2, 12),
            "tp3": round(tp3, 12),

            "atr": round(atr, 12),
            "atr_percent": round(atr_percent, 5),
            "risk_percent": round(risk_percent, 5),

            "volume_band": volume_band,
            "volume_ratio": round(volume_ratio, 4),

            "funding_rate": funding_rate,
            "spread_percent": spread,

            "trend_5m": analyses["5m"]["trend"],
            "trend_15m": analyses["15m"]["trend"],
            "trend_1h": analyses["1h"]["trend"],
            "trend_4h": analyses["4h"]["trend"],

            "adx_5m": round(
                analyses["5m"]["adx"], 4
            ),

            "adx_15m": round(
                analyses["15m"]["adx"], 4
            ),

            "rsi_5m": round(
                analyses["5m"]["rsi"], 4
            ),

            "rsi_15m": round(
                analyses["15m"]["rsi"], 4
            ),

            "macd_5m": round(
                analyses["5m"]["macd_hist"], 12
            ),

            "candle_timestamp": candle_timestamp,

            "data_status": "OK",
        }

        increment_diag("signals_created")

        return [signal]

    except ValueError as exc:

        increment_diag("insufficient_data")

        logging.warning(
            "%s: %s",
            symbol,
            exc
        )

        return []

    except Exception as exc:

        increment_diag("api_errors")

        logging.exception(
            "Market analysis failed: %s: %s",
            symbol,
            exc
        )

        return []


# ============================================================
# CSV STORAGE
# ============================================================

def append_signal(signal):

    with CSV_LOCK:

        file_exists = os.path.exists(
            SIGNALS_FILE
        )

        existing_header = None

        if file_exists:

            with open(
                SIGNALS_FILE,
                "r",
                encoding="utf-8-sig",
                newline=""
            ) as f:

                reader = csv.reader(f)

                existing_header = next(
                    reader,
                    None
                )

        fields = (
            existing_header
            if existing_header
            else CSV_FIELDS
        )

        # Existing columns are preserved.
        # New optional fields are only written
        # when the existing CSV schema supports them.
        row = {
            key: signal.get(key, "")
            for key in fields
        }

        with open(
            SIGNALS_FILE,
            "a",
            encoding="utf-8",
            newline=""
        ) as f:

            writer = csv.DictWriter(
                f,
                fieldnames=fields,
                extrasaction="ignore"
            )

            if not file_exists or not existing_header:
                writer.writeheader()

            writer.writerow(row)


# ============================================================
# TELEGRAM
# ============================================================

def telegram_message(signal):

    side_icon = (
        "🟢"
        if signal["side"] == "LONG"
        else "🔴"
    )

    class_icon = (
        "⭐"
        if signal["class"] == "ELITE"
        else "🔹"
    )

    return (
        f"{side_icon} MUFFI QUANT V6.0\n"
        f"{class_icon} {signal['class']} SIGNAL\n"
        f"━━━━━━━━━━━━━━\n"
        f"Symbol: {signal['symbol']}\n"
        f"Side: {signal['side']}\n"
        f"Score: {signal['score']}/100\n"
        f"━━━━━━━━━━━━━━\n"
        f"Entry: {signal['entry']}\n"
        f"Stop Loss: {signal['stop_loss']}\n"
        f"TP1: {signal['tp1']}\n"
        f"TP2: {signal['tp2']}\n"
        f"TP3: {signal['tp3']}\n"
        f"━━━━━━━━━━━━━━\n"
        f"ATR: {signal['atr_percent']}%\n"
        f"Risk distance: {signal['risk_percent']}%\n"
        f"Volume: {signal['volume_band']} "
        f"({signal['volume_ratio']}x)\n"
        f"Funding: {signal['funding_rate']}\n"
        f"━━━━━━━━━━━━━━\n"
        f"4H: {signal['trend_4h']} | "
        f"1H: {signal['trend_1h']}\n"
        f"15M: {signal['trend_15m']} | "
        f"5M: {signal['trend_5m']}\n"
        f"━━━━━━━━━━━━━━\n"
        f"Reasons:\n{signal['reasons']}\n"
        f"━━━━━━━━━━━━━━\n"
        f"Signal only. No real orders.\n"
        f"ID: {signal['signal_id']}"
    )


def send_telegram(signal):

    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:

        logging.warning(
            "Telegram secrets are not configured."
        )

        return False

    url = (
        "https://api.telegram.org/bot"
        + TELEGRAM_TOKEN
        + "/sendMessage"
    )

    try:

        response = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": telegram_message(signal),
                "disable_web_page_preview": True,
            },
            timeout=15,
        )

        response.raise_for_status()

        result = response.json()

        if not result.get("ok"):
            return False

        increment_diag("signals_sent")

        return True

    except Exception as exc:

        logging.error(
            "Telegram send failed: %s",
            exc
        )

        return False


# ============================================================
# DIAGNOSTICS
# ============================================================

def save_diagnostics():

    with DIAG_LOCK:

        snapshot = dict(DIAGNOSTICS)

    snapshot.update({
        "version": "V6.0",
        "generated_at": utc_iso(),
        "mode": "SIGNAL_ONLY",
        "real_orders_enabled": False,
        "automatic_parameter_changes": False,
        "scanner_changes_authorized": False,
        "top_markets": TOP_MARKETS,
        "minimum_turnover_usdt": MIN_TURNOVER_USDT,
        "standard_score": STANDARD_SCORE,
        "elite_score": ELITE_SCORE,
        "cooldown_hours": COOLDOWN_HOURS,
    })

    temp = DIAGNOSTICS_FILE + ".tmp"

    with open(
        temp,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            snapshot,
            f,
            ensure_ascii=False,
            indent=2
        )

    os.replace(
        temp,
        DIAGNOSTICS_FILE
    )

    logging.info(
        "Diagnostics: %s",
        snapshot
    )


# ============================================================
# MAIN SCANNER
# ============================================================

def main():

    ensure_directories()

    logging.info(
        "MUFFI QUANT V6.0 scanner started"
    )

    logging.info(
        "Mode: SIGNAL ONLY | Real orders: DISABLED"
    )

    markets = get_market_universe()

    if not markets:

        logging.warning(
            "No eligible markets found."
        )

        save_diagnostics()

        return

    signals = []

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {
            executor.submit(
                build_signal,
                market
            ): market["symbol"]
            for market in markets
        }

        for future in as_completed(futures):

            symbol = futures[future]

            try:

                result = future.result()

                if result:
                    signals.extend(result)

            except Exception as exc:

                increment_diag("api_errors")

                logging.error(
                    "Worker failed for %s: %s",
                    symbol,
                    exc
                )

    # Highest score first.
    signals.sort(
        key=lambda x: x["score"],
        reverse=True
    )

    for signal in signals:

        # CSV record is preserved even if Telegram fails.
        append_signal(signal)

        telegram_ok = send_telegram(signal)

        # Register cooldown after recording the signal.
        # This prevents duplicate alerts on the next run.
        candle_close_time = (
            int(signal["candle_timestamp"]) + 300
        )

        register_signal(
            signal["symbol"],
            signal["side"],
            candle_close_time
        )

        logging.info(
            "Signal recorded: %s %s score=%s telegram=%s",
            signal["symbol"],
            signal["side"],
            signal["score"],
            telegram_ok
        )

    save_diagnostics()

    logging.info(
        "MUFFI QUANT V6.0 scanner finished. Signals: %s",
        len(signals)
    )


if __name__ == "__main__":
    main()
