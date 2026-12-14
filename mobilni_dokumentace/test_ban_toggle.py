import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)
MOBILE = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/130.0 Mobile Safari/537.36"}

def show(label, r):
    body = r.data.decode("utf-8", "replace")
    tag = ""
    if "zablokovaný" in body: tag = " [BAN TEXT]"
    if "vypnutá" in body: tag = " [DISABLED TEXT]"
    print(f"{label}: {r.status_code}{tag} json={r.get_json() if r.is_json else '-'}")

state = {"user": None, "enabled": "true"}
mobilni_app._deps["get_cached_session_user"] = lambda tok: state["user"]
mobilni_app._deps["get_setting"] = lambda k, d=None: state["enabled"]

c = app.test_client(); c.set_cookie("web_session_token", "t")

# BT povoleny
state["user"] = {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False}
show("BT /mobilni-app", c.get("/mobilni-app", headers=MOBILE))
show("BT me", c.get("/api/mobilni/me", headers=MOBILE))
show("BT lines", c.get("/api/mobilni/desktop-lines", headers=MOBILE))

# BT ale BAN
state["user"] = {"nick": "Ban", "role": "BT", "is_banned": True, "is_deleted": False}
r = c.get("/mobilni-app", headers=MOBILE); show("BAN /mobilni-app", r)
show("BAN me", c.get("/api/mobilni/me", headers=MOBILE))
show("BAN lines", c.get("/api/mobilni/desktop-lines", headers=MOBILE))
r = c.get("/mobilni-app/instalace.html", headers=MOBILE); show("BAN instalace", r)

# BT ale aplikace vypnuta vypinacem
state["user"] = {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False}
state["enabled"] = "false"
r = c.get("/mobilni-app", headers=MOBILE); show("DISABLED /mobilni-app", r)
show("DISABLED me", c.get("/api/mobilni/me", headers=MOBILE))
show("DISABLED lines", c.get("/api/mobilni/desktop-lines", headers=MOBILE))
state["enabled"] = "true"
show("opet BT me", c.get("/api/mobilni/me", headers=MOBILE))

# bootload v prihlaseni
r = c.get("/mobilni-app/prihlaseni.html", headers=MOBILE)
body = r.data.decode("utf-8", "replace")
print("bootload present:", 'id="bootload"' in body and "Načítání" in body)
