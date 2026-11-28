#!/usr/bin/env python3
"""
Comprehensive Test Suite for Binance Crypto Day Trader Swarm
Covers:
1. Binance Public API Connectivity (24hr ticker, klines)
2. Watchlist generation and scanner output
3. Entry triggers and Exit bracket calculations (ATR stop, 1.5R TP1, 2.5R TP2)
4. Time Machine 10,000 Monte Carlo bootstrap simulation outputs
5. Position sizing and Binance min_notional calculations ($5.00 min, $50.00 max, crypto precision)
6. Risk manager checks (PASS and BLOCK audits for all constraints)
7. Paper broker execution and portfolio balance updates (BUY fill, cash deduction, flatten PnL)
8. Virtual Office server initialization and HTTP REST API endpoints
"""

import http.client
import importlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from trader.db import TradingDB

# Dynamically import hyphenated modules
scan_mod = importlib.import_module("trader-scanner.scan")
news_mod = importlib.import_module("trader-news.news")
whale_mod = importlib.import_module("trader-whale.whale")
analyst_mod = importlib.import_module("trader-analyst.analyst")
entry_mod = importlib.import_module("trader-entry.entry")
exit_mod = importlib.import_module("trader-exit.exit")
tm_mod = importlib.import_module("trader-timemachine.timemachine")
size_mod = importlib.import_module("trader-budget.size")
risk_mod = importlib.import_module("trader-risk.check")
broker_mod = importlib.import_module("trader-broker.broker")
alerts_mod = importlib.import_module("trader-alerts.alerts")
office_mod = importlib.import_module("office_app")


class TestBinancePublicAPI(unittest.TestCase):
    """1. Binance Public REST API Connectivity Tests."""

    def test_binance_24hr_ticker(self):
        """Verify 24hr ticker public endpoint returns valid price and volume data."""
        url = "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT"
        req = urllib.request.Request(url, headers={"User-Agent": "BinanceSwarmVerifier/1.0"})
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data.get("symbol"), "BTCUSDT")
            self.assertIn("lastPrice", data)
            self.assertIn("quoteVolume", data)
            self.assertIn("highPrice", data)
            self.assertIn("lowPrice", data)
            last_price = float(data["lastPrice"])
            self.assertGreater(last_price, 0.0)

    def test_binance_klines(self):
        """Verify klines public endpoint returns OHLCV candlestick data."""
        url = "https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=5m&limit=10"
        req = urllib.request.Request(url, headers={"User-Agent": "BinanceSwarmVerifier/1.0"})
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            self.assertEqual(resp.status, 200)
            klines = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(len(klines), 10)
            first_candle = klines[0]
            # [open_time, open, high, low, close, volume, close_time, quote_asset_volume, trades, ...]
            self.assertGreaterEqual(len(first_candle), 6)
            self.assertGreater(float(first_candle[4]), 0.0)  # close price


class TestScannerAndWatchlist(unittest.TestCase):
    """2. Watchlist generation and scanner output tests."""

    def test_analyze_breakout_scoring(self):
        """Verify scoring logic awards high breakout score to near-high tokens."""
        mock_item = {
            "symbol": "SOLUSDT",
            "lastPrice": "219.5",
            "highPrice": "220.0",
            "lowPrice": "205.0",
            "priceChangePercent": "5.5",
            "quoteVolume": "950000000.0",
        }
        cand = scan_mod.analyze_candidate(mock_item)
        self.assertIsNotNone(cand)
        self.assertEqual(cand["symbol"], "SOLUSDT")
        self.assertEqual(cand["setup"], "BREAKOUT_24H_HIGH")
        self.assertGreaterEqual(cand["score"], 50.0)
        self.assertLessEqual(cand["dist_from_high_pct"], 1.0)

    def test_watchlist_structure(self):
        """Verify scanner generates valid watchlist payload with hits and metadata."""
        res = scan_mod.scan_market(symbols=["BTCUSDT", "ETHUSDT"])
        self.assertIn("hits", res)
        self.assertIn("created_at", res)
        self.assertEqual(res.get("exchange"), "binance")
        self.assertGreater(len(res["hits"]), 0)
        hit = res["hits"][0]
        self.assertIn("symbol", hit)
        self.assertIn("price", hit)
        self.assertIn("score", hit)
        self.assertIn("setup", hit)


