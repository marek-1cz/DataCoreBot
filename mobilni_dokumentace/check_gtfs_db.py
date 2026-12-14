import sqlite3, os
p = r"C:\Users\marek\Desktop\testa\DataCoreBot\gtfs_stops_idpk.db"
print("size", os.path.getsize(p))
c = sqlite3.connect(p)
print("indexes:", [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")])
for t in ("trips", "routes", "stops", "stop_times"):
    print(t, c.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
