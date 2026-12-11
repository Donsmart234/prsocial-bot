"""Offline tests: crypto, initData auth, owner gate, API key flow, add-account job with a fake Instagram, a worker
cycle (order -> action -> check -> ledger), error handling (empty, account_limit, IG feedback block), removal."""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TESTTOKEN"
os.environ["PRSOCIAL_API_KEY"] = "prsa_default_key_0000"
os.environ.pop("SUPABASE_URL", None)

import config  # noqa: E402
config.TELEGRAM_BOT_TOKEN = "123:TESTTOKEN"
config.PRSOCIAL_API_KEY = "prsa_default_key_0000"

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import core as core_mod  # noqa: E402
import ig  # noqa: E402
import secure  # noqa: E402
from core import Core  # noqa: E402
from store import Store  # noqa: E402
from webapp import MiniApp, sign_init_data, verify_init_data  # noqa: E402
from worker import Worker  # noqa: E402

OWNER = 555


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.queue = {}        # path -> list of responses
        self.blocked_until = 0.0
        self.last_error = ""

    def push(self, path, resp):
        self.queue.setdefault(path, []).append(resp)

    async def _r(self, path, default):
        self.calls.append(path)
        q = self.queue.get(path)
        return q.pop(0) if q else default

    async def services(self, key=None):
        if key and "bad" in key:
            return {"error": "api_token_invalid"}
        return await self._r("/services", {"services": [
            {"service_id": 1, "name": "Follow on Instagram", "platform": "instagram", "action": "follow",
             "reward": 0.00144, "available": 5, "delay": 15},
            {"service_id": 2, "name": "Like on Instagram", "platform": "instagram", "action": "like",
             "reward": 0.00036, "available": 2, "delay": 15}]})

    async def accounts(self, platform="instagram", status=None):
        return await self._r("/accounts", {"ok": True, "accounts": []})

    async def accounts_add(self, usernames, platform="instagram"):
        return await self._r("/accounts/add", {"ok": True, "added": 1, "taken": [], "invalid": [],
                                               "confirm": [{"username": usernames[0], "state": "confirmed"}]})

    async def accounts_unlink(self, usernames, platform="instagram"):
        return await self._r("/accounts/unlink", {"ok": True, "unlinked": 1})

    async def accounts_confirm(self, usernames=None, post=False, fresh=False):
        return await self._r("/accounts/confirm", {"required": True, "accounts": [
            {"username": u, "state": "confirmed"} for u in (usernames or [])]})

    async def accounts_limits(self, usernames=None):
        return await self._r("/accounts/limits", {"accounts": []})

    async def get_order(self, service_id, account):
        return await self._r("/getOrder", {"response": {"id": 77, "url": "https://www.instagram.com/target_one/",
                                                        "action": "follow", "reward": 0.00144, "retry_after": 15}})

    async def check(self, order_id, account):
        return await self._r("/check", {"ok": True, "reward": 0.00144, "status": "on_check"})

    async def ignore(self, order_id, account):
        return await self._r("/ignore", {"ok": True})

    async def cancel(self, order_id, account):
        return await self._r("/cancel", {"ok": True})

    async def aclose(self):
        pass


class FakeIG:
    instances = []

    def __init__(self, username, password, settings, proxy, code_cb):
        self.username, self.password, self.code_cb = username, password, code_cb
        self.cl = None
        self.done = []
        self.fail = None
        FakeIG.instances.append(self)

    def login(self, force_fresh=False):
        if self.password == "wrong":
            raise ig.IGError("auth", "bad password")
        if self.password == "needcode":
            code = self.code_cb("challenge", "email")
            if code != "123456":
                raise ig.IGError("challenge", "no code")
        self.cl = object()
        return {"uuids": {"x": 1}, "cookies": {"sessionid": "s"}}

    def profile(self):
        return {"user_id": "1", "full_name": "Test User", "is_private": self.username == "privateone",
                "followers": 120, "following": 50, "posts": 9, "pic_url": ""}

    def do(self, action, url):
        if self.fail:
            raise ig.IGError(self.fail, "x")
        self.done.append((action, url))
        return True

    def like(self, url):
        self.done.append(("like", url))
        return True


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def make_core(tmp):
    c = Core(Store(path=os.path.join(tmp, "s.json")))
    c.api = FakeAPI()
    c.loop = asyncio.get_running_loop()
    await c.load()
    sent = []

    async def notify(text, **kw):
        sent.append(text)
    c.notify_cb = notify
    c.sent = sent
    return c


def test_secure_roundtrip():
    t = secure.enc({"a": 1})
    assert '"a"' not in t
    assert secure.dec_json(t) == {"a": 1}
    assert secure.mask_key("prsa_abcdefgh94c4") == "prsa_••••••••94c4"
    assert secure.dec("garbage") is None


def test_target_parse():
    assert ig.target_from_url("https://www.instagram.com/some.user/") == ("user", "some.user")
    assert ig.target_from_url("https://instagram.com/p/AbC_123/")[0] == "post"
    assert ig.target_from_url("https://www.instagram.com/reel/XyZ/?igsh=1")[0] == "post"
    assert ig.target_from_url("https://www.instagram.com/user1?hl=en") == ("user", "user1")


def test_init_data():
    s = sign_init_data({"auth_date": str(int(time.time())), "user": json.dumps({"id": OWNER})}, "123:TESTTOKEN")
    assert verify_init_data(s, "123:TESTTOKEN")["id"] == OWNER
    assert verify_init_data(s, "123:OTHER") is None


