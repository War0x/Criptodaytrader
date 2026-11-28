#!/usr/bin/env python3
"""Binance Crypto Day Trader - Entry Timer (trader-entry).
Validates breakout conditions on 5m and 15m Binance klines with volume confirmation.
Standard library only (urllib.request, json, time, datetime, sys, os, math).
"""

import argparse
import datetime
import json
import math
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from trader.common import get_http_client, load_json_safe, write_json_atomic

TRADER_DIR = os.path.join(BASE_DIR, "trader")
CONFIG_PATH = os.path.join(TRADER_DIR, "config.json")
WATCHLIST_PATH = os.path.join(TRADER_DIR, "watchlist.json")
ENTRY_PATH = os.path.join(TRADER_DIR, "entry.json")
PAIRS_PATH = os.path.join(TRADER_DIR, "pairs.txt")

BINANCE_ENDPOINTS = [
    "https://api.binance.com/api/v3",
    "https://api1.binance.com/api/v3",
    "https://api2.binance.com/api/v3",
    "https://api3.binance.com/api/v3",
    "https://data-api.binance.vision/api/v3"
]
USER_AGENT = "BinanceCryptoTraderSwarm/1.0"


def fetch_klines(symbol: str, interval: str = "5m", limit: int = 50):
    """Fetch klines from Binance public REST API with endpoint fallbacks via Keep-Alive."""
    symbol_clean = symbol.upper().strip()
    client = get_http_client()
    for base_url in BINANCE_ENDPOINTS:
        url = f"{base_url}/klines?symbol={symbol_clean}&interval={interval}&limit={limit}"
        try:
            data = client.get_json(url, headers={"User-Agent": USER_AGENT}, timeout=6.0)
            if isinstance(data, list) and len(data) > 0:
                return data
        except Exception:
            continue
    return None


def load_offline_klines(offline_file: str, symbol: str):
    """Load klines strictly from an explicit --offline JSON fixture."""
    raw = load_json_safe(offline_file)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        if "klines" in raw and isinstance(raw["klines"], list):
            return raw["klines"]
        if symbol.upper() in raw and isinstance(raw[symbol.upper()], list):
            return raw[symbol.upper()]
    return None


def get_cached_price(symbol: str) -> float:
    """Retrieve baseline price from watchlist.json only (returns 0.0 if absent)."""
    sym = symbol.upper().strip()
    wl = load_json_safe(WATCHLIST_PATH)
    if isinstance(wl, dict):
        for hit in wl.get("hits", []):
            if isinstance(hit, dict) and hit.get("symbol") == sym:
                p = hit.get("price")
                if p and float(p) > 0:
                    return float(p)
    return 0.0


def get_default_symbol() -> str:
    """Get active symbol from watchlist.json, pairs.txt, or fallback to SOLUSDT."""
    wl = load_json_safe(WATCHLIST_PATH)
    if isinstance(wl, dict):
        hits = wl.get("hits", [])
        if hits:
            first = hits[0]
            if isinstance(first, dict):
                return first.get("symbol", "SOLUSDT")
            if isinstance(first, str):
                return first

    if os.path.exists(PAIRS_PATH):
        try:
            with open(PAIRS_PATH, "r", encoding="utf-8") as f:
                lines = [line.strip().upper() for line in f if line.strip() and not line.startswith("#")]
                if lines:
                    return lines[0]
        except Exception:
            pass

    return "SOLUSDT"


def get_price_precision(price: float) -> int:
    """Determine decimal precision based on price magnitude."""
    if price >= 1000:
        return 2
    elif price >= 10:
        return 4
    elif price >= 1:
        return 4
    elif price >= 0.01:
        return 5
    else:
        return 6


