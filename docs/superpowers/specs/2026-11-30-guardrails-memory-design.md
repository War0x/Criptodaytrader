# Design Spec: Guardrails, Auditoría SQLite, Memoria de Símbolos y Circuit Breaker (Enfoque A)

**Fecha:** 2026-11-30  
**Repositorios objetivo:**
- `C:\Users\Warlin\OneDrive\Escritorio\Antigravity\Criptodaytrader`
- `C:\Users\Warlin\OneDrive\Escritorio\Antigravity\Daytrader`

---

## 1. Intención y Alcance

Adaptar al pipeline determinista de ambos bots (`Criptodaytrader` y `Daytrader`) cinco capacidades clave inspiradas en el diseño de `PolicyEngine`, `SpendTracker`, `Memory` y normalización de errores de `Conway-Research/automaton`, sin introducir llamadas LLM ni costos de tokens:

1. **Auditoría histórica de decisiones de riesgo en SQLite** (`risk_decisions` en `TradingDB`).
2. **Cooldown por símbolo tras Stop Loss** en `trader-risk/check.py` (configurable).
3. **Piso de capital (`Equity Floor`)** para frenar nuevas entradas si el equity cae debajo de un mínimo protegido (nunca bloquea salidas/cierre de riesgo).
4. **Verificación estricta en la frontera de ejecución (`broker.py` y `office_app.py`)** exigiendo dictamen `PASS` reciente con coincidencia de `fingerprint` SHA-256.
5. **Memoria operativa por símbolo (`@scanner`) y Circuit Breaker de API tipado (`office_app.py`)** respaldados por SQLite (`api_error_events`).

### No-objetivos y anti-objetivos
- **No-objetivos:** No agregar inferencia LLM en vivo, no usar embeddings/vectores, no reescribir `check.py` en clases genéricas de reglas dinámicas (Enfoque C), y no crear carpetas nuevas en la raíz de `Daytrader` (protegida por `Daytrader/tests/test_repo.py:OFFICE_ROOT_ENTRIES`).
- **Anti-objetivos:**
  - Romper pruebas unitarias existentes de `Daytrader` (`328` tests) o `Criptodaytrader` al activar por defecto un *equity floor* sobre configuraciones sintéticas mínimas.
  - Violar compatibilidad Python 3.8 o introducir em-dashes (`\u2014`) en archivos fuente de `Daytrader`.
  - Bloquear órdenes de salida (`SELL`/flatten/close) por reglas de entrada (*cooldown*, *equity floor*).

---

## 2. Restricciones de los Proyectos Existentes

1. **`Daytrader/tests/test_repo.py`:**
   - Exige lista exacta en la raíz (`OFFICE_ROOT_ENTRIES`). Todo módulo Python compartido nuevo en ambos repositorios **debe vivir dentro de `trader/`** (ej. `trader/db.py`, `trader/guardrails.py`).
   - Exige compatibilidad sintáctica Python 3.8 dentro de `trader-*/*.py` (sin `list[...]`, `dict[...]`, `tuple[...]`, `match`, `zoneinfo`).
   - Prohíbe `\u2014` (`—`) en todos los `.py/.md/.json/.csv/.txt/.xml` de `Daytrader`.
2. **Aislamiento de pruebas unitarias y `--offline`:**
   - Las funciones puras existentes (`Daytrader/trader-scanner/scan.py:scan_daily`, `scan_orb`, `Daytrader/trader-risk/check.py:check`, `Criptodaytrader/trader-risk/check.py:audit_orders`) se prueban con dicts en memoria sin `config.json` completo ni DB real.
   - Regla de activación segura: cuando `equity_floor_pct`, `min_equity_usd` o `stop_loss_cooldown_minutes` no estén presentes o valgan `0`/`None` en la config pasada a las funciones puras, las reglas nuevas quedan inactivas; en `trader/config.example.json` y `trader/config.json` de ejecución real sí se configuran sus valores activos por defecto.
   - Los scripts CLI solo escriben en `TradingDB` por defecto cuando trabajan con rutas estándar o cuando reciben `--db`; las pruebas aisladas que usen archivos temporales o `--no-write` no deben contaminar `trader/trading.db` real.

---

## 3. Alternativas Consideradas

