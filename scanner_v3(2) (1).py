#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MUFFI QUANT AI ULTIMATE V3
Gate.io USDT perpetual market scanner.
Signal-only: this program NEVER places, changes, or closes exchange orders.

V3 runs independently from V2:
  data/state_v3.json
  data/signals_v3.csv
  data/diagnostics_v3.json

Required environment variables:
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_ID

Optional:
  MIN_SCORE=95
  TOP_UNIVERSE=35
  MIN_TURNOVER_USDT=500000
  COOLDOWN_HOURS=6
  MAX_ATR_PCT=5
  MAX_RISK_PCT=3
  MAX_WORKERS=4
  STOP_ATR_BUFFER=0.25
  MAX_ENTRY_EXTENSION_ATR=1.25
  MIN_VOLUME_RATIO=1.20
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests


# ----------------------------- CONFIG ---------------------------------

BASE_URL = "https://api.gateio.ws/api/v4"
SETTLE = "usdt"
TOP_UNIVERSE = int(os.getenv("TOP_UNIVERSE", "35"))
MIN_TURNOVER_USDT = float(os.getenv("MIN_TURNOVER_USDT", "500000"))
MIN_SCORE = int(os.getenv("MIN_SCORE", "95"))
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "6"))
MAX_ATR_PCT = float(os.getenv("MAX_ATR_PCT", "5"))
MAX_RISK_PCT = float(os.getenv("MAX_RISK_PCT", "3"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "4"))
STOP_ATR_BUFFER = float(os.getenv("STOP_ATR_BUFFER", "0.25"))
MAX_ENTRY_EXTENSION_ATR = float(os.getenv("MAX_ENTRY_EXTENSION_ATR", "1.25"))
MIN_VOLUME_RATIO = float(os.getenv("MIN_VOLUME_RATIO", "1.20"))
MAX_SIGNALS_PER_RUN = int(os.getenv("MAX_SIGNALS_PER_RUN", "5"))

TIMEFRAMES = {
    "5m": "5m",
    "15m": "15m",
    "1h": "1h",
    "4h": "4h",
}
CANDLE_LIMIT = 120
DATA_DIR = Path("data")
STATE_FILE = DATA_DIR / "state_v3.json"
SIGNALS_FILE = DATA_DIR / "signals_v3.csv"
DIAGNOSTICS_FILE = DATA_DIR / "diagnostics_v3.json"

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("muffi_quant_v3")
HTTP = requests.Session()
HTTP.headers.update({"Accept": "application/json", "User-Agent": "MUFFI-QUANT-V3/1.0"})
diag_lock = threading.Lock()
diagnostics: dict[str, int] = {}


# ----------------------------- UTILITIES ------------------------------

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat(timespec="seconds")


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def bump(key: str, amount: int = 1) -> None:
    with diag_lock:
        diagnostics[key] = diagnostics.get(key, 0) + amount


def api_get(path: str, params: Optional[dict[str, Any]] = None) -> Any:
    url = BASE_URL + path
    last_error = None
    for attempt in range(3):
        try:
            response = HTTP.get(url, params=params, timeout=18)
            if response.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.2 * (attempt + 1))
                continue
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"Gate API request failed {path}: {last_error}")


def ema(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [sum(values[:period]) / period]
    for value in values[period:]:
        out.append(value * alpha + out[-1] * (1.0 - alpha))
    return [float("nan")] * (period - 1) + out


def rsi(values: list[float], period: int = 14) -> list[float]:
    if len(values) <= period:
        return []
    gains, losses = [], []
    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    result = [float("nan")] * period
    rs = avg_gain / avg_loss if avg_loss else 999.0
    result.append(100.0 - 100.0 / (1.0 + rs))
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rs = avg_gain / avg_loss if avg_loss else 999.0
        result.append(100.0 - 100.0 / (1.0 + rs))
    return result


def macd_hist(values: list[float]) -> list[float]:
    fast, slow = ema(values, 12), ema(values, 26)
    if not fast or not slow:
        return []
    macd_line = [a - b for a, b in zip(fast, slow)]
    valid = [x for x in macd_line if math.isfinite(x)]
    signal_valid = ema(valid, 9)
    if not signal_valid:
        return []
    signal_line = [float("nan")] * (len(macd_line) - len(signal_valid)) + signal_valid
    return [a - b for a, b in zip(macd_line, signal_line)]


def atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float]:
    if len(closes) < period + 1:
        return []
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    out = [float("nan")] * period
    current = sum(trs[:period]) / period
    out.append(current)
    for tr in trs[period:]:
        current = (current * (period - 1) + tr) / period
        out.append(current)
    return out


