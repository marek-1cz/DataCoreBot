import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import main

c = main.app.test_client()
for path in ("/api/jr/featured?count=40", "/api/jr/search?q=736&stops=0", "/api/jr/search?q=736", "/api/jr/line?id=R5293", "/api/jr/trips?line=R5293&dir=0&day=weekday&variant=v0"):
    r = c.get(path)
    try:
        j = r.get_json() or {}
        info = {k: (len(v) if isinstance(v, list) else type(v).__name__) for k, v in j.items()}
    except Exception as e:
        info = f"parse err {e}"
    print(path, "->", r.status_code, info)
print("DONE")