class TestWhaleSentimentAndFunding(unittest.TestCase):
    """2b. Whale and funding rate tracking tests."""

    def test_whale_heavy_long_detection(self):
        res = whale_mod.analyze_whale_metrics(
            symbol="BTCUSDT",
            funding_rate=0.000040,
            mark_price=96500.0,
            long_pct=68.0,
            short_pct=32.0,
            ls_ratio=2.12
        )
        self.assertEqual(res["sentiment"], "WHALE_HEAVY_LONG")
        self.assertEqual(res["trade_bias"], "STRONG_LONG")
        self.assertGreater(res["annualized_rate_pct"], 4.0)

    def test_whale_negative_funding_squeeze(self):
        res = whale_mod.analyze_whale_metrics(
            symbol="DOGEUSDT",
            funding_rate=-0.000020,
            mark_price=0.39,
            long_pct=55.0,
            short_pct=45.0,
            ls_ratio=1.22
        )
        self.assertEqual(res["sentiment"], "NEGATIVE_FUNDING_SQUEEZE")
        self.assertEqual(res["trade_bias"], "STRONG_LONG")
        self.assertLess(res["annualized_rate_pct"], 0.0)

    def test_whale_tracking_execution(self):
        fixture_file = os.path.join(BASE_DIR, "tests", "fixtures", "whale_data.json")
        payload = whale_mod.track_whales(offline_file=fixture_file)
        self.assertIn("metrics", payload)
        self.assertGreaterEqual(payload["tracked_symbols"], 9)


class TestEntryAndExitPlanning(unittest.TestCase):
    """3. Entry triggers and Exit bracket calculations."""

    def test_entry_trigger_evaluation(self):
        """Verify entry trigger logic detects valid breakout closure above resistance."""
        result = entry_mod.evaluate_breakout(symbol="DOGEUSDT", interval="5m", force_trigger=True)
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "triggered")
        self.assertEqual(result["symbol"], "DOGEUSDT")
        self.assertGreater(result["price"], 0.0)
        self.assertGreater(result["resistance_5m"], 0.0)
        self.assertIn("reason", result)

    def test_exit_bracket_math(self):
        """Verify exit planner generates stop, TP1 (>=1.5R), TP2 (>=2.5R) and OCO bracket."""
        plan = exit_mod.plan_exit(symbol="SOLUSDT", entry_price=200.0, stop_mode="auto")
        self.assertEqual(plan["symbol"], "SOLUSDT")
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["entry"], 200.0)
        self.assertLess(plan["stop"], plan["entry"])
        self.assertGreater(plan["target_1r"], plan["entry"])
        self.assertGreater(plan["target_2r"], plan["target_1r"])

        # Mathematical R:R verification
        r_risk = plan["reward_risk"]
        r_risk_2r = plan["reward_risk_2r"]
        self.assertGreaterEqual(r_risk, 1.50)
        self.assertGreaterEqual(r_risk_2r, 2.50)
        self.assertIn("bracket", plan)
        self.assertEqual(plan["bracket"]["order_type"], "BRACKET_OCO")


class TestTimeMachineSimulation(unittest.TestCase):
    """4. Time Machine 10,000 simulation outputs."""

    def test_monte_carlo_bootstrap_engine(self):
        """Verify Monte Carlo bootstrap generates win rates, drawdowns, and quantile bands."""
        res_doc = tm_mod.run_monte_carlo(
            symbol="SOLUSDT",
            entry=200.0,
            stop=195.0,
            target=208.0,
            replays=1000,  # Fast run for unit test
            horizon_bars=24,
            seed=42,
        )
        self.assertIn("results", res_doc)
        self.assertIn("bands", res_doc)
        results = res_doc["results"]
        bands = res_doc["bands"]
        self.assertIn("p_target", results)
        self.assertIn("p_stop", results)
        self.assertIn("win_rate", results)
        self.assertIn("expected_drawdown_pct", results)
        self.assertIn("expected_value_r", results)
        self.assertIn("verdict", results)
        self.assertTrue(len(bands) > 0)
        total_p = results["p_target"] + results["p_stop"] + results.get("p_neither", 0.0)
        self.assertAlmostEqual(total_p, 1.0, places=2)


