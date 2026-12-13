#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MUFFI QUANT AI ULTIMATE - Futures-only research scanner
Signal-only. No exchange order endpoints or trading credentials are used.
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
SETTLE = "usdt"
STATE_PATH = Path("data/state.json")
SIGNALS_PATH = Path("data/signals.csv")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

TOP_UNIVERSE = int(os.getenv("TOP_UNIVERSE", "35"))
MIN_TURNOVER_USDT = float(os.getenv("MIN_TURNOVER_USDT", "500000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "5"))
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "6"))
STANDARD_SCORE = float(os.getenv("STANDARD_SCORE", "68"))
ELITE_SCORE = float(os.getenv("ELITE_SCORE", "82"))
REQUEST_TIMEOUT = 15
USER_AGENT = "MUFFI-QUANT-AI-ULTIMATE/1.0"

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("muffi")

SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json", "User-Agent": USER_AGENT})


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_json(path: str, params: dict | None = None) -> Any:
    url = f"{BASE}{path}"
    last_error = None
    for attempt in range(4):
        try:
            response = SESSION.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if response.status_code == 429:
                wait = min(2 ** attempt * 2, 20)
                log.warning("Rate limited; waiting %ss", wait)
                time.sleep(wait)
                continue
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"Gate API failed: {path}: {last_error}")


def as_float(value: Any, default: float = 0.0) -> float:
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
        out[i] = alpha * values[i] + (1 - alpha) * out[i - 1]
    return out


def rsi(values: np.ndarray, period: int = 14) -> float:
    delta = np.diff(values)
    gains = np.maximum(delta, 0)
    losses = np.maximum(-delta, 0)
    if len(delta) < period:
        return 50.0
    avg_gain = float(np.mean(gains[-period:]))
    avg_loss = float(np.mean(losses[-period:]))
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> float:
    prev = close[:-1]
    tr = np.maximum(
        high[1:] - low[1:],
        np.maximum(np.abs(high[1:] - prev), np.abs(low[1:] - prev)),
    )
    if len(tr) < period:
        return float(np.mean(tr)) if len(tr) else 0.0
    return float(np.mean(tr[-period:]))


def candle_arrays(rows: list) -> tuple[np.ndarray, ...]:
    # Gate futures candle order: t, v, c, h, l, o, sum
    rows = sorted(rows, key=lambda x: int(x.get("t", 0)))
    close = np.array([as_float(x.get("c")) for x in rows], dtype=float)
    high = np.array([as_float(x.get("h")) for x in rows], dtype=float)
    low = np.array([as_float(x.get("l")) for x in rows], dtype=float)
    open_ = np.array([as_float(x.get("o")) for x in rows], dtype=float)
    volume = np.array([as_float(x.get("sum", x.get("v"))) for x in rows], dtype=float)
    return open_, high, low, close, volume


def market_universe() -> list[dict]:
    contracts = get_json(f"/futures/{SETTLE}/contracts")
    tickers = get_json(f"/futures/{SETTLE}/tickers")
    ticker_by_name = {x.get("contract"): x for x in tickers if x.get("contract")}

    eligible = []
    for contract in contracts:
        name = contract.get("name")
        ticker = ticker_by_name.get(name, {})
        if not name or contract.get("in_delisting") or contract.get("status") != "trading":
            continue
        if contract.get("type") == "direct" or contract.get("quanto_multiplier") is None:
            # Do not reject based on optional fields; only reject non-USDT by exact suffix below.
            pass
        if not name.endswith("_USDT"):
            continue
        turnover = as_float(ticker.get("volume_24h_quote") or ticker.get("volume_24h"))
        last = as_float(ticker.get("last"))
        if last <= 0 or turnover < MIN_TURNOVER_USDT:
            continue
        eligible.append({
            "symbol": name,
            "turnover": turnover,
            "last": last,
            "change_24h": as_float(ticker.get("change_percentage")),
            "funding": as_float(ticker.get("funding_rate")),
            "oi_usd": as_float(ticker.get("open_interest_usd")),
            "bid": as_float(ticker.get("highest_bid")),
            "ask": as_float(ticker.get("lowest_ask")),
        })

    eligible.sort(key=lambda x: x["turnover"], reverse=True)
    return eligible[:TOP_UNIVERSE]


def fetch_timeframe(symbol: str, interval: str, limit: int = 160) -> list:
    return get_json(
        f"/futures/{SETTLE}/candlesticks",
        {"contract": symbol, "interval": interval, "limit": limit},
    )


