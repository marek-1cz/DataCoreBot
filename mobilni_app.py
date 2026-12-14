import json
import os
import re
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

ALLOWED_MOBILE_ROLES = {"BT", "DEV", "DEVELOPER", "SA", "SUPERADMIN", "ADMIN", "SM"}

_deps = {
    "get_cached_session_user": None,
    "get_setting": None,
    "is_admin_bypass_active": lambda: False,
    "admin_bypass_bar": "",
    "render_error_page": None,
    "on_anomaly": None,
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


@mobilni_app_bp.after_request
def _mobile_security_headers(resp):
    try:
        path = request.path or ""
        if path.endswith("/sw.js") or path.endswith("manifest.webmanifest") or "/icon-" in path:
            return resp
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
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
    role_tokens = {
        r.strip().upper()
        for r in re.split(r"[,;\s]+", str(user.get("role") or ""))
        if r.strip()
    }
    return bool(role_tokens & ALLOWED_MOBILE_ROLES)


def _get_current_mobile_user():
    get_user = _deps["get_cached_session_user"]
    cookie_token = request.cookies.get("web_session_token") or request.cookies.get("admin_session_token")
    user = get_user(cookie_token) if (get_user and cookie_token) else None
    if not user and session.get("logged_in"):
        user = {
            "nick": session.get("nick") or session.get("username") or "Uživatel",
            "role": session.get("role") or "User",
            "is_banned": False,
            "is_deleted": False,
        }
    return user


def _mobile_app_enabled():
    fn = _deps.get("get_setting")
    if not fn:
        return True
    try:
        return str(fn("mobilni_app_enabled", "true")).strip().lower() != "false"
    except Exception:
        return True


def _check_mobile_auth():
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
    if not _user_can_access_mobile_app(user):
        _track_anomaly("forbidden")
        return user, ("forbidden", 403)
    return user, None


def _mobile_download_guard():
    user, err = _check_mobile_auth()
    if err:
        return Response("Forbidden", status=err[1])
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
        "smer": smer or (stops[0]["display"] + " → " + stops[-1]["display"] if len(stops) >= 2 else (stops[0]["display"] if stops else "")),
        "zdroj": zdroj or ("VLASTNÍ" if "custom" in filename else "ORIGINÁL"),
        "stops_count": len(stops),
        "trips_count": len(trips),
        "stops": stops,
        "trips": trips,
    }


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
            msg = "Do mobilní aplikace mají přístup jen přihlášené účty Beta tester, Developer a Superadmin."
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
            return render_err(500, "Chyba mobilní aplikace", str(e)), 500
        return Response(f"Chyba mobilní aplikace: {e}", status=500, mimetype="text/plain; charset=utf-8")


@mobilni_app_bp.route("/api/mobilni/me")
def api_mobilni_me():
    user, err = _check_mobile_auth()
    if err and err[0] == "unauth":
        return jsonify({"error": "unauth", "allowed": False}), 401
    if err:
        return jsonify({"error": err[0], "allowed": False, "role": (user or {}).get("role")}), 200
    _record_mobile_activity(user)
    # Kanonický identifikátor pro sdílené statistiky s desktopem a webem
    # (stejné pořadí jako _get_user_app_keys v main.py).
    app_key = ""
    raw_did = str(user.get("discord_id") or "").strip()
    if raw_did and raw_did not in ("None", "čeká na odpověd"):
        app_key = raw_did
    elif user.get("id") is not None and str(user.get("id")).strip() not in ("", "999999"):
        app_key = f"email-{user.get('id')}"
    elif user.get("email"):
        app_key = f"email-{str(user.get('email')).strip().lower()}"
    return jsonify({
        "nick": user.get("nick") or user.get("email") or "Uživatel",
        "role": user.get("role") or "BT",
        "discord_id": user.get("discord_id") or "",
        "email": user.get("email") or "",
        "app_key": app_key,
        "allowed": _user_can_access_mobile_app(user),
    })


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
        return jsonify({"ok": False, "error": str(e)}), 500
    _record_mobile_activity(user)
    return jsonify({"ok": True})


