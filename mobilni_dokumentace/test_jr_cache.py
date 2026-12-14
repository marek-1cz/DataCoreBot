import sys, time
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")

t = time.time()
import jr_api
r = jr_api.get_featured(40)
print("featured cold secs", round(time.time() - t, 2), "all_lines", len(r.get("all_lines") or []), "lines", len(r.get("lines") or []), "stops cache untouched:", jr_api._CACHE_STOPS is None)

t = time.time()
s = jr_api.search("736", include_stops=False)
print("search(no stops) secs", round(time.time() - t, 2), s)
print("stops cache still untouched:", jr_api._CACHE_STOPS is None)

t = time.time()
line = jr_api.get_line("R5293")
print("line secs", round(time.time() - t, 2), "dirs", len(line.get("directions") or []) if line else None)
if line and line.get("directions"):
    v = line["directions"][0]["variants"][0]
    trips = jr_api.get_trips("R5293", 0, "weekday", v["id"])
    print("trips:", len(trips.get("trips") or []))
print("DONE")
