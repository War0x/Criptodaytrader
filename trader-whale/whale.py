#!/usr/bin/env python3
"""Whale & Funding Rate Tracker for trader-whale.
Monitors Binance Futures funding rates, Open Interest, and Top Trader Long/Short sentiment ratios.
Standard library only: urllib.request, json, time, math, sys, os, argparse, concurrent.futures.

Usage:
    python trader-whale/whale.py                      # Scan watched pairs
    python trader-whale/whale.py --symbol BTCUSDT     # Inspect single pair
    python trader-whale/whale.py --symbols SOLUSDT,ETHUSDT,BTCUSDT
    python trader-whale/whale.py --offline tests/fixtures/whale_data.json
    python trader-whale/whale.py --json               # Output raw JSON to stdout
"""

import argparse
import concurrent.futures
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
WATCHLIST_FILE = os.path.join(TRADER_DIR, "watchlist.json")
PAIRS_FILE = os.path.join(TRADER_DIR, "pairs.txt")
WHALE_OUTPUT_FILE = os.path.join(TRADER_DIR, "whale.json")

# Binance Futures Public REST Endpoints
FAPI_FUNDING_URL = "https://fapi.binance.com/fapi/v1/fundingRate"
FAPI_PREMIUM_URL = "https://fapi.binance.com/fapi/v1/premiumIndex"
FAPI_TOP_LS_POSITION = "https://fapi.binance.com/futures/data/topLongShortPositionRatio"
FAPI_TOP_LS_ACCOUNT = "https://fapi.binance.com/futures/data/topLongShortAccountRatio"
FAPI_OPEN_INTEREST = "https://fapi.binance.com/fapi/v1/openInterest"

DEFAULT_PAIRS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT",
    "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "NEARUSDT", "SUIUSDT"
]


def load_target_pairs():
    """Load target symbols from watchlist.json or pairs.txt."""
    data = load_json_safe(WATCHLIST_FILE)
    if isinstance(data, dict):
        hits = data.get("hits", [])
        if hits:
            return [h.get("symbol") for h in hits if isinstance(h, dict) and h.get("symbol")]

    if os.path.exists(PAIRS_FILE):
        try:
            with open(PAIRS_FILE, "r", encoding="utf-8") as f:
                pairs = [line.strip().upper() for line in f if line.strip() and not line.startswith("#")]
                if pairs:
                    return pairs
        except Exception:
            pass

    return DEFAULT_PAIRS


def fetch_bulk_premium_indices():
    """Fetch current funding rate, mark price, index price, and next funding time for all pairs in 1 call."""
    try:
        raw = get_http_client().get_json(
            FAPI_PREMIUM_URL,
            headers={"User-Agent": "BinanceCryptoSwarm/1.0"},
            timeout=4.0,
        )
        if isinstance(raw, list):
            return {item["symbol"]: item for item in raw if item.get("symbol")}
    except Exception:
        pass
    return {}


def fetch_symbol_funding(symbol, bulk_cache=None):
    """Query Binance Futures funding rate and mark price for a symbol."""
    if bulk_cache and symbol in bulk_cache:
        item = bulk_cache[symbol]
        rate = float(item.get("lastFundingRate", 0.0))
        mark = float(item.get("markPrice", 0.0))
        next_funding_ms = item.get("nextFundingTime")
        return rate, mark, next_funding_ms

    url = f"{FAPI_FUNDING_URL}?symbol={symbol}&limit=3"
    try:
        raw = get_http_client().get_json(
            url,
            headers={"User-Agent": "BinanceCryptoSwarm/1.0"},
            timeout=4.0,
        )
        if raw and isinstance(raw, list):
            latest = raw[-1]
            rate = float(latest.get("fundingRate", 0.0))
            mark = float(latest.get("markPrice", 0.0))
            return rate, mark, None
    except Exception:
        pass
    return None, None, None


