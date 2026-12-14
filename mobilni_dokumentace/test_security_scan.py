import sys, os
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
state = {"user": None}
mobilni_app.init_mobilni_app(app, get_cached_session_user=lambda t: state["user"], get_setting=lambda k, d=None: "true", is_admin_bypass_active=lambda: False, admin_bypass_bar="", render_error_page=None, on_anomaly=lambda *a, **k: None)
c = app.test_client()
c.set_cookie("web_session_token", "t")
HM = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile"}

wav = None
base = os.path.join(os.path.dirname(os.path.abspath(mobilni_app.__file__)), "static", "zvuky")
for root, dirs, files in os.walk(base):
    for f in files:
        if f.endswith(".wav"):
            wav = os.path.relpath(os.path.join(root, f), base).replace(os.sep, "/")
            break
    if wav:
        break
print("test wav:", wav)

state["user"] = None
r = c.get(f"/mobilni-app/zvuky/{wav}", headers=HM)
print("anon zvuk:", r.status_code, "(expect 401)")
r = c.get("/mobilni-app/zvuky/%2e%2e%2ffonts/bahnschrift-latin.woff2", headers=HM)
print("traversal zvuky:", r.status_code, "(expect 404)")
r = c.get("/mobilni-app/../main.py", headers=HM)
print("traversal shell:", r.status_code, "(expect 404)")

state["user"] = {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False, "discord_id": "12345"}
r = c.get(f"/mobilni-app/zvuky/{wav}", headers=HM)
print("auth zvuk:", r.status_code, "(expect 200)")

codes = []
for i in range(62):
    r = c.post("/api/mobilni/client-log", json={"kind": "scan", "detail": "x"}, headers=HM)
    codes.append(r.status_code)
print("client-log 61st/62nd:", codes[60], codes[61], "(expect 429 429)")

r = c.get("/mobilni-app/sw.js", headers=HM)
body = r.get_data(as_text=True)
print("SW v9:", "v9" in body, "| api skip:", "indexOf('/api/') === 0" in body)
print("DONE")
