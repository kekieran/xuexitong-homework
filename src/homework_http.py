"""Lightweight, proxy-independent concurrent HTTP(S) cookie session for homework sync."""
from __future__ import annotations

import gzip
import http.client
import http.cookiejar
import json
import random
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

import homework_shared as shared


_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_POOL_IDLE_SEC = 25.0
_MAX_IDLE_PER_HOST = 8
# Concurrent requests per host. Measured 2026-12-19 on a 40-course account with
# shared keep-alive connections: 6 refreshed ~25% faster than 4 with no errors or
# 429/503. A 429/503 still drops that host to one request at a time for a while.
_MAX_PER_HOST = 6
# Unstable links drop TLS connections mid-read ("UNEXPECTED_EOF"). Safe
# (GET/HEAD) requests are retried on a fresh connection after a short pause.
# Timeouts are not retried: each already cost the full timeout, and retrying
# them made slow refreshes far slower.
_CONNECT_TIMEOUT_SEC = 4.0
_NETWORK_RETRIES = 2
_RETRY_DELAYS = (0.2, 0.5)
_TRANSIENT_ERRORS = (
    ssl.SSLError,
    ConnectionError,
    TimeoutError,
    http.client.IncompleteRead,
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    EOFError,
)
_IDEMPOTENT_POST_PATHS = (
    '/pc/notice/getnoticelist',
    '/course/phone/courselistdata',
    '/visit/courselistdata',
    '/work/getallwork',
)
_SSL_CONTEXT_LOCK = threading.Lock()
_SHARED_SSL_CONTEXT: ssl.SSLContext | None = None
_SHARED_CTX_LOCK = threading.Lock()
_SHARED_CTX_CACHE: dict[str, tuple[int, 'FastCookieContext']] = {}


class RateLimitedError(RuntimeError):
    """Raised when the remote host returns HTTP 429/503 or rate-limit text."""


class ChallengeRequiredError(RuntimeError):
    """Raised when the remote host presents a slider/captcha risk challenge."""


def sleep_jitter(min_sec: float = 0.04, max_sec: float = 0.14) -> None:
    if max_sec > 0 and max_sec >= min_sec >= 0:
        time.sleep(random.uniform(min_sec, max_sec))


def classify_risk_response(status: int, body_text: str = '', url: str = '') -> str | None:
    """Return 'rate_limited', 'challenge', or None."""
    if int(status or 0) in (429, 503):
        return 'rate_limited'
    text = str(body_text or '')
    lower_url = str(url or '').lower()
    if any(marker in lower_url for marker in ('/captcha', 'antispider', 'waf')):
        return 'challenge'
    if any(marker in text for marker in ('nc-container', 'geetest_panel', 'geetest_widget', 'verify-wrap', '滑块验证', '安全校验', '行为验证')):
        return 'challenge'
    # Only explicit wording: the generic "请稍后再试" also appears in normal
    # pages' script text (e.g. "设备存在风险，请稍后再试或换设备").
    if any(marker in text for marker in ('访问过于频繁', '请求过于频繁', '操作太频繁')):
        return 'rate_limited'
    return None


def raise_for_risk(status: int, body_text: str, url: str, *, rate_limited_message: str) -> None:
    """Raise the matching risk error for classify_risk_response(); return when there is none.

    Callers word the rate-limit message differently (some include the status code),
    so it is passed in; the challenge message is the same everywhere.
    """
    risk = classify_risk_response(status, body_text, url)
    if risk == 'rate_limited':
        raise RateLimitedError(rate_limited_message)
    if risk == 'challenge':
        raise ChallengeRequiredError('触发安全滑块或验证码校验，请打开验证窗口完成验证')


def dispose_response(response):
    """Safely release a Playwright APIResponse (or FastResponse) handle without raising."""
    if response is not None:
        try:
            response.dispose()
        except Exception:
            pass


def _shared_ssl_context() -> ssl.SSLContext:
    global _SHARED_SSL_CONTEXT
    if _SHARED_SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SHARED_SSL_CONTEXT is None:
                _SHARED_SSL_CONTEXT = ssl.create_default_context()
    return _SHARED_SSL_CONTEXT


class _HeaderAdapter:
    def __init__(self, msg):
        self._msg = msg

    def info(self):
        return self._msg