def fetch_symbol_top_ls(symbol):
    """Query Binance Futures top trader long/short position ratio."""
    url = f"{FAPI_TOP_LS_POSITION}?symbol={symbol}&period=5m&limit=3"
    try:
        raw = get_http_client().get_json(
            url,
            headers={"User-Agent": "BinanceCryptoSwarm/1.0"},
            timeout=4.0,
        )
        if raw and isinstance(raw, list):
            latest = raw[-1]
            long_pct = float(latest.get("longAccount", 0.5)) * 100.0
            short_pct = float(latest.get("shortAccount", 0.5)) * 100.0
            ratio = float(latest.get("longShortRatio", 1.0))
            return long_pct, short_pct, ratio
    except Exception:
        pass
    return None, None, None


def fetch_symbol_top_account_ls(symbol):
    """Query Binance Futures top trader long/short account ratio."""
    url = f"{FAPI_TOP_LS_ACCOUNT}?symbol={symbol}&period=5m&limit=3"
    try:
        raw = get_http_client().get_json(
            url,
            headers={"User-Agent": "BinanceCryptoSwarm/1.0"},
            timeout=4.0,
        )
        if raw and isinstance(raw, list):
            latest = raw[-1]
            long_pct = float(latest.get("longAccount", 0.5)) * 100.0
            short_pct = float(latest.get("shortAccount", 0.5)) * 100.0
            ratio = float(latest.get("longShortRatio", 1.0))
            return long_pct, short_pct, ratio
    except Exception:
        pass
    return None, None, None


def fetch_symbol_open_interest(symbol):
    """Query Binance Futures open interest."""
    url = f"{FAPI_OPEN_INTEREST}?symbol={symbol}"
    try:
        raw = get_http_client().get_json(
            url,
            headers={"User-Agent": "BinanceCryptoSwarm/1.0"},
            timeout=4.0,
        )
        if raw and isinstance(raw, dict):
            return float(raw.get("openInterest", 0.0))
    except Exception:
        pass
    return None


def fetch_symbol_full_telemetry(symbol, bulk_cache=None):
    """Fetches funding, top positions, top accounts, and open interest for a single symbol."""
    fr, mark, next_time = fetch_symbol_funding(symbol, bulk_cache=bulk_cache)
    pos_long, pos_short, pos_ratio = fetch_symbol_top_ls(symbol)
    acct_long, acct_short, acct_ratio = fetch_symbol_top_account_ls(symbol)
    oi = fetch_symbol_open_interest(symbol)

    return {
        "symbol": symbol,
        "funding_rate": fr,
        "mark_price": mark,
        "next_funding_ms": next_time,
        "pos_long": pos_long,
        "pos_short": pos_short,
        "pos_ratio": pos_ratio,
        "acct_long": acct_long,
        "acct_short": acct_short,
        "acct_ratio": acct_ratio,
        "open_interest": oi
    }