def adx_di(highs: list[float], lows: list[float], closes: list[float], period: int = 14):
    if len(closes) < period * 2 + 2:
        return None
    plus_dm, minus_dm, tr_list = [], [], []
    for i in range(1, len(closes)):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        tr_list.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    tr_s = sum(tr_list[:period])
    plus_s = sum(plus_dm[:period])
    minus_s = sum(minus_dm[:period])
    dx_values = []
    for i in range(period, len(tr_list)):
        if i > period:
            tr_s = tr_s - tr_s / period + tr_list[i]
            plus_s = plus_s - plus_s / period + plus_dm[i]
            minus_s = minus_s - minus_s / period + minus_dm[i]
        pdi = 100 * plus_s / tr_s if tr_s else 0.0
        mdi = 100 * minus_s / tr_s if tr_s else 0.0
        denom = pdi + mdi
        dx_values.append(100 * abs(pdi - mdi) / denom if denom else 0.0)
    if len(dx_values) < period:
        return None
    adx_value = sum(dx_values[-period:]) / period
    return adx_value, pdi, mdi


# ----------------------------- MARKET DATA ----------------------------

def get_contracts() -> list[str]:
    contracts = api_get(f"/futures/{SETTLE}/contracts")
    tickers = api_get(f"/futures/{SETTLE}/tickers")
    ticker_map = {x.get("contract"): x for x in tickers if x.get("contract")}
    eligible = []
    for contract in contracts:
        name = contract.get("name", "")
        if not name.endswith("_USDT"):
            continue
        if contract.get("in_delisting") or contract.get(" quanto_multiplier") is not None:
            continue
        ticker = ticker_map.get(name, {})
        turnover = safe_float(ticker.get("volume_24h_quote"))
        if turnover >= MIN_TURNOVER_USDT:
            eligible.append((name, turnover))
    eligible.sort(key=lambda x: x[1], reverse=True)
    return [name for name, _ in eligible[:TOP_UNIVERSE]]


def get_candles(contract: str, interval: str) -> dict[str, list[float]]:
    raw = api_get(
        f"/futures/{SETTLE}/candlesticks",
        {"contract": contract, "interval": interval, "limit": CANDLE_LIMIT},
    )
    # Gate returns newest-first; remove the currently forming candle.
    rows = sorted(raw, key=lambda x: int(x.get("t", 0)))
    if len(rows) > 1:
        rows = rows[:-1]
    result = {"time": [], "open": [], "high": [], "low": [], "close": [], "volume": []}
    for row in rows:
        result["time"].append(safe_float(row.get("t")))
        result["volume"].append(safe_float(row.get("v")))
        result["close"].append(safe_float(row.get("c")))
        result["high"].append(safe_float(row.get("h")))
        result["low"].append(safe_float(row.get("l")))
        result["open"].append(safe_float(row.get("o")))
    return result


def timeframe_bias(data: dict[str, list[float]]) -> tuple[str, dict[str, Any]]:
    closes = data["close"]
    if len(closes) < 60:
        return "FLAT", {}
    e20, e50 = ema(closes, 20), ema(closes, 50)
    if not e20 or not e50:
        return "FLAT", {}
    last, e20v, e50v = closes[-1], e20[-1], e50[-1]
    slope = e20[-1] - e20[-5] if len(e20) >= 5 else 0.0
    if last > e20v > e50v and slope > 0:
        bias = "LONG"
    elif last < e20v < e50v and slope < 0:
        bias = "SHORT"
    else:
        bias = "FLAT"
    return bias, {"ema20": e20v, "ema50": e50v, "slope": slope, "close": last}


# ----------------------------- SIGNAL LOGIC ---------------------------

