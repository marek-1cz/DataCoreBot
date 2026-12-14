import sys, time
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
mobilni_app.init_mobilni_app(app, get_cached_session_user=lambda t: {"nick": "T", "role": "BT", "is_banned": False, "is_deleted": False}, get_setting=lambda k, d=None: "true", is_admin_bypass_active=lambda: False, admin_bypass_bar="", render_error_page=None, on_anomaly=lambda *a, **k: None)
c = app.test_client()
c.set_cookie("web_session_token", "t")
H = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile"}

t = time.time(); r = c.get("/api/mobilni/desktop-lines", headers=H); print("1st:", r.status_code, len(r.get_json()["lines"]), round(time.time() - t, 2))
# Simulace vyprseni TTL: ts davno v minulosti, fp stale stejny -> musi jit z cache okamzite
mobilni_app._DESKTOP_LINES_CACHE["ts"] = 0
t = time.time(); r = c.get("/api/mobilni/desktop-lines", headers=H); print("after TTL expiry (fp cache):", r.status_code, len(r.get_json()["lines"]), round(time.time() - t, 3))
t = time.time(); r = c.get("/api/mobilni/desktop-lines", headers=H); print("3rd:", r.status_code, round(time.time() - t, 3))
fp = mobilni_app._desktop_lines_fingerprint(mobilni_app.os.path.join(mobilni_app.os.path.dirname(mobilni_app.os.path.abspath(mobilni_app.__file__)), "mobilni_linky"))
print("fp entries:", len(fp) if fp else fp)
print("DONE")
