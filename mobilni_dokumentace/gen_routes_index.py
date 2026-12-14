import sys, json, pathlib
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import jr_api

jr_api._init_routes_cache()
routes = jr_api._CACHE_ROUTES or []
out = []
for r in routes:
    out.append({
        "id": r["id"],
        "short": r["short"],
        "raw_short": r.get("raw_short", ""),
        "name": r.get("name", ""),
        "color": r.get("color", ""),
        "trip_count": r.get("trip_count", 0),
    })
p = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\gtfs_routes_index.json")
p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print("routes:", len(out), "bytes:", p.stat().st_size)
