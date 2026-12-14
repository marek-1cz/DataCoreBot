import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import jr_api

jr_api._get_db_path = lambda: r"C:\Users\marek\AppData\Local\Temp\kilo\gtfs_live.db"
# Simulace stareho statickeho indexu (ID pred precislovanim v novem releasu)
jr_api._CACHE_ROUTES = [{"id": "R5293", "short": "736", "raw_short": "490736", "name": "Stribro-Kladruby-Bor", "color": "#7b4dff", "trip_count": 30}]

line = jr_api.get_line("R5293")
print("stale ID R5293 ->", None if not line else (line["id"], line["short"], len(line["directions"]), [len(d["variants"]) for d in line["directions"]]))

line2 = jr_api.get_line("R6251")
print("nove ID R6251 ->", None if not line2 else (line2["id"], line2["short"], len(line2["directions"])))

trips = jr_api.get_trips("R5293", 0, "weekday", "v0")
ts = trips.get("trips") or []
print("trips pres stare ID:", len(ts), "prvni zastavky:", [s["name"] for s in ts[0]["stops"][:3]] if ts else None)

# Search/featured z noveho indexu (po resetu cache)
jr_api._CACHE_ROUTES = None
jr_api._LINE_CACHE.clear()
feat = jr_api.get_featured(40)
ids736 = [r for r in (feat.get("all_lines") or []) if r.get("short") == "736"]
print("featured 736:", ids736)
s = jr_api.search("736", include_stops=False)
print("search 736:", s)
print("DONE")