def analyze_timeframe(rows: list) -> dict | None:
    if not rows or len(rows) < 60:
        return None
    op, hi, lo, cl, vol = candle_arrays(rows)
    if len(cl) < 60 or np.any(cl <= 0):
        return None

    e20 = ema(cl, 20)
    e50 = ema(cl, 50)
    r = rsi(cl)
    a = atr(hi, lo, cl)
    if a <= 0:
        return None

    macd_line = ema(cl, 12) - ema(cl, 26)
    signal_line = ema(macd_line, 9)
    hist = float(macd_line[-1] - signal_line[-1])

    recent_vol = float(np.mean(vol[-20:-1])) if len(vol) >= 21 else 0.0
    vol_ratio = float(vol[-1] / recent_vol) if recent_vol > 0 else 1.0
    prior_high = float(np.max(hi[-21:-1]))
    prior_low = float(np.min(lo[-21:-1]))
    breakout_up = cl[-1] > prior_high
    breakout_down = cl[-1] < prior_low

    return {
        "close": float(cl[-1]),
        "ema20": float(e20[-1]),
        "ema50": float(e50[-1]),
        "rsi": r,
        "atr": a,
        "atr_pct": a / float(cl[-1]) * 100,
        "macd_hist": hist,
        "volume_ratio": vol_ratio,
        "breakout_up": bool(breakout_up),
        "breakout_down": bool(breakout_down),
        "trend": 1 if e20[-1] > e50[-1] else -1 if e20[-1] < e50[-1] else 0,
    }


def score_side(side: str, t5: dict, t15: dict, t1h: dict, market: dict) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    direction = 1 if side == "LONG" else -1

    for label, tf, weight in (("5m", t5, 24), ("15m", t15, 30), ("1h", t1h, 22)):
        if tf["trend"] == direction:
            score += weight * 0.55
            reasons.append(f"{label} EMA trend aligned")
        if direction * tf["macd_hist"] > 0:
            score += weight * 0.20
            reasons.append(f"{label} MACD momentum aligned")

    if side == "LONG" and 48 <= t5["rsi"] <= 72:
        score += 8
        reasons.append("5m RSI supports bullish momentum")
    elif side == "SHORT" and 28 <= t5["rsi"] <= 52:
        score += 8
        reasons.append("5m RSI supports bearish momentum")

    if side == "LONG" and t5["breakout_up"]:
        score += 10
        reasons.append("5m range breakout")
    if side == "SHORT" and t5["breakout_down"]:
        score += 10
        reasons.append("5m range breakdown")

    if t5["volume_ratio"] >= 1.5:
        score += min(8, (t5["volume_ratio"] - 1.0) * 4)
        reasons.append(f"volume expansion x{t5['volume_ratio']:.2f}")

    # Avoid chasing extreme funding against the intended side.
    funding = market["funding"]
    if side == "LONG" and funding > 0.001:
        score -= 5
        reasons.append("positive funding crowding risk")
    elif side == "SHORT" and funding < -0.001:
        score -= 5
        reasons.append("negative funding crowding risk")

    # Penalize extreme spread / low-quality execution conditions.
    bid, ask = market["bid"], market["ask"]
    if bid > 0 and ask > bid:
        spread_pct = (ask - bid) / ((ask + bid) / 2) * 100
        if spread_pct > 0.25:
            score -= min(15, spread_pct * 20)
            reasons.append(f"wide spread {spread_pct:.3f}%")

    return max(0.0, min(100.0, score)), reasons


def make_signal(market: dict, side: str, score: float, reasons: list[str], t5: dict) -> dict:
    entry = market["last"]
    risk_distance = max(t5["atr"] * 1.6, entry * 0.003)
    if side == "LONG":
        stop = entry - risk_distance
        direction = 1
    else:
        stop = entry + risk_distance
        direction = -1

    risk = abs(entry - stop)
    return {
        "created_at": now_iso(),
        "symbol": market["symbol"],
        "side": side,
        "class": "ELITE" if score >= ELITE_SCORE else "STANDARD",
        "score": round(score, 1),
        "entry": entry,
        "stop_loss": stop,
        "tp1": entry + direction * risk * 1.0,
        "tp2": entry + direction * risk * 2.0,
        "tp3": entry + direction * risk * 3.0,
        "risk_pct": risk / entry * 100,
        "volume_ratio": t5["volume_ratio"],
        "change_24h": market["change_24h"],
        "funding_rate": market["funding"],
        "open_interest_usd": market["oi_usd"],
        "reasons": reasons[:8],
        "status": "OPEN",
        "model": "RULE_BASELINE_1.0",
    }


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"last_sent": {}, "signals": []}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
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
        age = datetime.now(timezone.utc) - datetime.fromisoformat(previous)
        return age.total_seconds() < COOLDOWN_HOURS * 3600
    except ValueError:
        return False


