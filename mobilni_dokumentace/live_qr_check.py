import urllib.request, urllib.error

UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/130.0 Mobile Safari/537.36"}

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        print("  redirect ->", newurl)
        return None

opener = urllib.request.build_opener(NoRedirect)

for url in [
    "https://datacorebot.koyeb.app/mobilni-app/prihlaseni.html?zpet=%2Fmobilni-app%2Finstalace.html",
    "https://datacorebot.koyeb.app/mobilni-app/prihlaseni",
    "https://datacorebot.koyeb.app/mobilni-app/prihlaseni.html?zpet=/mobilni-app/instalace.html",
]:
    print("URL:", url)
    req = urllib.request.Request(url, headers=UA)
    try:
        r = opener.open(req, timeout=60)
        print("  status:", r.status, "len:", len(r.read()))
    except urllib.error.HTTPError as e:
        print("  HTTPError:", e.code)
    except Exception as e:
        print("  ERROR:", type(e).__name__, e)
