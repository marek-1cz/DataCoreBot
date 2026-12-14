import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)
MOBILE = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome Mobile"}

state = {"user": None, "enabled": "true"}
mobilni_app._deps["get_cached_session_user"] = lambda tok: state["user"]
mobilni_app._deps["get_setting"] = lambda k, d=None: state["enabled"]

c = app.test_client()

# 1) Anonymni instalovatelnost: manifest, ikony, SW musi byt 200 bez prihlaseni
for path in ("/mobilni-app/manifest.webmanifest", "/mobilni-app/icon-192.png", "/mobilni-app/icon-512.png", "/mobilni-app/icon-180.png", "/mobilni-app/sw.js"):
    r = c.get(path, headers=MOBILE)
    print("anon", path, r.status_code, "CSP:", bool(r.headers.get("Content-Security-Policy")))

r = c.get("/mobilni-app/sw.js", headers=MOBILE)
print("SW v7:", b"ois-idpk-mobil-v7" in r.data, "bypass:", b"manifest.webmanifest" in r.data)

# 2) Data stale chranena
c.set_cookie("web_session_token", "t")
r = c.get("/api/mobilni/desktop-lines", headers=MOBILE)
print("anon lines:", r.status_code)

# 3) /me obsahuje app_key + email
state["user"] = {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False, "discord_id": "123456789012345678", "email": "tester@example.cz", "id": 42}
c.set_cookie("web_session_token", "t")
r = c.get("/api/mobilni/me", headers=MOBILE)
print("me:", r.get_json())

state["user"] = {"nick": "MailOnly", "role": "BT", "is_banned": False, "is_deleted": False, "discord_id": "", "email": "mail@example.cz", "id": 77}
r = c.get("/api/mobilni/me", headers=MOBILE)
print("me email-only app_key:", (r.get_json() or {}).get("app_key"))
print("DONE")
