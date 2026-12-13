#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MUFFI QUANT AI ULTIMATE V2
Gate.io USDT perpetual research scanner.
Signal-only: this program never submits exchange orders.
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests

BASE = "https://api.gateio.ws/api/v4"
STATE_PATH = Path("data/state.json")
SIGNALS_PATH = Path("data/signals.csv")

TOP_UNIVERSE = max(1, min(int(os.getenv("TOP_UNIVERSE", "35")), 100))
MIN_TURNOVER_USDT = float(os.getenv("MIN_TURNOVER_USDT", "500000"))
MAX_WORKERS = max(1, min(int(os.getenv("MAX_WORKERS", "4")), 8))
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "6"))
STANDARD_SCORE = float(os.getenv("STANDARD_SCORE", "68"))
ELITE_SCORE = float(os.getenv("ELITE_SCORE", "82"))
MAX_ATR_PCT = float(os.getenv("MAX_ATR_PCT", "5.0"))
MAX_RISK_PCT = float(os.getenv("MAX_RISK_PCT", "3.0"))
REQUEST_TIMEOUT = 18
USER_AGENT = "MUFFI-QUANT-AI-ULTIMATE/2.0"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("muffi")
SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json", "User-Agent": USER_AGENT})

TIMEFRAMES = {
    "5m": (300, 180),
    "15m": (900, 180),
    "1h": (3600, 180),
    "4h": (14400, 180),
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return utc_now().isoformat()


def get_json(path: str, params: dict | None = None) -> Any:
    last_error = None
    for attempt in range(4):
        try:
            response = SESSION.get(BASE + path, params=params, timeout=REQUEST_TIMEOUT)
            if response.status_code == 429:
                wait = min(2 ** (attempt + 1), 16)
                log.warning("Gate rate limit; waiting %ss", wait)
                time.sleep(wait)
                continue
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"Gate API failed for {path}: {last_error}")