- **Enfoque A (Elegido):** Extender `trader/db.py` + crear `trader/guardrails.py` dentro de `trader/`, e integrarlo tanto en los scripts CLI (`check.py`, `scan.py`, `broker.py`) como en `office_app.py`. Logra *defense-in-depth* completo en CLI y web respetando `test_repo.py` y Python 3.8.
- **Enfoque B (Descartado):** Poner las reglas solo en `AutonomousTradingEngine` (`office_app.py`). Dejaría vulnerables las ejecuciones directas por CLI/subproceso.
- **Enfoque C (Descartado):** Framework genérico estilo `PolicyEngine` orientado a plugins/prioridades dinámicas. Sobre-ingeniería para reglas fijas deterministas.

---

## 4. Diseño Detallado por Componente

### 4.1 Extensión de Esquema SQLite (`trader/db.py` en ambos repos)
Migración segura e idempotente dentro de `TradingDB._init_schema()` sin romper bases existentes:

1. **Tabla `risk_decisions`:**
   ```sql
   CREATE TABLE IF NOT EXISTS risk_decisions (
       id           INTEGER PRIMARY KEY AUTOINCREMENT,
       ts           REAL NOT NULL,
       date_str     TEXT NOT NULL,
       symbol       TEXT NOT NULL,
       side         TEXT NOT NULL,
       kind         TEXT DEFAULT 'entry',
       fingerprint  TEXT NOT NULL,
       verdict      TEXT NOT NULL CHECK (verdict IN ('PASS', 'BLOCK')),
       max_loss_usd REAL DEFAULT 0.0,
       reasons_json TEXT DEFAULT '[]',
       warnings_json TEXT DEFAULT '[]',
       meta_json    TEXT DEFAULT '{}'
   );
   CREATE INDEX IF NOT EXISTS idx_risk_decisions_fp_ts ON risk_decisions(fingerprint, ts DESC);
   CREATE INDEX IF NOT EXISTS idx_risk_decisions_sym_ts ON risk_decisions(symbol, ts DESC);
   ```
   Métodos en `TradingDB`:
   - `record_risk_decision(symbol, side, fingerprint, verdict, kind="entry", max_loss_usd=0.0, reasons=None, warnings=None, date_str=None, ts=None, meta=None) -> int`
   - `has_recent_risk_pass(fingerprint, max_age_sec=900, now_ts=None) -> bool`
   - `get_recent_risk_decisions(symbol=None, limit=50) -> List[Dict[str, Any]]`

2. **Tabla `api_error_events`:**
   ```sql
   CREATE TABLE IF NOT EXISTS api_error_events (
       id          INTEGER PRIMARY KEY AUTOINCREMENT,
       ts          REAL NOT NULL,
       service     TEXT NOT NULL,
       error_type  TEXT NOT NULL,
       detail      TEXT DEFAULT '',
       is_success  INTEGER NOT NULL DEFAULT 0
   );
   CREATE INDEX IF NOT EXISTS idx_api_error_service_ts ON api_error_events(service, ts DESC);
   ```
   Y en `prune_and_checkpoint(keep_logs=1000)` añadir poda análoga para `risk_decisions` (mantener últimas `2000` filas) y `api_error_events` (mantener últimas `1000` filas).

---

### 4.2 Módulo Compartido `trader/guardrails.py` (en ambos repos, Python 3.8+ puro)

Funciones/clases limpias sin dependencias externas:

1. **Normalización y Circuit Breaker:**
   - `normalize_error_type(err_or_msg) -> str`  
     Mapea texto/excepción a: `"RATE_LIMIT"` (`429`, `rate limit`, `too many`), `"API_AUTH"` (`401`, `403`, `invalid key`, `signature`), `"INSUFFICIENT_BALANCE"` (`insufficient`, `balance`, `margin`), `"NETWORK_TIMEOUT"` (`timeout`, `timed out`, `connection`, `unreachable`, `dns`), `"INVALID_ORDER"` (`lot_size`, `min_notional`, `filter`), `"MARKET_CLOSED"` (`market closed`, `holiday`), o `"UNKNOWN"`.
   - `ApiCircuitBreaker(db=None, threshold=3, cooldown_sec=120, auth_cooldown_sec=300)`:
     - Lleva conteo consecutivo por `service` (`"binance"`, `"alpaca"`, `"yahoo"`), consultando o persistiendo estado en `kv_config` (`circuit_<service>`) + `api_error_events` si `db` está disponible (y en memoria si `db is None`).
     - `record_failure(service, err_or_msg, now_ts=None) -> Dict`: clasifica `error_type`; si `consecutive_failures >= threshold`, abre circuito por `auth_cooldown_sec` (cuando `error_type in ("API_AUTH", "RATE_LIMIT")`) o `cooldown_sec`.
     - `record_success(service, now_ts=None) -> None`: resetea fallos consecutivos y cierra el circuito.
     - `can_call(service, now_ts=None) -> Tuple[bool, float, str]`: retorna `(allowed, remaining_sec, reason)`.

