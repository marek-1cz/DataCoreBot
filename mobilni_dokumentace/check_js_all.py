import re, subprocess, sys, pathlib

files = [
    r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni_app.html",
    r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni\start.html",
    r"C:\Users\marek\Desktop\testa\DataCoreBot\ucet.html",
]
ok = True
for fp in files:
    text = pathlib.Path(fp).read_text(encoding="utf-8", errors="replace")
    blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", text, flags=re.S | re.I)
    for i, block in enumerate(blocks):
        if not block.strip():
            continue
        tmp = pathlib.Path(r"C:\Users\marek\AppData\Local\Temp\kilo") / f"jscheck_{pathlib.Path(fp).stem}_{i}.js"
        tmp.write_text(block, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(tmp)], capture_output=True, text=True)
        status = "OK" if r.returncode == 0 else "FAIL"
        if r.returncode != 0:
            ok = False
            print(fp, i, status)
            print(r.stderr[:2000])
        else:
            print(fp, i, status)
print("ALL OK" if ok else "FAILURES")
sys.exit(0 if ok else 1)
