"""Bezpečnostní a funkční testy mobilní aplikace OIS IDPK (role BT = jednorázový nákup).

Spuštění (ve složce s mobilni_app.py):  python test_mobilni_security.py
Test si vytvoří dočasný „projekt“ se zkušebními linkami a zvuky, nic ve tvém repu nemění.
"""
import importlib.util
import os
import shutil
import sys
import tempfile

from flask import Flask

HERE = os.path.dirname(os.path.abspath(__file__))
SB = tempfile.mkdtemp(prefix="mobilni_test_")
shutil.copy(os.path.join(HERE, "mobilni_app.py"), SB)
for sub in ("mobilni",):
    if os.path.isdir(os.path.join(HERE, sub)):
        shutil.copytree(os.path.join(HERE, sub), os.path.join(SB, sub))
if os.path.isfile(os.path.join(HERE, "mobilni_app.html")):
    shutil.copy(os.path.join(HERE, "mobilni_app.html"), SB)


def w(path, text):
    full = os.path.join(SB, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)


def line_txt(num, smer, zdroj=None):
    head = f"Linka: {num}\nSměr: {smer}\n" + (f"Zdroj: {zdroj}\n" if zdroj else "")
    return head + "Zastávky:\nAlfa = alfa\nBeta = beta\nSpoje:\n1 | Beta | Alfa@08:00; Beta@08:10\n"


w("mobilni_linky/336_auto.txt", line_txt("440336", "Original"))
w("mobilni_linky/comm_12_komunitni.txt", line_txt("12", "Komunitni", "KOMUNITNÍ"))
w("mobilni_linky/user_531_19.txt", line_txt("user_531_19", "Stary vlastni v koreni"))
w("mobilni_linky/vlastni/42/moje.txt", line_txt("777", "Moje vlastni"))
w("mobilni_linky/vlastni/43/cizi.txt", line_txt("888", "Cizi vlastni"))
w("static/zvuky/hlaseni/GONG.wav", "RIFFfake")
w("static/zvuky/zastavky/alfa.wav", "RIFFfake")

spec = importlib.util.spec_from_file_location("mobilni_app_sb", os.path.join(SB, "mobilni_app.py"))
M = importlib.util.module_from_spec(spec)
sys.modules["mobilni_app_sb"] = M
spec.loader.exec_module(M)

state = {"user": None, "enabled": "true"}
app = Flask(__name__, static_folder=os.path.join(SB, "static"))
app.secret_key = "test"
M.init_mobilni_app(
    app,
    get_cached_session_user=lambda tok: state["user"],
    get_setting=lambda k, d=None: state["enabled"],
    is_admin_bypass_active=lambda: False,
    admin_bypass_bar="",
    render_error_page=None,
    on_anomaly=lambda *a, **k: None,
)
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/130.0 Mobile Safari/537.36"}
fails = []


def check(label, cond, extra=""):
    print(("  OK   " if cond else "  CHYBA"), label, extra if not cond else "")
    if not cond:
        fails.append(label)


def client(user=None):
    c = app.test_client()
    c.set_cookie("web_session_token", "t")
    return c


def bt(uid=42, role="BT", **kw):
    u = {"id": uid, "nick": f"u{uid}", "role": role, "is_banned": False, "is_deleted": False, "email": f"u{uid}@x.cz"}
    u.update(kw)
    return u


print("== 1) anonym ==")
state["user"] = None
c = client()
check("anon /static/zvuky → 401", c.get("/static/zvuky/hlaseni/GONG.wav", headers=UA).status_code == 401)
check("anon /mobilni-app/zvuky → 401", c.get("/mobilni-app/zvuky/hlaseni/GONG.wav", headers=UA).status_code == 401)
check("anon linky → 401", c.get("/api/mobilni/desktop-lines", headers=UA).status_code == 401)
check("anon me → 401", c.get("/api/mobilni/me", headers=UA).status_code == 401)

print("== 2) kupující (BT): zařízení + zvuky ==")
state["user"] = bt()
c1 = client()
check("BT bez zařízení: linky 403 (device)", c1.get("/api/mobilni/desktop-lines", headers=UA).status_code == 403)
check("BT bez zařízení: /static/zvuky 403", c1.get("/static/zvuky/hlaseni/GONG.wav", headers=UA).status_code == 403)
r = c1.get("/api/mobilni/me?register=1", headers=UA)
j = r.get_json()
check("registrace zařízení: allowed", j.get("allowed") is True and j.get("device") == "ok", str(j))
check("cookie ois_dev je HttpOnly", "ois_dev=" in r.headers.get("Set-Cookie", "") and "HttpOnly" in r.headers.get("Set-Cookie", ""))
check("me má Cache-Control no-store", "no-store" in (r.headers.get("Cache-Control") or ""))
r = c1.get("/static/zvuky/hlaseni/GONG.wav", headers=UA)
check("BT /static/zvuky 200", r.status_code == 200)
r = c1.get("/mobilni-app/zvuky/zastavky/alfa.wav", headers=UA)
check("BT /mobilni-app/zvuky 200 + private cache", r.status_code == 200 and "private" in (r.headers.get("Cache-Control") or ""))
check("path traversal → 404", c1.get("/mobilni-app/zvuky/%2e%2e%2fmobilni_app.py", headers=UA).status_code == 404)

