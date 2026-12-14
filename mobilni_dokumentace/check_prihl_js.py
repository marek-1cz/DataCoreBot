import re, subprocess, pathlib
text = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni\prihlaseni.html").read_text(encoding="utf-8", errors="replace")
blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", text, flags=re.S | re.I)
for i, b in enumerate(blocks):
    if not b.strip():
        continue
    p = pathlib.Path(r"C:\Users\marek\AppData\Local\Temp\kilo") / f"prihl_{i}.js"
    p.write_text(b, encoding="utf-8")
    r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
    print(i, "OK" if r.returncode == 0 else "FAIL", r.stderr[:400])
