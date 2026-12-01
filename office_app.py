#!/usr/bin/env python3
"""Binance Crypto Day Trader - Virtual Office Server & Autonomous Trading Floor.
Standard library only: http.server, threading, urllib.request, json, time, os, sys, subprocess, webbrowser.

Phase 1 Hardening & Contract Unification:
  - Unified entry trigger contract (`status == "triggered"` OR legacy `is_triggered`)
  - Unified `orders.json` list schema with refusal propagation
  - SQLite WAL unidirectional idempotent sync (no Split-Brain, no trade duplication, WAL checkpointing)
  - 12-factor env var credential override (`BINANCE_API_KEY`, `BINANCE_API_SECRET`)
  - Localhost-restricted CORS + ephemeral session CSRF token on all POST endpoints
"""

import hmac
import http.client
import importlib.util
import json
import os
import secrets
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRADER_DIR = os.path.join(BASE_DIR, "trader")
PORT = 8766
SESSION_CSRF_TOKEN = secrets.token_hex(24)

from trader.common import (
    get_http_client,
    is_interactive_desktop,
    load_json_safe,
    prepare_excel_action,
    resolve_safe_xlsx_path,
)
from trader.db import TradingDB

read_json_safe = load_json_safe


def evaluate_entry_triggered(entry):
    """Evalúa el contrato unificado de entrada (status == 'triggered' o legado is_triggered)."""
    if not isinstance(entry, dict):
        return False
    return (str(entry.get("status", "")).lower() == "triggered") or bool(entry.get("is_triggered", False))


def load_runtime_config():
    """Carga config.json y prioriza secretos desde variables de entorno."""
    cfg = read_json_safe(os.path.join(TRADER_DIR, "config.json")) or {}
    if os.environ.get("BINANCE_API_KEY"):
        cfg["binance_api_key"] = os.environ["BINANCE_API_KEY"].strip()
    if os.environ.get("BINANCE_API_SECRET"):
        cfg["binance_api_secret"] = os.environ["BINANCE_API_SECRET"].strip()
    return cfg


def check_binance_connectivity():
    """Valida la conectividad real con la API pública de Binance usando Keep-Alive."""
    try:
        status, _, _, _ = get_http_client().request(
            "https://api.binance.com/api/v3/ping",
            headers={"User-Agent": "BinanceCryptoSwarm/1.0"},
            timeout=3.0,
        )
        return status == 200
    except Exception:
        return False


def fetch_binance_tickers():
    """Obtiene cotizaciones y cambio 24h en tiempo real desde Binance usando Keep-Alive."""
    target_symbols = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "DOGEUSDT", "NEARUSDT", "SUIUSDT", "LINKUSDT"}
    try:
        raw = get_http_client().get_json(
            "https://api.binance.com/api/v3/ticker/24hr",
            headers={"User-Agent": "BinanceCryptoSwarm/1.0"},
            timeout=4.0,
        )
        filtered = []
        for item in raw:
            sym = item.get("symbol")
            if sym in target_symbols:
                filtered.append({
                    "symbol": sym,
                    "price": float(item.get("lastPrice", 0.0)),
                    "change_pct": round(float(item.get("priceChangePercent", 0.0)), 2),
                    "high": float(item.get("highPrice", 0.0)),
                    "low": float(item.get("lowPrice", 0.0)),
                    "volume": float(item.get("quoteVolume", 0.0))
                })
        return filtered
    except Exception:
        return []


