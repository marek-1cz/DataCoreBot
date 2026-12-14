import sys, time
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import jr_api

t = time.time()
line = jr_api.get_line("R5293")
print("get_line cold secs", round(time.time() - t, 2), "dirs", len(line.get("directions") or []) if line else None)
print("routes cache untouched:", jr_api._CACHE_ROUTES is None, "| stops cache untouched:", jr_api._CACHE_STOPS is None)

t = time.time()
feat = jr_api.get_featured(40)
print("featured secs", round(time.time() - t, 2), "lines", len(feat.get("lines") or []), "all_lines", len(feat.get("all_lines") or []))
print("stops cache still untouched:", jr_api._CACHE_STOPS is None)

v = line["directions"][0]["variants"][0]
trips = jr_api.get_trips("R5293", 0, "weekday", v["id"])
print("trips:", len(trips.get("trips") or []))
print("DONE")
