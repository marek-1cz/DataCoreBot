import json
import os
import re
import sqlite3
from flask import Blueprint, Response, jsonify, redirect, request, send_file, send_from_directory, session

mobilni_app_bp = Blueprint("mobilni_app", __name__)

ALLOWED_MOBILE_ROLES = {"BT", "DEV", "DEVELOPER", "SA", "SUPERADMIN", "ADMIN", "SM"}

_deps = {
    "get_cached_session_user": None,
    "get_setting": None,
    "is_admin_bypass_active": lambda: False,
    "admin_bypass_bar": "",
    "render_error_page": None,
}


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
        return None, ("unauth", 401)
    if user.get("is_banned") or user.get("is_deleted"):
        return user, ("banned", 403)
    if not _mobile_app_enabled():
        return user, ("disabled", 403)
    if not _user_can_access_mobile_app(user):
        return user, ("forbidden", 403)
    return user, None


def _mobile_download_guard():
    user, err = _check_mobile_auth()
    if err:
        return Response("Forbidden", status=err[1])
    return None


_GTFS_ZONE_MAP = None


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
        "smer": smer or (stops[-1]["name"] if stops else ""),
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
            return redirect("/login?next=/mobilni-app")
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
    return jsonify({
        "nick": user.get("nick") or user.get("email") or "Uživatel",
        "role": user.get("role") or "BT",
        "discord_id": user.get("discord_id") or "",
        "allowed": _user_can_access_mobile_app(user),
    })


@mobilni_app_bp.route("/api/mobilni/desktop-lines")
def api_mobilni_desktop_lines():
    user, err = _check_mobile_auth()
    if err:
        return jsonify({"error": err[0]}), err[1]
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    linky_dir = os.path.join(curr_dir, "mobilni_linky")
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

    data = _parse_desktop_line_file(fpath, fname)
    zm = _gtfs_zone_map()
    if zm:
        for s in data.get("stops", []):
            if not s.get("zone"):
                s["zone"] = zm.get(s.get("name", ""), "") or zm.get(s.get("display", ""), "")
        for t in data.get("trips", []):
            for ts in t.get("stops", []):
                ts["zone"] = zm.get(ts.get("name", ""), "")
    return jsonify(data)


@mobilni_app_bp.route("/zvuky/<path:filename>")
@mobilni_app_bp.route("/mobilni-app/zvuky/<path:filename>")
def mobilni_app_zvuky(filename):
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
    guard = _mobile_download_guard()
    if guard is not None:
        return guard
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
    guard = _mobile_download_guard()
    if guard is not None:
        return guard
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(curr_dir, "static", "img", "ois_mobil_192.png"), mimetype="image/png")


@mobilni_app_bp.route("/mobilni-app/icon-512.png")
def mobilni_app_icon_512():
    guard = _mobile_download_guard()
    if guard is not None:
        return guard
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(curr_dir, "static", "img", "ois_mobil_512.png"), mimetype="image/png")


@mobilni_app_bp.route("/mobilni-app/icon-180.png")
def mobilni_app_icon_180():
    guard = _mobile_download_guard()
    if guard is not None:
        return guard
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    return send_file(os.path.join(curr_dir, "static", "img", "ois_mobil_180.png"), mimetype="image/png")


@mobilni_app_bp.route("/mobilni-app/sw.js")
def mobilni_app_sw():
    guard = _mobile_download_guard()
    if guard is not None:
        return guard
    sw_code = """const CACHE_NAME = 'ois-idpk-mobil-v6';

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
):
    """Registruje samostatný modul mobilní aplikace OIS IDPK do Flask aplikace."""
    _deps["get_cached_session_user"] = get_cached_session_user
    _deps["get_setting"] = get_setting
    _deps["is_admin_bypass_active"] = is_admin_bypass_active
    _deps["admin_bypass_bar"] = admin_bypass_bar or ""
    _deps["render_error_page"] = render_error_page
    app.register_blueprint(mobilni_app_bp)