class FastResponse:
    """Subset of Playwright APIResponse used across the homework engine."""

    def __init__(self, status: int, url: str, headers: dict[str, str], body: bytes):
        self.status = int(status)
        self.url = str(url)
        self.headers = dict(headers)
        self._body = body

    def body(self) -> bytes:
        return self._body

    def text(self) -> str:
        ctype = self.headers.get('content-type', '')
        match = re.search(r'charset\s*=\s*["\']?([A-Za-z0-9._-]+)', ctype, re.I)
        if match:
            encoding = match.group(1)
            try:
                return self._body.decode(encoding, errors='replace')
            except LookupError:
                return self._body.decode('utf-8', errors='replace')
        try:
            return self._body.decode('utf-8', errors='strict')
        except UnicodeDecodeError:
            try:
                return self._body.decode('gb18030', errors='strict')
            except UnicodeDecodeError:
                return self._body.decode('utf-8', errors='replace')

    def json(self):
        return json.loads(self.text())

    def dispose(self):
        self._body = b''


def _merge_url_params(url: str, params) -> str:
    if not params:
        return url
    parsed = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    extra = list(params.items()) if isinstance(params, dict) else list(params)
    merged = urllib.parse.urlencode([(str(k), '' if v is None else str(v)) for k, v in existing + extra])
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, merged, parsed.fragment))


def _decode_body(raw: bytes, encoding: str) -> bytes:
    enc = (encoding or '').strip().lower()
    if not raw or not enc:
        return raw
    if 'gzip' in enc or 'x-gzip' in enc:
        try:
            return gzip.decompress(raw)
        except Exception:
            return raw
    if 'deflate' in enc:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                return raw
    return raw


def has_session_cookies(session_path: Path) -> bool:
    """True when browser_session.json exists and contains unexpired Chaoxing cookies."""
    state = shared.read_json_file(session_path, None, corrupted='fallback')
    if not isinstance(state, dict):
        return False
    cookies = state.get('cookies')
    if not isinstance(cookies, list) or not cookies:
        return False
    now = time.time()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get('domain') or '').lower()
        name = str(cookie.get('name') or '')
        if not name or 'chaoxing.com' not in domain:
            continue
        expires = cookie.get('expires')
        if expires is None or float(expires) <= 0 or float(expires) > now:
            return True
    return False


def supports_concurrency(context) -> bool:
    """Explicit opt-in check so MagicMock contexts stay single-threaded."""
    return context is not None and getattr(context, 'supports_concurrent_requests', False) is True


_DEFAULT_HTTP_CONNECTION = http.client.HTTPConnection
_DEFAULT_HTTPS_CONNECTION = http.client.HTTPSConnection


class _FastConnectMixin:
    """Connect (and TLS handshake) within _CONNECT_TIMEOUT_SEC, then read with the full timeout."""

    def connect(self):
        full_timeout = self.timeout
        self.timeout = min(float(full_timeout or _CONNECT_TIMEOUT_SEC), _CONNECT_TIMEOUT_SEC)
        try:
            super().connect()
        finally:
            self.timeout = full_timeout
        if getattr(self, 'sock', None) is not None and full_timeout:
            self.sock.settimeout(full_timeout)


class _FastHTTPConnection(_FastConnectMixin, http.client.HTTPConnection):
    """HTTPConnection with fast connect timeout and full read timeout."""


class _FastHTTPSConnection(_FastConnectMixin, http.client.HTTPSConnection):
    """HTTPSConnection with fast connect/handshake timeout and full read timeout."""


class _RequestNamespace:
    def __init__(self, context: FastCookieContext):
        self._ctx = context

    def get(self, url, *, params=None, timeout=15000, headers=None, max_redirects=None, fail_on_status_code=False):
        return self._ctx._send('GET', url, params=params, timeout=timeout, headers=headers,
                               max_redirects=max_redirects, fail_on_status_code=fail_on_status_code)

    def post(self, url, *, params=None, form=None, data=None, timeout=15000, headers=None,
             max_redirects=None, fail_on_status_code=False, idempotent=False):
        return self._ctx._send('POST', url, params=params, form=form, data=data, timeout=timeout,
                               headers=headers, max_redirects=max_redirects,
                               fail_on_status_code=fail_on_status_code, idempotent=bool(idempotent))


