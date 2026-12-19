"""Shared Synology DSM 7.3+ session validation, bridge cookie, and CGI helpers.

Python 3.8+ compatible (Synology DSM 7.3 ships /usr/bin/python3 = 3.8; uses stdlib only).

Why not `/usr/syno/synoman/webman/authenticate.cgi`?
On DSM 7.3.2+, `authenticate.cgi` exits 7 (no output) for real browser desktop sessions
(`_SSID` / `id` / `did` / `stay_login` cookies) and exits 5 for `SYNO.API.Auth` sessions
when source IP differs from login IP. Instead, this module validates the browser's
forwarded `Cookie` header against DSM's own loopback webapi (`https://localhost:5001/webapi/entry.cgi`),
combines it with the DSM desktop username (`SYNO.SDS.Session`) and server-side `administrators`
group check, and mints a short-lived HttpOnly bridge cookie bound to the DSM session hash.
"""

import grp
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BACKEND_BASE = os.environ.get("GPHOTOS_BACKEND_URL", "http://127.0.0.1:8765").rstrip("/")
UI_PREFIX = "/webman/3rdparty/gphotos-migrator"
DEFAULT_SECRET_FILE = "/var/packages/gphotos-migrator/var/proxy.secret"
DEFAULT_BRIDGE_DIR = "/var/packages/gphotos-migrator/var/sessions"
DEFAULT_MOBILE_TOKENS_DIR = "/var/packages/gphotos-migrator/var/config/mobile_tokens"
DEFAULT_AUTH_LOG_FILE = "/var/packages/gphotos-migrator/var/proxy-auth.log"
AUTH_LOG_MAX_BYTES = 512 * 1024
DEFAULT_DSM_WEBAPI_URL = "https://localhost:5001/webapi/entry.cgi"
DEFAULT_DSM_WEBAPI_FALLBACK_URL = "http://127.0.0.1:5000/webapi/entry.cgi"
BRIDGE_COOKIE_NAME = "gphotos_dsm_bridge"
MOBILE_TOKEN_COOKIE_NAME = "gphotos_mobile_token"
DEFAULT_BRIDGE_TTL_SECONDS = 43200
MOBILE_TOKEN_COOKIE_MAX_AGE = 365 * 24 * 3600
DSM_USER_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")

# Lightweight auth-required DSM APIs tried in order before falling back to Initdata:
# 1. SYNO.Core.NormalUser (v1, get): ~200 B, returns authenticated user's own username when available
# 2. SYNO.Core.Desktop.Timeout (v1, get): ~100 B, proves valid DSM session without SynoToken
# 3. SYNO.Core.Desktop.Initdata (v1, get): verified live on DSM 7.3.2-86009 with real browser cookies
_WEBAPI_PROBES = (
    ("SYNO.Core.NormalUser", "1", "get"),
    ("SYNO.Core.Desktop.Timeout", "1", "get"),
    ("SYNO.Core.Desktop.Initdata", "1", "get"),
)

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
    }
)


def get_proxy_secret():
    env_secret = os.environ.get("GPHOTOS_PROXY_SECRET", "").strip()
    if env_secret:
        return env_secret
    secret_file = os.environ.get("GPHOTOS_PROXY_SECRET_FILE", DEFAULT_SECRET_FILE)
    try:
        if os.path.isfile(secret_file):
            with open(secret_file, "r", encoding="utf-8") as fh:
                return fh.read().strip()
    except OSError:
        pass
    return ""


def get_dsm_webapi_url():
    return os.environ.get("GPHOTOS_DSM_WEBAPI_URL", DEFAULT_DSM_WEBAPI_URL).strip()


def get_auth_log_file():
    return os.environ.get("GPHOTOS_AUTH_LOG_FILE", DEFAULT_AUTH_LOG_FILE).strip()


def get_bridge_dir():
    return os.environ.get("GPHOTOS_BRIDGE_DIR", DEFAULT_BRIDGE_DIR).strip()