2. **Memoria operativa por símbolo (`compute_symbol_memory`):**
   - Entrada: `trade_history: List[Dict]`, `symbol: str`, `lookback: int = 10`.
   - Analiza cierres de `symbol` (identifica cierres por `realized_pnl`/`pnl` != None o `side == "SELL"` o `status` iniciando con `"CLOSED"`):
     - `closed_trades`: cantidad de cierres analizados (últimos `lookback`).
     - `wins`, `losses`, `win_rate_pct`, `net_pnl`, `consecutive_losses` (racha perdedora más reciente hacia atrás), `last_stop_loss_ts` (timestamp epoch UTC si el último cierre perdedor tiene `exit_reason == "STOP_LOSS"` o menciona `"stop_loss"` / `"stop loss"` en `why`/`notes`/`status`), `last_loss_ts`.
     - `penalty_points`:
       - `0.0` si `consecutive_losses < 2` y (`closed_trades < 4` o `win_rate_pct >= 40.0` o `net_pnl >= 0`).
       - `min(25.0, consecutive_losses * 7.5 + (5.0 if (closed_trades >= 4 and net_pnl < 0 and win_rate_pct < 40.0) else 0.0))` en caso negativo.

3. **Evaluación de Cooldown tras Stop Loss (`evaluate_stop_loss_cooldown`):**
   - Recibe `trade_history`, `symbol`, `cooldown_minutes`, `now_ts=None`.
   - Si `cooldown_minutes <= 0`, retorna `(False, 0.0, "")`.
   - Usa `compute_symbol_memory`: si existe `last_stop_loss_ts` y `0 <= (now_ts - last_stop_loss_ts) < cooldown_minutes * 60`:
     retorna `(True, round(remaining_sec / 60.0, 1), f"Stop-Loss Cooldown: {symbol} bloqueado {rem_min:.1f} min restantes (ventana {cooldown_minutes}m)")`.

4. **Evaluación de Equity Floor (`evaluate_equity_floor`):**
   - Recibe `portfolio`, `config`.
   - Lee `budget = float(config.get("budget") or 0.0)`, `floor_pct = float(config.get("equity_floor_pct") or 0.0)`, `min_equity = float(config.get("min_equity_usd") or 0.0)`.
   - Si `floor_pct <= 0 and min_equity <= 0`, retorna `(False, 0.0, "")`.
   - `floor_usd = max(min_equity, (budget * floor_pct / 100.0) if (budget > 0 and floor_pct > 0) else 0.0)`.
   - Toma `equity = float(portfolio.get("portfolio_value", portfolio.get("cash", budget)))`.
   - Si `equity < floor_usd`: retorna `(True, floor_usd, f"Equity Floor: patrimonio ${equity:.2f} por debajo del piso protegido ${floor_usd:.2f}")`.

5. **Validación de frontera de ejecución (`verify_risk_approval_for_order`):**
   - Decisión de diseño (`OR` con validación de integridad y TTL):
     - Toma `order`, `risk_doc`, `fingerprint_fn`, `db=None`, `max_age_sec=900`.
     - Calcula `fp = fingerprint_fn(order)`.
     - Evalúa primero `risk_doc` (cuando existe y es un dict válido):
       1. Rechaza inmediatamente si existe algún dictamen explícito de bloqueo (`overall == "BLOCK"` o `int(block or 0) > 0` o entrada coincidente con `verdict == "BLOCK"`).
       2. Exige que exista una entrada en `risk_doc.get("results", [])` con `verdict == "PASS"` y `fingerprint == fp`.
       3. Valida vigencia temporal (`<= max_age_sec`, `900s`): usa `risk_doc.get("timestamp")` (Crypto) o `risk_doc.get("checked_at")` (Daytrader); si un test antiguo solo suministra `date` (`YYYY-MM-DD`) sin hora ISO, acepta coincidencia con la fecha UTC/ET del día actual.
     - Si `risk_doc` falta, no es legible o no trae resultados, **hace fallback (`OR`)** a `db.has_recent_risk_pass(fp, max_age_sec)` cuando `db is not None` (esto permite compatibilidad con flags CLI `--no-write` / tests unitarios aislados sin DB, pero evita ejecuciones cuando `risk.json` está bloqueado o modificado).
     - Retorna `(True, "OK", fp)` o `(False, motivo_claro, fp)`.

