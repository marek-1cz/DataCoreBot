import sys, time
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)
state = {"user": {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False, "discord_id": "12345"}}
mobilni_app._deps["get_cached_session_user"] = lambda tok: state["user"]
mobilni_app._deps["get_setting"] = lambda k, d=None: "true"

c = app.test_client()
c.set_cookie("web_session_token", "t")
H = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome Mobile"}

t = time.time()
r = c.get("/api/mobilni/desktop-lines", headers=H)
print("first desktop-lines:", r.status_code, "lines", len((r.get_json() or {}).get("lines") or []), "secs", round(time.time() - t, 2))

t = time.time()
r = c.get("/api/mobilni/desktop-lines", headers=H)
print("cached desktop-lines:", r.status_code, "lines", len((r.get_json() or {}).get("lines") or []), "secs", round(time.time() - t, 3))

t = time.time()
r = c.get("/api/mobilni/desktop-line?file=736_auto.txt", headers=H)
j = r.get_json() or {}
tot = sum(len(t2.get("stops", [])) for t2 in j.get("trips", []))
aud = sum(1 for t2 in j.get("trips", []) for s in t2.get("stops", []) if s.get("audio"))
print("first 736:", r.status_code, "trips stops", tot, "audio", aud, "secs", round(time.time() - t, 2))

t = time.time()
r = c.get("/api/mobilni/desktop-line?file=736_auto.txt", headers=H)
print("cached 736:", r.status_code, "secs", round(time.time() - t, 3))
print("DONE")
