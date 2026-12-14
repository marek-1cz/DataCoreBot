import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import jr_api

jr_api._get_db_path = lambda: r"C:\Users\marek\AppData\Local\Temp\kilo\gtfs_live.db"
jr_api._CACHE_ROUTES = [{"id": "R5293", "short": "736", "raw_short": "490736", "name": "x", "color": "", "trip_count": 30}]
t = jr_api.get_trips("R5293", 0, "weekday", "v0")
print("stale trips:", len(t.get("trips") or []))
print("DONE")