---

### 4.3 Integración en `Criptodaytrader`

1. **`trader/config.example.json` y `trader/config.json`:**
   Añadir claves configurables con valores seguros:
   ```json
   "stop_loss_cooldown_minutes": 120,
   "equity_floor_pct": 80.0,
   "min_equity_usd": 0.0,
   "require_risk_fingerprint": true,
   "error_circuit_threshold": 3,
   "error_circuit_cooldown_sec": 120
   ```
2. **`trader-risk/check.py`:**
   - Añadir parámetro opcional `now_ts=None` en `audit_orders(..., now_ts=None)` (compatible hacia atrás con llamadas existentes).
   - Evaluar `evaluate_equity_floor(portfolio, cfg)` (bloquea nuevas órdenes `BUY` si el patrimonio cae debajo del piso; incluye regla info/pass cuando está encima si está configurado).
   - Evaluar `evaluate_stop_loss_cooldown(history, symbol, cooldown_mins, now_ts=now_ts)` sobre compras (`BUY`).
   - En `audit_orders`, incluir `timestamp` ISO UTC y usar `fingerprint_order(order)`.
   - En `main()` cuando `not args.no_write` y se escribe el `risk.json` estándar (o `--db`), registrar cada veredicto en `TradingDB.record_risk_decision(...)` de manera tolerante (si falla SQLite, no impedir la salida CLI de `check.py`, aunque se loguee aviso en stderr).
3. **`trader-broker/broker.py`:**
   - En `execute` (cuando `not args.force`): usar `verify_risk_approval_for_order()` validando coincidencia exacta del **`fingerprint`** entre `orders[i]` y `risk.json` (y opcionalmente `TradingDB` cuando exista `trader/trading.db` en el mismo directorio de cartera). Si no coincide o expiró, aborta con mensaje explícito y `sys.exit(1)`.
4. **`trader-scanner/scan.py`:**
   - Añadir `apply_memory_scoring(candidates, history)` llamado en `scan_market(...)` cuando `not offline_file` (o si se pasa parámetro explícito `history=...`). Ajusta `score = round(max(0.0, score - mem["penalty_points"]), 1)` y agrega `"memory_penalty"` y `"consecutive_losses"` al candidato antes de ordenar descendente.
5. **`office_app.py` (`AutonomousTradingEngine` + `/api/status`) + `virtual_office.html`:**
   - Instanciar `ApiCircuitBreaker(db=self.db, ...)`.
   - En `run_cycle()`:
     - Si el circuito `"binance"` está abierto (`not can_call`), omite llamadas a la API en este ciclo, actualiza `self.status_message` (`"CIRCUIT BREAKER ACTIVO (Binance): espera Xs"`) y registra log `@engine`.
     - Cuando `check_binance_connectivity()` falla o `broker execute` falla por error de red/auth, invoca `breaker.record_failure(...)`; cuando tiene éxito, `breaker.record_success("binance")`.
     - Exponer en `/api/status` el bloque `"guardrails"` (`circuit_breaker`, `recent_risk_decisions`, `equity_floor_usd`) para visibilidad en el UI (`@risk` / `@engine` drawer).

---

### 4.4 Integración en `Daytrader`

1. **`trader/config.example.json` y `trader/config.json`:**
   Añadir las mismas claves configurables sin afectar las existentes (`stop_loss_cooldown_minutes: 120`, `equity_floor_pct: 80.0`, `min_equity_usd: 0.0`, `require_risk_fingerprint: true`, `error_circuit_threshold: 3`, `error_circuit_cooldown_sec: 120`).