def append_csv(signal: dict) -> None:
    SIGNALS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "created_at", "symbol", "side", "class", "score", "entry", "stop_loss",
        "tp1", "tp2", "tp3", "risk_pct", "volume_ratio", "change_24h",
        "funding_rate", "open_interest_usd", "status", "model", "reasons"
    ]
    exists = SIGNALS_PATH.exists()
    with SIGNALS_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            writer.writeheader()
        row = {k: signal.get(k, "") for k in fields}
        row["reasons"] = " | ".join(signal["reasons"])
        writer.writerow(row)


def telegram_send(message: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        log.warning("Telegram secrets missing; signal will be saved but not sent")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        response = SESSION.post(
            url,
            json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        return True
    except requests.RequestException:
        log.exception("Telegram send failed")
        return False


def format_signal(s: dict) -> str:
    label = "💎 ELITE / فرصت ویژه" if s["class"] == "ELITE" else "📊 STANDARD / فرصت معمولی"
    reasons = "\n".join(f"• {x}" for x in s["reasons"][:6])
    return (
        f"🚀 MUFFI QUANT AI ULTIMATE\n"
        f"{label}\n\n"
        f"ارز: {s['symbol']}\n"
        f"جهت: {s['side']}\n"
        f"امتیاز تحلیلی: {s['score']}/100\n\n"
        f"Entry: {s['entry']:.8g}\n"
        f"Stop Loss: {s['stop_loss']:.8g}\n"
        f"TP1: {s['tp1']:.8g}\n"
        f"TP2: {s['tp2']:.8g}\n"
        f"TP3: {s['tp3']:.8g}\n\n"
        f"حجم نسبت به میانگین: x{s['volume_ratio']:.2f}\n"
        f"تغییر ۲۴ساعته: {s['change_24h']:.2f}%\n"
        f"Funding: {s['funding_rate']:.5f}\n\n"
        f"دلایل:\n{reasons}\n\n"
        f"⚠️ امتیاز، احتمال برد نیست. فقط خروجی مدل پایه است؛ معامله واقعی نکن."
    )


def analyze_market(market: dict) -> list[dict]:
    symbol = market["symbol"]
    try:
        rows5, rows15, rows1h = (
            fetch_timeframe(symbol, "5m"),
            fetch_timeframe(symbol, "15m"),
            fetch_timeframe(symbol, "1h"),
        )
        t5, t15, t1h = (
            analyze_timeframe(rows5),
            analyze_timeframe(rows15),
            analyze_timeframe(rows1h),
        )
        if not all((t5, t15, t1h)):
            return []

        # Reject pathological volatility and stale/invalid prices.
        if t5["atr_pct"] > 8 or t5["close"] <= 0:
            return []

        found = []
        for side in ("LONG", "SHORT"):
            score, reasons = score_side(side, t5, t15, t1h, market)
            if score >= STANDARD_SCORE:
                found.append(make_signal(market, side, score, reasons, t5))
        return found
    except Exception as exc:
        log.warning("%s analysis failed: %s", symbol, exc)
        return []


def main() -> None:
    started = time.time()
    log.info("MUFFI QUANT AI ULTIMATE starting | signal-only")
    markets = market_universe()
    log.info("Eligible liquid USDT futures: %d", len(markets))

    state = load_state()
    candidates = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(analyze_market, market) for market in markets]
        for future in as_completed(futures):
            candidates.extend(future.result())

    candidates.sort(key=lambda x: x["score"], reverse=True)
    sent = 0
    for signal in candidates:
        if is_duplicate(state, signal):
            continue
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
            "status": "OPEN",
            "model": signal["model"],
        })
        key = f'{signal["symbol"]}:{signal["side"]}'
        state["last_sent"][key] = signal["created_at"]
        if telegram_send(format_signal(signal)):
            sent += 1

    # Keep state bounded; CSV remains the long-term audit log.
    state["signals"] = state.get("signals", [])[-3000:]
    save_state(state)
    log.info(
        "Finished | candidates=%d | sent=%d | elapsed=%.1fs",
        len(candidates), sent, time.time() - started
    )


if __name__ == "__main__":
    main()
