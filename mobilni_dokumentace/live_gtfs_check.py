import urllib.request, json

BASE = "https://datacorebot.koyeb.app"
UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/130 Mobile Safari/537.36"

def get(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", "replace")
            print(path, "->", r.status, "len", len(body))
            print(body[:600].replace("\n", " "))
            return body
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        print(path, "-> HTTP", e.code, "len", len(body))
        print(body[:600].replace("\n", " "))
        return ""
    except Exception as e:
        print(path, "-> ERR", repr(e))
        return ""

get("/api/jr/featured?count=5")
get("/api/mobilni/desktop-lines")
get("/api/jr/search?q=736")