def analyze_market(contract: str) -> Optional[dict[str, Any]]:
    try:
        frames = {tf: get_candles(contract, interval) for tf, interval in TIMEFRAMES.items()}
        for tf, data in frames.items():
            if len(data["close"]) < 60:
                bump("insufficient_candles")
                return None

        biases = {}
        bias_details = {}
        for tf in ("15m", "1h", "4h"):
            biases[tf], bias_details[tf] = timeframe_bias(frames[tf])

        if biases["15m"] == "LONG" and biases["1h"] == "LONG" and biases["4h"] == "LONG":
            side = "LONG"
        elif biases["15m"] == "SHORT" and biases["1h"] == "SHORT" and biases["4h"] == "SHORT":
            side = "SHORT"
        else:
            bump("timeframe_not_aligned")
            return None

        d = frames["5m"]
        closes, highs, lows, opens, volumes = d["close"], d["high"], d["low"], d["open"], d["volume"]
        entry = closes[-1]
        e20, e50 = ema(closes, 20), ema(closes, 50)
        rsis = rsi(closes)
        hist = macd_hist(closes)
        atrs = atr(highs, lows, closes)
        adx_info = adx_di(highs, lows, closes)
        if not all((e20, e50, rsis, hist, atrs)) or adx_info is None:
            bump("indicator_unavailable")
            return None

        atr_now = atrs[-1]
        rsi_now = rsis[-1]
        hist_now = hist[-1]
        hist_prev = hist[-2]
        adx_now, pdi, mdi = adx_info
        if not all(math.isfinite(x) for x in (atr_now, rsi_now, hist_now, hist_prev, e20[-1], e50[-1])):
            bump("nonfinite_indicator")
            return None
        if entry <= 0 or atr_now <= 0:
            bump("invalid_price_or_atr")
            return None

        atr_pct = atr_now / entry * 100
        if atr_pct > MAX_ATR_PCT:
            bump("atr_too_high")
            return None

        extension = abs(entry - e20[-1]) / atr_now
        if extension > MAX_ENTRY_EXTENSION_ATR:
            bump("late_entry")
            return None

        recent_low = min(lows[-13:-1])
        recent_high = max(highs[-13:-1])
        if side == "LONG":
            stop = recent_low - STOP_ATR_BUFFER * atr_now
            risk = entry - stop
            if risk <= 0:
                bump("invalid_stop")
                return None
            risk_pct = risk / entry * 100
            tp1, tp2, tp3 = entry + risk, entry + 2 * risk, entry + 3 * risk
            di_ok = pdi > mdi
            momentum_ok = hist_now > 0 and hist_now >= hist_prev
            rsi_ok = 52 <= rsi_now <= 72
            trend5_ok = entry > e20[-1] and e20[-1] > e50[-1]
            breakout_ok = entry >= max(highs[-7:-1])
            close_location = (entry - lows[-1]) / max(highs[-1] - lows[-1], 1e-12)
        else:
            stop = recent_high + STOP_ATR_BUFFER * atr_now
            risk = stop - entry
            if risk <= 0:
                bump("invalid_stop")
                return None
            risk_pct = risk / entry * 100
            tp1, tp2, tp3 = entry - risk, entry - 2 * risk, entry - 3 * risk
            di_ok = mdi > pdi
            momentum_ok = hist_now < 0 and hist_now <= hist_prev
            rsi_ok = 28 <= rsi_now <= 48
            trend5_ok = entry < e20[-1] and e20[-1] < e50[-1]
            breakout_ok = entry <= min(lows[-7:-1])
            close_location = (highs[-1] - entry) / max(highs[-1] - lows[-1], 1e-12)

        if risk_pct > MAX_RISK_PCT:
            bump("stop_risk_too_wide")
            return None
        if volumes[-1] <= 0:
            bump("invalid_volume")
            return None
        avg_volume = sum(volumes[-21:-1]) / 20
        volume_ratio = volumes[-1] / avg_volume if avg_volume > 0 else 0.0
        if volume_ratio < MIN_VOLUME_RATIO:
            bump("volume_too_low")
            return None

        # Rebuilt 100-point technical quality score. This is NOT a win probability.
        score = 0
        score += 45  # 15m + 1h + 4h alignment is a hard gate.
        score += 10 if trend5_ok else 0
        score += 15 if momentum_ok else 0
        score += 8 if rsi_ok else 0
        score += 7 if volume_ratio >= 1.5 else (4 if volume_ratio >= MIN_VOLUME_RATIO else 0)
        score += 7 if adx_now >= 25 else (4 if adx_now >= 20 else 0)
        score += 4 if di_ok else 0
        score += 2 if breakout_ok else 0
        score += 2 if close_location >= 0.70 else 0

        # Small penalties for stretched or weak conditions.
        if extension > 0.9:
            score -= 3
        if adx_now < 18:
            score -= 4
        score = max(0, min(100, int(score)))

        if score < MIN_SCORE:
            bump("score_below_threshold")
            return None

        bump("signals_qualified")
        return {
            "time": iso_now(),
            "contract": contract,
            "side": side,
            "entry": round(entry, 10),
            "stop": round(stop, 10),
            "tp1": round(tp1, 10),
            "tp2": round(tp2, 10),
            "tp3": round(tp3, 10),
            "score": score,
            "risk_pct": round(risk_pct, 3),
            "atr_pct": round(atr_pct, 3),
            "rsi": round(rsi_now, 2),
            "adx": round(adx_now, 2),
            "volume_ratio": round(volume_ratio, 2),
            "extension_atr": round(extension, 2),
            "bias_15m": biases["15m"],
            "bias_1h": biases["1h"],
            "bias_4h": biases["4h"],
        }
    except Exception as exc:
        log.warning("%s analysis error: %s", contract, exc)
        bump("analysis_errors")
        return None


