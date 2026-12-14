import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)
MOBILE = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/130.0 Mobile Safari/537.36"}

anomalies = []
mobilni_app._deps["on_anomaly"] = lambda kind, detail: anomalies.append((kind, detail))

state = {"user": None, "enabled": "true"}
mobilni_app._deps["get_cached_session_user"] = lambda tok: state["user"]
mobilni_app._deps["get_setting"] = lambda k, d=None: state["enabled"]

c = app.test_client()
c.set_cookie("web_session_token", "t")

# 1) Bezpecnostni hlavicky
r = c.get("/mobilni-app/start.html", headers=MOBILE)
print("start status", r.status_code)
print("XCTO", r.headers.get("X-Content-Type-Options"))
print("XFO", r.headers.get("X-Frame-Options"))
print("CSP?", bool(r.headers.get("Content-Security-Policy")))
print("Referrer", r.headers.get("Referrer-Policy"))

# 2) BT povoleny -> aktivita + client-log
state["user"] = {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False, "discord_id": "12345", "id": 999, "app_id": 7}
r = c.get("/api/mobilni/me", headers=MOBILE)
print("BT me", r.status_code, r.get_json())
amap = mobilni_app.get_mobile_activity_map()
print("activity has 12345:", "12345" in amap, amap.get("12345"))
print("last_active helper:", mobilni_app.get_mobile_last_active(state["user"]))

r = c.post("/api/mobilni/client-log", headers=MOBILE, json={"kind": "audio_missing", "detail": "test detail", "line": "736", "url": "https://x/"})
print("client-log", r.status_code, r.get_json())

# 3) Neprihlaseny -> client-log odmitnut + anomaly tracking (burst)
state["user"] = None
r = c.post("/api/mobilni/client-log", headers=MOBILE, json={"kind": "x", "detail": "y"})
print("anon client-log", r.status_code)
for i in range(35):
    c.get("/api/mobilni/me", headers=MOBILE)
print("anomalies:", anomalies)

# 4) Linka 736 pres API
state["user"] = {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False, "discord_id": "12345"}
r = c.get("/api/mobilni/desktop-line?file=736_auto.txt", headers=MOBILE)
j = r.get_json() or {}
tot = sum(len(t.get("stops", [])) for t in j.get("trips", []))
aud = sum(1 for t in j.get("trips", []) for s in t.get("stops", []) if s.get("audio"))
print("736 API", r.status_code, "trips stops", tot, "with audio", aud, "short", j.get("short"))
print("DONE")
