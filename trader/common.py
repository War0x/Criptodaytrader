# trader/common.py
"""Shared utilities for JSON persistence and Keep-Alive HTTP connections (Python 3.8+)."""

from collections import deque
import http.client
import json
import os
import ssl
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Deque, Dict, Optional, Tuple, Union


class HTTPRequestError(RuntimeError):
    """Explicit HTTP/network error carrying status code and optional response body."""

    def __init__(
        self,
        message: str,
        status: Optional[int] = None,
        reason: str = "",
        body: bytes = b"",
        url: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.body = body
        self.url = url


def load_json_safe(path: Union[str, os.PathLike], default: Any = None, encoding: str = "utf-8") -> Any:
    """Safely load JSON from disk, returning `default` if missing or unreadable."""
    if not path:
        return default
    str_path = os.fspath(path)
    if not os.path.exists(str_path):
        return default
    try:
        with open(str_path, "r", encoding=encoding) as fh:
            return json.load(fh)
    except Exception:
        return default


read_json_safe = load_json_safe


def write_json_atomic(
    path: Union[str, os.PathLike],
    data: Any,
    indent: Optional[int] = 2,
    ensure_ascii: bool = False,
) -> None:
    """Write JSON atomically via same-directory temp file + fsync + os.replace."""
    target = os.path.abspath(os.fspath(path))
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent or None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=indent, ensure_ascii=ensure_ascii)
            if indent is not None:
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


class PersistentHTTPClient:
    """Thread-safe Keep-Alive connection pool using stdlib http.client."""

    def __init__(self, max_per_host: int = 8, default_timeout: float = 6.0) -> None:
        self.max_per_host = max(1, int(max_per_host))
        self.default_timeout = float(default_timeout)
        self._lock = threading.Lock()
        self._pools: Dict[Tuple[str, str, int], Deque[http.client.HTTPConnection]] = {}
        self._ssl_ctx = ssl.create_default_context()

    def _acquire(self, scheme: str, host: str, port: int, timeout: float) -> Tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port)
        with self._lock:
            pool = self._pools.get(key)
            if pool:
                conn = pool.popleft()
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass
                return conn, True

        if scheme == "https":
            return http.client.HTTPSConnection(host, port=port, timeout=timeout, context=self._ssl_ctx), False
        return http.client.HTTPConnection(host, port=port, timeout=timeout), False

    def _release(self, scheme: str, host: str, port: int, conn: http.client.HTTPConnection, reusable: bool) -> None:
        if not reusable:
            self._close_conn(conn)
            return
        key = (scheme, host, port)
        with self._lock:
            pool = self._pools.setdefault(key, deque())
            if len(pool) < self.max_per_host:
                pool.append(conn)
                return
        self._close_conn(conn)

    @staticmethod
    def _close_conn(conn: http.client.HTTPConnection) -> None:
        try:
            conn.close()
        except Exception:
            pass

    def close_all(self) -> None:
        """Close all idle pooled connections."""
        with self._lock:
            for pool in self._pools.values():
                while pool:
                    self._close_conn(pool.popleft())
            self._pools.clear()

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: Optional[float] = None,
        max_redirects: int = 3,
    ) -> Tuple[int, str, bytes, Dict[str, str]]:
        """Execute an HTTP/HTTPS request with pooled Keep-Alive reuse."""
        req_timeout = float(timeout if timeout is not None else self.default_timeout)
        current_url = url
        redirects_left = max(0, int(max_redirects))

        while True:
            parsed = urllib.parse.urlsplit(current_url)
            scheme = parsed.scheme.lower()
            if scheme not in ("http", "https") or not parsed.hostname:
                raise HTTPRequestError(f"Unsupported or invalid URL: {current_url}", url=current_url)
            host = parsed.hostname
            port = parsed.port or (443 if scheme == "https" else 80)
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"

            req_headers = {
                "User-Agent": "TradingSwarmHTTP/1.0",
                "Accept": "*/*",
                "Connection": "keep-alive",
            }
            if headers:
                req_headers.update(headers)

            attempts = 0
            while True:
                conn, reused = self._acquire(scheme, host, port, req_timeout)
                try:
                    conn.request(method.upper(), target, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    raw_bytes = resp.read()
                    status = int(resp.status)
                    reason = resp.reason or ""
                    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                    should_close = (resp_headers.get("connection", "").lower() == "close") or (status >= 500)
                    self._release(scheme, host, port, conn, reusable=not should_close)
                    break
                except (http.client.HTTPException, OSError) as exc:
                    self._close_conn(conn)
                    if reused and attempts == 0:
                        attempts += 1
                        continue
                    raise HTTPRequestError(f"Network error for {current_url}: {exc}", url=current_url) from exc

            if status in (301, 302, 303, 307, 308) and method.upper() in ("GET", "HEAD") and redirects_left > 0:
                location = resp_headers.get("location")
                if location:
                    current_url = urllib.parse.urljoin(current_url, location)
                    redirects_left -= 1
                    continue

            return status, reason, raw_bytes, resp_headers

    def get_bytes(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> bytes:
        status, reason, raw_bytes, _ = self.request(url, method="GET", headers=headers, timeout=timeout)
        if status < 200 or status >= 300:
            raise HTTPRequestError(
                f"HTTP {status} {reason} for {url}",
                status=status,
                reason=reason,
                body=raw_bytes,
                url=url,
            )
        return raw_bytes

    def get_json(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        raw = self.get_bytes(url, headers=headers, timeout=timeout)
        return json.loads(raw.decode("utf-8"))

    def post_json(
        self,
        url: str,
        payload: Any = None,
        headers: Optional[Dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: Optional[float] = None,
        method: str = "POST",
    ) -> Any:
        req_headers = dict(headers or {})
        raw_body = body
        if payload is not None and raw_body is None:
            raw_body = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        status, reason, resp_bytes, _ = self.request(
            url, method=method, headers=req_headers, body=raw_body, timeout=timeout
        )
        if status < 200 or status >= 300:
            raise HTTPRequestError(
                f"HTTP {status} {reason} for {url}",
                status=status,
                reason=reason,
                body=resp_bytes,
                url=url,
            )
        return json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}


_CLIENT_LOCK = threading.Lock()
_DEFAULT_CLIENT: Optional[PersistentHTTPClient] = None


def get_http_client() -> PersistentHTTPClient:
    """Return process-wide shared PersistentHTTPClient singleton."""
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        with _CLIENT_LOCK:
            if _DEFAULT_CLIENT is None:
                _DEFAULT_CLIENT = PersistentHTTPClient()
    return _DEFAULT_CLIENT


def save_workbook_atomic(wb: Any, output_path: Union[str, os.PathLike]) -> str:
    """Save an openpyxl workbook atomically, falling back to a timestamped copy if locked."""
    target = os.path.abspath(os.fspath(output_path))
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".xlsx", dir=parent or None)
    os.close(fd)
    try:
        wb.save(tmp_path)
        try:
            os.replace(tmp_path, target)
            return target
        except PermissionError:
            stem, ext = os.path.splitext(os.path.basename(target))
            stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
            alt_path = os.path.join(parent, f"{stem}_{stamp}{ext or '.xlsx'}")
            suffix_idx = 1
            while os.path.exists(alt_path):
                alt_path = os.path.join(parent, f"{stem}_{stamp}_{suffix_idx}{ext or '.xlsx'}")
                suffix_idx += 1
            os.replace(tmp_path, alt_path)
            return alt_path
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
