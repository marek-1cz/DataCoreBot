import json
import os
import re
from flask import Blueprint, Response, redirect, request, send_file, session

mobilni_app_bp = Blueprint("mobilni_app", __name__)

ALLOWED_MOBILE_ROLES = {"BT", "DEV", "DEVELOPER", "SA", "SUPERADMIN", "ADMIN", "SM"}

_deps = {
    "get_cached_session_user": None,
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


@mobilni_app_bp.route("/mobilni-app")
@mobilni_app_bp.route("/mobilni_app")
def stranka_mobilni_app():
    try:
        get_user = _deps["get_cached_session_user"]
        is_bypass = _deps["is_admin_bypass_active"]
        render_err = _deps["render_error_page"]
        bypass_bar = _deps["admin_bypass_bar"]

        cookie_token = request.cookies.get("web_session_token") or request.cookies.get("admin_session_token")
        user = get_user(cookie_token) if (get_user and cookie_token) else None
        if not user and session.get("logged_in"):
            user = {"role": session.get("role") or "User", "is_banned": False, "is_deleted": False}
        if not user:
            return redirect("/login?next=/mobilni-app", code=302)

        if not _user_can_access_mobile_app(user) and not is_bypass():
            msg = "Mobilní aplikace je zatím dostupná pouze pro roli BT (Beta Tester) a vyšší (DEV, SA)."
            if render_err:
                return render_err(403, "Přístup odepřen", msg), 403
            return Response(msg, status=403, mimetype="text/plain; charset=utf-8")

        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "mobilni_app.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()

        if is_bypass() and bypass_bar and "</body>" in content:
            content = content.replace("</body>", f"{bypass_bar}\n</body>")

        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[MOBILNI APP ERROR] {e}", flush=True)
        render_err = _deps["render_error_page"]
        if render_err:
            return render_err(500, "Chyba mobilní aplikace", str(e)), 500
        return Response(f"Chyba mobilní aplikace: {e}", status=500, mimetype="text/plain; charset=utf-8")


@mobilni_app_bp.route("/mobilni-app/manifest.webmanifest")
def mobilni_app_manifest():
    manifest = {
        "name": "OIS IDPK Mobil",
        "short_name": "OIS IDPK",
        "description": "Mobilní palubní OIS IDPK aplikace",
        "start_url": "/mobilni-app",
        "scope": "/mobilni-app",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#023e63",
        "theme_color": "#023e63",
        "icons": [
            {
                "src": "/mobilni-app/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": "/mobilni-app/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable",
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


@mobilni_app_bp.route("/mobilni-app/sw.js")
def mobilni_app_sw():
    sw_code = """const CACHE_NAME = 'ois-idpk-mobil-v1';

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
    is_admin_bypass_active,
    admin_bypass_bar,
    render_error_page,
):
    """Registruje samostatný modul mobilní aplikace OIS IDPK do Flask aplikace."""
    _deps["get_cached_session_user"] = get_cached_session_user
    _deps["is_admin_bypass_active"] = is_admin_bypass_active
    _deps["admin_bypass_bar"] = admin_bypass_bar or ""
    _deps["render_error_page"] = render_error_page
    app.register_blueprint(mobilni_app_bp)
