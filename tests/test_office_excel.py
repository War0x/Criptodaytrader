#!/usr/bin/env python3
"""Regression and integration tests for Criptodaytrader Excel export and /api/open-history."""

import http.client
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import office_app as cripto_office

_spec = importlib.util.spec_from_file_location(
    "cripto_report_mod",
    os.path.join(ROOT, "trader-reporter", "report.py"),
)
report_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report_mod)


class TestCriptoExcelExport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.trader_dir = os.path.join(self.tmpdir, "trader")
        os.makedirs(self.trader_dir, exist_ok=True)
        self.history_path = os.path.join(self.trader_dir, "trade_history.json")
        self.excel_path = os.path.join(self.trader_dir, "Resumen_Ejecutivo_Crypto.xlsx")
        self.config_path = os.path.join(self.trader_dir, "config.json")
        self.portfolio_path = os.path.join(self.trader_dir, "portfolio.json")
        self.prices_path = os.path.join(self.trader_dir, "prices.json")

        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump({"budget": 100.0, "paper": True}, fh)
        with open(self.portfolio_path, "w", encoding="utf-8") as fh:
            json.dump({"cash": 100.0, "portfolio_value": 100.0, "positions": []}, fh)
        with open(self.prices_path, "w", encoding="utf-8") as fh:
            json.dump({"prices": {}}, fh)
        with open(self.history_path, "w", encoding="utf-8") as fh:
            json.dump(
                [
                    {
                        "trade_id": "PAPER-1",
                        "symbol": "BTCUSDT",
                        "side": "BUY",
                        "qty": 0.001,
                        "price": 60000.0,
                        "notional": 60.0,
                        "timestamp": "2026-11-29T10:00:00Z",
                        "why": "Breakout",
                    }
                ],
                fh,
            )

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_generate_excel_handles_null_trade_fields(self):
        history = [
            {
                "trade_id": None,
                "symbol": None,
                "side": None,
                "qty": None,
                "price": None,
                "notional": None,
                "entry_price": None,
                "pnl": None,
                "pnl_pct": None,
                "status": None,
                "mode": None,
                "why": None,
                "timestamp": None,
            }
        ]
        metrics = report_mod.calculate_metrics(history, {}, {"budget": 100.0})
        ok, res = report_mod.generate_excel_workbook(metrics, history, output_path=self.excel_path)
        self.assertTrue(ok, f"Expected workbook generation to tolerate null fields, got: {res}")
        self.assertTrue(os.path.exists(res))

    def test_generate_excel_locked_target_writes_timestamped_copy(self):
        history = []
        metrics = report_mod.calculate_metrics(history, {}, {"budget": 100.0})
        real_replace = os.replace

        def fail_target_replace(src, dst):
            if os.path.abspath(dst) == os.path.abspath(self.excel_path):
                raise PermissionError(13, "Permission denied", dst)
            return real_replace(src, dst)

        with patch.object(report_mod.os, "replace", side_effect=fail_target_replace):
            ok, res = report_mod.generate_excel_workbook(metrics, history, output_path=self.excel_path)

        self.assertTrue(ok, f"Expected locked-file fallback to succeed, got: {res}")
        self.assertNotEqual(os.path.abspath(res), os.path.abspath(self.excel_path))
        self.assertTrue(os.path.exists(res))
        wb = load_workbook(res)
        self.assertIn("Resumen Ejecutivo", wb.sheetnames)

    def test_open_history_regenerates_missing_excel_and_export_endpoint(self):
        server = cripto_office.ThreadingHTTPServer(("127.0.0.1", 0), cripto_office.BinanceOfficeHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        opened = []

        def fake_startfile(path):
            opened.append(path)

        try:
            with patch.object(cripto_office, "TRADER_DIR", self.trader_dir), \
                 patch.object(cripto_office, "is_interactive_desktop", return_value=True, create=True), \
                 patch.object(cripto_office.os, "startfile", side_effect=fake_startfile, create=True):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/")
                r_home = conn.getresponse()
                html = r_home.read().decode("utf-8")
                self.assertEqual(r_home.status, 200)
                token = re.search(r'<meta name="csrf-token" content="([^"]+)"', html).group(1)

                # Ensure xlsx does not exist before clicking
                self.assertFalse(os.path.exists(self.excel_path))

                conn.request(
                    "POST",
                    "/api/open-history",
                    body=b"{}",
                    headers={"Content-Type": "application/json", "X-CSRF-Token": token},
                )
                r_open = conn.getresponse()
                data = json.loads(r_open.read().decode("utf-8"))
                self.assertEqual(r_open.status, 200)
                self.assertTrue(data.get("ok"), f"Expected /api/open-history ok=True, got: {data}")
                self.assertTrue(data.get("opened_locally"), f"Expected opened_locally=True, got: {data}")
                self.assertTrue(opened, "Expected os.startfile to be called")
                self.assertTrue(opened[0].endswith(".xlsx"), f"Expected .xlsx target, got: {opened[0]}")
                self.assertTrue(os.path.exists(opened[0]))

                conn.request("GET", "/api/export-excel")
                r_dl = conn.getresponse()
                body = r_dl.read()
                self.assertEqual(r_dl.status, 200)
                self.assertIn("spreadsheetml.sheet", r_dl.getheader("Content-Type", ""))
                self.assertTrue(body.startswith(b"PK"), "Expected valid .xlsx ZIP stream")
                conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_open_history_isolated_desktop_skips_startfile_and_downloads_exact_file(self):
        from trader import common as cripto_common

        self.assertTrue(
            hasattr(cripto_common, "is_interactive_desktop"),
            "Expected trader.common.is_interactive_desktop helper",
        )
        with patch.object(cripto_common, "get_windows_desktop_info", return_value=("WinSta0", "Default")):
            self.assertTrue(cripto_common.is_interactive_desktop())
        with patch.object(cripto_common, "get_windows_desktop_info", return_value=("WinSta0", "exebox-HIDDEN")):
            self.assertFalse(cripto_common.is_interactive_desktop())
        with patch.object(cripto_common, "get_windows_desktop_info", return_value=("Service-0x0-3e7$", "Default")):
            self.assertFalse(cripto_common.is_interactive_desktop())

        server = cripto_office.ThreadingHTTPServer(("127.0.0.1", 0), cripto_office.BinanceOfficeHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        opened = []

        try:
            with patch.object(cripto_office, "TRADER_DIR", self.trader_dir), \
                 patch.object(cripto_office, "is_interactive_desktop", return_value=False, create=True), \
                 patch.object(cripto_office.os, "startfile", side_effect=opened.append, create=True):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/")
                html = conn.getresponse().read().decode("utf-8")
                token = re.search(r'<meta name="csrf-token" content="([^"]+)"', html).group(1)

                conn.request(
                    "POST",
                    "/api/open-history",
                    body=b"{}",
                    headers={"Content-Type": "application/json", "X-CSRF-Token": token},
                )
                r_open = conn.getresponse()
                data = json.loads(r_open.read().decode("utf-8"))
                self.assertEqual(r_open.status, 200)
                self.assertTrue(data.get("ok"), f"Expected ok=True, got: {data}")
                self.assertIs(data.get("opened_locally"), False, f"Expected opened_locally=False, got: {data}")
                self.assertEqual(opened, [], "os.startfile MUST NOT run inside isolated/hidden desktops")
                dl_url = data.get("download_url", "")
                self.assertTrue(dl_url.startswith("/api/export-excel?file="), f"Expected file download URL, got: {dl_url}")

                xlsx_before = [f for f in os.listdir(self.trader_dir) if f.endswith(".xlsx")]
                self.assertEqual(xlsx_before, ["Resumen_Ejecutivo_Crypto.xlsx"])

                conn.request("GET", dl_url)
                r_dl = conn.getresponse()
                body = r_dl.read()
                self.assertEqual(r_dl.status, 200)
                self.assertIn("spreadsheetml.sheet", r_dl.getheader("Content-Type", ""))
                self.assertTrue(body.startswith(b"PK"))

                xlsx_after = [f for f in os.listdir(self.trader_dir) if f.endswith(".xlsx")]
                self.assertEqual(xlsx_after, ["Resumen_Ejecutivo_Crypto.xlsx"])

                # Reject path traversal on ?file=
                conn.request("GET", "/api/export-excel?file=..\\config.json")
                r_bad = conn.getresponse()
                r_bad.read()
                self.assertEqual(r_bad.status, 400)
                conn.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
