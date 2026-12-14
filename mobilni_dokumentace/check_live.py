import urllib.request
for url in ["https://datacorebot.koyeb.app/download", "https://mapaidpk.net/download"]:
    try:
        s = urllib.request.urlopen(url, timeout=30).read().decode("utf-8", "replace")
        print(url)
        print("  len:", len(s))
        print("  v-run NEW:", 'id="v-run"' in s)
        print("  dlScreen OLD:", 'id="dlScreen"' in s)
    except Exception as e:
        print(url, "ERROR:", e)
