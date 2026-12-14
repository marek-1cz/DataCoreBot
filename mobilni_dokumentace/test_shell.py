import re, sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
app.register_blueprint(mobilni_app.mobilni_app_bp)
c = app.test_client()

for path in ["/mobilni-app/start.html", "/mobilni-app/prihlaseni.html", "/mobilni-app/instalace.html",
             "/mobilni-app/chyba.html", "/mobilni-app/app.css", "/mobilni-app/app.js",
             "/mobilni-app/start", "/mobilni-app/fonts/barlow-condensed-700-latin.woff2",
             "/mobilni-app/nic.html"]:
    r = c.get(path)
    print(path, r.status_code, len(r.data))

r = c.get("/mobilni-app/start.html")
body = r.data.decode("utf-8", "replace")
print("icon img:", "/static/img/ois_mobil_192.png" in body)
print("manifest link:", "/mobilni-app/manifest.webmanifest" in body)

r = c.get("/mobilni-app/app.js")
print("DEMO false:", "DEMO: false" in r.data.decode("utf-8", "replace"))

r = c.get("/mobilni-app/manifest.webmanifest")
print("manifest unauth (expected 403):", r.status_code)