print("== 3) kategorie a soukromí linek ==")
j = c1.get("/api/mobilni/desktop-lines", headers=UA).get_json()
cats = {(i["category"], i["short"]) for i in j["lines"]}
check("originální linka je v seznamu", any(c_ == "original" for c_, _ in cats), str(cats))
check("komunitní linka je v seznamu", any(c_ == "community" for c_, _ in cats), str(cats))
check("moje vlastní linka je v seznamu", ("custom", "777") in cats, str(cats))
check("cizí vlastní linka NENÍ vidět", not any(s == "888" for _, s in cats), str(cats))
check("starý vlastní soubor v kořeni NENÍ vidět kupujícímu", not any(i["file"] == "user_531_19.txt" for i in j["lines"]), str(cats))
check("detail mojí vlastní: 200", c1.get("/api/mobilni/desktop-line?file=moje.txt&cat=custom", headers=UA).status_code == 200)
check("detail mojí vlastní i bez cat (poslední použité): 200", c1.get("/api/mobilni/desktop-line?file=moje.txt", headers=UA).status_code == 200)
check("detail cizí vlastní: 404", c1.get("/api/mobilni/desktop-line?file=cizi.txt&cat=custom", headers=UA).status_code == 404)
check("detail cizí vlastní bez cat: 404", c1.get("/api/mobilni/desktop-line?file=cizi.txt", headers=UA).status_code == 404)
check("detail starého vlastního v kořeni: 404", c1.get("/api/mobilni/desktop-line?file=user_531_19.txt", headers=UA).status_code == 404)
check("detail originální: 200 + category", (c1.get("/api/mobilni/desktop-line?file=336_auto.txt", headers=UA).get_json() or {}).get("category") == "original")
check("traversal v file= je neutralizován", c1.get("/api/mobilni/desktop-line?file=../mobilni_app.py", headers=UA).status_code == 400)

print("== 4) správce vidí i starý soubor v kořeni ==")
state["user"] = bt(uid=1, role="ADMIN")
ca = client()
jl = ca.get("/api/mobilni/desktop-lines", headers=UA)
check("ADMIN bez registrace zařízení projde (výjimka)", jl.status_code == 200)
check("ADMIN vidí starý vlastní soubor", any(i["file"] == "user_531_19.txt" for i in jl.get_json()["lines"]))
check("ADMIN detail starého souboru 200", ca.get("/api/mobilni/desktop-line?file=user_531_19.txt&cat=custom", headers=UA).status_code == 200)

print("== 5) limit zařízení ==")
M.MAX_DEVICES = 3
state["user"] = bt(uid=7)
devs = []
for i in range(3):
    cc = client()
    ok = cc.get("/api/mobilni/me?register=1", headers=UA).get_json()
    devs.append(cc)
    check(f"zařízení {i + 1} se zaregistruje", ok.get("allowed") is True, str(ok))
c4 = client()
j4 = c4.get("/api/mobilni/me?register=1", headers=UA).get_json()
check("4. zařízení: device_limit + seznam", j4.get("error") == "device_limit" and len(j4.get("devices", [])) == 3, str(j4))
check("4. zařízení nedostane data", c4.get("/api/mobilni/desktop-lines", headers=UA).status_code == 403)
check("POST bez JSON → 415 (CSRF)", c4.post("/api/mobilni/devices/remove", data="id=x", headers=UA).status_code == 415)
rm_id = j4["devices"][0]["id"]
check("špatné id → 400", c4.post("/api/mobilni/devices/remove", json={"id": "zzz"}, headers=UA).status_code == 400)
check("odebrání zařízení", c4.post("/api/mobilni/devices/remove", json={"id": rm_id}, headers=UA).get_json().get("ok") is True)
check("po uvolnění se 4. zařízení zaregistruje", c4.get("/api/mobilni/me?register=1", headers=UA).get_json().get("allowed") is True)
M.remove_mobile_device("7")
check("reset zařízení (admin funkce): staré zařízení ztratí přístup", (M._DEV_OK_CACHE.clear() or True) and devs[1].get("/api/mobilni/desktop-lines", headers=UA).status_code == 403)

