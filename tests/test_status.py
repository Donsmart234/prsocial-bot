"""Tests for the live worker status, wake/sleep + first-task notifications, the unconfirmed-account path that used to
idle silently, check re-queueing, /api/status, the /status text, and the Instagram HTTP timeout patch."""
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_core as T  # noqa: E402  (sets env + fakes)

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import bot  # noqa: E402
import core as core_mod  # noqa: E402
import ig  # noqa: E402
from core import iso, local_now, utcnow  # noqa: E402
from webapp import MiniApp, sign_init_data  # noqa: E402
from worker import Worker  # noqa: E402


def hours(c, on: bool):
    h = local_now().hour
    s = c.state["settings"]
    if on:
        s["active_from"], s["active_to"] = 0, 24
    else:   # a window that excludes the current hour
        s["active_from"], s["active_to"] = ((h + 2) % 24, (h + 3) % 24 or 24) if h < 20 else (1, 2)


async def setup(tmp, conf_state="confirmed"):
    ig.Account = T.FakeIG
    core_mod.ig.Account = T.FakeIG
    c = await T.make_core(tmp)
    await c.claim(T.OWNER, "Owner")
    if conf_state != "confirmed":
        c.api.push("/accounts/add", {"ok": True, "added": 1, "taken": [], "invalid": [],
                                     "confirm": [{"username": "acc1", "state": conf_state, "how": "like_task"}]})
    await c.add_account("acc1", "pw")
    assert c.acc("acc1")["status"] == "active"
    w = Worker(c)
    hours(c, True)
    assert (await w.set_on(True))["ok"]
    await c.refresh_services(force=True)
    return c, w


def test_status_states_and_notifications():
    async def main():
        with tempfile.TemporaryDirectory() as tmp:
            c, w = await setup(tmp)
            st = c.worker_status()
            assert st["state"] in ("waiting", "pacing"), st
            # off
            c.state["worker_on"] = False
            assert c.worker_status()["state"] == "off"
            c.state["worker_on"] = True
            # sleeping: label says when it wakes, and the loop sleeps at most until then
            hours(c, False)
            st = c.worker_status()
            assert st["state"] == "sleeping" and st["label"].startswith("Sleeping · wakes ")
            assert st["label"].endswith(f"{c.state['settings']['active_from']:02d}:00")
            c.sent.clear()
            c.state["phase"] = "awake"
            wait = await w.tick()
            assert wait <= 300
            assert any("going to sleep" in m for m in c.sent), c.sent
            # wake up
            hours(c, True)
            c.sent.clear()
            await w.tick()
            assert any("woke up" in m for m in c.sent), c.sent
            assert c.state["last_activity"]["ts"]
            # the tick did a task -> first task of the day notification, once
            assert sum("First task done" in m for m in c.sent) == 1, c.sent
            c.acc("acc1")["next_at"] = None
            await w.work_one("acc1", c.acc("acc1"))
            assert sum("First task done" in m for m in c.sent) == 1
            # pacing with countdown after a task
            st = c.worker_status()
            assert st["state"] == "pacing" and st["next_action_at"], st
            assert "next action in" in st["label"]
            # working while an action runs
            c.running["acc1"] = {"order_id": 1, "action": "follow", "url": "u", "reward": 0.001, "since": iso()}
            st = c.worker_status()
            assert st["state"] == "working" and st["task"]["action"] == "follow"
            c.running.clear()
            # paused by an Instagram warning, with resume time
            await c.pause_account("acc1", 3600, "Instagram asked to slow down.")
            st = c.worker_status()
            assert st["state"] == "paused" and st["paused_until"] and "slow down" in st["reason"]
            # account_paused on PR.SOCIAL
            c.acc("acc1").update(status="active", paused_until=None, next_at=None)
            c.api.push("/getOrder", {"error": "account_paused", "retry_after": 1800})
            await w.work_one("acc1", c.acc("acc1"))
            st = c.worker_status()
            assert st["state"] == "paused" and "PR.SOCIAL" in st["reason"], st
            # waiting for orders when everything answered empty
            c.acc("acc1").update(pr_rest_until=None, next_at=None)
            w.cool.clear()
            c.api.push("/getOrder", {"error": "empty", "retry_after": 60})
            c.api.push("/getOrder", {"error": "empty", "retry_after": 60})
            await w.work_one("acc1", c.acc("acc1"))
            c.acc("acc1")["next_at"] = None
            await w.work_one("acc1", c.acc("acc1"))
            assert c.worker_status()["state"] == "waiting"
            assert c.worker_status()["label"] == "Awake · waiting for orders"
            # /status text
            txt = bot.status_text(c)
            assert "Awake · waiting for orders" in txt and "Last activity" in txt and "Next check at" in txt
    asyncio.run(main())