2. **Registro de cierres reales, PnL y motivo en `Daytrader/trader-reporter/report.py` y `Daytrader/office_app.py` (decisión aprobada):**
   - **`trader-reporter/report.py`:**
     - Añadir `record_closed_trade(symbol, qty, exit_price, entry_price=None, stop_price=0.0, target_price=0.0, setup="ORB", exit_reason="MANUAL", mode="PAPER TRADING", history_path=None, trader_dir=None)` que agregue un registro `SELL` atómico (`write_json_atomic`) con `trade_id`, `timestamp` ISO UTC, `pnl`, `pnl_pct`, `exit_reason` (`"STOP_LOSS"`, `"TAKE_PROFIT"`, `"BRACKET_CLOSED"`, `"MANUAL"`) y `status: f"CLOSED ({exit_reason})"`.
     - En `ensure_history_updated()`: emparejar solo registros abiertos (`side == "BUY"` y `status` sin prefijo `"CLOSED"`), preservando íntegros los cierres históricos `SELL` en `trade_history.json` y mostrándolos limpiamente en Excel `"Bitacora de Operaciones"` (con fallback seguro en `"notes"` / `"pnl"` sin romper `test_reporter.py`).
   - **`Daytrader/office_app.py`:**
     - En `run_cycle()` cuando `close_alpaca_position()` cierra por Stop Loss (`exit_reason="STOP_LOSS"`) o Take Profit (`exit_reason="TAKE_PROFIT"`), invocar `record_closed_trade(...)`, actualizar `TradingDB.close_position(...)` y regenerar el Excel vía `@reporter`.
     - Para órdenes nativas Alpaca `bracket` ejecutadas del lado del broker entre ciclos: comparar símbolos activos actuales (`alpaca_positions`) contra las posiciones abiertas previas de `portfolio.json`; si desapareció un símbolo, consultar órdenes cerradas en Alpaca (`GET /v2/orders?status=closed&symbols=<sym>&limit=5`) vía `get_http_client()` para capturar precio de salida real, clasificar `STOP_LOSS` vs `TAKE_PROFIT` según cercanía al `stop`/`target` del `plan` (o `filled_avg_price < entry_p`), y registrar el cierre con `record_closed_trade(...)` + `TradingDB.close_position(...)`.
3. **`trader-risk/check.py`:**
   - Añadir timestamp ISO UTC `"checked_at"` junto al campo `"date"` existente en el output de `check(...)`.
   - Mantener firma `check(orders_doc, config, portfolio, prices, broker_doc, now_utc, today_override=None, trade_history=None)` retrocompatible (si `trade_history is None` en llamadas directas antiguas, se omite cooldown salvo que se pase; en `main()` carga `trade_history.json` del directorio padre de `orders`/`portfolio` cuando existe y lo pasa).
   - Evaluar `evaluate_equity_floor` y `evaluate_stop_loss_cooldown` exclusivamente sobre órdenes con `kind == "entry"` (en `Daytrader`, `kind == "exit"` nunca es bloqueado: se vuelve `warnings`, respetando la regla sagrada de salidas de `check.py`).
   - En `main()` cuando `not args.no_write`, persistir decisiones en `TradingDB.record_risk_decision(...)` de forma segura (sin fallar CLI si DB no está disponible).
   - Nota crítica: mantener sintaxis Python 3.8 estricta y cero `\u2014` en `trader-risk/check.py`, `trader-scanner/scan.py` y `trader-reporter/report.py`.
4. **`Daytrader/office_app.py` (frontera de ejecución y Circuit Breaker) y `Daytrader/trader-broker/ticket.py`:**
   - **Frontera automatizada (`office_app.py`):** antes de llamar `execute_alpaca_order(...)` en `AutonomousTradingEngine.run_cycle()`, si `cfg.get("require_risk_fingerprint", True)` está activo, calcular `fingerprint` con la función de `trader-risk/check.py` y exigir `verify_risk_approval_for_order(order_info, risk_doc, fingerprint_fn, db=self.db, max_age_sec=900)`. (`execute_alpaca_order(...)` directo conserva su firma actual para compatibilidad con tests unitarios).
   - **Flujo manual CLI (`ticket.py`):** conserva intacta su validación diaria con `--now` por compatibilidad con `tests/test_broker.py` (sin imponer TTL de `900s` sobre fechas históricas de test).
   - **Circuit Breaker de `"alpaca"` y `"yahoo"`:**
     - **Regla inviolable de salidas:** aunque el circuito `"alpaca"` se abra por fallos repetidos en `execute_alpaca_order` o conectividad, `run_cycle()` **NUNCA omite** el monitoreo de posiciones abiertas ni `close_alpaca_position` cuando la API vuelva a responder; el circuito abierto de `"alpaca"` o `"yahoo"` solo pausa **nuevas entradas y escaneos de entrada**.
     - El breaker `"yahoo"` cubre tanto `fetch_stock_tickers()` como fallos HTTP `429`/red detectados en la salida de subprocesos `scanner`/`exit`/`entry` en `run_cycle()`, exponiendo `"guardrails"` (`circuit_breaker`, `equity_floor_usd`, `recent_risk_decisions`) en `/api/status` y `virtual_office.html`.