print("== 6) odebrání role BT / ban / vypnutí ==")
state["user"] = bt(uid=50)
cx = client()
cx.get("/api/mobilni/me?register=1", headers=UA)
check("BT má přístup", cx.get("/api/mobilni/me", headers=UA).get_json().get("allowed") is True)
state["user"] = bt(uid=50, role="USER")
check("role změněna na USER → zamítnuto", cx.get("/api/mobilni/me", headers=UA).get_json().get("allowed") is False)
check("… i linky 403", cx.get("/api/mobilni/desktop-lines", headers=UA).status_code == 403)
check("… i zvuky 403", cx.get("/static/zvuky/hlaseni/GONG.wav", headers=UA).status_code == 403)
state["user"] = bt(uid=50)
M.revoke_mobile_access(50, user_id=50)
check("revoke_mobile_access: okamžitě zamítnuto i při staré cache s rolí BT", cx.get("/api/mobilni/me", headers=UA).get_json().get("allowed") is False)
check("… i zvuky", cx.get("/static/zvuky/hlaseni/GONG.wav", headers=UA).status_code == 403)
M.clear_mobile_revocation(50)
check("po restore opět povoleno", cx.get("/api/mobilni/me", headers=UA).get_json().get("allowed") is True)
state["user"] = bt(uid=50, is_banned=True)
check("ban → banned", cx.get("/api/mobilni/me", headers=UA).get_json().get("error") == "banned")
state["user"] = bt(uid=50)
state["enabled"] = "false"
check("vypnutá aplikace → disabled", cx.get("/api/mobilni/me", headers=UA).get_json().get("error") == "disabled")
state["enabled"] = "true"

print("== 7) session fallback už nepouští ==")
state["user"] = None
cs = app.test_client()
with cs.session_transaction() as s:
    s["logged_in"] = True
    s["role"] = "BT"
    s["nick"] = "Stary"
check("Flask session s rolí BT bez tokenu → 401", cs.get("/api/mobilni/me", headers=UA).status_code == 401)

print("== 8) admin endpoint ==")
state["user"] = bt(uid=60)
cb = client()
check("BT nesmí volat admin endpoint", cb.post("/api/mobilni/admin/access", json={"user": "50", "action": "revoke"}, headers=UA).status_code == 403)
state["user"] = bt(uid=2, role="SA")
cadm = client()
check("SA: revoke", cadm.post("/api/mobilni/admin/access", json={"user": "55", "action": "revoke"}, headers=UA).get_json().get("ok") is True)
state["user"] = bt(uid=55)
check("… uživatel 55 je zablokovaný", client().get("/api/mobilni/me", headers=UA).get_json().get("allowed") is False)
state["user"] = bt(uid=2, role="SA")
cadm.post("/api/mobilni/admin/access", json={"user": "55", "action": "restore"}, headers=UA)
check("SA: špatná akce → 400", cadm.post("/api/mobilni/admin/access", json={"user": "55", "action": "x"}, headers=UA).status_code == 400)

print("== 9) statistiky (app_ping / submit_stats) ==")
state["user"] = None
ST = {"discord_id": "42", "action": "start", "app_version": "mobilni"}
check("mobilní ping anonymně → 401", client().post("/api/app_ping", json=ST, headers=UA).status_code == 401)
state["user"] = bt(uid=42, discord_id="123456789012345678")
cst = client()
cst.get("/api/mobilni/me?register=1", headers=UA)
check("cizí identita v těle → 403", cst.post("/api/app_ping", json=dict(ST, discord_id="999"), headers=UA).status_code == 403)
check("vlastní identita projde guardem (404 = route v testu neexistuje)", cst.post("/api/app_ping", json=dict(ST, discord_id="123456789012345678"), headers=UA).status_code == 404)
check("submit_stats: cizí identita 403", cst.post("/api/submit_stats", json={"source": "mobilni", "discord_id": "1", "line": "x"}, headers=UA).status_code == 403)
check("desktopový ping (bez mobilní značky) se nemění", client().post("/api/app_ping", json={"discord_id": "5", "action": "ping"}, headers=UA).status_code == 404)
codes = [client().post("/api/submit_stats", json={"line": "x"}, headers=dict(UA, **{"X-Forwarded-For": "9.9.9.9"})).status_code for _ in range(305)]
check("rate limit na IP (429 po 300/min)", codes[-1] == 429 and codes[0] == 404, str(set(codes)))

print("== 10) limit stahování zvuků ==")
M.DOWNLOAD_LIMIT_PER_HOUR = 5
state["user"] = bt(uid=70)
cd = client()
cd.get("/api/mobilni/me?register=1", headers=UA)
res = [cd.get("/static/zvuky/hlaseni/GONG.wav", headers=UA).status_code for _ in range(7)]
check("po limitu 429", res[:5] == [200] * 5 and res[5] == 429, str(res))

print("== 11) service worker ==")
sw = client().get("/mobilni-app/sw.js", headers=UA).get_data(as_text=True)
check("SW v10", "ois-idpk-mobil-v10" in sw)
check("SW umí purge", "type === 'purge'" in sw)
check("SW nekešuje /api/", "indexOf('/api/') === 0" in sw)

print()
shutil.rmtree(SB, ignore_errors=True)
if fails:
    print("SELHALO:", len(fails))
    for f in fails:
        print(" -", f)
    sys.exit(1)
print("VŠE V POŘÁDKU")