def number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def ema(values: np.ndarray, period: int) -> np.ndarray:
    alpha = 2.0 / (period + 1.0)
    out = np.empty(len(values), dtype=float)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def rsi_value(values: np.ndarray, period: int = 14) -> float:
    delta = np.diff(values)
    if len(delta) < period:
        return 50.0
    gains = np.maximum(delta, 0.0)
    losses = np.maximum(-delta, 0.0)
    avg_gain = float(np.mean(gains[-period:]))
    avg_loss = float(np.mean(losses[-period:]))
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def atr_value(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> float:
    if len(close) < 2:
        return 0.0
    prev = close[:-1]
    tr = np.maximum(high[1:] - low[1:],
                    np.maximum(np.abs(high[1:] - prev), np.abs(low[1:] - prev)))
    return float(np.mean(tr[-period:])) if len(tr) else 0.0


def adx_value(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> tuple[float, float, float]:
    if len(close) < period + 2:
        return 0.0, 0.0, 0.0
    up = high[1:] - high[:-1]
    down = low[:-1] - low[1:]
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    prev = close[:-1]
    tr = np.maximum(high[1:] - low[1:],
                    np.maximum(np.abs(high[1:] - prev), np.abs(low[1:] - prev)))
    tr_s = float(np.mean(tr[-period:]))
    if tr_s <= 1e-12:
        return 0.0, 0.0, 0.0
    plus_di = 100.0 * float(np.mean(plus_dm[-period:])) / tr_s
    minus_di = 100.0 * float(np.mean(minus_dm[-period:])) / tr_s
    dx = 100.0 * abs(plus_di - minus_di) / max(plus_di + minus_di, 1e-12)
    return dx, plus_di, minus_di


def candle_arrays(rows: list[dict]) -> tuple[np.ndarray, ...]:
    rows = sorted(rows, key=lambda x: int(x.get("t", 0)))
    op = np.array([number(x.get("o")) for x in rows], dtype=float)
    hi = np.array([number(x.get("h")) for x in rows], dtype=float)
    lo = np.array([number(x.get("l")) for x in rows], dtype=float)
    cl = np.array([number(x.get("c")) for x in rows], dtype=float)
    # Gate futures candle "sum" is trading volume in quote currency.
    vol = np.array([number(x.get("sum", x.get("v"))) for x in rows], dtype=float)
    return op, hi, lo, cl, vol


def market_universe() -> list[dict]:
    contracts = get_json("/futures/usdt/contracts")
    tickers = get_json("/futures/usdt/tickers")
    ticker_by_name = {x.get("contract"): x for x in tickers if x.get("contract")}
    eligible = []
    skipped_no_turnover = 0

    for contract in contracts:
        name = contract.get("name")
        ticker = ticker_by_name.get(name, {})
        if not name or not name.endswith("_USDT"):
            continue
        if contract.get("in_delisting") or contract.get("status") != "trading":
            continue

        # Gate documents volume_24h_quote as quote-currency turnover.
        turnover = number(ticker.get("volume_24h_quote") or ticker.get("volume_24h_settle"))
        if turnover <= 0:
            skipped_no_turnover += 1
            continue
        last = number(ticker.get("last"))
        if last <= 0 or turnover < MIN_TURNOVER_USDT:
            continue

        eligible.append({
            "symbol": name,
            "turnover": turnover,
            "last": last,
            "change_24h": number(ticker.get("change_percentage")),
            "funding": number(ticker.get("funding_rate")),
            "oi_usd": number(ticker.get("open_interest_usd")),  # unavailable in ticker response; do not mislabel contract count as USD
            "bid": number(ticker.get("highest_bid")),
            "ask": number(ticker.get("lowest_ask")),
        })

    eligible.sort(key=lambda x: x["turnover"], reverse=True)
    log.info("Contracts without usable quote turnover: %d", skipped_no_turnover)
    log.info("Liquid contracts above %.0f USDT turnover: %d", MIN_TURNOVER_USDT, len(eligible))
    return eligible[:TOP_UNIVERSE]


def fetch_timeframe(symbol: str, interval: str, limit: int = 180) -> list[dict]:
    rows = get_json(
        "/futures/usdt/candlesticks",
        {"contract": symbol, "interval": interval, "limit": limit},
    )
    seconds = TIMEFRAMES[interval][0]
    now_ts = int(time.time())
    # Exclude the currently forming candle to avoid intrabar/repainting signals.
    closed = []
    for row in rows if isinstance(rows, list) else []:
        ts = int(number(row.get("t"), -1))
        if ts >= 0 and ts + seconds <= now_ts:
            closed.append(row)
    return sorted(closed, key=lambda x: int(x.get("t", 0)))


def analyze_timeframe(rows: list[dict]) -> dict | None:
    if len(rows) < 65:
        return None
    op, hi, lo, cl, vol = candle_arrays(rows)
    if np.any(cl <= 0) or not np.all(np.isfinite(cl)):
        return None

    e20 = ema(cl, 20)
    e50 = ema(cl, 50)
    rsi = rsi_value(cl)
    atr = atr_value(hi, lo, cl)
    if atr <= 0:
        return None

    macd = ema(cl, 12) - ema(cl, 26)
    macd_signal = ema(macd, 9)
    macd_hist = float(macd[-1] - macd_signal[-1])
    vol_base = float(np.median(vol[-21:-1])) if len(vol) >= 21 else 0.0
    vol_ratio = float(vol[-1] / vol_base) if vol_base > 0 else 0.0

    prior_high = float(np.max(hi[-21:-1]))
    prior_low = float(np.min(lo[-21:-1]))
    # Breakout confirmation requires a closed candle beyond the previous range.
    breakout_up = cl[-1] > prior_high
    breakout_down = cl[-1] < prior_low

    adx, plus_di, minus_di = adx_value(hi, lo, cl)
    candle_range = max(float(hi[-1] - lo[-1]), 1e-12)
    close_location = float((cl[-1] - lo[-1]) / candle_range)
    ema20_slope = float((e20[-1] - e20[-4]) / max(cl[-1], 1e-12) * 100.0)

    return {
        "close": float(cl[-1]),
        "ema20": float(e20[-1]),
        "ema50": float(e50[-1]),
        "rsi": rsi,
        "atr": atr,
        "atr_pct": atr / float(cl[-1]) * 100.0,
        "macd_hist": macd_hist,
        "volume_ratio": vol_ratio,
        "breakout_up": bool(breakout_up),
        "breakout_down": bool(breakout_down),
        "trend": 1 if e20[-1] > e50[-1] else -1 if e20[-1] < e50[-1] else 0,
        "ema20_slope": ema20_slope,
        "adx": adx,
        "plus_di": plus_di,
        "minus_di": minus_di,
        "close_location": close_location,
    }


def score_side(side: str, tf: dict[str, dict], market: dict) -> tuple[float, list[str]]:
    direction = 1 if side == "LONG" else -1
    score = 0.0
    reasons: list[str] = []

    # Higher timeframes carry more weight; 5m is used for timing, not the main bias.
    weights = {"5m": 8.0, "15m": 14.0, "1h": 18.0, "4h": 14.0}
    for name, weight in weights.items():
        item = tf[name]
        if item["trend"] == direction:
            score += weight * 0.62
            reasons.append(f"{name} EMA20/EMA50 trend aligned")
        if direction * item["macd_hist"] > 0:
            score += weight * 0.28
            reasons.append(f"{name} MACD momentum aligned")
        if direction * item["ema20_slope"] > 0:
            score += weight * 0.10
            reasons.append(f"{name} EMA20 slope aligned")

    t5, t15, t1h = tf["5m"], tf["15m"], tf["1h"]
    if side == "LONG":
        if 48 <= t5["rsi"] <= 70 and 45 <= t15["rsi"] <= 72:
            score += 7
            reasons.append("RSI momentum supportive without extreme overbought")
        if t5["breakout_up"]:
            score += 8
            reasons.append("Closed 5m candle broke prior 20-candle high")
        if t5["close_location"] >= 0.70:
            score += 3
            reasons.append("5m close in upper part of candle")
        if t1h["plus_di"] > t1h["minus_di"]:
            score += 4
            reasons.append("1h directional movement favors buyers")
    else:
        if 30 <= t5["rsi"] <= 52 and 28 <= t15["rsi"] <= 55:
            score += 7
            reasons.append("RSI momentum supportive without extreme oversold")
        if t5["breakout_down"]:
            score += 8
            reasons.append("Closed 5m candle broke prior 20-candle low")
        if t5["close_location"] <= 0.30:
            score += 3
            reasons.append("5m close in lower part of candle")
        if t1h["minus_di"] > t1h["plus_di"]:
            score += 4
            reasons.append("1h directional movement favors sellers")

    if t5["volume_ratio"] >= 1.35:
        bonus = min(8.0, max(0.0, (t5["volume_ratio"] - 1.0) * 4.0))
        score += bonus
        reasons.append(f"5m quote volume expansion x{t5['volume_ratio']:.2f}")

    if t1h["adx"] >= 18:
        score += min(5.0, (t1h["adx"] - 18.0) * 0.25)
        reasons.append(f"1h trend strength ADX {t1h['adx']:.1f}")

    funding = market["funding"]
    if side == "LONG" and funding > 0.001:
        score -= 5
        reasons.append("Crowded positive funding: long-side penalty")
    elif side == "SHORT" and funding < -0.001:
        score -= 5
        reasons.append("Crowded negative funding: short-side penalty")

    bid, ask = market["bid"], market["ask"]
    if bid > 0 and ask > bid:
        spread_pct = (ask - bid) / ((ask + bid) / 2.0) * 100.0
        if spread_pct > 0.20:
            score -= min(18.0, spread_pct * 25.0)
            reasons.append(f"Spread penalty {spread_pct:.3f}%")

    # Penalize trading against a strong 4h trend; do not make it an absolute ban.
    if tf["4h"]["trend"] == -direction and tf["4h"]["adx"] >= 25:
        score -= 8
        reasons.append("Countertrend to strong 4h structure")

    return round(max(0.0, min(100.0, score)), 1), reasons


def make_signal(market: dict, side: str, score: float, reasons: list[str], tf: dict[str, dict]) -> dict | None:
    entry = market["last"]
    atr = tf["5m"]["atr"]
    risk_distance = max(atr * 1.5, entry * 0.003)
    risk_pct = risk_distance / entry * 100.0
    if risk_pct > MAX_RISK_PCT:
        return None

    direction = 1 if side == "LONG" else -1
    stop = entry - direction * risk_distance
    risk = abs(entry - stop)
    return {
        "created_at": now_iso(),
        "symbol": market["symbol"],
        "side": side,
        "class": "ELITE" if score >= ELITE_SCORE else "STANDARD",
        "score": score,
        "entry": entry,
        "stop_loss": stop,
        "tp1": entry + direction * risk,
        "tp2": entry + direction * risk * 2.0,
        "tp3": entry + direction * risk * 3.0,
        "risk_pct": risk_pct,
        "volume_ratio": tf["5m"]["volume_ratio"],
        "change_24h": market["change_24h"],
        "funding_rate": market["funding"],
        "open_interest_usd": market["oi_usd"],
        "reasons": reasons[:10],
        "status": "OPEN",
        "model": "CONFLUENCE_V2",
    }


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"last_sent": {}, "signals": []}
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state root is not an object")
        state.setdefault("last_sent", {})
        state.setdefault("signals", [])
        return state
    except (OSError, json.JSONDecodeError, ValueError):
        log.exception("State file invalid; starting fresh")
        return {"last_sent": {}, "signals": []}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE_PATH)