class TestPositionSizingAndMinNotional(unittest.TestCase):
    """5. Position sizing and Binance min_notional calculations."""

    def setUp(self):
        self.config = {
            "budget": 100.0,
            "currency": "USDT",
            "exchange": "binance",
            "paper": True,
            "max_loss_per_trade_usd": 2.5,
            "max_daily_loss_usd": 7.5,
            "max_trades_per_day": 5,
            "min_reward_risk": 1.5,
            "require_stop": True,
            "max_position_pct": 50,
            "min_notional_usdt": 5.0,
            "slippage_tolerance_pct": 0.2,
        }
        self.portfolio = {
            "cash": 100.0,
            "portfolio_value": 100.0,
            "currency": "USDT",
            "positions": [],
        }

    def test_position_sizing_position_cap(self):
        """Verify position sizing does not exceed 50% ($50) position cap."""
        plan = {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "entry": 70000.0,
            "stop": 69950.0,
            "target_1r": 70100.0,
            "reward_risk": 2.0,
        }
        result = size_mod.size_trade(plan, self.config, self.portfolio)
        self.assertIsNone(result.get("refusal"))
        order = result["order"]
        self.assertLessEqual(order["notional"], 50.0)
        self.assertGreaterEqual(order["notional"], 5.0)

    def test_position_sizing_max_loss_constraint(self):
        """Verify position sizing respects $2.50 maximum loss limit."""
        plan = {
            "symbol": "SOLUSDT",
            "side": "BUY",
            "entry": 200.0,
            "stop": 190.0,  # Risk $10/coin (5%). Max loss $2.50 -> max 0.25 SOL ($50 notional)
            "target_1r": 215.0,
            "reward_risk": 1.5,
        }
        result = size_mod.size_trade(plan, self.config, self.portfolio)
        self.assertIsNone(result.get("refusal"))
        order = result["order"]
        self.assertLessEqual(order["max_loss"], 2.51)

    def test_position_sizing_min_notional_rejection(self):
        """Verify order below $5.00 min notional is refused."""
        plan = {
            "symbol": "ETHUSDT",
            "side": "BUY",
            "entry": 3000.0,
            "stop": 1000.0,  # Risk $2000/coin. Max loss $2.50 -> 0.00125 ETH = $3.75 (< $5.00 min notional)
            "target_1r": 6000.0,
            "reward_risk": 1.5,
        }
        result = size_mod.size_trade(plan, self.config, self.portfolio)
        self.assertIsNotNone(result.get("refusal"))
        self.assertIn("below Binance minimum requirement", result["refusal"])

    def test_precision_rounding_subdollar_crypto(self):
        """Verify sub-dollar pairs like DOGE retain sufficient precision without R:R collapse."""
        plan = {
            "symbol": "DOGEUSDT",
            "side": "BUY",
            "entry": 0.06547,
            "stop": 0.06530,
            "target_1r": 0.06573,
            "reward_risk": 1.53,
        }
        result = size_mod.size_trade(plan, self.config, self.portfolio)
        self.assertIsNone(result.get("refusal"))
        order = result["order"]
        entry = order["entry_price"]
        stop = order["stop_loss_stop_price"]
        target = order["take_profit_limit_price"]
        calc_rr = round(abs(target - entry) / abs(entry - stop), 2)
        # Sizing must preserve at least 1.50 R:R for risk auditor
        self.assertGreaterEqual(calc_rr, 1.50)

    def test_explicit_step_size_and_lot_filtering(self):
        """Verify custom stepSize is respected in lot sizing calculations."""
        plan = {
            "symbol": "SOLUSDT",
            "side": "BUY",
            "entry": 200.0,
            "stop": 195.0,
            "target_1r": 210.0,
            "reward_risk": 2.0,
            "step_size": 0.05,
        }
        result = size_mod.size_trade(plan, self.config, self.portfolio, step_size=0.05)
        self.assertIsNone(result.get("refusal"))
        order = result["order"]
        self.assertEqual(order["step_size"], 0.05)
        self.assertTrue(round(order["qty_float"] / 0.05, 5).is_integer())
        self.assertLessEqual(order["notional"], 50.0)
        self.assertGreaterEqual(order["notional"], 5.0)
        self.assertLessEqual(order["max_loss"], 2.50)


