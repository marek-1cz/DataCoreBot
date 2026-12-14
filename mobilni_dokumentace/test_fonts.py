import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from flask import Flask
import mobilni_app

app = Flask(__name__)
mobilni_app.init_mobilni_app(app, get_cached_session_user=lambda t: None, is_admin_bypass_active=lambda: False, admin_bypass_bar="", render_error_page=None)
c = app.test_client()
for f in ("bahnschrift-latin.woff2", "bahnschrift-latin-ext.woff2"):
    r = c.get(f"/mobilni-app/fonts/{f}")
    print(f, r.status_code, len(r.data), r.mimetype)
print("DONE")
