import sys, sqlite3, json
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import jr_api

conn = sqlite3.connect(r"C:\Users\marek\AppData\Local\Temp\kilo\gtfs_live.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
trip_counts = dict(cur.execute("SELECT route_id, count(*) FROM trips GROUP BY route_id").fetchall())
from collections import defaultdict
by_short = defaultdict(list)
for r in cur.execute("SELECT route_id, route_short_name, route_long_name FROM routes"):
    raw = r["route_short_name"] or ""
    sn = jr_api._short_name(raw)
    by_short[sn].append({
        "id": r["route_id"], "short": sn, "raw_short": raw,
        "name": r["route_long_name"] or "", "color": jr_api._get_color(sn),
        "trip_count": trip_counts.get(r["route_id"], 0),
    })
out = []
for sn, variants in by_short.items():
    variants.sort(key=lambda x: x["trip_count"], reverse=True)
    best = variants[0]
    best["trip_count"] = sum(v["trip_count"] for v in variants)
    out.append(best)
out.sort(key=lambda x: (0, int(x["short"])) if x["short"].isdigit() else (1, x["short"]))
with open(r"C:\Users\marek\Desktop\testa\DataCoreBot\gtfs_routes_index.json", "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
print("routes:", len(out))
print("736 entry:", [r for r in out if r["short"] == "736"])