# ----------------------------- STATE / OUTPUT -------------------------

def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"last_signal": {}}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        log.warning("Could not parse V3 state; starting fresh.")
        return {"last_signal": {}}


def save_state(state: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def is_in_cooldown(signal: dict[str, Any], state: dict[str, Any]) -> bool:
    key = f'{signal["contract"]}:{signal["side"]}'
    previous = state.get("last_signal", {}).get(key)
    if not previous:
        return False
    try:
        then = datetime.fromisoformat(previous.replace("Z", "+00:00"))
        elapsed = (utc_now() - then).total_seconds() / 3600
        return elapsed < COOLDOWN_HOURS
    except Exception:
        return False


def record_signal(signal: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fields = [
        "time", "contract", "side", "entry", "stop", "tp1", "tp2", "tp3",
        "score", "risk_pct", "atr_pct", "rsi", "adx", "volume_ratio",
        "extension_atr", "bias_15m", "bias_1h", "bias_4h",
    ]
    exists = SIGNALS_FILE.exists()
    with SIGNALS_FILE.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            writer.writeheader()
        writer.writerow({k: signal.get(k, "") for k in fields})


def send_telegram(message: str) -> bool:
    if not BOT_TOKEN or not CHAT_ID:
        log.warning("Telegram secrets are missing; signal will be saved locally only.")
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        response = requests.post(
            url,
            json={"chat_id": CHAT_ID, "text": message, "disable_web_page_preview": True},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        return bool(payload.get("ok"))
    except Exception as exc:
        log.error("Telegram send failed: %s", exc)
        return False


def format_signal(s: dict[str, Any]) -> str:
    direction = "🟢 LONG" if s["side"] == "LONG" else "🔴 SHORT"
    return (
        "🚀 MUFFI QUANT AI ULTIMATE V3\n"
        "📊 STRICT ELITE | SIGNAL ONLY\n\n"
        f"ارز: {s['contract']}\n"
        f"جهت: {direction}\n"
        f"ورود: {s['entry']}\n"
        f"حد ضرر ساختاری: {s['stop']}\n"
        f"TP1: {s['tp1']}\n"
        f"TP2: {s['tp2']}\n"
        f"TP3: {s['tp3']}\n\n"
        f"امتیاز کیفیت تکنیکال: {s['score']}/100\n"
        f"ریسک فاصله حدضرر: {s['risk_pct']}%\n"
        f"ATR: {s['atr_pct']}%\n"
        f"RSI: {s['rsi']} | ADX: {s['adx']}\n"
        f"نسبت حجم: {s['volume_ratio']}x\n"
        f"تأیید روند: 15m / 1h / 4h هم‌جهت\n\n"
        "⚠️ امتیاز 95 به معنی احتمال برد 95٪ نیست.\n"
        "این ربات فقط سیگنال می‌دهد و هیچ معامله‌ای باز یا بسته نمی‌کند."
    )


def save_diagnostics() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with diag_lock:
        snapshot = dict(diagnostics)
    snapshot.update({
        "timestamp": iso_now(),
        "min_score": MIN_SCORE,
        "universe_limit": TOP_UNIVERSE,
        "max_atr_pct": MAX_ATR_PCT,
        "max_risk_pct": MAX_RISK_PCT,
    })
    DIAGNOSTICS_FILE.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ----------------------------- MAIN ------------------------------------

def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.info("MUFFI QUANT V3 starting | min score=%s | signal-only", MIN_SCORE)
    state = load_state()

    try:
        markets = get_contracts()
    except Exception as exc:
        log.exception("Could not load Gate.io markets: %s", exc)
        save_diagnostics()
        raise

    log.info("Selected %d USDT perpetual markets.", len(markets))
    candidates = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(analyze_market, market): market for market in markets}
        for future in as_completed(futures):
            result = future.result()
            if result:
                candidates.append(result)

    candidates.sort(key=lambda x: (x["score"], -x["risk_pct"]), reverse=True)
    sent = 0
    for signal in candidates:
        if sent >= MAX_SIGNALS_PER_RUN:
            break
        if is_in_cooldown(signal, state):
            bump("cooldown_skipped")
            continue
        record_signal(signal)
        send_telegram(format_signal(signal))
        key = f'{signal["contract"]}:{signal["side"]}'
        state.setdefault("last_signal", {})[key] = signal["time"]
        save_state(state)
        sent += 1
        log.info("Signal recorded: %s %s score=%s", signal["contract"], signal["side"], signal["score"])

    save_diagnostics()
    log.info("V3 finished | candidates=%d | sent=%d | diagnostics=%s",
             len(candidates), sent, DIAGNOSTICS_FILE)


if __name__ == "__main__":
    main()