def analyze_whale_metrics(
    symbol,
    funding_rate,
    mark_price,
    long_pct,
    short_pct,
    ls_ratio,
    top_account_long_pct=None,
    top_account_short_pct=None,
    top_account_ls_ratio=None,
    open_interest=None,
    next_funding_time_ms=None
):
    """Interpret funding rate and whale sentiment ratio.
    Maintains exact backwards compatibility with earlier positional parameters.
    """
    annualized_funding = round(funding_rate * 3.0 * 365.0 * 100.0, 2)

    if funding_rate < -0.00001:
        sentiment = "NEGATIVE_FUNDING_SQUEEZE"
        signal = f"Negative funding ({annualized_funding}% APR). Shorts are paying longs; breakout triggers squeeze."
        trade_bias = "STRONG_LONG"
    elif long_pct >= 66.0 and ls_ratio >= 1.9:
        sentiment = "WHALE_HEAVY_LONG"
        signal = f"Whales heavily clustered on long side ({long_pct:.1f}% / ratio {ls_ratio:.2f}). Bullish trend support."
        trade_bias = "STRONG_LONG"
    elif short_pct >= 62.0 and ls_ratio <= 0.65:
        sentiment = "WHALE_HEAVY_SHORT"
        signal = f"Top traders positioning short ({short_pct:.1f}%). Watch for overhead sell resistance."
        trade_bias = "STRONG_SHORT"
    elif annualized_funding >= 25.0:
        sentiment = "OVERHEATED_LONG_FUNDING"
        signal = f"Overheated funding ({annualized_funding}% APR). High long leverage holding costs."
        trade_bias = "NEUTRAL_TO_SHORT"
    elif long_pct >= 55.0:
        sentiment = "MODERATE_LONG_BIAS"
        signal = f"Steady positive bias from smart money ({long_pct:.1f}% long)."
        trade_bias = "LONG"
    else:
        sentiment = "NEUTRAL_FLOW"
        signal = "Balanced long/short positioning across major derivatives accounts."
        trade_bias = "NEUTRAL"

    res = {
        "symbol": symbol,
        "funding_rate": funding_rate,
        "mark_price": mark_price,
        "annualized_rate_pct": annualized_funding,
        "top_trader_long_pct": round(long_pct, 2),
        "top_trader_short_pct": round(short_pct, 2),
        "long_short_ratio": round(ls_ratio, 2),
        "sentiment": sentiment,
        "trade_bias": trade_bias,
        "signal": signal
    }

    if top_account_long_pct is not None:
        res["top_account_long_pct"] = round(top_account_long_pct, 2)
    if top_account_short_pct is not None:
        res["top_account_short_pct"] = round(top_account_short_pct, 2)
    if top_account_ls_ratio is not None:
        res["top_account_ls_ratio"] = round(top_account_ls_ratio, 2)

    if open_interest is not None:
        res["open_interest"] = round(open_interest, 4)
        if mark_price:
            res["open_interest_usdt"] = round(open_interest * mark_price, 2)

    if next_funding_time_ms:
        try:
            dt = datetime.datetime.fromtimestamp(next_funding_time_ms / 1000.0, tz=datetime.timezone.utc)
            res["next_funding_utc"] = dt.isoformat()
            now_ms = time.time() * 1000.0
            mins_left = max(0, int((next_funding_time_ms - now_ms) / 60000.0))
            res["funding_countdown_min"] = mins_left
        except Exception:
            pass

    return res


def track_whales(symbols=None, offline_file=None):
    """Collects and analyzes whale metrics across requested symbols without fabricated fallback data."""
    if offline_file:
        data = load_json_safe(offline_file)
        if data is not None:
            return data
        print(f"[whale] Offline load error: missing or invalid fixture {offline_file}", file=sys.stderr)
        return {
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "exchange": "binance_futures",
            "tracked_symbols": 0,
            "offline": True,
            "error": f"Invalid offline fixture: {offline_file}",
            "metrics": {},
        }

    target_pairs = symbols if symbols else load_target_pairs()
    results = {}
    failed_symbols = []

    # 1. Fetch bulk premium index cache in 1 call (fastest path)
    bulk_cache = fetch_bulk_premium_indices()

    # 2. Concurrently fetch top long/short and open interest for target symbols
    raw_data_map = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(target_pairs) or 1)) as executor:
        future_to_sym = {
            executor.submit(fetch_symbol_full_telemetry, sym, bulk_cache): sym
            for sym in target_pairs
        }
        for future in concurrent.futures.as_completed(future_to_sym):
            sym = future_to_sym[future]
            try:
                raw_data_map[sym] = future.result()
            except Exception:
                raw_data_map[sym] = None

    # 3. Analyze real telemetry; record failures transparently instead of injecting fake ratios
    for sym in target_pairs:
        raw = raw_data_map.get(sym)
        if raw and raw["funding_rate"] is not None and raw["pos_long"] is not None:
            metrics = analyze_whale_metrics(
                symbol=sym,
                funding_rate=raw["funding_rate"],
                mark_price=raw["mark_price"] or 0.0,
                long_pct=raw["pos_long"],
                short_pct=raw["pos_short"],
                ls_ratio=raw["pos_ratio"],
                top_account_long_pct=raw["acct_long"],
                top_account_short_pct=raw["acct_short"],
                top_account_ls_ratio=raw["acct_ratio"],
                open_interest=raw["open_interest"],
                next_funding_time_ms=raw["next_funding_ms"]
            )
            results[sym] = metrics
        else:
            failed_symbols.append(sym)

    payload = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "exchange": "binance_futures",
        "tracked_symbols": len(results),
        "offline": len(results) == 0,
        "failed_symbols": failed_symbols,
        "metrics": results
    }
    if len(results) == 0:
        payload["error"] = "Binance Futures telemetry API unreachable"

    return payload