def get_mobile_tokens_dir():
    return os.environ.get("GPHOTOS_MOBILE_TOKENS_DIR", DEFAULT_MOBILE_TOKENS_DIR).strip()


def get_bridge_ttl_seconds():
    raw = os.environ.get("GPHOTOS_BRIDGE_TTL_SECONDS", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_BRIDGE_TTL_SECONDS


def is_skip_auth_test_mode():
    return (
        os.environ.get("GPHOTOS_SKIP_DSM_AUTH") == "1"
        and os.environ.get("GPHOTOS_FORCE_WEBAPI_AUTH") != "1"
    )


def is_valid_dsm_username(username):
    return bool(username and DSM_USER_RE.match(username))


def is_dsm_admin(username):
    """Determine if the authenticated DSM user belongs to the Synology administrators group."""
    if is_skip_auth_test_mode():
        return os.environ.get("GPHOTOS_TEST_DSM_ADMIN", "1").strip() == "1"
    if not username or not DSM_USER_RE.match(username):
        return False
    # Optional test override for admin membership when exercising webapi auth outside a Synology NAS
    test_admins = os.environ.get("GPHOTOS_TEST_ADMIN_USERS", "").strip()
    if test_admins:
        allowed = {u.strip().lower() for u in test_admins.split(",") if u.strip()}
        return username.lower() in allowed
    try:
        admin_grp = grp.getgrnam("administrators")
        if username in admin_grp.gr_mem:
            return True
    except KeyError:
        pass
    return username == "admin"


def sanitize_header_part(value):
    s = str(value)
    if "\r" in s or "\n" in s or "\x00" in s:
        return None
    return s


def write_response(status, headers, body):
    out = sys.stdout.buffer
    out.write(("Status: %d\r\n" % int(status)).encode("ascii"))
    for k, v in headers:
        if k.lower() in HOP_BY_HOP_HEADERS:
            continue
        sk = sanitize_header_part(k)
        sv = sanitize_header_part(v)
        if sk is None or sv is None:
            continue
        out.write(("%s: %s\r\n" % (sk, sv)).encode("latin-1", errors="ignore"))
    out.write(("Content-Length: %d\r\n" % len(body)).encode("ascii"))
    out.write(b"\r\n")
    out.write(body)
    out.flush()


def parse_cookies(cookie_header):
    """Parse HTTP Cookie header into a {name: value} dict safely without rejecting DSM cookie names."""
    cookies = {}
    if not cookie_header:
        return cookies
    for part in cookie_header.split(";"):
        item = part.strip()
        if not item or "=" not in item:
            continue
        name, val = item.split("=", 1)
        name = name.strip()
        val = val.strip()
        if name:
            cookies[name] = val
    return cookies


def compute_dsm_session_fingerprint(cookie_header):
    """Compute a stable SHA-256 fingerprint of the active DSM session cookies.

    Binds the bridge cookie to the DSM `id` / `_SSID` session tokens so that logging out
    of DSM or switching DSM users invalidates any previously issued bridge cookie.
    """
    cookies = parse_cookies(cookie_header)
    id_val = cookies.get("id", "")
    ssid_val = cookies.get("_SSID", "")
    if id_val or ssid_val:
        material = "id=%s&_SSID=%s" % (id_val, ssid_val)
    else:
        filtered = sorted(
            (k, v)
            for k, v in cookies.items()
            if k not in (BRIDGE_COOKIE_NAME, MOBILE_TOKEN_COOKIE_NAME)
        )
        if not filtered:
            return ""
        material = "&".join("%s=%s" % (k, v) for k, v in filtered)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _loopback_ssl_context(url):
    """Build SSL context for DSM webapi probe.

    DSM's local loopback HTTPS listener (`https://localhost:5001` / `https://127.0.0.1:5001`)
    presents DSM's self-signed certificate by default, which is not signed by a public CA.
    Skip certificate verification strictly for loopback HTTPS URLs.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        return None
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return ssl._create_unverified_context()
    return ssl.create_default_context()


def _client_ip_headers():
    """Extract sanitized client IP forwarding headers for loopback webapi probes."""
    headers = {}
    xff = os.environ.get("HTTP_X_FORWARDED_FOR", "").strip()
    remote = os.environ.get("REMOTE_ADDR", "").strip()
    if xff:
        safe_xff = sanitize_header_part(xff)
        if safe_xff:
            headers["X-Forwarded-For"] = safe_xff
    elif remote:
        safe_remote = sanitize_header_part(remote)
        if safe_remote:
            headers["X-Forwarded-For"] = safe_remote
    if remote:
        safe_remote = sanitize_header_part(remote)
        if safe_remote:
            headers["X-Real-IP"] = safe_remote
    return headers


def _extract_server_user(payload):
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    for key in ("username", "user", "account"):
        cand = data.get(key)
        if isinstance(cand, str) and is_valid_dsm_username(cand.strip()):
            return cand.strip()
    session_obj = data.get("Session")
    if isinstance(session_obj, dict):
        for key in ("user", "username", "account"):
            cand = session_obj.get(key)
            if isinstance(cand, str) and is_valid_dsm_username(cand.strip()):
                return cand.strip()
    return None


def _run_webapi_probe(
    opener,
    base_url,
    api_name,
    version,
    method,
    forward_cookie,
    clean_token,
    extra_headers,
    via_fallback=False,
):
    """Execute a single DSM webapi probe and return `(outcome, server_user, probe_diag)`.

    `outcome` is one of: `"ok"`, `"dsm_error"`, `"http_error"`, `"conn_error"`.
    Never records cookie or token values in `probe_diag`.
    """
    params = {"api": api_name, "version": version, "method": method}
    if clean_token:
        params["SynoToken"] = clean_token
    qs = urllib.parse.urlencode(params)
    sep = "&" if "?" in base_url else "?"
    url = base_url + sep + qs
    req_headers = {
        "Cookie": forward_cookie,
        "Accept": "application/json",
    }
    if extra_headers:
        req_headers.update(extra_headers)
    if clean_token:
        req_headers["X-SYNO-TOKEN"] = clean_token

    probe_diag = {
        "api": api_name,
        "http_status": None,
        "dsm_success": None,
        "dsm_error_code": None,
        "server_user_found": False,
        "syno_token_sent": bool(clean_token),
        "via_fallback_url": bool(via_fallback),
        "exc": None,
    }
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with opener.open(req, timeout=8) as resp:
            probe_diag["http_status"] = int(resp.status)
            if resp.status != 200:
                return "http_error", None, probe_diag
            raw = resp.read(2 * 1024 * 1024)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as err:
        probe_diag["http_status"] = int(err.code)
        probe_diag["exc"] = "HTTPError:%d" % int(err.code)
        try:
            err_raw = err.read(64 * 1024) if err.fp else b""
            err_payload = json.loads(err_raw.decode("utf-8", errors="replace"))
            if isinstance(err_payload, dict):
                err_obj = err_payload.get("error")
                if isinstance(err_obj, dict) and err_obj.get("code") is not None:
                    probe_diag["dsm_error_code"] = err_obj.get("code")
        except Exception:
            pass
        return "http_error", None, probe_diag
    except (urllib.error.URLError, OSError) as err:
        probe_diag["exc"] = type(err).__name__
        return "conn_error", None, probe_diag
    except Exception as err:
        probe_diag["exc"] = type(err).__name__
        return "http_error", None, probe_diag

    if isinstance(payload, dict) and payload.get("success") is True:
        server_user = _extract_server_user(payload)
        probe_diag["dsm_success"] = True
        probe_diag["server_user_found"] = bool(server_user)
        return "ok", server_user, probe_diag

    probe_diag["dsm_success"] = False
    if isinstance(payload, dict):
        err_obj = payload.get("error")
        if isinstance(err_obj, dict) and err_obj.get("code") is not None:
            probe_diag["dsm_error_code"] = err_obj.get("code")
    return "dsm_error", None, probe_diag


def validate_dsm_session_via_webapi(cookie_header, syno_token=None, diagnostics=None):
    """Validate browser DSM session cookies against DSM's local webapi.

    Returns `(is_valid: bool, server_username: str | None)`.
    When `syno_token` is supplied (from `SYNO.SDS.Session.SynoToken`), it is sent as
    both `SynoToken` query param and `X-SYNO-TOKEN` header so DSM's `Initdata` returns
    the full `Session.user` identity even for foreign-IP sessions.
    Resiliently falls through per-probe HTTP/DSM errors to `Initdata`, retries `Initdata`
    cookie-only if a stale `SynoToken` was rejected, and falls back to loopback HTTP:5000
    only on connection errors when using the default URL.
    Fails closed on missing cookies, HTTP/network errors, or DSM auth error codes.
    """
    diag = diagnostics if diagnostics is not None else {}
    probes_log = diag.setdefault("webapi_probes", [])

    if not cookie_header or not cookie_header.strip():
        diag["no_dsm_cookies"] = True
        return False, None

    # Strip our own cookies before forwarding to DSM webapi
    cookies = parse_cookies(cookie_header)
    diag["cookie_names"] = sorted(cookies.keys())
    dsm_pairs = [
        "%s=%s" % (k, v)
        for k, v in cookies.items()
        if k not in (BRIDGE_COOKIE_NAME, MOBILE_TOKEN_COOKIE_NAME)
    ]
    if not dsm_pairs:
        diag["no_dsm_cookies"] = True
        return False, None
    forward_cookie = "; ".join(dsm_pairs)

    clean_token = None
    if syno_token:
        tok = sanitize_header_part(str(syno_token).strip())
        if tok:
            clean_token = tok

    base_url = get_dsm_webapi_url()
    ssl_ctx = _loopback_ssl_context(base_url)
    # Bypass any ambient HTTP_PROXY so loopback DSM webapi calls stay strictly local
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl_ctx) if ssl_ctx is not None else urllib.request.HTTPSHandler(),
    )
    ip_headers = _client_ip_headers()
    saw_non_conn_response = False
    all_conn_errors = True

    for api_name, version, method in _WEBAPI_PROBES:
        outcome, server_user, probe_rec = _run_webapi_probe(
            opener,
            base_url,
            api_name,
            version,
            method,
            forward_cookie,
            clean_token,
            ip_headers,
            via_fallback=False,
        )
        probes_log.append(probe_rec)
        if outcome == "ok":
            return True, server_user
        if outcome != "conn_error":
            saw_non_conn_response = True
            all_conn_errors = False
        # Any DSM/HTTP error from a non-final probe (including 119 or HTTP 403 on
        # NormalUser/Timeout due to loopback/QuickConnect binding) falls through to the
        # next probe; only failing ALL probes (including Initdata) fails closed.
        continue

    # If a SynoToken was sent and DSM rejected all probes (e.g. stale or QuickConnect-rotated
    # SynoToken), retry Initdata once cookie-only before failing closed.
    if clean_token and saw_non_conn_response:
        outcome, server_user, probe_rec = _run_webapi_probe(
            opener,
            base_url,
            "SYNO.Core.Desktop.Initdata",
            "1",
            "get",
            forward_cookie,
            None,
            ip_headers,
            via_fallback=False,
        )
        probes_log.append(probe_rec)
        if outcome == "ok":
            return True, server_user

    # If the default HTTPS:5001 loopback URL was completely unreachable (e.g. HTTP-only DSM),
    # try loopback HTTP:5000 once with Initdata.
    if (
        all_conn_errors
        and not os.environ.get("GPHOTOS_DSM_WEBAPI_URL", "").strip()
        and base_url == DEFAULT_DSM_WEBAPI_URL
    ):
        http_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        outcome, server_user, probe_rec = _run_webapi_probe(
            http_opener,
            DEFAULT_DSM_WEBAPI_FALLBACK_URL,
            "SYNO.Core.Desktop.Initdata",
            "1",
            "get",
            forward_cookie,
            clean_token,
            ip_headers,
            via_fallback=True,
        )
        probes_log.append(probe_rec)
        if outcome == "ok":
            return True, server_user

    return False, None


def format_probe_summary(diagnostics):
    """Build a short, secret-free diagnostic summary safe for 403 responses and UI toasts."""
    if not isinstance(diagnostics, dict):
        return ""
    parts = []
    bridge_status = diagnostics.get("bridge_status", "")
    if bridge_status and bridge_status not in ("absent", "ok"):
        parts.append("bridge=%s" % bridge_status)
    if diagnostics.get("no_dsm_cookies"):
        parts.append("no_dsm_cookies")
    probes = diagnostics.get("webapi_probes") or []
    if probes:
        probe_strs = []
        for p in probes:
            short_api = str(p.get("api", "?")).split(".")[-1]
            if p.get("dsm_success") is True:
                tag = "ok"
            elif p.get("dsm_error_code") is not None:
                tag = str(p.get("dsm_error_code"))
            elif p.get("http_status") is not None and p.get("http_status") != 200:
                tag = "http%s" % p.get("http_status")
            elif p.get("exc"):
                tag = str(p.get("exc"))
            else:
                tag = "fail"
            if not p.get("syno_token_sent") and short_api == "Initdata":
                short_api = "Initdata(no-tok)"
            probe_strs.append("%s=%s" % (short_api, tag))
        parts.append("probes: " + ", ".join(probe_strs))
    return "; ".join(parts)


def log_auth_failure(auth_err, diagnostics, target_path="", method=""):
    """Append a structured, secret-free JSONL record for every proxy auth failure.

    Never logs cookie values, SynoToken values, or mobile token values.
    Best-effort: never raises or breaks CGI execution.
    """
    try:
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        proto = "https" if os.environ.get("HTTPS", "").lower() in ("on", "1", "true") else "http"
        if os.environ.get("SERVER_PORT") == "5001":
            proto = "https"
        if os.environ.get("HTTP_X_FORWARDED_PROTO", "").lower() == "https":
            proto = "https"
        safe_path = str(target_path or "").split("?", 1)[0][:128]
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "auth_err": str(auth_err or "unknown"),
            "method": str(method or os.environ.get("REQUEST_METHOD", "")),
            "path": safe_path,
            "host": os.environ.get("HTTP_HOST", ""),
            "remote_addr": os.environ.get("REMOTE_ADDR", ""),
            "has_xff": bool(os.environ.get("HTTP_X_FORWARDED_FOR", "").strip()),
            "proto": proto,
            "server_port": os.environ.get("SERVER_PORT", ""),
            "cookie_names": list(diag.get("cookie_names") or []),
            "paths_tried": list(diag.get("paths_tried") or []),
            "bridge_status": diag.get("bridge_status", ""),
            "syno_token_source": diag.get("syno_token_source", "none"),
            "user_hint_source": diag.get("user_hint_source", "none"),
            "has_user_hint": bool(diag.get("has_user_hint")),
            "webapi_probes": list(diag.get("webapi_probes") or []),
        }
        line = json.dumps(record, separators=(",", ":"))
        log_path = get_auth_log_file()
        if log_path:
            log_dir = os.path.dirname(log_path)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            try:
                if os.path.isfile(log_path) and os.path.getsize(log_path) > AUTH_LOG_MAX_BYTES:
                    with open(log_path, "r", encoding="utf-8", errors="replace") as rf:
                        tail_lines = rf.readlines()[-200:]
                    with open(log_path, "w", encoding="utf-8") as wf:
                        wf.writelines(tail_lines)
            except OSError:
                pass
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        try:
            sys.stderr.write("[gphotos-proxy-auth] " + line + "\n")
            sys.stderr.flush()
        except Exception:
            pass
    except Exception:
        pass


def _bridge_file_path(token):
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return os.path.join(get_bridge_dir(), token_hash + ".json")


def _prune_expired_bridges(bridge_dir, now):
    try:
        entries = os.listdir(bridge_dir)
    except OSError:
        return
    # Opportunistic bounded cleanup so expired bridge files never accumulate
    for name in entries[:64]:
        if not name.endswith(".json"):
            continue
        path = os.path.join(bridge_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                rec = json.load(fh)
            if float(rec.get("expires_at", 0)) <= now:
                os.unlink(path)
        except Exception:
            try:
                os.unlink(path)
            except OSError:
                pass


def build_bridge_cookie_header(token, is_https):
    """Build a Set-Cookie header value for an existing or newly minted bridge token."""
    attrs = [
        "%s=%s" % (BRIDGE_COOKIE_NAME, token),
        "Path=%s/" % UI_PREFIX,
        "HttpOnly",
        "SameSite=Lax",
        "Max-Age=%d" % get_bridge_ttl_seconds(),
    ]
    if is_https:
        attrs.append("Secure")
    return "; ".join(attrs)


def load_valid_bridge_with_refresh(cookie_header, is_https=False, diagnostics=None):
    """Validate bridge cookie and emit a refreshed Set-Cookie when < 50% TTL remains.

    Returns `(username, is_admin, refreshed_set_cookie_or_None)` or `None`.
    """
    diag = diagnostics if diagnostics is not None else {}
    cookies = parse_cookies(cookie_header)
    token = cookies.get(BRIDGE_COOKIE_NAME, "").strip()
    if not token:
        diag["bridge_status"] = "absent"
        return None
    if len(token) < 32:
        diag["bridge_status"] = "invalid_len"
        return None

    current_fp = compute_dsm_session_fingerprint(cookie_header)
    if not current_fp:
        diag["bridge_status"] = "no_dsm_fp"
        return None

    path = _bridge_file_path(token)
    if not os.path.isfile(path):
        diag["bridge_status"] = "not_found"
        return None

    try:
        with open(path, "r", encoding="utf-8") as fh:
            rec = json.load(fh)
    except Exception:
        diag["bridge_status"] = "parse_error"
        return None

    now = time.time()
    expires_at = float(rec.get("expires_at", 0))
    stored_fp = str(rec.get("dsm_fp", ""))
    username = str(rec.get("username", "")).strip()

    if expires_at <= now:
        diag["bridge_status"] = "expired"
        try:
            os.unlink(path)
        except OSError:
            pass
        return None

    if not stored_fp or not hmac.compare_digest(stored_fp, current_fp):
        diag["bridge_status"] = "fp_mismatch"
        try:
            os.unlink(path)
        except OSError:
            pass
        return None

    if not is_valid_dsm_username(username) or not is_dsm_admin(username):
        diag["bridge_status"] = "not_admin"
        try:
            os.unlink(path)
        except OSError:
            pass
        return None

    # Sliding TTL: if less than half the TTL remains, extend expires_at on disk
    # AND re-issue the browser Set-Cookie with a reset Max-Age so the browser
    # never deletes an active dashboard's bridge cookie.
    refreshed_cookie = None
    ttl = get_bridge_ttl_seconds()
    if (expires_at - now) < (ttl / 2.0):
        try:
            rec["expires_at"] = now + ttl
            tmp_path = path + ".tmp.%d" % os.getpid()
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out_fh:
                json.dump(rec, out_fh)
            os.replace(tmp_path, path)
            refreshed_cookie = build_bridge_cookie_header(token, is_https)
        except Exception:
            pass

    diag["bridge_status"] = "ok"
    return username, True, refreshed_cookie


def load_valid_bridge(cookie_header):
    """Return `(username, is_admin)` if a valid, unexpired, DSM-session-bound bridge cookie exists."""
    res = load_valid_bridge_with_refresh(cookie_header, is_https=False)
    if res is None:
        return None
    return res[0], res[1]


def mint_bridge_cookie(username, dsm_fp, is_https):
    """Persist a server-side bridge session bound to `dsm_fp` and return a Set-Cookie header value."""
    bridge_dir = get_bridge_dir()
    os.makedirs(bridge_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(bridge_dir, 0o700)
    except OSError:
        pass

    now = time.time()
    _prune_expired_bridges(bridge_dir, now)

    token = secrets.token_hex(32)
    path = _bridge_file_path(token)
    tmp_path = path + ".tmp.%d" % os.getpid()
    record = {
        "username": username,
        "is_admin": True,
        "dsm_fp": dsm_fp,
        "created_at": now,
        "expires_at": now + get_bridge_ttl_seconds(),
    }
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.replace(tmp_path, path)

    return build_bridge_cookie_header(token, is_https)


def _mobile_token_file_path(raw_token):
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    return os.path.join(get_mobile_tokens_dir(), token_hash + ".json")


def build_mobile_token_cookie(raw_token, is_https):
    attrs = [
        "%s=%s" % (MOBILE_TOKEN_COOKIE_NAME, raw_token),
        "Path=%s/" % UI_PREFIX,
        "HttpOnly",
        "SameSite=Lax",
        "Max-Age=%d" % MOBILE_TOKEN_COOKIE_MAX_AGE,
    ]
    if is_https:
        attrs.append("Secure")
    return "; ".join(attrs)


def validate_mobile_token(raw_token):
    """Validate a personal revocable mobile access token.

    Returns `username` (str) if the token exists on disk, is valid, and belongs to an
    active DSM administrator; otherwise returns `None` (fail closed).
    """
    if not raw_token:
        return None
    tok = str(raw_token).strip()
    if len(tok) < 32 or sanitize_header_part(tok) is None:
        return None

    path = _mobile_token_file_path(tok)
    if not os.path.isfile(path):
        return None

    try:
        with open(path, "r", encoding="utf-8") as fh:
            rec = json.load(fh)
    except Exception:
        return None

    username = str(rec.get("username", "")).strip()
    if not is_valid_dsm_username(username) or not is_dsm_admin(username):
        return None

    # Best-effort throttled last_used_at update (at most once every 5 minutes)
    now = time.time()
    last_touch = float(rec.get("last_used_epoch", 0) or 0)
    if (now - last_touch) >= 300:
        try:
            rec["last_used_epoch"] = now
            rec["last_used_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
            tmp_path = path + ".tmp.%d" % os.getpid()
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out_fh:
                json.dump(rec, out_fh)
            os.replace(tmp_path, path)
        except Exception:
            pass

    return username


def authenticate_proxy_request(
    desktop_dsm_user,
    is_https,
    syno_token=None,
    mobile_token=None,
    syno_token_source="none",
    user_hint_source="none",
    target_path="",
    method="",
    diagnostics=None,
):
    """Authenticate a `proxy.cgi` request.

    Returns `(username, is_admin, set_cookie_header_or_None, error_code_or_None)`.
    `error_code` is one of: `None`, `"invalid_session"`, `"missing_user"`, `"user_mismatch"`,
    `"invalid_mobile_token"`, `"not_admin"`.
    """
    diag = diagnostics if diagnostics is not None else {}
    paths_tried = diag.setdefault("paths_tried", [])
    diag["syno_token_source"] = syno_token_source if syno_token else "none"
    diag["user_hint_source"] = user_hint_source if (desktop_dsm_user or "").strip() else "none"
    diag["has_user_hint"] = bool((desktop_dsm_user or "").strip())

    def _fail(err_code):
        log_auth_failure(err_code, diag, target_path=target_path, method=method)
        return None, False, None, err_code

    if is_skip_auth_test_mode():
        user = os.environ.get("GPHOTOS_TEST_DSM_USER", "admin").strip()
        if not is_valid_dsm_username(user):
            return _fail("invalid_session")
        return user, is_dsm_admin(user), None, None

    hint_user = (desktop_dsm_user or "").strip()
    cookie_header = os.environ.get("HTTP_COOKIE", "")
    cookies = parse_cookies(cookie_header)
    diag["cookie_names"] = sorted(cookies.keys())

    # 1. Explicit personal mobile access link (?token=...) — opt-in per-user revocable token
    if mobile_token:
        paths_tried.append("mobile_query")
        tok_user = validate_mobile_token(mobile_token)
        if not tok_user:
            return _fail("invalid_mobile_token")
        if hint_user and tok_user.lower() != hint_user.lower():
            return _fail("user_mismatch")
        return tok_user, True, build_mobile_token_cookie(mobile_token.strip(), is_https), None

    # 2. Existing HttpOnly personal mobile token cookie (re-validated against disk on every request
    #    so revoking a token immediately invalidates active phone sessions)
    cookie_mobile_tok = cookies.get(MOBILE_TOKEN_COOKIE_NAME, "").strip()
    if cookie_mobile_tok:
        paths_tried.append("mobile_cookie")
        tok_user = validate_mobile_token(cookie_mobile_tok)
        if tok_user:
            if hint_user and tok_user.lower() != hint_user.lower():
                return _fail("user_mismatch")
            return tok_user, True, None, None

    # 3. Standard DSM session bridge cookie (with sliding Set-Cookie renewal)
    paths_tried.append("bridge_cookie")
    bridge = load_valid_bridge_with_refresh(cookie_header, is_https=is_https, diagnostics=diag)
    if bridge is not None:
        username, admin_flag, refreshed_cookie = bridge
        if hint_user and username.lower() != hint_user.lower():
            return _fail("user_mismatch")
        return username, admin_flag, refreshed_cookie, None

    # 4. Strict DSM webapi session validation
    paths_tried.append("webapi_probe")
    valid_session, server_user = validate_dsm_session_via_webapi(
        cookie_header, syno_token=syno_token, diagnostics=diag
    )
    if not valid_session:
        return _fail("invalid_session")

    if server_user and hint_user and server_user.lower() != hint_user.lower():
        return _fail("user_mismatch")

    candidate_user = server_user or hint_user
    if not is_valid_dsm_username(candidate_user):
        return _fail("missing_user")

    if not is_dsm_admin(candidate_user):
        return _fail("not_admin")

    dsm_fp = compute_dsm_session_fingerprint(cookie_header)
    set_cookie = mint_bridge_cookie(candidate_user, dsm_fp, is_https) if dsm_fp else None
    return candidate_user, True, set_cookie, None


def authenticate_oauth_callback():
    """Authenticate an `oauth_callback.cgi` top-level navigation.

    Returns `(authenticated: bool, username: str | None, is_admin: bool)`.
    - If a valid bridge cookie is present -> `(True, username, is_admin)`.
    - Otherwise validates the DSM session via webapi -> `(True, server_user_or_None, is_admin_if_user)`.
      When `username` is None, the backend resolves the initiating user from server-side OAuth state.
    - Invalid/expired DSM session -> `(False, None, False)`.
    """
    if is_skip_auth_test_mode():
        user = os.environ.get("GPHOTOS_TEST_DSM_USER", "admin").strip()
        if not is_valid_dsm_username(user):
            return False, None, False
        return True, user, is_dsm_admin(user)

    diag = {"paths_tried": []}
    cookie_header = os.environ.get("HTTP_COOKIE", "")
    diag["cookie_names"] = sorted(parse_cookies(cookie_header).keys())
    diag["paths_tried"].append("bridge_cookie")
    bridge = load_valid_bridge_with_refresh(cookie_header, is_https=False, diagnostics=diag)
    if bridge is not None:
        username, admin_flag, _ = bridge
        return True, username, admin_flag

    diag["paths_tried"].append("webapi_probe")
    valid_session, server_user = validate_dsm_session_via_webapi(
        cookie_header, diagnostics=diag
    )
    if not valid_session:
        log_auth_failure("invalid_session", diag, target_path="/oauth_callback.cgi", method="GET")
        return False, None, False

    if server_user and is_valid_dsm_username(server_user):
        return True, server_user, is_dsm_admin(server_user)
    return True, None, False
