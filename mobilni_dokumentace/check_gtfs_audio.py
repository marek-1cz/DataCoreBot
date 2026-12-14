import sys, os
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
from mobilni_app import _parse_desktop_line_file

base = r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni_linky"
tot = aud = 0
bad = []
for f in sorted(os.listdir(base)):
    if not f.endswith(".txt"):
        continue
    d = _parse_desktop_line_file(os.path.join(base, f), f)
    for t in d["trips"]:
        for s in t["stops"]:
            tot += 1
            if s.get("audio"):
                aud += 1
            else:
                bad.append((f, s.get("name")))
print("total", tot, "with_audio", aud, "without", tot - aud)
for item in bad[:40]:
    print(item)
