import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)
DESKTOP_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0"}
MOBILE_UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/130.0 Mobile Safari/537.36"}

def show(label, r):
    print(f"{label}: {r.status_code} loc={r.headers.get('Location')}")

c = app.test_client()
r = c.get("/mobilni-app", headers=DESKTOP_UA); show("desktop /mobilni-app", r)
r = c.get("/mobilni-app", headers=MOBILE_UA); show("unauth mobile /mobilni-app", r)
r = c.get("/mobilni-app/instalace.html", headers=MOBILE_UA); show("unauth instalace", r)
r = c.get("/api/mobilni/desktop-lines", headers=MOBILE_UA); show("unauth lines", r)
r = c.get("/api/mobilni/desktop-line?file=336_auto.txt", headers=MOBILE_UA); show("unauth line", r)

mobilni_app._deps["get_cached_session_user"] = lambda tok: {"nick": "Tester", "role": "BT", "is_banned": False, "is_deleted": False}
c2 = app.test_client(); c2.set_cookie("web_session_token", "t")
r = c2.get("/mobilni-app", headers=MOBILE_UA); show("BT /mobilni-app", r)
r = c2.get("/mobilni-app/instalace.html", headers=MOBILE_UA); show("BT instalace", r)
r = c2.get("/api/mobilni/desktop-lines", headers=MOBILE_UA); show("BT lines", r)
r = c2.get("/api/mobilni/desktop-line?file=336_auto.txt", headers=MOBILE_UA); show("BT line", r)

mobilni_app._deps["get_cached_session_user"] = lambda tok: {"nick": "Cizak", "role": "USER", "is_banned": False, "is_deleted": False}
r = c2.get("/mobilni-app", headers=MOBILE_UA); show("USER /mobilni-app", r)
r = c2.get("/mobilni-app/instalace.html", headers=MOBILE_UA); show("USER instalace", r)
r = c2.get("/api/mobilni/desktop-lines", headers=MOBILE_UA); show("USER lines", r)
print("USER me:", c2.get("/api/mobilni/me", headers=MOBILE_UA).get_json())
