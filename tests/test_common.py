#!/usr/bin/env python3
"""Unit tests for shared trader/common.py JSON and PersistentHTTPClient utilities."""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from trader.common import HTTPRequestError, PersistentHTTPClient, load_json_safe, write_json_atomic

scan_mod = import_module("trader-scanner.scan")
analyst_mod = import_module("trader-analyst.analyst")
entry_mod = import_module("trader-entry.entry")
exit_mod = import_module("trader-exit.exit")
news_mod = import_module("trader-news.news")
whale_mod = import_module("trader-whale.whale")
tm_mod = import_module("trader-timemachine.timemachine")


class _KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connection_count = 0

    def log_message(self, format, *args):
        pass

    def handle(self):
        type(self).connection_count += 1
        super().handle()

    def do_GET(self):
        if self.path == "/json":
            payload = json.dumps({"ok": True, "conns": type(self).connection_count}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/fail":
            payload = b'{"msg":"bad request"}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        data = json.loads(raw.decode("utf-8"))
        out = json.dumps({"echo": data, "ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class TestTraderCommon(unittest.TestCase):
    def test_json_safe_and_atomic_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            missing = tmp / "sub" / "missing.json"
            self.assertEqual(load_json_safe(missing, default={"x": 1}), {"x": 1})

            corrupt = tmp / "corrupt.json"
            corrupt.write_text("{broken json", encoding="utf-8")
            self.assertIsNone(load_json_safe(corrupt))

            target = tmp / "nested" / "data.json"
            write_json_atomic(target, {"symbol": "BTCUSDT", "qty": 0.25})
            loaded = load_json_safe(target)
            self.assertEqual(loaded, {"symbol": "BTCUSDT", "qty": 0.25})

    def test_persistent_http_client_keepalive_and_errors(self):
        _KeepAliveHandler.connection_count = 0
        server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = PersistentHTTPClient(max_per_host=4, default_timeout=3.0)
        try:
            r1 = client.get_json(f"http://127.0.0.1:{port}/json")
            r2 = client.get_json(f"http://127.0.0.1:{port}/json")
            r3 = client.post_json(f"http://127.0.0.1:{port}/echo", payload={"pair": "SOLUSDT"})
            self.assertTrue(r1["ok"] and r2["ok"] and r3["ok"])
            self.assertEqual(r3["echo"], {"pair": "SOLUSDT"})
            self.assertEqual(_KeepAliveHandler.connection_count, 1)

            with self.assertRaises(HTTPRequestError) as ctx:
                client.get_json(f"http://127.0.0.1:{port}/fail")
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn(b"bad request", ctx.exception.body)
        finally:
            client.close_all()
            server.shutdown()
            server.server_close()


class _FailingHTTPClient:
    def get_json(self, *args, **kwargs):
        raise HTTPRequestError("simulated offline")

    def get_bytes(self, *args, **kwargs):
        raise HTTPRequestError("simulated offline")


class TestNoSilentMocks(unittest.TestCase):
    def test_submodules_fail_explicitly_without_network(self):
        offline_client = _FailingHTTPClient()

        with patch.object(scan_mod, "get_http_client", return_value=offline_client):
            res_scan = scan_mod.scan_market(symbols=["BTCUSDT", "SOLUSDT"])
            self.assertTrue(res_scan.get("offline"))
            self.assertEqual(res_scan.get("hits"), [])

        with patch.object(analyst_mod, "get_http_client", return_value=offline_client):
            self.assertIsNone(analyst_mod.fetch_orderbook_depth("BTCUSDT"))

        with patch.object(entry_mod, "get_http_client", return_value=offline_client):
            res_entry = entry_mod.evaluate_breakout("SOLUSDT", interval="5m")
            self.assertEqual(res_entry.get("status"), "offline")
            self.assertTrue(res_entry.get("offline"))

        with patch.object(exit_mod, "get_http_client", return_value=offline_client):
            res_exit = exit_mod.plan_exit(symbol="BTCUSDT")
            self.assertEqual(res_exit.get("status"), "offline")
            self.assertTrue(res_exit.get("offline"))

        with patch.object(news_mod, "get_http_client", return_value=offline_client):
            self.assertEqual(news_mod.fetch_live_news(target_symbols={"BTC"}), [])

        with patch.object(whale_mod, "get_http_client", return_value=offline_client):
            res_whale = whale_mod.track_whales(symbols=["BTCUSDT"])
            self.assertTrue(res_whale.get("offline"))
            self.assertEqual(res_whale.get("tracked_symbols"), 0)

        with patch.object(tm_mod, "get_http_client", return_value=offline_client), \
             patch.object(tm_mod, "PLAN_PATH", str(Path(tempfile.gettempdir()) / "nonexistent_plan_phase2.json")):
            res_tm = tm_mod.run_monte_carlo(symbol="SOLUSDT")
            self.assertEqual(res_tm.get("status"), "offline")
            self.assertTrue(res_tm.get("offline"))


if __name__ == "__main__":
    unittest.main()