5. **`trader-scanner/scan.py` (democión por penalización aprobada):**
   - Mantener intactas las funciones puras `scan_daily(...)` y `scan_orb(...)` usadas en tests `--offline`.
   - En `cmd_daily` y `cmd_orb` cuando `not a.offline`: leer `trade_history.json` desde `os.path.join(os.path.dirname(os.path.abspath(a.out)), "trade_history.json")` (si existe), anotar `"memory_penalty"` y `"consecutive_losses"` en cada elemento de `hits` usando `guardrails.compute_symbol_memory`, y **degradar los símbolos con `memory_penalty > 0` debajo de todos los candidatos limpios (`memory_penalty == 0`)**, conservando el orden relativo interno (`volumen en dolares` para `daily`, orden de aparición/ruptura ORB para `orb`) dentro de cada grupo.

---

## 5. Estrategia de Verificación y Pruebas

Todas las mejoras seguirán ciclo TDD (prueba roja primero → implementación → verde):
1. **`tests/test_guardrails.py`** en **ambos repos**:
   - `normalize_error_type` (rate limit, timeout, auth, balance).
   - `ApiCircuitBreaker` (apertura tras N fallos, bloqueo durante cooldown, reseteo tras éxito y expiración).
   - `compute_symbol_memory` y `evaluate_stop_loss_cooldown` (sin historial, tras win, tras Stop Loss activo y expirado).
   - `evaluate_equity_floor` (por debajo vs encima del piso; salidas nunca bloqueadas).
   - `TradingDB`: persistencia e idempotencia de `risk_decisions` y `api_error_events`, más `has_recent_risk_pass` y poda en `prune_and_checkpoint`.
2. **Pruebas de frontera e integración**:
   - `Criptodaytrader`: `broker.py execute` rechaza orden modificada aunque `risk.json` diga `PASS` si el `fingerprint` no coincide o expiró (`>900s`); `check.py` bloquea entrada durante cooldown y bajo equity floor; `scan.py` penaliza score de símbolo perdedor.
   - `Daytrader`: `record_closed_trade` + Excel reporter no sobrescribe cierres `SELL`; detección de cierre bracket Alpaca en `office_app.py`; `check.py` bloquea `entry` bajo equity floor o cooldown mientras permite `exit` (warning); `scan.py` degrada tickers con `memory_penalty > 0` debajo de candidatos limpios; `test_repo.py` 11/11 en verde; `office_app.py` verifica fingerprint antes de compra Alpaca y mantiene monitoreo de salidas aunque el breaker de entrada esté abierto.
3. **Regresión completa**: ejecutar `discover -s tests` en ambos repositorios tras completar la implementación y reportar resultados exactos.

---

## 6. Decisiones Técnicas Tomadas por Diseño (para revisión del usuario)

1. **`verify_risk_approval_for_order` con fallback `OR` (integridad + TTL `900s`):** exige que `risk_doc` vigente (`<= 900s`) tenga `PASS` con el mismo `fingerprint` (y nunca esté en `BLOCK`); solo consulta `TradingDB.has_recent_risk_pass()` como respaldo si `risk_doc` falta o no es legible, evitando romper ejecuciones `--no-write`.
2. **`ticket.py` sin cambios de TTL diario:** el flujo interactivo manual de `Daytrader/trader-broker/ticket.py` mantiene su validación por fecha diaria `--now` para no romper `tests/test_broker.py`; el TTL de `900s` aplica sobre la ejecución autónoma en `Daytrader/office_app.py` y `Criptodaytrader/trader-broker/broker.py`.
3. **Circuit Breaker nunca bloquea monitoreo de salidas (`SL`/`TP`):** si `"alpaca"` o `"yahoo"` entra en *cooldown*, solo se pausan nuevas entradas/escaneos; los cierres protectores sobre posiciones abiertas nunca se omiten.
4. **Breaker `"yahoo"` compartido entre ticks UI y subprocesos de ciclo:** cubre `fetch_stock_tickers()` y errores `429`/red de `scan.py`/`exit.py`/`entry.py` en `Daytrader/office_app.py`.
