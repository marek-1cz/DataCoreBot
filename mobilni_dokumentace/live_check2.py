import urllib.request, urllib.error

BASE = "https://datacorebot.koyeb.app"
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/130.0 Mobile Safari/537.36"}

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

opener = urllib.request.build_opener(NoRedirect)

for path in ["/mobilni-app/instalace.html", "/mobilni-app/manifest.webmanifest", "/mobilni-app/sw.js",
             "/mobilni-app/icon-192.png", "/mobilni-app/start.html", "/mobilni-app/prihlaseni.html",
             "/api/mobilni/me", "/mobilni-app"]:
    req = urllib.request.Request(BASE + path, headers=UA)
    try:
        r = opener.open(req, timeout=30)
        body = r.read().decode("utf-8", "replace")
        print(path, "->", r.status, "len", len(body), ("loc=" + (r.headers.get("Location") or "")) if r.status in (301,302,307,308) else "")
        if path.endswith("me"):
            print("   body:", body[:200])
        if path == "/mobilni-app/instalace.html" and r.status == 200:
            print("   WARNING public instalace, title snippet:", body[:300].replace("\n", " "))
    except urllib.error.HTTPError as e:
        print(path, "->", e.code)
    except Exception as e:
        print(path, "ERROR", e)