class TestRiskManagerAudits(unittest.TestCase):
    """6. Risk manager checks (PASS and BLOCK verification)."""

    def setUp(self):
        self.config = {
            "budget": 100.0,
            "currency": "USDT",
            "exchange": "binance",
            "paper": True,
            "max_loss_per_trade_usd": 2.5,
            "max_daily_loss_usd": 7.5,
            "max_trades_per_day": 5,
            "min_reward_risk": 1.5,
            "require_stop": True,
            "max_position_pct": 50,
            "min_notional_usdt": 5.0,
            "slippage_tolerance_pct": 0.2,
        }
        self.portfolio = {
            "cash": 100.0,
            "portfolio_value": 100.0,
            "currency": "USDT",
            "positions": [],
        }

    def test_risk_pass_clean_order(self):
        """Verify compliant order receives PASS verdict."""
        orders = [{
            "symbol": "SOLUSDT",
            "side": "BUY",
            "qty": "0.24",
            "qty_float": 0.24,
            "notional": 48.0,
            "entry_price": 200.0,
            "stop_loss_stop_price": 195.0,
            "take_profit_limit_price": 208.0,  # 8 / 5 = 1.6 R
            "risk_per_unit": 5.0,
            "reward_risk": 1.6,
            "max_loss": 1.20,
        }]
        res = risk_mod.audit_orders(orders, self.config, self.portfolio, [], check_network=False)
        self.assertEqual(res["overall"], "PASS")
        self.assertEqual(res["pass_count"], 1)
        self.assertEqual(res["block_count"], 0)

    def test_risk_block_missing_stop(self):
        """Verify order without stop loss is blocked."""
        orders = [{
            "symbol": "SOLUSDT",
            "side": "BUY",
            "qty": "0.24",
            "notional": 48.0,
            "entry_price": 200.0,
            "stop_loss_stop_price": None,
            "take_profit_limit_price": 210.0,
            "max_loss": 1.20,
        }]
        res = risk_mod.audit_orders(orders, self.config, self.portfolio, [], check_network=False)
        self.assertEqual(res["overall"], "BLOCK")
        self.assertIn("Mandatory Stop", res["results"][0]["reasons"][0])

    def test_risk_block_reward_risk_too_low(self):
        """Verify order with R:R < 1.50 is blocked."""
        orders = [{
            "symbol": "SOLUSDT",
            "side": "BUY",
            "qty": "0.24",
            "notional": 48.0,
            "entry_price": 200.0,
            "stop_loss_stop_price": 190.0,  # Risk $10
            "take_profit_limit_price": 210.0,  # Reward $10 -> 1.0 R < 1.5 R
            "max_loss": 2.40,
        }]
        res = risk_mod.audit_orders(orders, self.config, self.portfolio, [], check_network=False)
        self.assertEqual(res["overall"], "BLOCK")
        self.assertTrue(any("Reward/Risk" in r for r in res["results"][0]["reasons"]))

    def test_risk_block_exceed_daily_trades(self):
        """Verify 6th trade of the day is blocked (max 5)."""
        today_utc = time.strftime("%Y-%m-%d", time.gmtime())
        history = [
            {"timestamp": f"{today_utc}T10:00:00Z", "max_loss": 0.5}
            for _ in range(5)
        ]
        orders = [{
            "symbol": "SOLUSDT",
            "side": "BUY",
            "qty": "0.1",
            "notional": 20.0,
            "entry_price": 200.0,
            "stop_loss_stop_price": 195.0,
            "take_profit_limit_price": 210.0,
            "max_loss": 0.5,
            "reward_risk": 2.0,
        }]
        res = risk_mod.audit_orders(orders, self.config, self.portfolio, history, check_network=False)
        self.assertEqual(res["overall"], "BLOCK")
        self.assertTrue(any("Daily Trade Cap" in r for r in res["results"][0]["reasons"]))