def run_agent_script(agent_id, custom_args=None):
    """Ejecuta el script de un agente en segundo plano."""
    agent_map = {
        "scanner": os.path.join(BASE_DIR, "trader-scanner", "scan.py"),
        "news": os.path.join(BASE_DIR, "trader-news", "news.py"),
        "whale": os.path.join(BASE_DIR, "trader-whale", "whale.py"),
        "analyst": os.path.join(BASE_DIR, "trader-analyst", "analyst.py"),
        "entry": os.path.join(BASE_DIR, "trader-entry", "entry.py"),
        "exit": os.path.join(BASE_DIR, "trader-exit", "exit.py"),
        "timemachine": os.path.join(BASE_DIR, "trader-timemachine", "timemachine.py"),
        "budget": os.path.join(BASE_DIR, "trader-budget", "size.py"),
        "risk": os.path.join(BASE_DIR, "trader-risk", "check.py"),
        "broker": os.path.join(BASE_DIR, "trader-broker", "broker.py"),
        "alerts": os.path.join(BASE_DIR, "trader-alerts", "alerts.py"),
        "reporter": os.path.join(BASE_DIR, "trader-reporter", "report.py")
    }
    script = agent_map.get(agent_id)
    if script and os.path.exists(script):
        cmd = [sys.executable, script]
        if custom_args:
            cmd.extend(custom_args)
        elif agent_id == "budget":
            cmd.append("--write")
        elif agent_id == "broker":
            cmd.append("status")
        elif agent_id == "alerts":
            cmd.extend(["check", "--auto-flatten"])

        try:
            res = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=15)
            out_text = res.stdout.strip() if res.stdout else ""
            err_text = res.stderr.strip() if res.stderr else ""
            return res.returncode == 0, out_text or err_text
        except Exception as e:
            return False, str(e)
    return False, f"Script para {agent_id} no encontrado."


