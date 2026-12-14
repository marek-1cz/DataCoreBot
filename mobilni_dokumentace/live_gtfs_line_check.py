import urllib.request, json, time

BASE = "https://datacorebot.koyeb.app"
UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Chrome/130 Mobile Safari/537.36"

def get(path):
    t = time.time()
    req = urllib.request.Request(BASE + path, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read().decode("utf-8", "replace")
            print(path, "->", r.status, "secs", round(time.time() - t, 2), "len", len(body))
            return json.loads(body)
    except urllib.error.HTTPError as e:
        print(path, "-> HTTP", e.code, e.read().decode("utf-8", "replace")[:300])
        return {}
    except Exception as e:
        print(path, "-> ERR", repr(e))
        return {}

feat = get("/api/jr/featured?count=40")
print("featured keys:", list(feat.keys()), "lines:", len(feat.get("lines") or []), "all_lines:", len(feat.get("all_lines") or []))

line = get("/api/jr/line?id=R5293")
print("line keys:", list(line.keys()))
dirs = line.get("directions") or []
print("dirs:", len(dirs))
if dirs:
    v = (dirs[0].get("variants") or [{}])[0]
    print("variant0 keys:", list(v.keys()), "id:", v.get("id"), "stops:", len(v.get("stops") or []))
    trips = get(f"/api/jr/trips?line=R5293&dir=0&day=weekday&variant={v.get('id')}")
    print("trips keys:", list(trips.keys()), "count:", len(trips.get("trips") or []))
    if trips.get("trips"):
        print("trip0:", json.dumps(trips["trips"][0], ensure_ascii=False)[:500])