class TestBrokerExecutionAndPortfolio(unittest.TestCase):
    """7. Paper broker execution and portfolio balance updates."""

    def test_paper_execution_and_flatten(self):
        """Verify paper order fills instantly, updates cash & positions, and flattens correctly."""
        initial_portfolio = {
            "cash": 100.0,
            "portfolio_value": 100.0,
            "currency": "USDT",
            "positions": [],
        }
        # Use synthetic test pair so live API doesn't alter expected unit test prices
        order = {
            "symbol": "SYNTHUSDT",
            "side": "BUY",
            "qty": 0.25,
            "entry_price": 200.0,
            "stop_loss_stop_price": 195.0,
            "take_profit_limit_price": 210.0,
            "why": "Unit test paper execution",
        }

        # 1. Execute BUY (deducts notional $50.00 + 0.1% commission $0.05)
        updated_port, trade_record = broker_mod.execute_paper_order(order, initial_portfolio, live_price=200.0)
        self.assertEqual(trade_record["status"], "FILLED")
        self.assertEqual(trade_record["fee"], 0.05)
        self.assertEqual(updated_port["cash"], 49.95)
        self.assertEqual(len(updated_port["positions"]), 1)
        self.assertEqual(updated_port["positions"][0]["symbol"], "SYNTHUSDT")
        self.assertEqual(updated_port["positions"][0]["qty"], 0.25)
        self.assertEqual(updated_port["portfolio_value"], 99.95)

        # 2. Update current_price for profit simulation ($208.0)
        updated_port["positions"][0]["current_price"] = 208.0

        # 3. Flatten position (proceeds $52.00 - 0.1% exit fee $0.052 -> $101.90 cash, net PnL $1.90)
        flattened_port, flat_record = broker_mod.flatten_position("SYNTHUSDT", updated_port, [], dry_run=False)
        self.assertEqual(flat_record["status"], "FILLED")
        self.assertEqual(len(flattened_port["positions"]), 0)
        self.assertEqual(flattened_port["cash"], 101.9)
        self.assertEqual(flattened_port["portfolio_value"], 101.9)
        self.assertEqual(flat_record["gross_pnl"], 2.0)
        self.assertEqual(flat_record["pnl"], 1.9)
        self.assertAlmostEqual(flat_record["commission"], 0.102, places=3)

    def test_hmac_sha256_signing(self):
        """Verify HMAC-SHA256 signature generator for signed Binance REST requests."""
        test_params = {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "LIMIT",
            "quantity": "0.001",
            "price": "65000",
            "timestamp": "1600000000000",
            "recvWindow": "5000",
        }
        test_secret = "test_binance_secret_key"
        query_str, signature = broker_mod.sign_binance_request(test_params, test_secret)
        
        # Verify query string format and non-empty SHA256 hex signature (64 chars)
        self.assertIn("symbol=BTCUSDT", query_str)
        self.assertIn("side=BUY", query_str)
        self.assertEqual(len(signature), 64)
        
        # Verify deterministic match
        import hmac, hashlib
        expected_sig = hmac.new(test_secret.encode("utf-8"), query_str.encode("utf-8"), hashlib.sha256).hexdigest()
        self.assertEqual(signature, expected_sig)