def _generate_crypto_excel(output_path=None):
    """Genera o actualiza el libro Excel ejecutivo de Criptodaytrader."""
    report_path = os.path.join(BASE_DIR, "trader-reporter", "report.py")
    spec = importlib.util.spec_from_file_location("cripto_reporter", report_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target = output_path or os.path.join(TRADER_DIR, "Resumen_Ejecutivo_Crypto.xlsx")
    metrics = mod.generate_executive_report(
        config_path=os.path.join(TRADER_DIR, "config.json"),
        portfolio_path=os.path.join(TRADER_DIR, "portfolio.json"),
        history_path=os.path.join(TRADER_DIR, "trade_history.json"),
        excel_path=target,
        prices_path=os.path.join(TRADER_DIR, "prices.json"),
        quiet=True,
    )
    ok_xls = bool(metrics.get("excel_generated"))
    detail = metrics.get("excel_path") if ok_xls else (metrics.get("excel_error") or target)
    return ok_xls, detail


class AutonomousTradingEngine:
    """
    Motor Autónomo de Day Trading respaldado por SQLite WAL (idempotente)
    y desacople de agentes macro/intradía.
    """

    def __init__(self, cycle_interval=25):
        self.cycle_interval = cycle_interval
        self.is_running = True
        self.is_cycling = False
        self.cycle_count = 0
        self.status_message = "Centinela autónomo activo y vigilando mercado"
        self.logs = []
        self._lock = threading.Lock()
        self._thread = None
        self._macro_thread = None

        self.db = TradingDB(os.path.join(TRADER_DIR, "trading.db"))
        self.sync_db_from_json()
        self._seed_initial_logs()

    def sync_db_from_json(self):
        """Ingesta unidireccional e idempotente de archivos JSON autoritativos hacia SQLite WAL."""
        try:
            self.db.import_from_json(
                positions_path=os.path.join(TRADER_DIR, "portfolio.json"),
                watchlist_path=os.path.join(TRADER_DIR, "watchlist.json"),
                history_path=os.path.join(TRADER_DIR, "trade_history.json"),
                config_path=os.path.join(TRADER_DIR, "config.json"),
                sync_positions_exact=True,
            )
        except Exception as e:
            print(f"[engine] Error sincronizando DB desde JSON: {e}")

    def _seed_initial_logs(self):
        now_utc = time.strftime("%H:%M:%S UTC", time.gmtime())
        self.logs = [
            {"time": now_utc, "agent": "@engine", "msg": "Motor Autónomo v2.1 (SQLite WAL + Contratos Unificados) iniciado.", "level": "success"},
            {"time": now_utc, "agent": "@scanner", "msg": "Binance 24h ticker scan activo en pares USDT.", "level": "info"},
            {"time": now_utc, "agent": "@exit", "msg": "Plan de salida estructurado: Bracket OCO con ratio R:R >= 1.50R.", "level": "info"},
            {"time": now_utc, "agent": "@risk", "msg": "Auditoría de 10 reglas de riesgo activa. Capital 100% resguardado.", "level": "info"}
        ]

    def log(self, agent, msg, level="info"):
        timestamp = time.strftime("%H:%M:%S UTC", time.gmtime())
        entry = {
            "time": timestamp,
            "agent": agent,
            "msg": msg,
            "level": level
        }
        with self._lock:
            self.logs.insert(0, entry)
            if len(self.logs) > 60:
                self.logs.pop()

        try:
            self.db.log_event(level.upper(), agent, "LOG", msg)
        except Exception:
            pass

        print(f"[{timestamp}] [{agent}] {msg}")

    def get_logs(self):
        with self._lock:
            return list(self.logs)

    def toggle(self, enable=None):
        if enable is None:
            self.is_running = not self.is_running
        else:
            self.is_running = bool(enable)
        state = "REANUDADO" if self.is_running else "PAUSADO"
        lvl = "success" if self.is_running else "warning"
        self.log("@engine", f"Piloto autónomo {state} desde la consola de control.", lvl)
        return self.is_running

    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()

        if self._macro_thread is None or not self._macro_thread.is_alive():
            self._macro_thread = threading.Thread(target=self._macro_loop, daemon=True)
            self._macro_thread.start()

    def _macro_loop(self):
        """Ejecuta agentes macro/fundamentales de baja frecuencia guardando contexto solo en SQLite."""
        while True:
            try:
                self.log("@news", "Actualizando catalizadores y noticias de mercado en segundo plano...", "info")
                run_agent_script("news")
                run_agent_script("whale")
                run_agent_script("analyst")
                self.db.set_config("macro_last_run", time.time())
                self.db.set_config("macro_regime", "RISK_ON")
            except Exception as e:
                self.log("@news", f"Aviso macro: {e}", "warning")
            time.sleep(3600)

    def _run_loop(self):
        time.sleep(2)
        while True:
            try:
                if self.is_running:
                    self.run_cycle()
            except Exception as ex:
                self.log("@engine", f"Excepción en ciclo de trading: {str(ex)}", "danger")
            time.sleep(self.cycle_interval)

    def run_cycle(self):
        self.cycle_count += 1
        self.is_cycling = True

        try:
            # 1. Comprobación de conectividad real
            if not check_binance_connectivity():
                self.status_message = "DESCONECTADO DE BINANCE (Sin Internet o API inalcanzable)"
                self.log("@engine", "⚠️ Desconectado de Binance API. Operaciones pausadas por seguridad.", "danger")
                return

            self.status_message = "Vigilando mercado en vivo (Binance Spot)"

            # 2. Monitoreo de posiciones abiertas y auto-flatten
            self.sync_db_from_json()
            positions = self.db.get_positions()
            if positions:
                for pos in positions:
                    sym = pos.get("symbol", "")
                    qty = pos.get("qty", 0)
                    entry_p = pos.get("entry_price", 0)
                    self.log("@alerts", f"Monitoreando posición abierta en {sym} ({qty} @ ${entry_p}). Verificando SL/TP...", "info")

                prev_positions = len(positions)
                run_agent_script("alerts", custom_args=["check", "--auto-flatten"])
                self.sync_db_from_json()
                positions = self.db.get_positions()
                if len(positions) != prev_positions:
                    run_agent_script("reporter", custom_args=["summary"])

            # 3. Límite de posiciones simultáneas
            cfg = load_runtime_config()
            max_positions = int(cfg.get("max_positions", 1))

            if len(positions) >= max_positions:
                pos = positions[0]
                sym = pos.get("symbol")
                entry_p = pos.get("entry_price")
                self.status_message = f"OPERANDO POSICIÓN: {sym} en cartera (Entrada: ${entry_p})"
                return

            # 4. Escaneo del mercado
            run_agent_script("scanner")
            self.sync_db_from_json()
            watchlist_items = self.db.get_watchlist()

            if not watchlist_items:
                self.log("@scanner", "Escaneo finalizado sin candidatos que superen el filtro de volumen $5M USDT.", "warning")
                return

            top_hit = watchlist_items[0]
            candidate = top_hit.get("symbol")
            score = top_hit.get("score", 0)
            chg = top_hit.get("change_24h_pct", 0)
            price = top_hit.get("price", top_hit.get("last_price", 0))
            self.log("@scanner", f"Candidato líder seleccionado: {candidate} (Precio: ${price}, 24h: {chg:+}%, Score: {score}/100).", "success")

            # 5. Generar plan de salida / R:R con trader-exit
            run_agent_script("exit", custom_args=["plan", "--symbol", candidate, "-w"])
            plan = read_json_safe(os.path.join(TRADER_DIR, "plan.json")) or {}
            rr = plan.get("reward_risk", 0)
            stop_p = plan.get("stop", 0)
            target_p = plan.get("target", 0)
            self.log("@exit", f"Plan de salida estructurado para {candidate}: Stop ${stop_p} | Target ${target_p} (R:R {rr:.2f}R).", "info")

            # 6. Evaluar gatillo de entrada con contrato unificado (`status == "triggered"`)
            run_agent_script("entry", custom_args=["check", "--symbol", candidate, "-w", "--interval", "5m"])
            entry = read_json_safe(os.path.join(TRADER_DIR, "entry.json")) or {}
            is_triggered = evaluate_entry_triggered(entry)
            reason = entry.get("reason", "Condición técnica en espera")

            self.log("@entry", f"Gatillo 5m en {candidate}: {'CONFIRMADO ✅' if is_triggered else 'EN ESPERA ⏳'} ({reason}).", "success" if is_triggered else "info")

            # 7. Dimensionar posición con trader-budget
            run_agent_script("budget", custom_args=["--write"])
            orders_doc = read_json_safe(os.path.join(TRADER_DIR, "orders.json")) or {}
            order_list = orders_doc.get("orders", []) if isinstance(orders_doc, dict) else []
            if not order_list:
                refusal = orders_doc.get("refusal", "Orden rechazada por restricciones de sizing.")
                self.log("@budget", f"Sizing detenido para {candidate}: {refusal}", "warning")
                return

            order_info = order_list[0]
            order_qty = order_info.get("qty", 0)
            order_notional = float(order_info.get("notional", 0))
            self.log("@budget", f"Tamaño de orden calculado para {candidate}: {order_qty} (~${order_notional:.2f} USDT).", "info")

            # 8. Auditoría exhaustiva de 10 reglas con trader-risk
            run_agent_script("risk")
            risk_doc = read_json_safe(os.path.join(TRADER_DIR, "risk.json")) or {}
            overall_risk = risk_doc.get("overall", "BLOCK")

            if overall_risk == "PASS" and is_triggered:
                self.log("@risk", f"Auditoría de 10 reglas aprobada (PASS) para {candidate}. Orden autorizada.", "success")
                self.log("@broker", f"🚀 Ejecutando compra Paper Trading para {candidate} ({order_qty} a ~${price})...", "warning")
                ok, out = run_agent_script("broker", custom_args=["execute"])
                if ok:
                    run_agent_script("reporter", custom_args=["summary"])
                    self.sync_db_from_json()
                    self.log("@broker", f"✅ Compra completada para {candidate}. Protegida con Stop ${stop_p} y Take-Profit ${target_p}.", "success")
                else:
                    self.log("@broker", f"⚠️ Error ejecutando orden en broker para {candidate}: {out}", "danger")
            else:
                block_reasons = []
                for r in risk_doc.get("results", []):
                    block_reasons.extend(r.get("reasons", []))
                summary_reason = block_reasons[0] if block_reasons else ("Esperando ruptura técnica de volumen" if not is_triggered else "Filtro de riesgo")
                self.log("@risk", f"Centinela {candidate}: Gatillo={'SI' if is_triggered else 'NO'}, Riesgo={overall_risk}. Motivo: {summary_reason}. Capital protegido.", "info")

            # 9. Mantenimiento periódico de SQLite WAL
            if self.cycle_count % 20 == 0:
                try:
                    self.db.prune_and_checkpoint(keep_logs=1000)
                except Exception:
                    pass
        finally:
            self.is_cycling = False


engine = AutonomousTradingEngine()


class BinanceOfficeHandler(SimpleHTTPRequestHandler):
    """Manejador HTTP para la Oficina Virtual de Binance Crypto Trading."""

    def translate_path(self, path):
        clean_path = urllib.parse.urlparse(path).path
        if clean_path == "/" or clean_path == "/index.html":
            target = os.path.join(BASE_DIR, "virtual_office.html")
            if os.path.exists(target):
                return target
        return super().translate_path(path)

    def _allowed_origin(self):
        origin = self.headers.get("Origin")
        if origin in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return origin
        return None

    def _verify_post_security(self):
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return False, "Origen HTTP no autorizado."
        token = self.headers.get("X-CSRF-Token", "")
        if not hmac.compare_digest(token, SESSION_CSRF_TOKEN):
            return False, "Token CSRF inválido o faltante."
        return True, ""

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        allowed = self._allowed_origin()
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url_path = urllib.parse.urlparse(self.path).path

        if url_path == "/" or url_path == "/index.html":
            html_path = os.path.join(BASE_DIR, "virtual_office.html")
            if os.path.exists(html_path):
                with open(html_path, "r", encoding="utf-8") as f:
                    html_text = f.read()
                csrf_meta = f'  <meta name="csrf-token" content="{SESSION_CSRF_TOKEN}">\n</head>'
                html_text = html_text.replace("</head>", csrf_meta, 1)
                content = html_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(FALLBACK_HTML.encode("utf-8"))

        elif url_path == "/api/status":
            is_connected = check_binance_connectivity()
            tickers = fetch_binance_tickers() if is_connected else []

            summary = engine.db.get_portfolio_summary()
            positions = engine.db.get_positions()
            watchlist = engine.db.get_watchlist()
            cfg = load_runtime_config()
            safe_cfg = {k: v for k, v in cfg.items() if "secret" not in k.lower() and "key" not in k.lower()}
            history = read_json_safe(os.path.join(TRADER_DIR, "trade_history.json")) or []
            plan = read_json_safe(os.path.join(TRADER_DIR, "plan.json")) or {}
            entry_doc = read_json_safe(os.path.join(TRADER_DIR, "entry.json")) or {}
            orders_doc = read_json_safe(os.path.join(TRADER_DIR, "orders.json")) or {}
            risk_doc = read_json_safe(os.path.join(TRADER_DIR, "risk.json")) or {}
            news_doc = read_json_safe(os.path.join(TRADER_DIR, "news.json")) or {}
            whale_doc = read_json_safe(os.path.join(TRADER_DIR, "whale.json")) or {}
            tm_doc = read_json_safe(os.path.join(TRADER_DIR, "timemachine.json")) or {}
            analyst_doc = read_json_safe(os.path.join(TRADER_DIR, "market_analysis.json")) or {}
            alerts_doc = read_json_safe(os.path.join(TRADER_DIR, "alerts.json")) or {}

            active_pair = "BTCUSDT"
            active_price = 0.0

            if positions:
                active_pair = positions[0].get("symbol", "BTCUSDT")
            elif watchlist:
                active_pair = watchlist[0].get("symbol", "BTCUSDT")

            for t in tickers:
                if t.get("symbol") == active_pair:
                    active_price = t.get("price", 0.0)
                    break

            budget = cfg.get("budget", 100.0)
            cash = summary.get("available_cash", budget)

            for pos in positions:
                sym = pos.get("symbol")
                for t in tickers:
                    if t.get("symbol") == sym and t.get("price"):
                        live_p = float(t["price"])
                        pos["current_price"] = live_p
                        entry_p = float(pos.get("entry_price", live_p))
                        qty = float(pos.get("qty", 0))
                        if entry_p > 0 and qty > 0:
                            pos["pnl"] = round((live_p - entry_p) * qty, 4)
                            pos["pnl_pct"] = round(((live_p - entry_p) / entry_p) * 100.0, 2)
                        break

            res = {
                "exchange": "binance",
                "connected": is_connected,
                "autonomous": engine.is_running,
                "engine_state": engine.status_message,
                "engine_cycle": engine.cycle_count,
                "mode": "BINANCE PAPER TRADING" if cfg.get("paper", True) else "BINANCE LIVE",
                "budget": budget,
                "cash": cash,
                "portfolio_value": summary.get("equity_base", cash),
                "currency": cfg.get("currency", "USDT"),
                "active_pair": active_pair,
                "active_price": active_price,
                "config": safe_cfg,
                "portfolio": {"cash": cash, "positions": positions},
                "positions": positions,
                "watchlist": {"hits": watchlist},
                "plan": plan,
                "entry": entry_doc,
                "orders": orders_doc,
                "risk": risk_doc,
                "news": {
                    "updated_at": news_doc.get("updated_at"),
                    "total_articles": news_doc.get("total_articles", 0),
                    "offline": news_doc.get("offline", False),
                    "sentiment_summary": news_doc.get("sentiment_summary", {}),
                },
                "whale": {
                    "updated_at": whale_doc.get("updated_at"),
                    "tracked_symbols": whale_doc.get("tracked_symbols", 0),
                    "offline": whale_doc.get("offline", False),
                    "metrics": whale_doc.get("metrics", {}),
                },
                "analyst": analyst_doc.get("analysis", analyst_doc),
                "timemachine": {
                    "symbol": tm_doc.get("symbol"),
                    "simulations": tm_doc.get("simulations"),
                    "results": tm_doc.get("results", {}),
                },
                "alerts": alerts_doc,
                "history": history,
                "tickers": tickers,
                "logs": engine.get_logs(),
                "server_time": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
                "total_trades": summary.get("total_trades", len(history))
            }
            self.send_json(res)

        elif url_path == "/api/tickers":
            tickers = fetch_binance_tickers()
            self.send_json({"ok": True, "tickers": tickers})

        elif url_path == "/api/export-excel":
            parsed_url = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed_url.query)
            req_file = qs.get("file", [""])[0].strip() if "file" in qs else ""
            if req_file:
                try:
                    resolved = resolve_safe_xlsx_path(TRADER_DIR, req_file)
                except ValueError as e:
                    self.send_json({"ok": False, "msg": str(e)}, status=400)
                    return
                if resolved:
                    ok_xls, xls_result = True, resolved
                else:
                    ok_xls, xls_result = _generate_crypto_excel()
            else:
                ok_xls, xls_result = _generate_crypto_excel()

            if ok_xls and xls_result and os.path.exists(xls_result):
                with open(xls_result, "rb") as fh:
                    content = fh.read()
                filename = os.path.basename(xls_result)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            else:
                self.send_json({"ok": False, "msg": f"Error al exportar Excel: {xls_result}"}, status=500)

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        ok_sec, err_msg = self._verify_post_security()
        if not ok_sec:
            self.send_json({"ok": False, "msg": err_msg}, status=403)
            return

        url_path = urllib.parse.urlparse(self.path).path

        if url_path == "/api/toggle-autonomous":
            content_len = int(self.headers.get("Content-Length", 0))
            post_body = self.rfile.read(content_len).decode("utf-8") if content_len > 0 else "{}"
            try:
                body = json.loads(post_body)
            except Exception:
                body = {}
            enable = body.get("enable")
            state = engine.toggle(enable)
            self.send_json({"ok": True, "autonomous": state, "msg": f"Piloto automático {'activado' if state else 'pausado'}."})

        elif url_path == "/api/run-agent":
            content_len = int(self.headers.get("Content-Length", 0))
            post_body = self.rfile.read(content_len).decode("utf-8") if content_len > 0 else "{}"
            try:
                body = json.loads(post_body)
            except Exception:
                body = {}
            agent_id = body.get("agent")
            allowed_agents = {"scanner", "news", "whale", "analyst", "entry", "exit", "timemachine", "budget", "risk", "broker", "alerts", "reporter"}
            if not agent_id or agent_id not in allowed_agents:
                self.send_json({"ok": False, "msg": "Agente inválido en la petición."}, 400)
                return

            def _task():
                run_agent_script(agent_id)
            threading.Thread(target=_task, daemon=True).start()
            self.send_json({"ok": True, "msg": f"Agente @{agent_id} ejecutado en segundo plano."})

        elif url_path == "/api/open-history":
            default_excel = os.path.join(TRADER_DIR, "Resumen_Ejecutivo_Crypto.xlsx")
            ok_xls, xls_result = _generate_crypto_excel(default_excel)
            if not ok_xls or not xls_result or not os.path.exists(xls_result):
                self.send_json({"ok": False, "msg": f"Error al exportar a Excel: {xls_result}"})
                return

            payload = prepare_excel_action(
                xls_result,
                default_excel,
                interactive=is_interactive_desktop(),
                open_fn=getattr(os, "startfile", None),
            )
            self.send_json(payload)

        else:
            self.send_response(404)
            self.end_headers()