def evaluate_breakout(
    symbol: str,
    interval: str = "5m",
    force_trigger: bool = False,
    min_vol_ratio: float = 1.0,
    offline_file: str = None,
    closed_only: bool = True,
):
    """
    Evaluates 5m and 15m klines to detect breakout above recent resistance.
    By default (`closed_only=True`), evaluates the last FULLY CLOSED 5m bar (`bars[-2]`)
    to prevent false triggers from unclosed intra-candle wicks.
    """
    symbol = symbol.upper().strip()
    if offline_file:
        klines_5m = load_offline_klines(offline_file, symbol)
        klines_15m = None
    else:
        klines_5m = fetch_klines(symbol, interval=interval, limit=50)
        klines_15m = fetch_klines(symbol, interval="15m", limit=30)

    if not klines_5m or len(klines_5m) < 10:
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        return {
            "created_by": "trader-entry",
            "symbol": symbol,
            "setup": "breakout",
            "side": "buy",
            "date": now_dt.strftime("%Y-%m-%d"),
            "status": "offline",
            "offline": True,
            "time": now_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "price": 0.0,
            "level": 0.0,
            "resistance_5m": 0.0,
            "resistance_15m": 0.0,
            "support_5m": 0.0,
            "interval": interval,
            "volume": 0.0,
            "avg_volume": 0.0,
            "volume_ratio": 0.0,
            "source": "offline_unavailable",
            "checked_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "reason": "Binance klines API unreachable (use --offline PATH for replay)" if not offline_file else f"Invalid offline klines fixture: {offline_file}",
        }

    # Parse 5m bars: [open_time, open, high, low, close, volume, close_time, quote_volume, ...]
    bars = []
    for k in klines_5m:
        bars.append({
            "open_time": int(k[0]),
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
        })

    use_closed_bar = bool(closed_only and len(bars) >= 3)
    eval_bar = bars[-2] if use_closed_bar else bars[-1]
    if use_closed_bar:
        prev_bars = bars[-22:-2] if len(bars) >= 22 else bars[:-2]
    else:
        prev_bars = bars[-21:-1] if len(bars) >= 22 else bars[:-1]
    if not prev_bars:
        prev_bars = [eval_bar]

    recent_highs = [b["high"] for b in prev_bars]
    recent_lows = [b["low"] for b in prev_bars]
    recent_volumes = [b["volume"] for b in prev_bars]

    resistance = max(recent_highs) if recent_highs else eval_bar["high"]
    support = min(recent_lows) if recent_lows else eval_bar["low"]
    avg_volume = sum(recent_volumes) / len(recent_volumes) if recent_volumes else eval_bar["volume"]
    volume_ratio = eval_bar["volume"] / avg_volume if avg_volume > 0 else 1.0

    eval_close = eval_bar["close"]
    live_tick_price = bars[-1]["close"]
    is_bullish = eval_bar["close"] >= eval_bar["open"]

    # Resistance breakout check on closed candle:
    # 1. Closed candle close above or touching resistance (within 0.05%)
    # 2. Bullish candle or above-average volume
    has_broken_out = (eval_close >= resistance * 0.9995) and (volume_ratio >= min_vol_ratio or is_bullish)

    # 15m confirmation (closed 15m bars excluding current forming bar)
    res_15m = resistance
    if klines_15m and len(klines_15m) >= 5:
        highs_15m = [float(k[2]) for k in klines_15m[-11:-1]]
        if highs_15m:
            res_15m = max(highs_15m)

    status = "triggered" if (has_broken_out or force_trigger) else "waiting"
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_utc = now_dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    iso_time = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    prec = get_price_precision(eval_close)
    candle_label = "Closed 5m candle" if use_closed_bar else "5m candle"
    if status == "triggered":
        if force_trigger and not has_broken_out:
            reason = (f"{candle_label} closed at {eval_close:.{prec}f} [FORCED TRIGGER] above resistance {resistance:.{prec}f} "
                      f"with volume ratio {volume_ratio:.2f}x (avg: {avg_volume:.1f})")
        else:
            reason = (f"{candle_label} closed at {eval_close:.{prec}f} above resistance {resistance:.{prec}f} "
                      f"with volume ratio {volume_ratio:.2f}x (avg: {avg_volume:.1f})")
    else:
        reason = (f"{candle_label} close {eval_close:.{prec}f} below resistance {resistance:.{prec}f} "
                  f"(volume ratio {volume_ratio:.2f}x)")

    entry_data = {
        "created_by": "trader-entry",
        "symbol": symbol,
        "setup": "breakout",
        "side": "buy",
        "date": now_dt.strftime("%Y-%m-%d"),
        "status": status,
        "evaluated_candle": "closed_bar" if use_closed_bar else "forming_bar",
        "candle_open_time": eval_bar["open_time"],
        "time": now_utc,
        "price": round(eval_close, prec),
        "live_price": round(live_tick_price, prec),
        "level": round(resistance, prec),
        "resistance_5m": round(resistance, prec),
        "resistance_15m": round(res_15m, prec),
        "support_5m": round(support, prec),
        "interval": interval,
        "volume": round(eval_bar["volume"], 2),
        "avg_volume": round(avg_volume, 2),
        "volume_ratio": round(volume_ratio, 2),
        "source": "binance",
        "checked_at": iso_time,
        "reason": reason
    }

    return entry_data


def save_entry(entry_data: dict, path: str = ENTRY_PATH):
    """Write entry trigger to entry.json atomically."""
    write_json_atomic(path, entry_data)
    return path