class TestVirtualOfficeServer(unittest.TestCase):
    """8. Virtual Office server initialization and HTTP REST APIs."""

    @classmethod
    def setUpClass(cls):
        """Start a test HTTP server on port 8779 in a background thread."""
        cls.port = 8779
        cls.server = office_mod.ThreadingHTTPServer(("127.0.0.1", cls.port), office_mod.BinanceOfficeHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        time.sleep(0.3)

    @classmethod
    def tearDownClass(cls):
        """Shutdown test HTTP server."""
        cls.server.shutdown()
        cls.server.server_close()

    def test_office_root_html(self):
        """Verify HTTP 200 on / and delivery of Binance themed HTML."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        html_body = resp.read().decode("utf-8")
        self.assertIn("BINANCE CRYPTO DAY TRADER", html_body)
        self.assertIn("#0b0e14", html_body)
        conn.close()

    def test_office_api_status(self):
        """Verify HTTP 200 on /api/status returning swarm state."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/status")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data.get("exchange"), "binance")
        self.assertIn("budget", data)
        self.assertIn("cash", data)
        self.assertIn("connected", data)
        self.assertIn("tickers", data)
        conn.close()

    def test_office_api_tickers(self):
        """Verify HTTP 200 on /api/tickers returning live ticker list."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/tickers")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data.get("ok"))
        self.assertIn("tickers", data)
        conn.close()

    def test_office_post_csrf_protection(self):
        """Verify CSRF meta token injection and HTTP 403 enforcement on unauthenticated POST."""
        prev_state = office_mod.engine.is_running
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", "/")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            html_body = resp.read().decode("utf-8")
            match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html_body)
            self.assertIsNotNone(match, "Expected CSRF meta token in root HTML")
            csrf_token = match.group(1)

            conn.request("POST", "/api/toggle-autonomous", body=b"{}", headers={"Content-Type": "application/json"})
            r_no_tok = conn.getresponse()
            r_no_tok.read()
            self.assertEqual(r_no_tok.status, 403)

            conn.request(
                "POST",
                "/api/toggle-autonomous",
                body=b"{}",
                headers={"Content-Type": "application/json", "Origin": "https://evil.example", "X-CSRF-Token": csrf_token},
            )
            r_bad_origin = conn.getresponse()
            r_bad_origin.read()
            self.assertEqual(r_bad_origin.status, 403)

            conn.request(
                "POST",
                "/api/toggle-autonomous",
                body=json.dumps({"enable": False}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": csrf_token},
            )
            r_ok = conn.getresponse()
            payload = json.loads(r_ok.read().decode("utf-8"))
            self.assertEqual(r_ok.status, 200)
            self.assertTrue(payload.get("ok"))
            self.assertFalse(payload.get("autonomous"))
            conn.close()
        finally:
            office_mod.engine.is_running = prev_state

    def test_office_status_redacts_secrets(self):
        """Verify /api/status excludes API keys and secrets from config payload."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/status")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read().decode("utf-8"))
        cfg = data.get("config", {})
        self.assertNotIn("binance_api_key", cfg)
        self.assertNotIn("binance_api_secret", cfg)
        conn.close()


