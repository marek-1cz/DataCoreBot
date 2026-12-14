import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
state = {"user": None, "enabled": "true", "bypass": False}
mobilni_app.init_mobilni_app(
    app,
    get_cached_session_user=lambda tok: state["user"],
    get_setting=lambda k, d=None: state["enabled"] if k == "mobilni_app_enabled" else "true",
    is_admin_bypass_active=lambda: state["bypass"],
    admin_bypass_bar="",
    render_error_page=lambda code, title, msg: f"<h1>{title}</h1><p>{msg}</p>",
    on_anomaly=lambda *a, **k: None,
)
app.secret_key = "test"
c = app.test_client()
HM = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile"}
HD = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome"}
c.set_cookie("web_session_token", "t")

def me():
    r = c.get("/api/mobilni/me", headers=HM)
    return r.status_code, r.get_json()

def check(name, user, enabled="true", bypass=False):
    state["user"], state["enabled"], state["bypass"] = user, enabled, bypass
    print(name, "me:", me())
    r = c.get("/mobilni-app", headers=HM)
    print(name, "root mobile:", r.status_code, r.headers.get("Location", "")[:80])

base = {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False, "discord_id": "12345", "email": "t@t.cz", "id": 7}
check("allowed BT", dict(base))
check("banned", {**base, "is_banned": True})
check("deleted", {**base, "is_deleted": True})
check("disabled app", dict(base), enabled="false")
check("forbidden USER", {**base, "role": "USER"})
check("unauth", None)
check("admin bypass", None, bypass=True)

state["user"], state["enabled"], state["bypass"] = dict(base), "true", False
r = c.get("/mobilni-app", headers=HD)
print("desktop allowed:", r.status_code)

# shell stranky verejne
for p in ("start.html", "prihlaseni.html", "chyba.html"):
    r = c.get(f"/mobilni-app/{p}", headers=HM)
    print("shell", p, r.status_code)
r = c.get("/mobilni-app/instalace.html", headers=HM)
print("instalace allowed:", r.status_code)
state["user"] = None
r = c.get("/mobilni-app/instalace.html", headers=HM)
print("instalace unauth:", r.status_code, r.headers.get("Location", ""))
print("DONE")
