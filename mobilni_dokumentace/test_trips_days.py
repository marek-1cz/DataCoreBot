import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import jr_api

jr_api._get_db_path = lambda: r"C:\Users\marek\AppData\Local\Temp\kilo\gtfs_live.db"
for day in ("weekday", "saturday", "sunday"):
    for di in (0, 1):
        t = jr_api.get_trips("R6251", di, day, "v0")
        ts = t.get("trips") or []
        print(day, "dir", di, "trips:", len(ts), ([s["name"] for s in ts[0]["stops"][:2]] if ts else ""))
print("DONE")
