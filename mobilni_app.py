import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from flask import Blueprint, Response, jsonify, redirect, request, send_file, send_from_directory, session

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

mobilni_app_bp = Blueprint("mobilni_app", __name__)

# Jednorázový nákup = role BT (BETA_TESTER). Odebráním role přístup okamžitě končí.
ALLOWED_MOBILE_ROLES = {"BT", "BETA_TESTER", "DEV", "DEVELOPER", "SA", "SUPERADMIN", "ADMIN", "SM"}
# Správci a vývojáři: bez limitu zařízení, vidí i starší „vlastní“ linky v kořeni mobilni_linky/
PRIVILEGED_ROLES = {"DEV", "DEVELOPER", "SA", "SUPERADMIN", "ADMIN", "SM"}
ADMIN_API_ROLES = {"SA", "SUPERADMIN", "ADMIN", "SM"}


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except Exception:
        return default


MAX_DEVICES = _env_int("MOBILNI_MAX_DEVICES", 3)            # kolik zařízení smí mít jeden kupující
DOWNLOAD_LIMIT_PER_HOUR = _env_int("MOBILNI_DL_PER_HOUR", 1500)  # zvuky na uživatele
LINES_LIMIT_PER_HOUR = _env_int("MOBILNI_LINES_PER_HOUR", 600)   # seznam/detail linek na uživatele
PROTECT_STATIC_ZVUKY = os.environ.get("MOBILNI_PROTECT_STATIC_ZVUKY", "1") != "0"

_deps = {
    "get_cached_session_user": None,
    "get_setting": None,
    "is_admin_bypass_active": lambda: False,
    "admin_bypass_bar": "",
    "render_error_page": None,
    "on_anomaly": None,
    # volitelné (viz init_mobilni_app):
    "invalidate_session_cache": None,   # callable(user_id=...) – okamžité zrušení cache session
    "get_session_user_fresh": None,     # callable(flask_session) -> čerstvý user z DB (jinak se session bez tokenu nepoužije)
    "get_client_ip": None,              # callable() -> IP klienta
}

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_ACTIVITY_DB = os.path.join(_BASE_DIR, "mobilni_activity.db")
_ERRORS_DB = os.path.join(_BASE_DIR, "mobilni_errors.db")
_ACTIVITY_LAST_WRITE = {}
_ANOMALY_EVENTS = []
_ANOMALY_LAST_REPORT = 0.0
_ANOMALY_KIND_LAST = {}
_CLIENT_LOG_TIMES = {}


def _prague_now_str():
    try:
        if ZoneInfo is not None:
            return datetime.now(ZoneInfo("Europe/Prague")).strftime("%d.%m.%Y %H:%M:%S")
    except Exception:
        pass
    return datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M:%S")


def _activity_conn():
    conn = sqlite3.connect(_ACTIVITY_DB, timeout=5)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mobile_activity ("
        "user_key TEXT PRIMARY KEY, nick TEXT, last_seen TEXT)"
    )
    return conn


