import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import main

print("import main OK")

# Fake DB pro users tabulku
ROW = {"id": 5, "discord_id": "123456789012345678", "nick": "Tester", "email": "t@example.cz", "role": "BT", "is_banned": False, "is_deleted": False, "login_token": "", "login_token_expires_at": 0}

class Resp:
    def __init__(self, data):
        self.data = data

class FakeQuery:
    def __init__(self, table, filters=None, update_data=None):
        self.table = table
        self.filters = filters or []
        self.update_data = update_data
    def select(self, *a, **k):
        return self
    def eq(self, col, val):
        self.filters.append((col, val))
        return self
    def execute(self):
        if self.update_data is not None:
            for col, val in self.filters:
                if col == "login_token":
                    continue
                ROW[col] = val if col != "id" else ROW.get("id")
            # update podle filtru login_token=code jen pokud sedi
            token_ok = True
            for col, val in self.filters:
                if col == "login_token":
                    token_ok = (ROW.get("login_token") == val)
            if token_ok:
                ROW.update(self.update_data)
            return Resp([])
        return Resp([dict(ROW)] if ROW else [])

class FakeDB:
    def table(self, name):
        assert name == "users", name
        return FakeQuery(name)
    # update() vraci query builder primo
    def __getattr__(self, name):
        raise AttributeError(name)

class FakeUsersTable(FakeQuery):
    def update(self, data):
        return FakeQuery("users", [], data)

class FakeDB2:
    def table(self, name):
        return FakeUsersTable(name)

main.get_db = lambda: FakeDB2()
main.find_user_record = lambda target: dict(ROW) if str(target).strip() == "Tester" or str(target).strip() == ROW["discord_id"] else None
main._mint_session_for_user = lambda db, u: "fake-token-123"

sent = []
import asyncio

async def fake_send():
    sent.append(ROW.get("login_token"))

class FakeLoop:
    def __call__(self, coro, loop=None):
        code = ROW.get("login_token")
        sent.append(code)
        coro.close()
        fut = asyncio.Future()
        fut.set_result(None)
        return fut

# get_bot_loop vratí objekt, jehoz run_coroutine_threadsafe podporujeme pres monkeypatch asyncio
orig_rcts = asyncio.run_coroutine_threadsafe
def fake_rcts(coro, loop):
    sent.append(ROW.get("login_token"))
    coro.close()
    import concurrent.futures
    fut = concurrent.futures.Future()
    fut.set_result(None)
    return fut
asyncio.run_coroutine_threadsafe = fake_rcts
main.get_bot_loop = lambda: object()

c = main.app.test_client()

r = c.post("/api/auth/discord-dm/start", json={"discord_id": "Tester"})
print("start:", r.status_code, r.get_json(), "token saved:", ROW.get("login_token"), "sent:", sent)
code_saved = ROW.get("login_token")

r = c.post("/api/auth/discord-dm/verify", json={"discord_id": "Tester", "code": "000000"})
print("verify wrong:", r.status_code, r.get_json())

r = c.post("/api/auth/discord-dm/verify", json={"discord_id": "Tester", "code": code_saved})
print("verify ok:", r.status_code, r.get_json(), "cookie:", "web_session_token" in r.headers.get("Set-Cookie", ""), "token cleared:", ROW.get("login_token") == "")

r = c.post("/api/auth/discord-dm/start", json={"discord_id": "neexistuje12345"})
print("start unknown:", r.status_code, r.get_json())
print("DONE")