FALLBACK_HTML = """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <title>Binance Crypto Day Trader - Virtual Office</title>
  <style>
    body { background: #0b0e14; color: #F0B90B; font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
    .box { text-align: center; border: 1px solid #F0B90B; padding: 40px; border-radius: 12px; }
  </style>
</head>
<body>
  <div class="box">
    <h1>BINANCE CRYPTO DAY TRADER VIRTUAL OFFICE</h1>
    <p>Cargando interfaz gráfica completa desde virtual_office.html...</p>
    <p><a href="/" style="color: #0ecb81;">Recargar página</a></p>
  </div>
</body>
</html>"""


class _SingleInstanceHTTPServer(ThreadingHTTPServer):
    """Evita doble bind silencioso en Windows cuando el puerto ya esta ocupado."""
    allow_reuse_address = False


def bind_server():
    server_address = ("127.0.0.1", PORT)
    return _SingleInstanceHTTPServer(server_address, BinanceOfficeHandler)


def start_server(httpd=None):
    if httpd is None:
        httpd = bind_server()
    print(f"[OK] Servidor Binance Crypto Virtual Office corriendo en: http://127.0.0.1:{PORT}")
    httpd.serve_forever()


def launch_window():
    if not is_interactive_desktop():
        print(f"[INFO] Entorno aislado/sin escritorio interactivo: abre http://127.0.0.1:{PORT} en tu navegador.")
        return
    time.sleep(1.2)
    url = f"http://127.0.0.1:{PORT}"
    browser_paths = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
    ]
    for browser in browser_paths:
        if os.path.exists(browser):
            try:
                subprocess.Popen([browser, f"--app={url}", "--window-size=1420,900"])
                print(f"[OK] Ventana nativa lanzada con: {os.path.basename(browser)}")
                return
            except Exception:
                pass
    print(f"[INFO] Abriendo en navegador predeterminado: {url}")
    webbrowser.open(url)


if __name__ == "__main__":
    print("=" * 65)
    print("   BINANCE CRYPTO DAY TRADER - VIRTUAL OFFICE (12 AGENTES)")
    print(f"   Puerto local: {PORT} | Interfaz Dark & Gold Binance Neon")
    print("=" * 65)

    try:
        httpd = bind_server()
    except OSError:
        print(f"[INFO] La Oficina Virtual ya está ejecutándose en: http://127.0.0.1:{PORT}")
        launch_window()
        sys.exit(0)

    engine.start()
    server_thread = threading.Thread(target=start_server, args=(httpd,), daemon=True)
    server_thread.start()
    launch_window()
    print("\nOficina Virtual en ejecución continua. Presiona Ctrl+C para salir.\n")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nCerrando Binance Crypto Virtual Office...")