class TestPhase1Hardening(unittest.TestCase):
    """9. Phase 1 regressions: SQLite idempotency, WAL checkpoint, and unified contracts."""

    def test_entry_trigger_contract_unification(self):
        self.assertTrue(office_mod.evaluate_entry_triggered({"status": "triggered"}))
        self.assertFalse(office_mod.evaluate_entry_triggered({"status": "waiting"}))
        self.assertTrue(office_mod.evaluate_entry_triggered({"is_triggered": True}))
        self.assertFalse(office_mod.evaluate_entry_triggered({}))

    def test_trading_db_idempotent_import_and_wal_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            hist = tmp / "trade_history.json"
            hist.write_text(
                json.dumps(
                    [
                        {
                            "trade_id": "PAPER-1111",
                            "symbol": "DOGEUSDT",
                            "side": "BUY",
                            "qty": 100.0,
                            "price": 0.1,
                            "timestamp": "2026-11-13T20:00:00Z",
                        },
                        {
                            "trade_id": "PAPER-2222",
                            "symbol": "DOGEUSDT",
                            "side": "SELL",
                            "qty": 100.0,
                            "price": 0.105,
                            "pnl": 0.5,
                            "timestamp": "2026-11-13T20:10:00Z",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            db_path = tmp / "test_phase1.db"
            db = TradingDB(db_path)
            try:
                p1 = db.import_from_json(history_path=hist)
                p2 = db.import_from_json(history_path=hist)
                self.assertEqual(p1["history"], 2)
                self.assertEqual(p2["history"], 0)
                self.assertEqual(db.get_portfolio_summary()["total_trades"], 2)

                for i in range(15):
                    db.log_event("INFO", "@test", "LOG", f"entry {i}")
                db.prune_and_checkpoint(keep_logs=5)
                self.assertLessEqual(len(db.get_recent_logs(limit=50)), 5)
            finally:
                db.close_all()


class TestPhase3QuantitativeExecution(unittest.TestCase):
    """10. Phase 3: closed-candle breakout check and native Binance Spot OCO exit."""

    def test_entry_closed_candle_prevents_intra_candle_wick_trigger(self):
        from unittest.mock import patch

        now_ms = 1794614400000
        # 22 prior closed bars oscillating below resistance 100.0; closed bar [-2] closes at 99.5 (no breakout),
        # while incomplete forming bar [-1] spikes up to 105.0 (intra-candle fake breakout).
        klines = [
            [now_ms + i * 300000, "98.0", "100.0", "97.5", "99.0", "1000.0", now_ms + (i + 1) * 300000, "99000", "50", "500", "49500", "0"]
            for i in range(22)
        ]
        klines.append([now_ms + 22 * 300000, "99.0", "99.8", "98.5", "99.5", "1100.0", now_ms + 23 * 300000, "109450", "55", "600", "59700", "0"])
        klines.append([now_ms + 23 * 300000, "99.5", "105.5", "99.4", "105.0", "5000.0", now_ms + 24 * 300000, "525000", "200", "4000", "420000", "0"])

        with patch.object(entry_mod, "fetch_klines", side_effect=[klines, None]):
            res_wait = entry_mod.evaluate_breakout("SOLUSDT", interval="5m", closed_only=True)
        self.assertEqual(res_wait["status"], "waiting")
        self.assertEqual(res_wait["evaluated_candle"], "closed_bar")
        self.assertEqual(res_wait["price"], 99.5)

        # Now confirm breakout when closed candle [-2] itself finishes above 100.0 with higher volume
        klines[-2] = [now_ms + 22 * 300000, "99.2", "102.0", "99.0", "101.5", "2200.0", now_ms + 23 * 300000, "223300", "120", "1500", "152250", "0"]
        with patch.object(entry_mod, "fetch_klines", side_effect=[klines, None]):
            res_trig = entry_mod.evaluate_breakout("SOLUSDT", interval="5m", closed_only=True)
        self.assertEqual(res_trig["status"], "triggered")
        self.assertEqual(res_trig["evaluated_candle"], "closed_bar")
        self.assertEqual(res_trig["price"], 101.5)

    def test_binance_live_oco_exit_payload(self):
        from unittest.mock import MagicMock, patch

        fake_client = MagicMock()
        fake_client.post_json.return_value = {"orderListId": 987654, "listOrderStatus": "EXECUTING"}

        with patch.object(broker_mod, "get_http_client", return_value=fake_client):
            resp = broker_mod.place_binance_oco_exit(
                symbol="SOLUSDT",
                qty=0.25,
                target_price=215.0,
                stop_price=195.0,
                stop_limit_price=194.8,
                api_key="test_key",
                api_secret="test_secret",
                testnet=True,
            )

        self.assertEqual(resp["orderListId"], 987654)
        fake_client.post_json.assert_called_once()
        called_url = fake_client.post_json.call_args[0][0]
        called_headers = fake_client.post_json.call_args[1]["headers"]
        self.assertIn("/api/v3/orderList/oco?", called_url)
        self.assertIn("testnet.binance.vision", called_url)
        self.assertIn("aboveType=LIMIT_MAKER", called_url)
        self.assertIn("abovePrice=215.0", called_url)
        self.assertIn("belowType=STOP_LOSS_LIMIT", called_url)
        self.assertIn("belowStopPrice=195.0", called_url)
        self.assertIn("belowPrice=194.8", called_url)
        self.assertIn("belowTimeInForce=GTC", called_url)
        self.assertIn("signature=", called_url)
        self.assertEqual(called_headers.get("X-MBX-APIKEY"), "test_key")


if __name__ == "__main__":
    unittest.main()
