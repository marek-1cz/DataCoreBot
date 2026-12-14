import sys, time
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import jr_api

t = time.time()
feat = jr_api.get_featured(40)
print("featured cold secs", round(time.time() - t, 3), "all_lines", len(feat.get("all_lines") or []), "routes from static index:", jr_api._CACHE_ROUTES is not None and jr_api._CACHE_ROUTES[0].get("trip_count") is not None)
print("stops untouched:", jr_api._CACHE_STOPS is None)

t = time.time()
s = jr_api.search("736", include_stops=False)
print("search secs", round(time.time() - t, 3), s)

t = time.time()
line = jr_api.get_line("R5293")
print("get_line secs", round(time.time() - t, 3), "dirs", len(line.get("directions") or []) if line else None)

# Invalidace po zmene DB souboru (mtime)
jr_api._DB_MTIME = 0
jr_api._check_db_fresh()
print("after mtime change: routes cache reset:", jr_api._CACHE_ROUTES is None, "| line cache empty:", len(jr_api._LINE_CACHE) == 0)
feat2 = jr_api.get_featured(5)
print("featured after invalidation all_lines:", len(feat2.get("all_lines") or []))
print("DONE")