def shared_fast_context(session_path: Path) -> FastCookieContext | None:
    """Return a process-wide cached FastCookieContext keyed by session file mtime."""
    target = Path(session_path)
    if not has_session_cookies(target):
        return None
    try:
        mtime_ns = target.stat().st_mtime_ns
    except OSError:
        return None
    key = str(target.resolve())
    with _SHARED_CTX_LOCK:
        cached = _SHARED_CTX_CACHE.get(key)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]
        ctx = FastCookieContext(session_path=target)
        if cached is not None:
            try:
                cached[1].close()
            except Exception:
                pass
        _SHARED_CTX_CACHE[key] = (mtime_ns, ctx)
        return ctx


class FastCookieContext:
    """Thread-safe direct HTTPS session backed by Playwright storage_state cookies."""

    is_fast_http_context = True
    supports_concurrent_requests = True

    def __init__(self, session_path: Path | None = None, *, state: dict | None = None, run_in_browser=None,
                 max_per_host: int = _MAX_PER_HOST, retry_backoff: float = 0.5, max_rate_retries: int = 2):
        self.session_path = Path(session_path) if session_path else None
        self.run_in_browser = run_in_browser
        self._lock = threading.RLock()
        # Idle keep-alive connections shared by every thread, per (scheme, host, port).
        # Each new TLS handshake costs 1-2.5 s on slow links and sometimes times out,
        # so connections must outlive the short-lived worker threads of one refresh.
        self._idle_conns: dict[tuple[str, str, int], list[tuple[object, float]]] = {}
        self._host_limit = max(1, min(_MAX_PER_HOST, int(max_per_host)))
        self._host_semaphores: dict[str, threading.BoundedSemaphore] = {}
        self._throttled_hosts: dict[str, float] = {}
        self._host_serial_locks: dict[str, threading.Lock] = {}
        self._retry_backoff = max(0.0, float(retry_backoff))
        self._max_rate_retries = max(0, int(max_rate_retries))
        self._jar = http.cookiejar.CookieJar()
        self._meta: dict[tuple[str, str, str], dict] = {}
        self._origins: list = []
        self._dirty = False
        self._get_cache: dict[str, tuple[float, int, str, bytes]] = {}
        self._ssl_ctx = _shared_ssl_context()
        self.request = _RequestNamespace(self)
        if state is not None:
            self._load_state_dict(state)
        elif self.session_path is not None:
            self.reload_storage_state()

    def reload_storage_state(self):
        if self.session_path is None:
            return
        state = shared.read_json_file(self.session_path, {}, corrupted='fallback')
        with self._lock:
            self._jar = http.cookiejar.CookieJar()
            self._meta.clear()
            self._origins = []
            self._get_cache.clear()
            if isinstance(state, dict):
                self._load_state_dict(state)
            self._dirty = False

    def remember_response(self, url: str, status: int, final_url: str, body: bytes) -> None:
        if status != 200 or not url or final_url != url or not body:
            return
        with self._lock:
            self._get_cache[url] = (time.monotonic(), int(status), str(final_url), bytes(body))

    def cached_response(self, url: str, max_age: float = 15.0) -> bytes | None:
        with self._lock:
            entry = self._get_cache.get(url)
            if not entry:
                return None
            ts, status, final_url, body = entry
            if status != 200 or final_url != url or (time.monotonic() - ts) > max_age:
                self._get_cache.pop(url, None)
                return None
            return body

    def _load_state_dict(self, state: dict):
        self._origins = list(state.get('origins') or [])
        self.add_cookies(state.get('cookies') or [], mark_dirty=False)

    def add_cookies(self, cookies: list[dict], *, mark_dirty: bool = True):
        now = time.time()
        with self._lock:
            for item in cookies or ():
                if not isinstance(item, dict):
                    continue
                name = str(item.get('name') or '')
                domain = str(item.get('domain') or '')
                if not name or not domain:
                    continue
                path = str(item.get('path') or '/')
                raw_expires = item.get('expires')
                try:
                    exp_num = float(raw_expires) if raw_expires is not None else -1.0
                except (TypeError, ValueError):
                    exp_num = -1.0
                if exp_num > 0 and exp_num <= now:
                    continue
                expires_int = int(exp_num) if exp_num > 0 else None
                cookie = http.cookiejar.Cookie(
                    version=0,
                    name=name,
                    value=str(item.get('value') or ''),
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=True,
                    domain_initial_dot=domain.startswith('.'),
                    path=path,
                    path_specified=True,
                    secure=bool(item.get('secure', False)),
                    expires=expires_int,
                    discard=(expires_int is None),
                    comment=None,
                    comment_url=None,
                    rest={'HttpOnly': None} if item.get('httpOnly') else {},
                )
                self._jar.set_cookie(cookie)
                self._meta[(domain, path, name)] = {
                    'httpOnly': bool(item.get('httpOnly', False)),
                    'sameSite': item.get('sameSite') or 'Lax',
                }
            if mark_dirty:
                self._dirty = True
                self._get_cache.clear()

    def clear_cookies(self):
        with self._lock:
            self._jar = http.cookiejar.CookieJar()
            self._meta.clear()
            self._get_cache.clear()
            self._dirty = True

    def cookies(self) -> list[dict]:
        with self._lock:
            result = []
            now = time.time()
            for cookie in self._jar:
                if cookie.expires is not None and cookie.expires <= now:
                    continue
                meta = self._meta.get((cookie.domain, cookie.path, cookie.name), {})
                http_only = bool(meta.get('httpOnly') or ('HttpOnly' in getattr(cookie, '_rest', {})))
                entry = {
                    'name': cookie.name,
                    'value': cookie.value,
                    'domain': cookie.domain,
                    'path': cookie.path,
                    'expires': float(cookie.expires) if cookie.expires is not None else -1,
                    'httpOnly': http_only,
                    'secure': bool(cookie.secure),
                }
                if meta.get('sameSite'):
                    entry['sameSite'] = meta['sameSite']
                result.append(entry)
            return result

    def storage_state(self) -> dict:
        with self._lock:
            return {'cookies': self.cookies(), 'origins': list(self._origins)}

    def save_storage_state(self):
        if self.session_path is None:
            return
        with self._lock:
            if not self._dirty:
                return
            snapshot = self.storage_state()
            self._dirty = False
        shared.write_json_file(self.session_path, snapshot)

    def close(self):
        self.save_storage_state()
        with self._lock:
            entries = [entry for idle in self._idle_conns.values() for entry in idle]
            self._idle_conns.clear()
        for conn, _used_at in entries:
            try:
                conn.close()
            except Exception:
                pass

    def _host_semaphore(self, host: str) -> threading.BoundedSemaphore:
        key = (host or '').strip().lower()
        with self._lock:
            sem = self._host_semaphores.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(self._host_limit)
                self._host_semaphores[key] = sem
            return sem

    def _note_host_rate_limit(self, host: str, cooldown_sec: float = 10.0) -> None:
        key = (host or '').strip().lower()
        if not key:
            return
        until = time.monotonic() + max(1.0, float(cooldown_sec))
        with self._lock:
            prev = self._throttled_hosts.get(key, 0.0)
            if until > prev:
                self._throttled_hosts[key] = until

    def is_host_throttled(self, host: str, *, now: float | None = None) -> bool:
        key = (host or '').strip().lower()
        cur = time.monotonic() if now is None else now
        with self._lock:
            until = self._throttled_hosts.get(key, 0.0)
            if until <= cur:
                self._throttled_hosts.pop(key, None)
                return False
            return True

    def host_concurrency_limit(self, host: str, *, now: float | None = None) -> int:
        return 1 if self.is_host_throttled(host, now=now) else self._host_limit

    def _host_serial_lock(self, host: str) -> threading.Lock:
        key = (host or '').strip().lower()
        with self._lock:
            lock = self._host_serial_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._host_serial_locks[key] = lock
            return lock

    def _get_conn(self, scheme: str, host: str, port: int, timeout_sec: float):
        key = (scheme, host, port)
        now = time.monotonic()
        reuse = None
        with self._lock:
            idle = self._idle_conns.get(key) or []
            # Entries are in put order, so the expired ones are at the front.
            cut = 0
            while cut < len(idle) and now - idle[cut][1] >= _POOL_IDLE_SEC:
                cut += 1
            expired = [conn for conn, _ in idle[:cut]]
            del idle[:cut]
            if idle:
                # Most recently used: the least likely to have been dropped by the server.
                reuse = idle.pop()[0]
        for conn in expired:
            try:
                conn.close()
            except Exception:
                pass
        if reuse is not None:
            reuse.timeout = timeout_sec
            if getattr(reuse, 'sock', None) is not None:
                try:
                    reuse.sock.settimeout(timeout_sec)
                except OSError:
                    pass
            return reuse, True
        if scheme == 'https':
            if http.client.HTTPSConnection is _DEFAULT_HTTPS_CONNECTION:
                conn = _FastHTTPSConnection(host, port=port, timeout=timeout_sec, context=self._ssl_ctx)
            else:
                conn = http.client.HTTPSConnection(host, port=port, timeout=timeout_sec, context=self._ssl_ctx)
        else:
            if http.client.HTTPConnection is _DEFAULT_HTTP_CONNECTION:
                conn = _FastHTTPConnection(host, port=port, timeout=timeout_sec)
            else:
                conn = http.client.HTTPConnection(host, port=port, timeout=timeout_sec)
        return conn, False

    def _put_conn(self, scheme: str, host: str, port: int, conn):
        key = (scheme, host, port)
        with self._lock:
            idle = self._idle_conns.setdefault(key, [])
            idle[:] = [entry for entry in idle if entry[0] is not conn]
            idle.append((conn, time.monotonic()))
            # The host semaphore already bounds this; the cap only guards odd callers.
            surplus = idle[:-_MAX_IDLE_PER_HOST] if len(idle) > _MAX_IDLE_PER_HOST else []
            del idle[:len(surplus)]
        for old, _used_at in surplus:
            try:
                old.close()
            except Exception:
                pass

    def _single_hop(self, method: str, url: str, headers: dict[str, str], body: bytes | None,
                    timeout_sec: float, *, idempotent: bool = False):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            raise ValueError('无效的请求地址')
        if any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError('无效的请求地址')
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        target = parsed.path or '/'
        if parsed.query:
            target = target + '?' + parsed.query

        req_headers: dict[str, str] = {}
        lower_keys = set()
        for k, v in (headers or {}).items():
            req_headers[str(k)] = str(v)
            lower_keys.add(str(k).lower())
        if 'user-agent' not in lower_keys:
            req_headers['User-Agent'] = _USER_AGENT
        if 'accept' not in lower_keys:
            req_headers['Accept'] = 'application/json, text/html, application/xhtml+xml, */*;q=0.9'
        if 'accept-encoding' not in lower_keys:
            req_headers['Accept-Encoding'] = 'gzip, deflate'
        if 'accept-language' not in lower_keys:
            req_headers['Accept-Language'] = 'zh-CN,zh;q=0.9'

        cookie_req = urllib.request.Request(url, method=method)
        with self._lock:
            self._jar.add_cookie_header(cookie_req)
        cookie_header = cookie_req.get_header('Cookie')
        if cookie_header and 'cookie' not in lower_keys:
            req_headers['Cookie'] = cookie_header

        path_low = (parsed.path or '').lower()
        can_retry = method.upper() in ('GET', 'HEAD') or idempotent or any(
            p in path_low for p in _IDEMPOTENT_POST_PATHS
        )
        throttled = self.is_host_throttled(host)
        with self._host_semaphore(host):
            serial_ctx = self._host_serial_lock(host) if throttled else None
            if serial_ctx is not None:
                serial_ctx.acquire()
            try:
                retries_left = _NETWORK_RETRIES if can_retry else 0
                stale_retry = True
                while True:
                    conn, was_pooled = self._get_conn(parsed.scheme, host, port, timeout_sec)
                    try:
                        conn.request(method, target, body=body, headers=req_headers)
                        resp = conn.getresponse()
                        raw = resp.read()
                        msg = resp.headers
                        status = resp.status
                        will_close = resp.will_close or msg.get('connection', '').lower() == 'close'
                        if will_close:
                            try:
                                conn.close()
                            except Exception:
                                pass
                        else:
                            self._put_conn(parsed.scheme, host, port, conn)
                        break
                    except (http.client.HTTPException, OSError, EOFError) as exc:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        if was_pooled and stale_retry:
                            # An idle pooled connection may simply have expired.
                            stale_retry = False
                            continue
                        if (not isinstance(exc, _TRANSIENT_ERRORS)
                                or isinstance(exc, ssl.SSLCertVerificationError)
                                or retries_left <= 0):
                            raise
                        delay = _RETRY_DELAYS[min(_NETWORK_RETRIES - retries_left, len(_RETRY_DELAYS) - 1)]
                        retries_left -= 1
                        time.sleep(delay + random.uniform(0.0, 0.2))
            finally:
                if serial_ctx is not None:
                    serial_ctx.release()

        if msg.get_all('Set-Cookie'):
            with self._lock:
                self._jar.extract_cookies(_HeaderAdapter(msg), cookie_req)
                self._dirty = True

        decompressed = _decode_body(raw, msg.get('Content-Encoding', ''))
        lower_headers = {str(k).lower(): str(v) for k, v in msg.items()}
        return status, lower_headers, decompressed, msg

    def _send(self, method: str, url: str, *, params=None, form=None, data=None,
              timeout=15000, headers=None, max_redirects=None, fail_on_status_code=False,
              idempotent: bool = False) -> FastResponse:
        current_url = _merge_url_params(str(url), params)
        current_method = method.upper()
        req_headers = dict(headers or {})
        body: bytes | None = None
        if form is not None:
            pairs = list(form.items()) if isinstance(form, dict) else list(form)
            body = urllib.parse.urlencode([(str(k), '' if v is None else str(v)) for k, v in pairs]).encode('utf-8')
            if not any(k.lower() == 'content-type' for k in req_headers):
                req_headers['Content-Type'] = 'application/x-www-form-urlencoded'
        elif data is not None:
            if isinstance(data, bytes):
                body = data
            elif isinstance(data, str):
                body = data.encode('utf-8')
            else:
                body = json.dumps(data, ensure_ascii=False).encode('utf-8')
                if not any(k.lower() == 'content-type' for k in req_headers):
                    req_headers['Content-Type'] = 'application/json'

        timeout_sec = max(0.5, float(timeout or 15000) / 1000.0)
        redirect_limit = 20 if max_redirects is None else max(0, int(max_redirects))
        hops = 0
        rate_attempt = 0
        while True:
            status, resp_headers, content, _msg = self._single_hop(
                current_method, current_url, req_headers, body, timeout_sec, idempotent=idempotent
            )
            if status in (429, 503):
                self._note_host_rate_limit(urllib.parse.urlsplit(current_url).hostname or '')
            if status in (429, 503) and rate_attempt < self._max_rate_retries:
                retry_after = resp_headers.get('retry-after', '')
                try:
                    delay = max(0.0, min(10.0, float(retry_after)))
                except (TypeError, ValueError):
                    delay = self._retry_backoff * (2 ** rate_attempt) + random.uniform(0.0, 0.15)
                rate_attempt += 1
                if delay > 0:
                    time.sleep(delay)
                continue
            if status in _REDIRECT_CODES and hops < redirect_limit:
                location = resp_headers.get('location')
                if not location:
                    break
                next_url = urllib.parse.urljoin(current_url, location)
                next_parsed = urllib.parse.urlsplit(next_url)
                if next_parsed.scheme not in {'http', 'https'}:
                    break
                hops += 1
                prev_host = urllib.parse.urlsplit(current_url).netloc
                if next_parsed.netloc != prev_host:
                    # Drop cross-origin referer/origin/cookie overrides on redirect hops.
                    for hdr in list(req_headers):
                        if hdr.lower() in {'cookie', 'authorization'}:
                            req_headers.pop(hdr, None)
                if status in {301, 302, 303} and current_method != 'GET':
                    current_method = 'GET'
                    body = None
                    for hdr in list(req_headers):
                        if hdr.lower() in {'content-type', 'content-length'}:
                            req_headers.pop(hdr, None)
                current_url = next_url
                continue
            break

        if fail_on_status_code and status >= 400:
            if status in (429, 503):
                raise RateLimitedError(f'HTTP {status}')
            raise RuntimeError(f'HTTP {status}')
        return FastResponse(status, current_url, resp_headers, content)
