import sys, pathlib
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from mobilni_app import _parse_desktop_line_file, _gtfs_zone_map
base = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni_linky")
zm = _gtfs_zone_map()
print("zone_map_size", len(zm))
for fn in ["336_auto.txt", "531_custom.txt", "722_auto.txt"]:
    d = _parse_desktop_line_file(str(base / fn), fn)
    for s in d["stops"]:
        if not s.get("zone"):
            s["zone"] = zm.get(s.get("name", ""), "") or zm.get(s.get("display", ""), "")
    zfilled = sum(1 for s in d["stops"] if s.get("zone"))
    empty_times = sum(1 for t in d["trips"] for ts in t["stops"] if not ts.get("time"))
    zones_trip = 0; trip_stops = 0
    for t in d["trips"]:
        for ts in t["stops"]:
            ts["zone"] = zm.get(ts.get("name", ""), "")
            trip_stops += 1
            if ts["zone"]: zones_trip += 1
    print(fn, "stops", len(d["stops"]), "zones", zfilled, "trips", len(d["trips"]), "empty_times_after_interp", empty_times, "trip_stop_zones", zones_trip, "/", trip_stops)
    if d["trips"]:
        games = d["trips"][0]
        print(" sample_trip", games["id"], games["first_stop"], "->", games["last_stop"], games["stops"][:3])