def _record_mobile_activity(user):
    if not user:
        return
    keys = []
    for field in ("discord_id", "id", "app_id"):
        value = user.get(field)
        if value is not None and str(value).strip() != "":
            keys.append(str(value).strip())
    if not keys:
        return
    now_ts = time.time()
    throttle_key = keys[0]
    if now_ts - _ACTIVITY_LAST_WRITE.get(throttle_key, 0) < 60:
        return
    _ACTIVITY_LAST_WRITE[throttle_key] = now_ts
    nick = str(user.get("nick") or user.get("email") or "")
    seen = _prague_now_str()
    try:
        conn = _activity_conn()
        try:
            for key in keys:
                conn.execute(
                    "INSERT INTO mobile_activity(user_key, nick, last_seen) VALUES(?,?,?) "
                    "ON CONFLICT(user_key) DO UPDATE SET nick=excluded.nick, last_seen=excluded.last_seen",
                    (key, nick, seen),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def get_mobile_activity_map():
    """Vrátí {user_key(str): last_seen} pro všechny zaznamenané uživatele."""
    result = {}
    try:
        conn = _activity_conn()
        try:
            for key, last_seen in conn.execute("SELECT user_key, last_seen FROM mobile_activity"):
                if key:
                    result[str(key)] = last_seen
        finally:
            conn.close()
    except Exception:
        pass
    return result


def get_mobile_last_active(user):
    if not user:
        return None
    activity = get_mobile_activity_map()
    for field in ("discord_id", "id", "app_id"):
        value = user.get(field)
        if value is not None and str(value) in activity:
            return activity[str(value)]
    return None


def _call_on_anomaly(kind, detail):
    callback = _deps.get("on_anomaly")
    if callback:
        try:
            callback(kind, detail)
        except Exception:
            pass


def note_mobile_anomaly(kind, detail=""):
    """Okamžité hlášení anomálie (throttle 900 s na kind), volané např. z e-mail auth."""
    global _ANOMALY_LAST_REPORT
    now = time.time()
    if now - _ANOMALY_KIND_LAST.get(kind, 0) < 900:
        return
    _ANOMALY_KIND_LAST[kind] = now
    _call_on_anomaly(kind, detail)


def _track_anomaly(kind):
    global _ANOMALY_LAST_REPORT
    now = time.time()
    cutoff = now - 300
    while _ANOMALY_EVENTS and _ANOMALY_EVENTS[0][0] < cutoff:
        _ANOMALY_EVENTS.pop(0)
    _ANOMALY_EVENTS.append((now, kind))
    counts = {}
    for _, k in _ANOMALY_EVENTS:
        counts[k] = counts.get(k, 0) + 1
    triggered = counts.get(kind, 0) >= 30 or len(_ANOMALY_EVENTS) >= 60
    if triggered and now - _ANOMALY_LAST_REPORT >= 900:
        _ANOMALY_LAST_REPORT = now
        _ANOMALY_KIND_LAST[kind] = now
        detail = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        _call_on_anomaly(kind, f"Počet za 5 min: {detail} (celkem {len(_ANOMALY_EVENTS)})")


# ───────────────────────── identita, role, odebrání přístupu ─────────────────────────
def _role_tokens(user):
    return {
        r.strip().upper()
        for r in re.split(r"[,;\s]+", str((user or {}).get("role") or ""))
        if r.strip()
    }


def _user_keys(user):
    keys = []
    for field in ("id", "discord_id", "app_id"):
        v = (user or {}).get(field)
        if v is not None and str(v).strip() not in ("", "None"):
            keys.append(str(v).strip())
    em = str((user or {}).get("email") or "").strip().lower()
    if em:
        keys.append(em)
    return keys


def _primary_key(user):
    user = user or {}
    for field in ("id", "discord_id", "email", "nick"):
        v = user.get(field)
        if v is not None and str(v).strip() not in ("", "None"):
            return str(v).strip().lower() if field == "email" else str(v).strip()
    return ""


def _app_key_for(user):
    """Kanonický identifikátor pro sdílené statistiky (stejné pořadí jako _get_user_app_keys v main.py)."""
    raw_did = str((user or {}).get("discord_id") or "").strip()
    if raw_did and raw_did not in ("None", "čeká na odpověd"):
        return raw_did
    uid = (user or {}).get("id")
    if uid is not None and str(uid).strip() not in ("", "999999"):
        return f"email-{uid}"
    if (user or {}).get("email"):
        return f"email-{str(user.get('email')).strip().lower()}"
    return ""


_REVOKED = {}
_REVOKE_TTL = 600  # s – po této době už musí platit čerstvá role z hlavní DB/cache


def revoke_mobile_access(*keys, user_id=None):
    """Okamžitě zablokuje mobilní aplikaci pro uživatele (id / discord_id / e-mail).
    Volej z místa, kde odebíráš roli BT (admin panel). Po _REVOKE_TTL sekundách rozhoduje už jen role."""
    now = time.time()
    all_keys = [k for k in keys if k is not None] + ([user_id] if user_id is not None else [])
    for k in all_keys:
        k = str(k).strip().lower()
        if k:
            _REVOKED[k] = now
    fn = _deps.get("invalidate_session_cache")
    if fn and user_id is not None:
        try:
            fn(user_id=user_id)
        except Exception:
            pass


def clear_mobile_revocation(*keys):
    for k in keys:
        _REVOKED.pop(str(k).strip().lower(), None)


def _is_revoked(user):
    if not _REVOKED:
        return False
    now = time.time()
    for k in [k for k, t in _REVOKED.items() if now - t > _REVOKE_TTL]:
        _REVOKED.pop(k, None)
    return any(k.lower() in _REVOKED for k in _user_keys(user))


# ───────────────────────── rate limit (v paměti) ─────────────────────────
_RATE = {}
_RATE_LOCK = threading.Lock()


def _rate_hit(key, limit, window):
    """True = povoleno. False = překročen limit."""
    now = time.time()
    with _RATE_LOCK:
        lst = [t for t in _RATE.get(key, ()) if now - t < window]
        if len(lst) >= limit:
            _RATE[key] = lst
            return False
        lst.append(now)
        _RATE[key] = lst
        if len(_RATE) > 5000:
            for k in [k for k, v in _RATE.items() if not v or now - v[-1] > 3600]:
                _RATE.pop(k, None)
    return True


def _client_ip():
    fn = _deps.get("get_client_ip")
    if fn:
        try:
            return str(fn() or "")
        except Exception:
            pass
    cf = request.headers.get("CF-Connecting-IP")
    if cf:
        return cf.strip()
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr or ""


# ───────────────────────── zařízení (limit pro kupující) ─────────────────────────
_DEVICES_DB = os.path.join(_BASE_DIR, "mobilni_devices.db")
_DEV_COOKIE = "ois_dev"
_DEV_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_DEV_OK_CACHE = {}


def _devices_conn():
    conn = sqlite3.connect(_DEVICES_DB, timeout=5)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mobile_devices ("
        "user_key TEXT NOT NULL, device_id TEXT NOT NULL, label TEXT, "
        "first_seen TEXT, last_seen TEXT, PRIMARY KEY(user_key, device_id))"
    )
    return conn


def _device_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


def _request_device_token():
    c = request.cookies.get(_DEV_COOKIE) or ""
    return c if _DEV_RE.match(c) else ""


def _device_exempt(user):
    return bool(_role_tokens(user) & PRIVILEGED_ROLES)


def _device_label():
    ua = request.headers.get("User-Agent") or ""
    low = ua.lower()
    if "iphone" in low:
        base = "iPhone"
    elif "ipad" in low:
        base = "iPad"
    elif "android" in low:
        m = re.search(r"Android [\d.]+; ([^;)]+)", ua)
        base = (m.group(1).strip()[:40] if m else "Android")
    else:
        base = "Zařízení"
    if "edg" in low:
        br = "Edge"
    elif "firefox" in low:
        br = "Firefox"
    elif "chrome" in low or "crios" in low:
        br = "Chrome"
    elif "safari" in low:
        br = "Safari"
    else:
        br = ""
    return f"{base} · {br}" if br else base


def _device_check(user, register=False):
    """Vrací (stav, nový_token). Stav: ok | limit | unregistered. Při chybě DB neblokuje (fail-open)."""
    if _deps["is_admin_bypass_active"]() or _device_exempt(user):
        return "ok", None
    ukey = _primary_key(user)
    if not ukey:
        return "ok", None
    token = _request_device_token()
    new_token = None
    if not token and register:
        token = secrets.token_urlsafe(24)
        new_token = token
    if not token:
        return "unregistered", None
    dh = _device_hash(token)
    now = time.time()
    if not new_token and now - _DEV_OK_CACHE.get((ukey, dh), 0) < 60:
        return "ok", None
    try:
        conn = _devices_conn()
        try:
            stamp = _prague_now_str()
            row = conn.execute(
                "SELECT 1 FROM mobile_devices WHERE user_key=? AND device_id=?", (ukey, dh)
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE mobile_devices SET last_seen=? WHERE user_key=? AND device_id=?", (stamp, ukey, dh)
                )
                conn.commit()
                _DEV_OK_CACHE[(ukey, dh)] = now
                return "ok", None
            if not register:
                return "unregistered", None
            n = conn.execute("SELECT COUNT(*) FROM mobile_devices WHERE user_key=?", (ukey,)).fetchone()[0]
            if n >= MAX_DEVICES:
                return "limit", None
            conn.execute(
                "INSERT INTO mobile_devices(user_key, device_id, label, first_seen, last_seen) VALUES(?,?,?,?,?)",
                (ukey, dh, _device_label(), stamp, stamp),
            )
            conn.commit()
            _DEV_OK_CACHE[(ukey, dh)] = now
            return "ok", new_token
        finally:
            conn.close()
    except Exception as ex:
        print(f"[MOBILNI DEVICES ERROR] {ex}", flush=True)
        return "ok", None


def _devices_public(user):
    ukey = _primary_key(user)
    token = _request_device_token()
    cur = _device_hash(token) if token else ""
    out = []
    try:
        conn = _devices_conn()
        try:
            for dev_id, label, first_seen, last_seen in conn.execute(
                "SELECT device_id, label, first_seen, last_seen FROM mobile_devices WHERE user_key=? ORDER BY last_seen DESC",
                (ukey,),
            ):
                out.append({"id": dev_id, "label": label or "Zařízení", "first_seen": first_seen,
                            "last_seen": last_seen, "current": dev_id == cur})
        finally:
            conn.close()
    except Exception:
        pass
    return out


def remove_mobile_device(user_key, device_id=None):
    """Odebere jedno zařízení (nebo všechna, když device_id=None). Použitelné i z admin panelu."""
    user_key = str(user_key)
    try:
        conn = _devices_conn()
        try:
            if device_id:
                conn.execute("DELETE FROM mobile_devices WHERE user_key=? AND device_id=?", (user_key, device_id))
            else:
                conn.execute("DELETE FROM mobile_devices WHERE user_key=?", (user_key,))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        return False
    for k in [k for k in _DEV_OK_CACHE if k[0] == user_key and (not device_id or k[1] == device_id)]:
        _DEV_OK_CACHE.pop(k, None)
    return True


@mobilni_app_bp.after_request
def _mobile_security_headers(resp):
    try:
        path = request.path or ""
        if path.endswith("/sw.js") or path.endswith("manifest.webmanifest") or "/icon-" in path:
            return resp
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        if path.startswith("/api/mobilni/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "media-src 'self'; font-src 'self' data:; connect-src 'self'; "
            "manifest-src 'self'; worker-src 'self'; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'none'",
        )
    except Exception:
        pass
    return resp


def _user_can_access_mobile_app(user: dict) -> bool:
    if not user or user.get("is_banned") or user.get("is_deleted"):
        return False
    return bool(_role_tokens(user) & ALLOWED_MOBILE_ROLES)


def _get_current_mobile_user():
    get_user = _deps["get_cached_session_user"]
    cookie_token = request.cookies.get("web_session_token") or request.cookies.get("admin_session_token")
    if not cookie_token:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            cookie_token = auth[7:].strip()
    if not cookie_token:
        cookie_token = (request.headers.get("X-Session-Token") or "").strip()

    # 1) Nejprve čerstvý lookup z DB podle Flask session (role se může刚 změnit, cache je stará)
    if session.get("logged_in"):
        fresh = _deps.get("get_session_user_fresh")
        if fresh:
            try:
                user = fresh(session)
                if user:
                    return user
            except Exception:
                pass

    # 2) Fallback na session cache (2 min TTL)
    user = get_user(cookie_token) if (get_user and cookie_token) else None
    if user:
        return user

    # 3) Fallback na get_current_authenticated_user
    get_auth = _deps.get("get_current_authenticated_user")
    if get_auth:
        try:
            u2 = get_auth()
            if u2:
                return u2
        except Exception:
            pass
    return None


def _mobile_app_enabled():
    fn = _deps.get("get_setting")
    if not fn:
        return True
    try:
        return str(fn("mobilni_app_enabled", "true")).strip().lower() != "false"
    except Exception:
        return True


def _check_mobile_auth(require_device=False):
    is_bypass = _deps["is_admin_bypass_active"]
    user = _get_current_mobile_user()
    if is_bypass():
        return user or {"nick": "Admin Bypass", "role": "SA"}, None
    if not user:
        _track_anomaly("unauth")
        return None, ("unauth", 401)
    if user.get("is_banned") or user.get("is_deleted"):
        _track_anomaly("banned")
        return user, ("banned", 403)
    if not _mobile_app_enabled():
        _track_anomaly("disabled")
        return user, ("disabled", 403)
    # Pokud má uživatel platnou roli, vymazat jeho revokaci (role byla obnovena)
    if _user_can_access_mobile_app(user):
        clear_mobile_revocation(*_user_keys(user))
    if _is_revoked(user) or not _user_can_access_mobile_app(user):
        _track_anomaly("forbidden")
        return user, ("forbidden", 403)
    if require_device:
        status, _ = _device_check(user, register=False)
        if status != "ok":
            return user, ("device", 403)
    return user, None


def _mobile_download_guard():
    """Zvuky a linky: přihlášení + role + zařízení + limit stahování na uživatele."""
    user, err = _check_mobile_auth(require_device=True)
    if err:
        return Response("Forbidden", status=err[1])
    if not _deps["is_admin_bypass_active"]() and not _rate_hit(
        f"dl:{_primary_key(user)}", DOWNLOAD_LIMIT_PER_HOUR, 3600
    ):
        note_mobile_anomaly("download_abuse", f"Uživatel: `{user.get('nick') or _primary_key(user)}`")
        return Response("Too Many Requests", status=429)
    return None


def _lines_rate_guard(user):
    if _deps["is_admin_bypass_active"]():
        return None
    if not _rate_hit(f"ln:{_primary_key(user)}", LINES_LIMIT_PER_HOUR, 3600):
        note_mobile_anomaly("lines_abuse", f"Uživatel: `{user.get('nick') or _primary_key(user)}`")
        return jsonify({"error": "rate_limit"}), 429
    return None


@mobilni_app_bp.before_app_request
def _mobile_global_guards():
    """Guardy, které musí platit mimo samotné routy blueprintu."""
    path = request.path or ""
    # 1) Flask servíruje celé static/ veřejně na /static/. Bez tohohle šly „chráněné“ zvuky
    #    stáhnout anonymně přes /static/zvuky/... (vypnutí: MOBILNI_PROTECT_STATIC_ZVUKY=0).
    if path.startswith("/static/zvuky/") or path == "/static/zvuky":
        if PROTECT_STATIC_ZVUKY:
            guard = _mobile_download_guard()
            if guard:
                return guard
        return None
    # 2) Sdílené statistiky: požadavky z mobilní aplikace musí patřit přihlášenému kupujícímu
    #    a identita se bere ze serveru, ne z těla požadavku. Plus rate limit proti zahlcení DB.
    if request.method == "POST" and path in ("/api/app_ping", "/api/submit_stats"):
        ip = _client_ip()
        if not _rate_hit(f"ip:{path}:{ip}", 300, 60):
            note_mobile_anomaly("stats_rate_limit", f"IP: `{ip}` {path}")
            return jsonify({"status": "error", "reason": "rate_limit"}), 429
        data = request.get_json(silent=True)
        if isinstance(data, dict) and (
            str(data.get("source") or "") == "mobilni" or str(data.get("app_version") or "") == "mobilni"
        ):
            user, err = _check_mobile_auth(require_device=True)
            if err:
                return jsonify({"status": "error", "reason": err[0]}), err[1]
            if not _deps["is_admin_bypass_active"]():
                if str(data.get("discord_id") or "").strip() != _app_key_for(user):
                    return jsonify({"status": "error", "reason": "identity_mismatch"}), 403
    return None


_GTFS_ZONE_MAP = None
_DESKTOP_LINES_CACHE = {"ts": 0.0, "items": None, "fp": None}
_DESKTOP_LINE_CACHE = {}  # {fname: (mtime, parsed data)}


def _desktop_lines_fingerprint(linky_dir):
    """Levný otisk slozky linek (nazvy + mtime). Zmeni-li se kterykoli soubor,
    cache se preparsuje; jinak se parsovani zbytecne neopakuje po vyprseni TTL
    (drive zustavalo 'Nacitam...' pri navratu na seznam po par minutach)."""
    try:
        parts = []
        for fname in sorted(os.listdir(linky_dir)):
            if fname.endswith(".txt"):
                parts.append((fname, os.path.getmtime(os.path.join(linky_dir, fname))))
        return tuple(parts)
    except Exception:
        return None


def _load_desktop_lines_items(linky_dir):
    items = []
    if os.path.isdir(linky_dir):
        for fname in sorted(os.listdir(linky_dir)):
            if not fname.endswith(".txt"):
                continue
            try:
                parsed = _parse_desktop_line_file(os.path.join(linky_dir, fname), fname)
                if parsed["stops"]:
                    items.append({
                        "file": parsed["file"],
                        "id": parsed["id"],
                        "short": parsed["short"],
                        "smer": parsed["smer"],
                        "zdroj": parsed["zdroj"],
                        "category": parsed.get("category", "original"),
                        "stops_count": parsed["stops_count"],
                        "trips_count": parsed["trips_count"],
                    })
            except Exception as ex:
                print(f"[MOBILNI LINKY PARSE ERROR] {fname}: {ex}", flush=True)
    items.sort(key=lambda x: (int(re.sub(r"\D", "", x["short"]) or 99999), x["file"]))
    return items


def _interp_trip_times(trip_stops):
    def to_min(t):
        p = str(t or "").split(":")
        if len(p) < 2:
            return None
        try:
            return int(p[0]) * 60 + int(float(p[1]))
        except Exception:
            return None

    mins = {}
    for i, s in enumerate(trip_stops):
        m = to_min(s.get("time"))
        if m is not None:
            mins[i] = m
    if not mins:
        return
    for i, s in enumerate(trip_stops):
        if i in mins:
            continue
        prev = max([k for k in mins if k < i], default=None)
        nxt = min([k for k in mins if k > i], default=None)
        if prev is not None and nxt is not None:
            v = mins[prev] + (mins[nxt] - mins[prev]) * (i - prev) / (nxt - prev)
        elif prev is not None:
            v = mins[prev]
        elif nxt is not None:
            v = mins[nxt]
        else:
            continue
        m = int(round(v))
        s["time"] = f"{(m // 60) % 24:02d}:{m % 60:02d}"


def _gtfs_zone_map():
    global _GTFS_ZONE_MAP
    if _GTFS_ZONE_MAP is not None:
        return _GTFS_ZONE_MAP
    _GTFS_ZONE_MAP = {}
    try:
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gtfs_stops_idpk.db")
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for name, zone in conn.execute("SELECT name, zone_id FROM stops"):
                if not name or not zone:
                    continue
                parts = []
                for chunk in str(zone).replace(";", ",").split(","):
                    p = chunk.strip()
                    if p[:1] in ("P", "p"):
                        p = p[1:]
                    if p:
                        parts.append(p)
                if parts and name not in _GTFS_ZONE_MAP:
                    _GTFS_ZONE_MAP[name] = ",".join(parts)
        finally:
            conn.close()
    except Exception:
        _GTFS_ZONE_MAP = {}
    return _GTFS_ZONE_MAP


def _strip_diacritics(text):
    import unicodedata

    normalized = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


_STOP_TOKEN_EXPAND = {
    "aut": "autobusova",
    "st": "stanice",
    "zel": "zeleznicni",
    "rest": "restaurace",
    "rozc": "rozcesti",
    "nadr": "nadrazi",
    "nam": "namesti",
    "sidl": "sidliste",
    "nem": "nemocnice",
    "skol": "skola",
    "tc": "tachov",
    "pol": "poliklinika",
}


def _stop_tokens(name):
    raw = _strip_diacritics(name).lower()
    raw = re.sub(r"[^a-z0-9]+", " ", raw)
    tokens = set()
    for tok in raw.split():
        if tok:
            tokens.add(_STOP_TOKEN_EXPAND.get(tok, tok))
    return tokens


def _token_score(tokens_a, tokens_b):
    if not tokens_a or not tokens_b:
        return 0.0
    remaining = set(tokens_b)
    matches = 0
    for tok in tokens_a:
        if tok in remaining:
            remaining.discard(tok)
            matches += 1
    for tok in tokens_a:
        if tok in tokens_b:
            continue
        hit = None
        for cand in remaining:
            pref = 0
            for ch_a, ch_b in zip(tok, cand):
                if ch_a != ch_b:
                    break
                pref += 1
            if pref >= 3 and min(len(tok), len(cand)) >= 3:
                hit = cand
                break
        if hit:
            remaining.discard(hit)
            matches += 1
    if matches < 2 and len(tokens_a) > 1 and len(tokens_b) > 1:
        return 0.0
    denom = max(len(tokens_a), len(tokens_b))
    return matches / denom if denom else 0.0


def _enrich_trip_stops(trips, stops):
    if not trips:
        return
    candidates = []
    for st in stops or []:
        token_sets = []
        for field in ("name", "display"):
            value = st.get(field)
            if value:
                ts = _stop_tokens(value)
                if ts:
                    token_sets.append(ts)
        candidates.append((st, token_sets))

    wav_map = {}
    for wav_dir in (
        os.path.join(_BASE_DIR, "static", "zvuky", "zastavky"),
        os.path.join(_BASE_DIR, "zvuky", "zastavky"),
    ):
        try:
            if os.path.isdir(wav_dir):
                for fname in os.listdir(wav_dir):
                    if fname.lower().endswith(".wav"):
                        key = _strip_diacritics(fname[:-4]).lower()
                        wav_map.setdefault(key, fname)
        except Exception:
            pass

    for trip in trips:
        for ts in trip.get("stops") or []:
            if ts.get("audio"):
                continue
            trip_tokens = _stop_tokens(ts.get("name") or "")
            if not trip_tokens:
                continue
            best = None
            best_score = 0.0
            for st, token_sets in candidates:
                for cand_tokens in token_sets:
                    score = _token_score(trip_tokens, cand_tokens)
                    if score > best_score:
                        best_score = score
                        best = st
            if best is not None and best_score >= 0.45:
                if best.get("audio"):
                    ts["audio"] = best["audio"]
                if best.get("zone"):
                    ts["zone"] = best["zone"]
                if best.get("type"):
                    ts["type"] = best["type"]
                continue
            slug_key = _strip_diacritics(ts.get("name") or "").lower()
            slug_key = re.sub(r"[^a-z0-9]+", "_", slug_key).strip("_")
            wav = wav_map.get(slug_key)
            if not wav:
                best_wav_score = 0.0
                for wav_key, wav_name in wav_map.items():
                    wav_tokens = _stop_tokens(wav_key.replace("_", " "))
                    wav_score = _token_score(trip_tokens, wav_tokens)
                    if wav_score > best_wav_score:
                        best_wav_score = wav_score
                        wav = wav_name
                if best_wav_score < 0.45:
                    wav = None
            if wav:
                ts["audio"] = wav


def _line_category(filename, zdroj=""):
    """original = originální linky s hlášením, community = komunitní, custom = vlastní (z launcheru na PC)."""
    low = str(filename or "").lower()
    z = str(zdroj or "").upper()
    if low.startswith("comm_") or "KOMUN" in z:
        return "community"
    if low.startswith("user_") or "custom" in low or "VLAST" in z:
        return "custom"
    return "original"


def _parse_desktop_line_file(filepath: str, filename: str) -> dict:
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        lines = [ln.strip() for ln in f.read().splitlines()]

    line_raw = ""
    smer = ""
    zdroj = ""
    stops = []
    trips = []
    section = None

    for ln in lines:
        if not ln:
            continue
        low = ln.lower()
        if low.startswith("linka:"):
            line_raw = ln.split(":", 1)[1].strip()
            continue
        if low.startswith("směr:") or low.startswith("smer:"):
            smer = ln.split(":", 1)[1].strip()
            continue
        if low.startswith("zdroj:"):
            zdroj = ln.split(":", 1)[1].strip()
            continue
        if low.startswith("zastávky:") or low.startswith("zastavky:"):
            section = "stops"
            continue
        if low.startswith("spoje:"):
            section = "spoje"
            continue

        if section == "stops" and "=" in ln:
            left, right = ln.split("=", 1)
            name = left.strip()
            parts = [p.strip() for p in right.split("|")]
            audio = parts[0].strip() if parts else ""
            if audio and not audio.lower().endswith(".wav"):
                audio = audio + ".wav"
            display = name
            zone = ""
            zz = False
            for p in parts[1:]:
                pl = p.lower()
                if pl.startswith("display:"):
                    val = p.split(":", 1)[1].strip()
                    if val:
                        display = val
                elif pl.startswith("tarifní zona:") or pl.startswith("tarifni zona:") or pl.startswith("zóna:") or pl.startswith("zona:"):
                    zone = p.split(":", 1)[1].strip()
                elif pl.startswith("další znaky:") or pl.startswith("dalsi znaky:"):
                    flags = p.split(":", 1)[1].strip().upper()
                    if "ZZ" in flags:
                        zz = True
            stops.append({
                "name": name,
                "display": display,
                "audio": audio,
                "zone": zone,
                "type": "z" if zz else "n",
            })
        elif section == "spoje" and "|" in ln:
            parts = [p.strip() for p in ln.split("|")]
            if len(parts) >= 3:
                trip_id = parts[0]
                dest = parts[1]
                trip_stops = []
                for item in parts[2].split(";"):
                    item = item.strip()
                    if not item:
                        continue
                    if "@" in item:
                        sname, stime = item.rsplit("@", 1)
                        trip_stops.append({"name": sname.strip(), "time": stime.strip()})
                    else:
                        trip_stops.append({"name": item, "time": ""})
                if trip_stops:
                    _interp_trip_times(trip_stops)
                    trips.append({
                        "id": trip_id,
                        "dest": dest,
                        "first_stop": trip_stops[0]["name"],
                        "last_stop": trip_stops[-1]["name"],
                        "dep_time": trip_stops[0]["time"],
                        "arr_time": trip_stops[-1]["time"],
                        "stops": trip_stops,
                    })

    _enrich_trip_stops(trips, stops)

    # Odvodit krátké číslo linky pro zobrazení (např. 440336 -> 336, user_531_19 -> 531)
    short = filename.split("_", 1)[0]
    if short == "comm" and "_" in filename:
        short = filename.split("_")[1]
    m_num = re.search(r"(\d{1,4})$", line_raw) if line_raw else None
    if line_raw and line_raw.isdigit() and len(line_raw) >= 4:
        short = str(int(line_raw[-3:]))
    elif line_raw and not line_raw.startswith("user_") and len(line_raw) <= 5:
        short = line_raw

    return {
        "file": filename,
        "id": line_raw or filename,
        "short": short,
        "smer": _smer_display(smer, stops),
        "zdroj": zdroj or ("VLASTNÍ" if "custom" in filename else "ORIGINÁL"),
        "category": _line_category(filename, zdroj or ("VLASTNÍ" if "custom" in filename else "ORIGINÁL")),
        "stops_count": len(stops),
        "trips_count": len(trips),
        "stops": stops,
        "trips": trips,
    }


def _smer_display(smer, stops):
    if smer:
        val = smer
    elif stops and len(stops) >= 2:
        val = stops[0]["display"] + " → " + stops[-1]["display"]
    elif stops:
        val = stops[0]["display"]
    else:
        val = ""
    return (val.replace("autobusová stanice", "aut. st.")
             .replace("Autobusová stanice", "Aut. st.")
             .replace("železniční stanice", "žel. st.")
             .replace("Železniční stanice", "Žel. st."))


def _is_mobile_request():
    ua = (request.headers.get("User-Agent") or "").lower()
    return any(k in ua for k in ("android", "iphone", "ipad", "ipod", "mobile", "opera mini", "windows phone"))

@mobilni_app_bp.route("/mobilni-app")
@mobilni_app_bp.route("/mobilni_app")
def stranka_mobilni_app():
    if not _is_mobile_request():
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        desktop_page = os.path.join(curr_dir, "mobilni", "desktop.html")
        if os.path.isfile(desktop_page):
            return send_from_directory(os.path.join(curr_dir, "mobilni"), "desktop.html"), 403
        msg = "Tato funkce je podporována pouze pro Android, iOS (mobilní zařízení)."
        render_err = _deps["render_error_page"]
        if render_err:
            return render_err(403, "Nepodporované zařízení", msg), 403
        return Response(msg, status=403, mimetype="text/plain; charset=utf-8")
    user, err = _check_mobile_auth()
    if err:
        if err[0] == "unauth":
            # Anonymni mobilni navstevnik -> mobilni prihlaseni (ne webovy /login):
            # po prihlaseni se vrati na start.html, ktery uz rozhodne instalace vs. appka.
            return redirect("/mobilni-app/prihlaseni.html?zpet=%2Fmobilni-app%2Fstart.html")
        if err[0] == "banned":
            msg = "Tvůj účet je zablokovaný, proto se do mobilní aplikace nemůžeš přihlásit. Pokud si myslíš, že je to chyba, kontaktuj podporu."
        elif err[0] == "disabled":
            msg = "Mobilní aplikace je momentálně vypnutá správcem. Zkus to prosím později."
        else:
            msg = "Mobilní aplikace je dostupná jen kupujícím (role Beta tester) a správcům. Pokud máš zaplaceno, napiš podpoře."
        render_err = _deps["render_error_page"]
        if render_err:
            return render_err(403, "Nepovolený přístup", msg), 403
        return Response(msg, status=403, mimetype="text/plain; charset=utf-8")
    _record_mobile_activity(user)
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "mobilni_app.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()

        if _deps["is_admin_bypass_active"]() and _deps["admin_bypass_bar"] and "</body>" in content:
            content = content.replace("</body>", f"{_deps['admin_bypass_bar']}\n</body>")

        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[MOBILNI APP ERROR] {e}", flush=True)
        render_err = _deps["render_error_page"]
        if render_err:
            return render_err(500, "Chyba mobilní aplikace", "Něco se pokazilo. Zkus to prosím za chvíli."), 500
        return Response("Chyba mobilní aplikace.", status=500, mimetype="text/plain; charset=utf-8")


@mobilni_app_bp.route("/api/mobilni/me")
def api_mobilni_me():
    user, err = _check_mobile_auth()
    if err and err[0] == "unauth":
        return jsonify({"error": "unauth", "allowed": False}), 401
    if err:
        return jsonify({"error": err[0], "allowed": False, "role": (user or {}).get("role")}), 200
    _record_mobile_activity(user)
    payload = {
        "nick": user.get("nick") or user.get("email") or "Uživatel",
        "role": user.get("role") or "BT",
        "discord_id": user.get("discord_id") or "",
        "email": user.get("email") or "",
        "app_key": _app_key_for(user),
        "allowed": _user_can_access_mobile_app(user),
        "privileged": bool(_role_tokens(user) & PRIVILEGED_ROLES),
    }
    new_token = None
    if request.args.get("register") == "1":
        status, new_token = _device_check(user, register=True)
        payload["device"] = status
        if status == "limit":
            payload["allowed"] = False
            payload["error"] = "device_limit"
            payload["devices"] = _devices_public(user)
            payload["max_devices"] = MAX_DEVICES
    resp = jsonify(payload)
    if new_token:
        secure = request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https"
        resp.set_cookie(_DEV_COOKIE, new_token, max_age=365 * 24 * 3600, httponly=True,
                        secure=secure, samesite="Lax", path="/")
    return resp


@mobilni_app_bp.route("/api/mobilni/devices")
def api_mobilni_devices():
    user, err = _check_mobile_auth()
    if err:
        return jsonify({"error": err[0]}), err[1]
    return jsonify({"devices": _devices_public(user), "max": MAX_DEVICES, "exempt": _device_exempt(user)})


@mobilni_app_bp.route("/api/mobilni/devices/remove", methods=["POST"])
def api_mobilni_devices_remove():
    user, err = _check_mobile_auth()
    if err:
        return jsonify({"error": err[0]}), err[1]
    if not request.is_json:  # proti CSRF: cizí web nemůže poslat JSON bez CORS preflightu
        return jsonify({"error": "json_required"}), 415
    data = request.get_json(silent=True) or {}
    dev_id = str(data.get("id") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", dev_id):
        return jsonify({"error": "bad_id"}), 400
    remove_mobile_device(_primary_key(user), dev_id)
    return jsonify({"ok": True, "devices": _devices_public(user)})


@mobilni_app_bp.route("/api/mobilni/admin/access", methods=["POST"])
def api_mobilni_admin_access():
    """Pro správce: odebrání přístupu hned (bez čekání na cache) a reset zařízení.
    Body JSON: {"user": "<id|discord_id|e-mail>", "action": "revoke"|"restore"|"reset_devices"}"""
    user, err = _check_mobile_auth()
    if err or not (_role_tokens(user) & ADMIN_API_ROLES):
        return jsonify({"error": "forbidden"}), 403
    if not request.is_json:
        return jsonify({"error": "json_required"}), 415
    data = request.get_json(silent=True) or {}
    target = str(data.get("user") or "").strip()
    action = str(data.get("action") or "").strip()
    if not target or len(target) > 120:
        return jsonify({"error": "bad_user"}), 400
    if action == "revoke":
        revoke_mobile_access(target, user_id=int(target) if target.isdigit() else None)
    elif action == "restore":
        clear_mobile_revocation(target)
    elif action == "reset_devices":
        remove_mobile_device(target)
    else:
        return jsonify({"error": "bad_action"}), 400
    return jsonify({"ok": True})


@mobilni_app_bp.route("/api/mobilni/client-log", methods=["POST"])
def api_mobilni_client_log():
    user, err = _check_mobile_auth()
    if err:
        return jsonify({"error": err[0]}), err[1]
    _uk = str(user.get("discord_id") or user.get("email") or user.get("nick") or "")
    _now = time.time()
    _times = [t for t in _CLIENT_LOG_TIMES.get(_uk, []) if _now - t < 3600]
    if len(_times) >= 60:
        _CLIENT_LOG_TIMES[_uk] = _times
        return jsonify({"ok": False, "error": "rate_limit"}), 429
    _times.append(_now)
    _CLIENT_LOG_TIMES[_uk] = _times
    data = request.get_json(silent=True) or {}
    kind = str(data.get("kind") or "error")[:80]
    detail = str(data.get("detail") or "")[:1000]
    url = str(data.get("url") or "")[:500]
    line_short = str(data.get("line") or data.get("line_short") or "")[:80]
    ua = str(request.headers.get("User-Agent") or "")[:500]
    nick = str(user.get("nick") or user.get("email") or "")
    role = str(user.get("role") or "")
    try:
        conn = sqlite3.connect(_ERRORS_DB, timeout=5)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS client_errors ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, nick TEXT, role TEXT, "
                "kind TEXT, detail TEXT, url TEXT, line_short TEXT, ua TEXT, created_at TEXT)"
            )
            conn.execute(
                "INSERT INTO client_errors(nick, role, kind, detail, url, line_short, ua, created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (nick, role, kind, detail, url, line_short, ua, _prague_now_str()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[MOBILNI CLIENT-LOG ERROR] {e}", flush=True)
        return jsonify({"ok": False, "error": "server"}), 500
    _record_mobile_activity(user)
    return jsonify({"ok": True})


# ───────────────────────── linky: originální / komunitní / vlastní ─────────────────────────
# Originální a komunitní linky leží v mobilni_linky/ (komunitní s prefixem comm_ nebo „zdroj: KOMUNITNÍ“).
# Vlastní linky (tvoří se v launcheru na PC) patří k účtu: mobilni_linky/vlastni/<id uživatele>/*.txt
# (název složky = id uživatele, případně discord_id). Cizí vlastní linky se nikomu neukážou.
_SAFE_SEG = re.compile(r"^[A-Za-z0-9@._-]{1,120}$")


def _user_custom_dirs(user):
    base = os.path.realpath(os.path.join(_BASE_DIR, "mobilni_linky", "vlastni"))
    out = []
    for k in _user_keys(user):
        if not _SAFE_SEG.match(k):
            continue
        d = os.path.realpath(os.path.join(base, k))
        if d.startswith(base + os.sep) and os.path.isdir(d) and d not in out:
            out.append(d)
    return out


def _get_line_data(fpath, fname):
    """Naparsovaná linka (cache podle mtime) včetně doplněných tarifních zón."""
    try:
        mtime = os.path.getmtime(fpath)
    except Exception:
        return None
    cached = _DESKTOP_LINE_CACHE.get(fpath)
    if cached and cached[0] == mtime:
        return cached[1]
    data = _parse_desktop_line_file(fpath, fname)
    zm = _gtfs_zone_map()
    if zm:
        for s in data.get("stops", []):
            if not s.get("zone"):
                s["zone"] = zm.get(s.get("name", ""), "") or zm.get(s.get("display", ""), "")
        for t in data.get("trips", []):
            for ts in t.get("stops", []):
                ts["zone"] = zm.get(ts.get("name", ""), "")
    _DESKTOP_LINE_CACHE[fpath] = (mtime, data)
    return data


def _line_summary(parsed, category):
    return {
        "file": parsed["file"],
        "id": parsed["id"],
        "short": parsed["short"],
        "smer": parsed["smer"],
        "zdroj": parsed["zdroj"],
        "category": category,
        "stops_count": parsed["stops_count"],
        "trips_count": parsed["trips_count"],
    }


@mobilni_app_bp.route("/api/mobilni/desktop-lines")
def api_mobilni_desktop_lines():
    user, err = _check_mobile_auth(require_device=True)
    if err:
        return jsonify({"error": err[0]}), err[1]
    limited = _lines_rate_guard(user)
    if limited:
        return limited
    privileged = _deps["is_admin_bypass_active"]() or _device_exempt(user)
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    linky_dir = os.path.join(curr_dir, "mobilni_linky")
    fp = _desktop_lines_fingerprint(linky_dir)
    cached = _DESKTOP_LINES_CACHE.get("items")
    if cached is None or fp is None or _DESKTOP_LINES_CACHE.get("fp") != fp:
        cached = _load_desktop_lines_items(linky_dir)
        _DESKTOP_LINES_CACHE["items"] = cached
        _DESKTOP_LINES_CACHE["ts"] = time.time()
        _DESKTOP_LINES_CACHE["fp"] = fp
    # starší „vlastní“ soubory v kořeni (neznámý majitel) vidí jen správci/vývojáři
    items = [i for i in cached if i.get("category") != "custom" or privileged]
    for d in _user_custom_dirs(user):
        try:
            names = sorted(f for f in os.listdir(d) if f.endswith(".txt"))
        except Exception:
            continue
        for fname in names:
            try:
                parsed = _get_line_data(os.path.join(d, fname), fname)
                if parsed and parsed["stops"]:
                    items.append(_line_summary(parsed, "custom"))
            except Exception as ex:
                print(f"[MOBILNI VLASTNI LINKY PARSE ERROR] {fname}: {ex}", flush=True)
    return jsonify({"lines": items})


@mobilni_app_bp.route("/api/mobilni/desktop-line")
def api_mobilni_desktop_line():
    user, err = _check_mobile_auth(require_device=True)
    if err:
        return jsonify({"error": err[0]}), err[1]
    limited = _lines_rate_guard(user)
    if limited:
        return limited
    privileged = _deps["is_admin_bypass_active"]() or _device_exempt(user)
    fname = os.path.basename((request.args.get("file") or "").strip())
    cat = (request.args.get("cat") or "").strip().lower()
    if not fname or not fname.endswith(".txt"):
        return jsonify({"error": "Neplatný název souboru linky."}), 400

    curr_dir = os.path.dirname(os.path.abspath(__file__))
    root_path = os.path.join(curr_dir, "mobilni_linky", fname)
    own = [os.path.join(d, fname) for d in _user_custom_dirs(user)]
    candidates = []  # (cesta, je_vlastni)
    if cat == "custom":
        candidates += [(p, True) for p in own]
        candidates.append((root_path, False))
    else:
        candidates.append((root_path, False))
        candidates += [(p, True) for p in own]
    for fpath, is_own in candidates:
        if not os.path.isfile(fpath):
            continue
        data = _get_line_data(fpath, fname)
        if not data:
            continue
        if is_own:
            data = dict(data)
            data["category"] = "custom"
        elif data.get("category") == "custom" and not privileged:
            continue  # cizí / nepřiřazená vlastní linka v kořeni
        return jsonify(data)
    return jsonify({"error": "Linka nebyla nalezena."}), 404


@mobilni_app_bp.route("/zvuky/<path:filename>")
@mobilni_app_bp.route("/mobilni-app/zvuky/<path:filename>")
def mobilni_app_zvuky(filename):
    # Zvuky jsou placený obsah: přihlášení + role + registrované zařízení + limit stahování.
    guard = _mobile_download_guard()
    if guard:
        return guard
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    zvuky_dir = os.path.join(curr_dir, "static", "zvuky")
    resp = send_from_directory(zvuky_dir, filename)
    resp.headers["Cache-Control"] = "private, no-cache"  # nikdy do sdílené/CDN cache
    return resp


@mobilni_app_bp.route("/mobilni-app/fonts/<path:filename>")
def mobilni_app_fonts(filename):
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    return send_from_directory(os.path.join(curr_dir, "static", "fonts"), filename)



_SHELL_PAGES = {"start.html", "prihlaseni.html", "instalace.html", "chyba.html", "app.css", "app.js"}


@mobilni_app_bp.route("/mobilni-app/start")
@mobilni_app_bp.route("/mobilni-app/prihlaseni")
@mobilni_app_bp.route("/mobilni-app/instalace")
@mobilni_app_bp.route("/mobilni-app/chyba")
def mobilni_shell_short():
    name = request.path.rsplit("/", 1)[-1]
    if name == "prihlaseni":
        # kratka adresa z QR kodu: po prihlaseni a overeni role zpet na instalaci
        return redirect("/mobilni-app/prihlaseni.html?zpet=/mobilni-app/instalace.html")
    return redirect(f"/mobilni-app/{name}.html")


@mobilni_app_bp.route("/mobilni-app/<path:page>")
def mobilni_shell(page):
    if page in _SHELL_PAGES:
        if page == "instalace.html":
            # instalace (vc. QR ze stranky Mobilni verze) vyzaduje prihlaseny ucet s povolenou roli
            user, err = _check_mobile_auth()
            if err:
                if err[0] == "unauth":
                    return redirect("/mobilni-app/prihlaseni.html?zpet=%2Fmobilni-app%2Finstalace.html")
                if err[0] == "banned":
                    msg = "Tvůj účet je zablokovaný, proto aplikaci nelze nainstalovat ani použít."
                elif err[0] == "disabled":
                    msg = "Mobilní aplikace je momentálně vypnutá správcem."
                else:
                    msg = "K instalaci mobilní aplikace je potřeba zakoupený přístup (role Beta tester) nebo účet správce."
                render_err = _deps["render_error_page"]
                if render_err:
                    return render_err(403, "Nepovolený přístup", msg), 403
                return Response(msg, status=403, mimetype="text/plain; charset=utf-8")
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        return send_from_directory(os.path.join(curr_dir, "mobilni"), page)
    return Response("Not Found", status=404)


@mobilni_app_bp.route("/mobilni-app/manifest.webmanifest")
def mobilni_app_manifest():
    # Manifest je verejny: Chrome ho pro kontrolu instalovatelnosti stahuje
    # bez cookies, s 401 by Chrome instalaci nikdy nenabidl. Data aplikace
    # (linky, zvuky) zustavaji chranena _check_mobile_auth / download guardem.
    manifest = {
        "name": "OIS IDPK Mobil",
        "short_name": "OIS IDPK",
        "description": "Mobilní palubní OIS IDPK aplikace",
        "id": "/mobilni-app/start.html",
        "start_url": "/mobilni-app/start.html",
        "scope": "/mobilni-app",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#03568a",
        "theme_color": "#03568a",
        "icons": [
            {
                "src": "/mobilni-app/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": "/mobilni-app/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": "/mobilni-app/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return Response(
        json.dumps(manifest, ensure_ascii=False),
        mimetype="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@mobilni_app_bp.route("/mobilni-app/icon-192.png")
def mobilni_app_icon_192():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(curr_dir, "static", "img", "ois_mobil_192.png"), mimetype="image/png")


@mobilni_app_bp.route("/mobilni-app/icon-512.png")
def mobilni_app_icon_512():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(curr_dir, "static", "img", "ois_mobil_512.png"), mimetype="image/png")


@mobilni_app_bp.route("/mobilni-app/icon-180.png")
def mobilni_app_icon_180():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(curr_dir, "static", "img", "ois_mobil_180.png"), mimetype="image/png")


@mobilni_app_bp.route("/mobilni-app/sw.js")
def mobilni_app_sw():
    sw_code = """const CACHE_NAME = 'ois-idpk-mobil-v10';

self.addEventListener('install', (event) => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

// Po odhlášení / odebrání přístupu aplikace pošle {type:'purge'} a smažou se všechny cache (i zvuky).
self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'purge') {
    event.waitUntil(caches.keys().then((keys) => Promise.all(keys.map((k) => caches.delete(k)))));
  }
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // API odpovedi (vc. prihlaseni/me a linek) nikdy nekachovat — mohly by po
  // odhlaseni nebo vyprseni session zustat dostupne z cache bez site.
  if (url.pathname.indexOf('/api/') === 0) return;
  // Mimo scope /mobilni-app/ nic neinterceptujeme (napr. legacy /zvuky/).
  if (url.pathname.indexOf('/mobilni-app/') !== 0) return;
  // Manifest, ikony a SW samotny nikdy neinterceptovat ani nekachovat:
  // Chrome si je pro instalovatelnost stahuje primo po siti.
  if (url.pathname.indexOf('manifest.webmanifest') >= 0 || url.pathname.indexOf('/icon-') >= 0 || url.pathname.endsWith('/sw.js')) return;

  // Network-first: vždy stáhne aktuální verzi ze serveru, při výpadku použije cache
  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.status === 200 && res.type === 'basic') {
          const copy = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req))
  );
});
"""
    return Response(
        sw_code,
        mimetype="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


def init_mobilni_app(
    app,
    *,
    get_cached_session_user,
    get_setting=None,
    is_admin_bypass_active,
    admin_bypass_bar,
    render_error_page,
    on_anomaly=None,
    invalidate_session_cache=None,
    get_session_user_fresh=None,
    get_client_ip=None,
    get_current_authenticated_user=None,
):
    """Registruje samostatný modul mobilní aplikace OIS IDPK do Flask aplikace."""
    _deps["get_cached_session_user"] = get_cached_session_user
    _deps["get_setting"] = get_setting
    _deps["is_admin_bypass_active"] = is_admin_bypass_active
    _deps["admin_bypass_bar"] = admin_bypass_bar or ""
    _deps["render_error_page"] = render_error_page
    _deps["on_anomaly"] = on_anomaly
    _deps["invalidate_session_cache"] = invalidate_session_cache
    _deps["get_session_user_fresh"] = get_session_user_fresh
    _deps["get_client_ip"] = get_client_ip
    _deps["get_current_authenticated_user"] = get_current_authenticated_user
    app.register_blueprint(mobilni_app_bp)

    def _warm_desktop_cache():
        # Parsování všech desktop linek při prvním požadavku trvá sekundy —
        # zahřejeme cache na pozadí hned po startu serveru.
        try:
            curr_dir = os.path.dirname(os.path.abspath(__file__))
            linky_dir = os.path.join(curr_dir, "mobilni_linky")
            items = _load_desktop_lines_items(linky_dir)
            _DESKTOP_LINES_CACHE["items"] = items
            _DESKTOP_LINES_CACHE["ts"] = time.time()
            _DESKTOP_LINES_CACHE["fp"] = _desktop_lines_fingerprint(linky_dir)
        except Exception:
            pass

    threading.Thread(target=_warm_desktop_cache, daemon=True).start()
