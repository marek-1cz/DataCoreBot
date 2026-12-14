import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)

DESKTOP_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36"}
MOBILE_UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/130.0 Mobile Safari/537.36"}

def show(label, r):
    body = r.data.decode("utf-8", "replace")
    print(f"{label}: {r.status_code} len={len(r.data)} loc={r.headers.get('Location')}")

# --- desktop PC ---
c = app.test_client()
r = c.get("/mobilni-app", headers=DESKTOP_UA)
show("desktop /mobilni-app", r)
body = r.data.decode("utf-8", "replace")
print("  desktop msg:", "pouze pro" in body.lower() and "mobilní zařízení" in body)
print("  desktop QR:", "/static/img/mobilni_qr.png" in body)

# --- mobilni prohlizec (bez prihlaseni) ---
r = c.get("/mobilni-app", headers=MOBILE_UA)
show("mobile /mobilni-app unauth", r)
print("  main app served:", "OIS IDPK Mobil" in r.data.decode("utf-8", "replace"))

# --- ochrana bez prihlaseni ---
for path in ["/mobilni-app/instalace.html", "/mobilni-app/manifest.webmanifest", "/mobilni-app/sw.js", "/mobilni-app/icon-192.png"]:
    r = c.get(path, headers=MOBILE_UA)
    show(f"unauth {path}", r)

# --- prihlaseni BT ---
mobilni_app._deps["get_cached_session_user"] = lambda tok: {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False}
c2 = app.test_client()
c2.set_cookie("web_session_token", "test-token")
r = c2.get("/mobilni-app/instalace.html", headers=MOBILE_UA)
show("BT instalace", r)
r = c2.get("/mobilni-app/manifest.webmanifest", headers=MOBILE_UA)
show("BT manifest", r)
print("  start_url ok:", b"/mobilni-app/start.html" in r.data)
r = c2.get("/mobilni-app/sw.js", headers=MOBILE_UA)
show("BT sw.js", r)
r = c2.get("/mobilni-app/icon-192.png", headers=MOBILE_UA)
show("BT icon-192", r)
r = c2.get("/api/mobilni/me", headers=MOBILE_UA)
show("BT /api/mobilni/me", r)
print("  me body:", r.get_json())

# --- prihlaseni USER (role neni povolena) ---
mobilni_app._deps["get_cached_session_user"] = lambda tok: {"nick": "Cizak", "role": "USER", "is_banned": False, "is_deleted": False}
r = c2.get("/mobilni-app/instalace.html", headers=MOBILE_UA)
show("USER instalace", r)
r = c2.get("/mobilni-app/manifest.webmanifest", headers=MOBILE_UA)
show("USER manifest", r)
r = c2.get("/mobilni-app/icon-192.png", headers=MOBILE_UA)
show("USER icon-192", r)
r = c2.get("/api/mobilni/me", headers=MOBILE_UA)
show("USER /api/mobilni/me", r)
print("  me body:", r.get_json())