def test_full_flow():
    ig.Account = FakeIG
    core_mod.ig.Account = FakeIG

    async def main():
        with tempfile.TemporaryDirectory() as tmp:
            c = await make_core(tmp)
            assert await c.claim(OWNER, "Owner")
            assert not await c.claim(999, "Intruder")
            assert c.is_owner(OWNER) and not c.is_owner(999)

            # API key: bad key refused, good key saved encrypted, reset back to default
            r = await c.set_key("prsa_bad_key_1234")
            assert not r["ok"]
            r = await c.set_key("prsa_custom_key_abcd")
            assert r["ok"] and r["source"] == "custom" and "abcd" in r["masked"]
            assert c.api_key() == "prsa_custom_key_abcd"
            raw = Path(tmp, "s.json").read_text()
            assert "prsa_custom_key_abcd" not in raw
            await c.reset_key()
            assert c.api_key() == "prsa_default_key_0000"

            # wrong password
            await c.add_account("@BadOne", "wrong")
            assert c.acc("badone")["status"] == "login_failed"

            # challenge code via owner
            async def answer_later():
                for _ in range(50):
                    await asyncio.sleep(0.05)
                    if c.code_waits:
                        assert c.submit_code(None, "123 456") == "coded"
                        return
            t = asyncio.create_task(answer_later())
            await c.add_account("coded", "needcode")
            await t
            assert c.acc("coded")["status"] == "active", c.acc("coded")
            assert any("security code" in m for m in c.sent)

            # private account is not linked
            await c.add_account("privateone", "pw")
            assert c.acc("privateone")["status"] == "private"

            # password stored encrypted only
            raw = Path(tmp, "s.json").read_text()
            assert "needcode" not in raw and "sessionid" not in raw

            # worker refuses to start without key problems; starts with an active account
            w = Worker(c)
            assert (await w.set_on(True))["ok"]
            c.state["settings"]["active_from"], c.state["settings"]["active_to"] = 0, 24
            await w.tick()
            fake = c.ig["coded"]
            assert fake.done and fake.done[0][0] in ("follow", "like")
            rows = await c.store.ledger_since("2000-01-01")
            assert rows and rows[0]["status"] == "on_check"
            snap = await c.snapshot()
            assert snap["earnings"]["today"]["done"] == 1
            assert snap["earnings"]["today"]["pending"] > 0
            # pacing: next action is scheduled >= min_gap ahead
            assert w._ready_in("coded", c.acc("coded")) >= c.state["settings"]["min_gap"] - 2

            # settled when PR.SOCIAL's completed count grows
            c.acc("coded")["completed_seen"] = 0
            await c._settle_from_completed("coded", 1)
            c.ledger_at = 0
            snap = await c.snapshot()
            assert snap["earnings"]["today"]["earned"] > 0

            # account_limit -> waits retry_after
            c.acc("coded")["next_at"] = None
            c.api.push("/getOrder", {"error": "account_limit", "limit": "hour", "retry_after": 1200})
            await w.work_one("coded", c.acc("coded"))
            assert w._ready_in("coded", c.acc("coded")) > 1000

            # empty -> service cooldown
            c.acc("coded")["next_at"] = None
            c.api.push("/getOrder", {"error": "empty", "retry_after": 60})
            await w.work_one("coded", c.acc("coded"))
            assert any(v > time.monotonic() for v in w.cool.values())

            # Instagram action block -> order ignored, account paused 24h, owner told
            w.cool.clear()
            c.acc("coded")["next_at"] = None
            fake.fail = "feedback"
            n_ign = c.api.calls.count("/ignore")
            await w.work_one("coded", c.acc("coded"))
            assert c.api.calls.count("/ignore") == n_ign + 1
            assert c.acc("coded")["status"] == "paused"
            assert w._ready_in("coded", c.acc("coded")) > 20 * 3600
            assert any("paused" in m for m in c.sent)

            # broken target -> cancel
            fake.fail = "target"
            c.acc("coded").update(status="active", paused_until=None, next_at=None)
            await w.work_one("coded", c.acc("coded"))
            assert "/cancel" in c.api.calls

            # Mini App API: owner only
            app = web.Application()
            MiniApp(c, w, asyncio.ensure_future).register(app)
            client = TestClient(TestServer(app))
            await client.start_server()
            good = sign_init_data({"auth_date": str(int(time.time())), "user": json.dumps({"id": OWNER})},
                                  "123:TESTTOKEN")
            bad = sign_init_data({"auth_date": str(int(time.time())), "user": json.dumps({"id": 999})},
                                 "123:TESTTOKEN")
            r = await client.post("/api/dash", json={"initData": bad})
            assert r.status == 403
            r = await client.post("/api/dash", json={"initData": good})
            j = await r.json()
            assert j["ok"] and j["accounts"] and j["services"]
            r = await client.post("/api/apikey/test", json={"initData": good})
            assert (await r.json())["test"]["ok"]
            r = await client.post("/api/settings", json={"initData": good, "patch": {"min_gap": 5, "max_day": 40}})
            s = (await r.json())["settings"]
            assert s["min_gap"] == 20 and s["max_day"] == 40     # clamped to >= 20 s
            r = await client.get("/app")
            assert r.status == 200 and "PR.SOCIAL Worker" in await r.text()
            r = await client.post("/api/accounts/remove", json={"initData": good, "username": "coded"})
            assert (await r.json())["ok"] and not c.acc("coded")
            await client.close()
    asyncio.run(main())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
