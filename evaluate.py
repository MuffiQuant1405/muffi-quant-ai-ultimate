#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MUFFI QUANT V6.1 - EVALUATION ENGINE
Gate.io USDT perpetuals | SIGNAL ONLY | NO REAL ORDERS

V6.1:
- Closed 5m candles only.
- Evaluates chronologically and stops at first missing candle.
- A final outcome is valid when confirmed on a continuous candle,
  even if a later candle-history gap exists.
- Stores outcome confirmation timestamp and history coverage separately.
- Stores MFE/MAE under both legacy and analyzer-compatible column names.
- Rebuilds old final records lacking confirmation metadata from candles.
- Does not invent fills, realized R, or intrabar ordering.
- No automatic parameter changes.
"""
import os, csv, json, time, hashlib, logging
from datetime import datetime, timezone
from collections import Counter, defaultdict
import requests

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
FINAL_STATES = {"TP3", "SL", "SL_AFTER_TP1", "SL_AFTER_TP2", "EXPIRED"}

FIELDS = [
    "signal_id","created_at","symbol","side","model","class","score","reasons",
    "entry","stop_loss","tp1","tp2","tp3","tp1_hit","tp2_hit","tp3_hit",
    "stop_hit","outcome","mfe_r","mae_r","max_favorable_r","max_adverse_r",
    "realized_r","evaluated_at","last_checked_ts","candles_checked",
    "data_status","history_status","history_gap_ts","outcome_data_status",
    "outcome_confirmed_at","outcome_candle_ts","evaluation_version"
]
session = requests.Session()
session.headers.update({"Accept":"application/json","User-Agent":"MUFFI-QUANT-V6.1"})
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

def now():
    return datetime.now(timezone.utc)

def iso():
    return now().isoformat()

def num(v):
    try:
        x=float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None

def truth(v):
    return str(v).strip().lower() in {"1","true","yes","y"}

def parse_ts(v):
    if not v: raise ValueError("Missing timestamp")
    d=datetime.fromisoformat(str(v).strip().replace("Z","+00:00"))
    if d.tzinfo is None: raise ValueError("Timestamp must include timezone")
    return int(d.timestamp())

def ensure_dir():
    os.makedirs("data",exist_ok=True)

def read_csv(path):
    if not os.path.exists(path): return []
    with open(path,"r",newline="",encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))

def write_csv(path, rows):
    tmp=path+".tmp"
    with open(tmp,"w",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=FIELDS,extrasaction="ignore")
        w.writeheader()
        for r in rows: w.writerow({k:r.get(k,"") for k in FIELDS})
    os.replace(tmp,path)

def signal_id(row):
    raw="|".join(str(row.get(k,"")) for k in
        ("created_at","symbol","side","entry","stop_loss","sl","tp1","tp2","tp3"))
    return hashlib.sha256(raw.encode()).hexdigest()[:24]

def validate(row):
    side=str(row.get("side","")).strip().upper()
    sym=str(row.get("symbol","")).strip()
    entry=num(row.get("entry")); stop=num(row.get("stop_loss") or row.get("sl"))
    t1=num(row.get("tp1")); t2=num(row.get("tp2")); t3=num(row.get("tp3"))
    if not sym: raise ValueError("Missing symbol")
    if side not in ("LONG","SHORT"): raise ValueError("Invalid side")
    if any(x is None or x <= 0 for x in (entry,stop,t1,t2,t3)):
        raise ValueError("Missing/invalid prices")
    if side=="LONG" and not stop < entry < t1 < t2 < t3:
        raise ValueError("Invalid LONG price structure")
    if side=="SHORT" and not t3 < t2 < t1 < entry < stop:
        raise ValueError("Invalid SHORT price structure")
    created=parse_ts(row.get("created_at"))
    return dict(symbol=sym,side=side,entry=entry,stop=stop,tp1=t1,tp2=t2,tp3=t3,
                risk=abs(entry-stop),created=created)

def parse_candle(x):
    try:
        if not isinstance(x,dict): return None
        t=int(x["t"]); o=float(x["o"]); h=float(x["h"]); l=float(x["l"]); c=float(x["c"])
        if t<=0 or min(o,h,l,c)<=0 or h<l or h<max(o,c) or l>min(o,c): return None
        return {"t":t,"o":o,"h":h,"l":l,"c":c}
    except (KeyError,TypeError,ValueError): return None

def fetch_candles(symbol,start,end):
    if start>end: return [],None
    out=[]; chunk=CHUNK_HOURS*3600; cursor=start
    while cursor<=end:
        stop=min(cursor+chunk-TF,end)
        params={"contract":symbol,"interval":INTERVAL,"from":cursor,"to":stop}
        payload=None; err=None
        for attempt in range(MAX_RETRIES):
            try:
                r=session.get(f"{API}/futures/{SETTLE}/candlesticks",params=params,timeout=REQUEST_TIMEOUT)
                if r.status_code==429:
                    time.sleep(2**attempt); continue
                r.raise_for_status(); payload=r.json(); break
            except Exception as e:
                err=str(e); time.sleep(1+attempt)
        if payload is None: return None,f"API_ERROR:{err or 'rate limit'}"
        if not isinstance(payload,list): return None,"INVALID_API_RESPONSE"
        for item in payload:
            c=parse_candle(item)
            if c and start<=c["t"]<=end: out.append(c)
        cursor=stop+TF
    unique={c["t"]:c for c in out}
    return sorted(unique.values(),key=lambda z:z["t"]),None

def continuous_prefix(candles,start,end):
    """Return only the continuous sequence beginning at start and first gap."""
    if start>end: return [],None
    by={c["t"]:c for c in candles}; result=[]
    t=start
    while t<=end:
        c=by.get(t)
        if c is None: return result,t
        result.append(c); t+=TF
    return result,None

def evaluate(row, previous=None):
    previous=previous or {}
    result=dict(row)
    sid=str(row.get("signal_id") or signal_id(row))
    result["signal_id"]=sid
    result["evaluation_version"]="V6.1"
    try: info=validate(row)
    except Exception as e:
        result.update(data_status="INVALID_SIGNAL",history_status="INVALID_SIGNAL",
                      outcome="INVALID",evaluated_at=iso())
        logging.error("%s invalid: %s",sid,e); return result

    # Preserve a well-documented final result. Old final rows without proof
    # are deliberately recalculated from the original signal start.
    old_final=str(previous.get("outcome","")).upper() in FINAL_STATES
    has_proof=bool(previous.get("outcome_candle_ts")) and previous.get("outcome_data_status")=="OK"
    if old_final and has_proof:
        merged=dict(previous)
        merged["evaluation_version"]="V6.1"
        return merged

    now_ts=int(time.time())
    last_closed=(now_ts//TF)*TF-TF
    start=(info["created"]//TF)*TF+TF
    # Rebuild from the beginning for legacy/unverified results. Otherwise
    # continue only after the last processed continuous candle.
    if not (old_final and not has_proof):
        cursor=int(num(previous.get("last_checked_ts")) or 0)
        if cursor>0: start=max(start,cursor+TF)

    max_age=info["created"]+MAX_AGE_HOURS*3600
    end=min(last_closed,max_age)
    result.update(entry=info["entry"],stop_loss=info["stop"],tp1=info["tp1"],
                  tp2=info["tp2"],tp3=info["tp3"])
    if start>end:
        result.update(data_status="WAITING_FOR_CLOSED_CANDLE",
                      history_status="WAITING",evaluated_at=iso())
        return result

    candles,error=fetch_candles(info["symbol"],start,end)
    if error:
        result.update(data_status=error,history_status=error,evaluated_at=iso())
        return result
    prefix,gap=continuous_prefix(candles,start,end)
    history_status="OK" if gap is None else "DATA_GAP"
    result["history_status"]=history_status
    result["history_gap_ts"]=gap or ""
    result["last_checked_ts"]=int(prefix[-1]["t"]) if prefix else (int(num(previous.get("last_checked_ts")) or 0))
    checked=int(num(previous.get("candles_checked")) or 0)
    if old_final and not has_proof:
        checked=0
    checked+=len(prefix)

    # For verified old progress, retain prior extrema and target flags.
    mfe=num(previous.get("mfe_r"))
    if mfe is None: mfe=num(previous.get("max_favorable_r"))
    mae=num(previous.get("mae_r"))
    if mae is None: mae=num(previous.get("max_adverse_r"))
    mfe=max(0.0,mfe or 0.0); mae=max(0.0,mae or 0.0)
    t1=truth(previous.get("tp1_hit")) if not (old_final and not has_proof) else False
    t2=truth(previous.get("tp2_hit")) if not (old_final and not has_proof) else False
    t3=truth(previous.get("tp3_hit")) if not (old_final and not has_proof) else False
    sh=truth(previous.get("stop_hit")) if not (old_final and not has_proof) else False
    outcome="OPEN" if old_final and not has_proof else str(previous.get("outcome","OPEN")).upper()
    outcome_ts=previous.get("outcome_candle_ts","") if has_proof else ""
    outcome_time=previous.get("outcome_confirmed_at","") if has_proof else ""

    for c in prefix:
        h,l=c["h"],c["l"]
        if info["side"]=="LONG":
            fav=(h-info["entry"])/info["risk"]; adv=(info["entry"]-l)/info["risk"]
            stop_hit=l<=info["stop"]; hit1=h>=info["tp1"]; hit2=h>=info["tp2"]; hit3=h>=info["tp3"]
        else:
            fav=(info["entry"]-l)/info["risk"]; adv=(h-info["entry"])/info["risk"]
            stop_hit=h>=info["stop"]; hit1=l<=info["tp1"]; hit2=l<=info["tp2"]; hit3=l<=info["tp3"]
        mfe=max(mfe,fav,0.0); mae=max(mae,adv,0.0)
        # Conservative ambiguity rule: stop wins if stop and any target
        # are inside the same OHLC candle.
        if stop_hit:
            sh=True
            outcome="SL_AFTER_TP2" if (t2 or hit2) else ("SL_AFTER_TP1" if (t1 or hit1) else "SL")
            outcome_ts=c["t"]; outcome_time=datetime.fromtimestamp(c["t"],timezone.utc).isoformat()
            break
        if hit1: t1=True
        if hit2: t1=True; t2=True
        if hit3:
            t1=t2=t3=True; outcome="TP3"
            outcome_ts=c["t"]; outcome_time=datetime.fromtimestamp(c["t"],timezone.utc).isoformat()
            break

    if outcome in {"TP3","SL","SL_AFTER_TP1","SL_AFTER_TP2"}:
        outcome_status="OK"
        # Outcome is verified on continuous history up to its own candle.
        data_status="OK"
    else:
        outcome_status=""
        data_status="OK" if gap is None else f"DATA_GAP:{gap}"

    # Expiration is valid only if all candles through the age boundary exist.
    if outcome=="OPEN" and gap is None and last_closed>=max_age:
        outcome="EXPIRED"
        outcome_status="OK"
        outcome_ts=int(prefix[-1]["t"]) if prefix else ""
        outcome_time=datetime.fromtimestamp(outcome_ts,timezone.utc).isoformat() if outcome_ts else ""

    result.update(
        tp1_hit=t1,tp2_hit=t2,tp3_hit=t3,stop_hit=sh,outcome=outcome,
        mfe_r=round(mfe,5),mae_r=round(mae,5),
        max_favorable_r=round(mfe,5),max_adverse_r=round(mae,5),
        realized_r="",candles_checked=checked,evaluated_at=iso(),
        data_status=data_status,outcome_data_status=outcome_status,
        outcome_candle_ts=outcome_ts,outcome_confirmed_at=outcome_time
    )
    return result

def build_learning(rows):
    completed=[r for r in rows if r.get("outcome") in {"TP3","SL","SL_AFTER_TP1","SL_AFTER_TP2"} and r.get("outcome_data_status")=="OK"]
    counts=Counter(r.get("outcome","") for r in rows)
    sides=defaultdict(Counter); symbols=defaultdict(Counter)
    for r in completed:
        sides[r.get("side","UNKNOWN")][r["outcome"]]+=1
        symbols[r.get("symbol","UNKNOWN")][r["outcome"]]+=1
    n=len(completed); wins=sum(r["outcome"]=="TP3" for r in completed)
    return {
        "version":"V6.1","generated_at":iso(),"mode":"SIGNAL_ONLY",
        "real_orders_enabled":False,"automatic_parameter_changes":False,
        "total_records":len(rows),"completed_non_expired":n,
        "tp3_successes":wins,"tp3_rate_pct":round(100*wins/n,2) if n else None,
        "outcomes":dict(counts),"verified_final_outcomes_only":True,
        "realized_profitability_available":False,
        "warning":"Candle-touch outcomes are not actual fills or net profitability. Fees, slippage, funding and intrabar sequence are unavailable.",
        "by_symbol":{k:dict(v) for k,v in symbols.items()},
        "by_side":{k:dict(v) for k,v in sides.items()}
    }

def main():
    ensure_dir()
    if not os.path.exists(SIGNALS_FILE):
        logging.warning("No signals file: %s",SIGNALS_FILE); return
    signals=read_csv(SIGNALS_FILE); old_rows=read_csv(RESULTS_FILE)
    old_map={}
    for r in old_rows:
        k=r.get("signal_id")
        if k: old_map[k]=r
    out={}; seen=set()
    for s in signals:
        sid=s.get("signal_id") or signal_id(s)
        if sid in seen:
            logging.error("Duplicate signal ignored: %s",sid); continue
        seen.add(sid); s["signal_id"]=sid
        try: out[sid]=evaluate(s,old_map.get(sid))
        except Exception:
            logging.exception("Evaluation error: %s",sid)
            fallback=dict(old_map.get(sid) or s)
            fallback.update(signal_id=sid,data_status="INTERNAL_ERROR",
                            history_status="INTERNAL_ERROR",evaluated_at=iso())
            out[sid]=fallback
    for k,v in old_map.items():
        if k not in out: out[k]=v
    rows=list(out.values())
    write_csv(RESULTS_FILE,rows)
    learning=build_learning(rows)
    tmp=LEARNING_FILE+".tmp"
    with open(tmp,"w",encoding="utf-8") as f: json.dump(learning,f,ensure_ascii=False,indent=2)
    os.replace(tmp,LEARNING_FILE)
    logging.info("V6.1 complete | records=%d | verified_completed=%d | TP3 rate=%s",
                 learning["total_records"],learning["completed_non_expired"],learning["tp3_rate_pct"])

if __name__=="__main__": main()