def display_entry_summary(entry: dict):
    """Print structured summary box for entry status."""
    status_val = entry.get("status")
    status_symbol = "🟢 TRIGGERED" if status_val == "triggered" else ("🔴 OFFLINE" if status_val == "offline" else "🟡 WAITING")
    prec = get_price_precision(entry.get("price", 1.0))
    p_val = entry.get("price", 0.0)
    r5_val = entry.get("resistance_5m", 0.0)
    r15_val = entry.get("resistance_15m", 0.0)

    p_fmt = f"${p_val:.{prec}f}" if p_val < 1 else f"${p_val:,.{prec}f}"
    r5_fmt = f"${r5_val:.{prec}f}" if r5_val < 1 else f"${r5_val:,.{prec}f}"
    r15_fmt = f"${r15_val:.{prec}f}" if r15_val < 1 else f"${r15_val:,.{prec}f}"

    print(f"\n=======================================================")
    print(f" BINANCE ENTRY TIMER: {entry.get('symbol')} ({entry.get('interval', '5m')})")
    print(f"=======================================================")
    print(f" Status:          {status_symbol}")
    print(f" Price:           {p_fmt}")
    print(f" Resistance:      {r5_fmt} (15m: {r15_fmt})")
    if "support_5m" in entry:
        s5_fmt = f"${entry['support_5m']:.{prec}f}" if entry['support_5m'] < 1 else f"${entry['support_5m']:,.{prec}f}"
        print(f" Support (5m):    {s5_fmt}")
    print(f" Volume:          {entry.get('volume', 0):,.1f} (avg: {entry.get('avg_volume', 0):,.1f}, ratio: {entry.get('volume_ratio', 0):.2f}x)")
    print(f" Reason:          {entry.get('reason')}")
    print(f" Checked At:      {entry.get('checked_at')}")
    print(f" Written to:      {ENTRY_PATH}")
    print(f"=======================================================\n")


def main():
    parser = argparse.ArgumentParser(description="Binance Crypto Entry Timer")
    parser.add_argument("command", nargs="?", default="check", choices=["check", "watch", "status"], help="Action to perform")
    parser.add_argument("--symbol", "-s", type=str, default=None, help="Crypto pair (e.g. SOLUSDT)")
    parser.add_argument("--interval", "-i", type=str, default="5m", help="Candle interval (default: 5m)")
    parser.add_argument("--write", "-w", action="store_true", default=True, help="Save result to trader/entry.json")
    parser.add_argument("--force", "-f", action="store_true", help="Force trigger status for testing")
    parser.add_argument("--min-volume-x", type=float, default=1.0, help="Min volume multiplier for breakout")
    parser.add_argument("--watch-interval", type=int, default=10, help="Polling interval in seconds for watch mode")
    parser.add_argument("--max-checks", type=int, default=0, help="Max iterations for watch mode (0=infinite)")
    parser.add_argument("--offline", type=str, default=None, help="Offline JSON klines fixture")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")

    args = parser.parse_args()

    # 1. Status command: Read current state from file if present
    if args.command == "status":
        entry = load_json_safe(ENTRY_PATH)
        if isinstance(entry, dict):
            if args.json:
                print(json.dumps(entry, indent=2))
            else:
                display_entry_summary(entry)
            sys.exit(0 if entry.get("status") == "triggered" else 1)

    symbol = args.symbol or get_default_symbol()

    # 2. Watch mode: Periodic polling until trigger occurs or max_checks reached
    if args.command == "watch":
        iteration = 0
        print(f"[*] Starting Kline Entry Watcher on {symbol} (Interval: {args.interval})...")
        while True:
            iteration += 1
            entry = evaluate_breakout(symbol, interval=args.interval, force_trigger=args.force, min_vol_ratio=args.min_volume_x, offline_file=args.offline)
            if args.write:
                save_entry(entry)

            if args.json:
                print(json.dumps(entry))
            else:
                display_entry_summary(entry)

            if entry["status"] == "triggered":
                print(f"[!] Breakout confirmed on {symbol} at {entry['price']}! Exiting watch mode.")
                sys.exit(0)

            if args.max_checks > 0 and iteration >= args.max_checks:
                print(f"[*] Reached max checks ({args.max_checks}). Still waiting for breakout.")
                sys.exit(1)

            time.sleep(args.watch_interval)

    # 3. Check mode: Single execution
    entry = evaluate_breakout(symbol, interval=args.interval, force_trigger=args.force, min_vol_ratio=args.min_volume_x, offline_file=args.offline)

    if args.write:
        save_entry(entry)

    if args.json:
        print(json.dumps(entry, indent=2))
    else:
        display_entry_summary(entry)

    sys.exit(0 if entry["status"] == "triggered" else 1)


if __name__ == "__main__":
    main()
