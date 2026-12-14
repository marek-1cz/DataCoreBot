import sqlite3
c = sqlite3.connect(r"C:\Users\marek\AppData\Local\Temp\kilo\gtfs_live.db")
print("tables:", [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")])
print("R5293:", c.execute("SELECT route_id, route_short_name, route_long_name FROM routes WHERE route_id='R5293'").fetchall())
print("short 736/490736:", c.execute("SELECT route_id, route_short_name FROM routes WHERE route_short_name IN ('736','490736')").fetchall())
print("routes total:", c.execute("SELECT count(*) FROM routes").fetchone())
print("sample R5xxx:", c.execute("SELECT route_id, route_short_name FROM routes WHERE route_id LIKE 'R5%' LIMIT 5").fetchall())
print("trips for R5293:", c.execute("SELECT count(*) FROM trips WHERE route_id='R5293'").fetchone())