def test_unconfirmed_account_gets_confirmation_post():
    """The idle bug: an unconfirmed account whose like service answers empty must ask for PR.SOCIAL's own post
    (post=1) and like it, instead of looping silently."""
    async def main():
        with tempfile.TemporaryDirectory() as tmp:
            c, w = await setup(tmp, conf_state="none")
            c.api.queue["/accounts/confirm"] = []
            # meta refresh: still 'none'
            c.api.push("/accounts/confirm", {"required": True, "accounts": [{"username": "acc1", "state": "none"}]})
            c.api.push("/getOrder", {"error": "empty", "retry_after": 60})
            await w.tick()
            fake = c.ig["acc1"]
            assert not fake.done
            assert c.api.calls.count("/getOrder") == 1
            # next look: like is cooling, follow needs confirmation -> ask for a post
            c.api.push("/accounts/confirm", {"required": True, "accounts": [
                {"username": "acc1", "state": "waiting", "how": "post", "post_url": "https://www.instagram.com/p/ABC/",
                 "until": iso(utcnow() + timedelta(minutes=30))}]})
            c.acc("acc1")["next_at"] = None
            await w.work_one("acc1", c.acc("acc1"))
            assert c.confirm["acc1"]["state"] == "waiting"
            await w.work_one("acc1", c.acc("acc1"))
            assert ("like", "https://www.instagram.com/p/ABC/") in fake.done
            assert c.confirm["acc1"]["state"] == "checking"
            assert "confirmation post" in c.state["last_activity"]["text"]
    asyncio.run(main())


def test_unconfirmed_no_orders_is_waiting_and_told_once():
    async def main():
        with tempfile.TemporaryDirectory() as tmp:
            c, w = await setup(tmp, conf_state="none")
            c.confirm["acc1"] = {"state": "none", "how": "like_task"}
            c.api.push("/getOrder", {"error": "empty", "retry_after": 60})
            await w.work_one("acc1", c.acc("acc1"))
            c.acc("acc1")["next_at"] = None
            c.api.push("/accounts/confirm", {"error": "confirm_unavailable"})
            await w.work_one("acc1", c.acc("acc1"))
            st = c.worker_status()
            assert st["state"] == "waiting" and "first like" in st["detail"], st
            assert sum("can't start yet" in m for m in c.sent) == 1
            c.acc("acc1")["next_at"] = None
            await w.work_one("acc1", c.acc("acc1"))
            assert sum("can't start yet" in m for m in c.sent) == 1
            assert not c.ig["acc1"].done          # nothing faked
    asyncio.run(main())


def test_check_pending_requeues():
    async def main():
        with tempfile.TemporaryDirectory() as tmp:
            c, w = await setup(tmp)
            n = c.api.calls.count("/accounts/add")
            c.api.push("/getOrder", {"error": "account_check_pending"})
            await w.work_one("acc1", c.acc("acc1"))
            assert c.api.calls.count("/accounts/add") == n + 1
            assert w._ready_in("acc1", c.acc("acc1")) > 500
            # not again within 30 min
            c.acc("acc1")["next_at"] = None
            c.api.push("/getOrder", {"error": "account_check_pending"})
            await w.work_one("acc1", c.acc("acc1"))
            assert c.api.calls.count("/accounts/add") == n + 1
    asyncio.run(main())


def test_api_status_owner_only():
    async def main():
        with tempfile.TemporaryDirectory() as tmp:
            c, w = await setup(tmp)
            app = web.Application()
            MiniApp(c, w, asyncio.ensure_future).register(app)
            client = TestClient(TestServer(app))
            await client.start_server()
            good = sign_init_data({"auth_date": str(int(time.time())), "user": json.dumps({"id": T.OWNER})},
                                  "123:TESTTOKEN")
            bad = sign_init_data({"auth_date": str(int(time.time())), "user": json.dumps({"id": 1})}, "123:TESTTOKEN")
            assert (await client.post("/api/status", json={"initData": bad})).status == 403
            j = await (await client.post("/api/status", json={"initData": good})).json()
            assert j["ok"] and j["status"]["state"] in ("waiting", "pacing", "working")
            j = await (await client.post("/api/dash", json={"initData": good})).json()
            assert "status" in j and "last_activity_at" in j["status"]
            html = await (await client.get("/app")).text()
            assert "pollStatus" in html and 'id="status"' in html
            u = next(iter(c.state["accounts"]))
            for act in ("pause", "resume"):
                r = await client.post(f"/api/accounts/{act}", json={"initData": good, "username": u})
                assert r.status == 200 and (await r.json())["ok"], act
            await client.close()
    asyncio.run(main())


def test_owner_pause_resume():
    async def main():
        with tempfile.TemporaryDirectory() as tmp:
            c, w = await setup(tmp)
            u = next(iter(c.state["accounts"]))
            await c.pause_account(u, 86400, "Instagram blocked actions for now (action block).", notify=False)
            assert c.is_resting(u)
            assert await c.owner_resume(u)
            a = c.acc(u)
            assert not c.is_resting(u) and a["status"] == "active" and not a.get("paused_until")
            assert await c.owner_pause(u) and c.is_resting(u) and c.acc(u)["disabled"]
            assert await c.owner_resume(u) and not c.is_resting(u)
            assert not await c.owner_pause("nobody")
    asyncio.run(main())


def test_ig_http_timeouts():
    class Sess:
        def __init__(self):
            self.seen = None

        def request(self, method, url, **kw):
            self.seen = kw
            return "ok"

    class Cl:
        pass
    cl = Cl()
    cl.private, cl.public, cl.graphql = Sess(), Sess(), Sess()
    inner = cl.private
    ig._http_timeouts(cl)
    ig._http_timeouts(cl)          # idempotent
    assert cl.private.request("GET", "x") == "ok"
    assert inner.seen["timeout"] == 45


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn) and fn.__module__ == "__main__":
            fn()
            print("ok", name)