@mobilni_app_bp.route("/api/mobilni/desktop-lines")
def api_mobilni_desktop_lines():
    user, err = _check_mobile_auth()
    if err:
        return jsonify({"error": err[0]}), err[1]
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    linky_dir = os.path.join(curr_dir, "mobilni_linky")
    fp = _desktop_lines_fingerprint(linky_dir)
    cached = _DESKTOP_LINES_CACHE.get("items")
    if cached is not None and fp is not None and _DESKTOP_LINES_CACHE.get("fp") == fp:
        return jsonify({"lines": cached})
    items = _load_desktop_lines_items(linky_dir)
    _DESKTOP_LINES_CACHE["items"] = items
    _DESKTOP_LINES_CACHE["ts"] = time.time()
    _DESKTOP_LINES_CACHE["fp"] = fp
    return jsonify({"lines": items})


@mobilni_app_bp.route("/api/mobilni/desktop-line")
def api_mobilni_desktop_line():
    user, err = _check_mobile_auth()
    if err:
        return jsonify({"error": err[0]}), err[1]
    fname = os.path.basename((request.args.get("file") or "").strip())
    if not fname or not fname.endswith(".txt"):
        return jsonify({"error": "Neplatný název souboru linky."}), 400

    curr_dir = os.path.dirname(os.path.abspath(__file__))
    fpath = os.path.join(curr_dir, "mobilni_linky", fname)
    if not os.path.isfile(fpath):
        return jsonify({"error": "Linka nebyla nalezena."}), 404

    try:
        _mtime = os.path.getmtime(fpath)
    except Exception:
        _mtime = None
    _cached_line = _DESKTOP_LINE_CACHE.get(fname)
    if _cached_line and _mtime is not None and _cached_line[0] == _mtime:
        return jsonify(_cached_line[1])

    data = _parse_desktop_line_file(fpath, fname)
    zm = _gtfs_zone_map()
    if zm:
        for s in data.get("stops", []):
            if not s.get("zone"):
                s["zone"] = zm.get(s.get("name", ""), "") or zm.get(s.get("display", ""), "")
        for t in data.get("trips", []):
            for ts in t.get("stops", []):
                ts["zone"] = zm.get(ts.get("name", ""), "")
    try:
        _DESKTOP_LINE_CACHE[fname] = (os.path.getmtime(fpath), data)
    except Exception:
        pass
    return jsonify(data)


@mobilni_app_bp.route("/zvuky/<path:filename>")
@mobilni_app_bp.route("/mobilni-app/zvuky/<path:filename>")
def mobilni_app_zvuky(filename):
    # Zvuky jsou placeny obsah aplikace: vyzaduji prihlaseni s povolenou roli
    # (stejne jako linky). Bez guardu si je mohl stahnout kdokoli anonymne.
    guard = _mobile_download_guard()
    if guard:
        return guard
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    zvuky_dir = os.path.join(curr_dir, "static", "zvuky")
    return send_from_directory(zvuky_dir, filename)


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
                    msg = "K instalaci mobilní aplikace je potřeba přihlášený účet Beta tester, Developer nebo Superadmin."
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
    sw_code = """const CACHE_NAME = 'ois-idpk-mobil-v9';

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
):
    """Registruje samostatný modul mobilní aplikace OIS IDPK do Flask aplikace."""
    _deps["get_cached_session_user"] = get_cached_session_user
    _deps["get_setting"] = get_setting
    _deps["is_admin_bypass_active"] = is_admin_bypass_active
    _deps["admin_bypass_bar"] = admin_bypass_bar or ""
    _deps["render_error_page"] = render_error_page
    _deps["on_anomaly"] = on_anomaly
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