def is_duplicate(state: dict, signal: dict) -> bool:
    key = f'{signal["symbol"]}:{signal["side"]}'
    previous = state["last_sent"].get(key)
    if not previous:
        return False
    try:
        dt = datetime.fromisoformat(str(previous).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (utc_now() - dt).total_seconds() < COOLDOWN_HOURS * 3600
    except (ValueError, TypeError):
        return False


CSV_FIELDS = [
    "created_at", "symbol", "side", "class", "score", "entry", "stop_loss",
    "tp1", "tp2", "tp3", "risk_pct", "volume_ratio", "change_24h",
    "funding_rate", "open_interest_usd", "status", "model", "reasons"
]


def append_csv(signal: dict) -> None:
    SIGNALS_PATH.parent.mkdir(parents=True, exist_ok=True)
    exists = SIGNALS_PATH.exists() and SIGNALS_PATH.stat().st_size > 0
    with SIGNALS_PATH.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        if not exists:
            writer.writeheader()
        row = {key: signal.get(key, "") for key in CSV_FIELDS}
        row["reasons"] = " | ".join(signal.get("reasons", []))
        writer.writerow(row)


def telegram_send(message: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        log.error("Telegram secrets missing")
        return False
    try:
        response = SESSION.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            log.error("Telegram API rejected message: %s", payload)
            return False
        return True
    except (requests.RequestException, ValueError):
        log.exception("Telegram send failed")
        return False


def format_signal(signal: dict) -> str:
    label = "💎 ELITE / فرصت ویژه" if signal["class"] == "ELITE" else "📊 STANDARD"
    reasons = "\n".join(f"• {item}" for item in signal["reasons"][:7])
    return (
        f"🚀 MUFFI QUANT AI ULTIMATE V2\n{label}\n\n"
        f"ارز: {signal['symbol']}\nجهت: {signal['side']}\n"
        f"امتیاز تحلیلی: {signal['score']}/100 (احتمال برد نیست)\n\n"
        f"Entry: {signal['entry']:.8g}\nSL: {signal['stop_loss']:.8g}\n"
        f"TP1: {signal['tp1']:.8g}\nTP2: {signal['tp2']:.8g}\nTP3: {signal['tp3']:.8g}\n\n"
        f"ریسک فاصله تا SL: {signal['risk_pct']:.2f}%\n"
        f"حجم 5m نسبت به میانه: x{signal['volume_ratio']:.2f}\n"
        f"تغییر 24h: {signal['change_24h']:.2f}%\n"
        f"Funding: {signal['funding_rate']:.6f}\n\n"
        f"دلایل:\n{reasons}\n\n"
        "⚠️ نسخه آزمایشی و فقط سیگنال؛ سفارش واقعی اجرا نمی‌شود."
    )


def analyze_market(market: dict, diagnostics: dict) -> list[dict]:
    symbol = market["symbol"]
    try:
        raw = {
            interval: fetch_timeframe(symbol, interval)
            for interval in ("5m", "15m", "1h", "4h")
        }
        tf = {name: analyze_timeframe(rows) for name, rows in raw.items()}
        if any(value is None for value in tf.values()):
            diagnostics["insufficient_data"] += 1
            return []

        if tf["5m"]["atr_pct"] > MAX_ATR_PCT:
            diagnostics["volatility_reject"] += 1
            return []

        found = []
        for side in ("LONG", "SHORT"):
            score, reasons = score_side(side, tf, market)
            diagnostics["long_scored" if side == "LONG" else "short_scored"] += 1
            diagnostics["best_score"] = max(diagnostics["best_score"], score)
            if score < STANDARD_SCORE:
                continue
            signal = make_signal(market, side, score, reasons, tf)
            if signal is None:
                diagnostics["risk_reject"] += 1
                continue
            found.append(signal)
        return found
    except Exception as exc:
        diagnostics["api_or_analysis_errors"] += 1
        log.warning("%s analysis failed: %s", symbol, exc)
        return []


def main() -> None:
    started = time.time()
    log.info("MUFFI QUANT AI ULTIMATE V2 starting | signal-only | no order endpoints")
    markets = market_universe()
    log.info("Selected liquid USDT perpetuals: %d / top universe %d", len(markets), TOP_UNIVERSE)

    state = load_state()
    diagnostics = {
        "insufficient_data": 0,
        "volatility_reject": 0,
        "risk_reject": 0,
        "api_or_analysis_errors": 0,
        "long_scored": 0,
        "short_scored": 0,
        "best_score": 0.0,
    }
    candidates: list[dict] = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(analyze_market, market, diagnostics) for market in markets]
        for future in as_completed(futures):
            candidates.extend(future.result())

    candidates.sort(key=lambda item: item["score"], reverse=True)
    sent = 0
    duplicates = 0
    for signal in candidates:
        if is_duplicate(state, signal):
            duplicates += 1
            continue

        delivered = telegram_send(format_signal(signal))
        signal["status"] = "SENT" if delivered else "TELEGRAM_FAILED"
        append_csv(signal)
        state["signals"].append({
            "created_at": signal["created_at"],
            "symbol": signal["symbol"],
            "side": signal["side"],
            "score": signal["score"],
            "class": signal["class"],
            "entry": signal["entry"],
            "stop_loss": signal["stop_loss"],
            "tp1": signal["tp1"],
            "tp2": signal["tp2"],
            "tp3": signal["tp3"],
            "risk_pct": signal["risk_pct"],
            "status": signal["status"],
            "model": signal["model"],
        })
        if delivered:
            key = f'{signal["symbol"]}:{signal["side"]}'
            state["last_sent"][key] = signal["created_at"]
            sent += 1

    state["signals"] = state.get("signals", [])[-3000:]
    save_state(state)

    log.info(
        "DIAGNOSTICS | insufficient_data=%d | volatility_reject=%d | risk_reject=%d | "
        "api_or_analysis_errors=%d | long_scored=%d | short_scored=%d | best_score=%.1f",
        diagnostics["insufficient_data"], diagnostics["volatility_reject"],
        diagnostics["risk_reject"], diagnostics["api_or_analysis_errors"],
        diagnostics["long_scored"], diagnostics["short_scored"], diagnostics["best_score"],
    )
    log.info(
        "FINISHED | candidates=%d | duplicates=%d | sent=%d | elapsed=%.1fs",
        len(candidates), duplicates, sent, time.time() - started,
    )


if __name__ == "__main__":
    main()