def save_whale_data(payload, filepath=WHALE_OUTPUT_FILE):
    """Save whale tracking output to trader/whale.json atomically."""
    write_json_atomic(filepath, payload)


def print_whale_table(payload):
    """Print formatted terminal report of whale and funding rate signals."""
    metrics = payload.get("metrics", {})
    print("=" * 105)
    print(" 🐋 BINANCE WHALE & FUNDING RATE TRACKER (trader-whale)")
    print(f" Timestamp: {payload.get('updated_at')} | Source: Binance Futures Public API")
    print(f" Tracked Derivatives Pairs: {len(metrics)}")
    print("=" * 105)
    print(f"{'SYMBOL':<10} {'FUNDING (8H)':<13} {'ANNUAL %':<10} {'POS LONG%':<10} {'L/S POS':<9} {'ACCT L/S':<9} {'OI (USDT)':<15} {'SENTIMENT':<22}")
    print("-" * 105)

    for sym, m in metrics.items():
        fr_str = f"{m['funding_rate']:.6f}"
        apr_str = f"{m['annualized_rate_pct']:+.2f}%"
        long_str = f"{m['top_trader_long_pct']:.1f}%"
        ratio_str = f"{m['long_short_ratio']:.2f}"
        acct_ratio_str = f"{m.get('top_account_ls_ratio', m['long_short_ratio']):.2f}"
        oi_usdt = m.get("open_interest_usdt")
        oi_str = f"${oi_usdt/1e6:.1f}M" if oi_usdt else "N/A"
        print(f"{sym:<10} {fr_str:<13} {apr_str:<10} {long_str:<10} {ratio_str:<9} {acct_ratio_str:<9} {oi_str:<15} {m['sentiment']:<22}")

    print("=" * 105)
    print("🔥 NOTABLE WHALE ALERTS:")
    alerts_found = 0
    for sym, m in metrics.items():
        if m['sentiment'] in ["WHALE_HEAVY_LONG", "NEGATIVE_FUNDING_SQUEEZE", "OVERHEATED_LONG_FUNDING", "WHALE_HEAVY_SHORT"]:
            alerts_found += 1
            print(f"  • [{sym}] {m['sentiment']} ({m.get('trade_bias', 'NEUTRAL')}): {m['signal']}")
    if alerts_found == 0:
        print("  • No extreme whale positioning anomalies detected; steady baseline orderflow.")

    # Smart Money Flow Alignment Guidance
    long_aligned = [s for s, m in metrics.items() if m.get("trade_bias") in ["STRONG_LONG", "LONG"]]
    short_aligned = [s for s, m in metrics.items() if m.get("trade_bias") in ["STRONG_SHORT", "NEUTRAL_TO_SHORT"]]
    print("-" * 105)
    print(f"💡 INSTITUTIONAL ALIGNMENT GUIDANCE:")
    print(f"  • Long Alignment Recommended : {', '.join(long_aligned) if long_aligned else 'None'}")
    print(f"  • Short Alignment Recommended: {', '.join(short_aligned) if short_aligned else 'None'}")
    print("=" * 105)


def main():
    parser = argparse.ArgumentParser(description="Binance Whale & Funding Rate Sentiment Monitor")
    parser.add_argument("--symbol", type=str, help="Specific symbol to check (e.g. BTCUSDT)")
    parser.add_argument("--symbols", type=str, help="Comma-separated symbols list")
    parser.add_argument("--offline", type=str, help="Offline JSON data file")
    parser.add_argument("--json", action="store_true", help="Output raw JSON to stdout")
    parser.add_argument("--no-save", action="store_true", help="Do not write trader/whale.json")

    args = parser.parse_args()

    symbols = None
    if args.symbol:
        sym = args.symbol.strip().upper()
        if not sym.endswith("USDT"):
            sym += "USDT"
        symbols = [sym]
    elif args.symbols:
        symbols = [s.strip().upper() if s.strip().upper().endswith("USDT") else s.strip().upper() + "USDT" for s in args.symbols.split(",")]

    payload = track_whales(symbols=symbols, offline_file=args.offline)

    if not args.no_save:
        save_whale_data(payload)

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print_whale_table(payload)

    sys.exit(1 if payload.get("offline") else 0)


if __name__ == "__main__":
    main()