import sys, re, pathlib, subprocess
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)
MOBILE = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome Mobile"}

c = app.test_client()
r = c.get("/mobilni-app/prihlaseni.html?zpet=/mobilni-app/instalace.html", headers=MOBILE)
body = r.data.decode("utf-8", "replace")
print("prihlaseni anon:", r.status_code, "guard installed present:", "OIS.guard('installed')" in body, "bootload failsafe:", "bootload" in body and "6000" in body)
r2 = c.get("/mobilni-app/instalace.html", headers=MOBILE)
print("instalace anon:", r2.status_code, "->", r2.headers.get("Location"))

text = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\new_web.html").read_text(encoding="utf-8", errors="replace")
print("mob-device CSS:", "body.mob-device .mob-mobilecta" in text, "QR hide:", "body.mob-device .mob-qrbox{display:none}" in text)
print("mobile CTA count:", text.count("Stáhnout mobilní aplikaci"))
print("detect script:", "mob-device" in text and "navigator.userAgent" in text)
print("new shots:", "LINKA 736" in text, "OVLADAČ" in text)

blocks = re.findall(r"<script(?![^>]*\bsrc=)(?![^>]*ld\+json)[^>]*>(.*?)</script>", text, flags=re.S | re.I)
bad = 0
for i, block in enumerate(blocks):
    if not block.strip():
        continue
    tmp = pathlib.Path(r"C:\Users\marek\AppData\Local\Temp\kilo") / f"webjs_{i}.js"
    tmp.write_text(block, encoding="utf-8")
    rr = subprocess.run(["node", "--check", str(tmp)], capture_output=True, text=True)
    if rr.returncode != 0:
        bad += 1
        print("JS FAIL block", i, rr.stderr[:500])
print("JS blocks checked:", len(blocks), "failures:", bad)
print("DONE")
