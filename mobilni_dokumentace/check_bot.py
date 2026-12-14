import sys, json, urllib.request
sys.path.insert(0, r"C:\Users\marek\Desktop\MR-SOFTWARE-V2\mr-software-v2")
from core.config import load_env

env = load_env(r"C:\Users\marek\Desktop\MR-SOFTWARE-V2\mr-software-v2\.env")
token = (env.get("DISCORD_BOT_TOKEN") or "").strip()
if not token:
    print("DISCORD_BOT_TOKEN chybi")
    raise SystemExit

def get(path):
    req = urllib.request.Request("https://discord.com/api/v10" + path,
                                 headers={"Authorization": f"Bot {token}",
                                          "User-Agent": "MR-SW2-check (local; contact: local-user)"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)

me = get("/users/@me")
print("bot:", me.get("username"))
guilds = get("/users/@me/guilds")
print("pocet guild:", len(guilds))
for g in guilds:
    print("guild:", g.get("name"), g.get("id"))
