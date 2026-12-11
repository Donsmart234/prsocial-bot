"""Telegram Mini App: /app (UI) and /api/* (POST, Telegram initData verified, owner only)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from aiohttp import web

import config
from core import Core

log = logging.getLogger("webapp")
STATIC = Path(__file__).parent / "static"


def verify_init_data(init_data: str, bot_token: str, max_age: int = 86400 * 7) -> dict | None:
    if not init_data or not bot_token:
        return None
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    received = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        if max_age and time.time() - int(data.get("auth_date", "0")) > max_age:
            return None
        return json.loads(data.get("user", "{}"))
    except ValueError:
        return None


def sign_init_data(fields: dict, bot_token: str) -> str:
    """Test helper: build a valid initData string."""
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": h})


class MiniApp:
    def __init__(self, core: Core, worker, create_task):
        self.core = core
        self.worker = worker
        self.create_task = create_task

    def register(self, app: web.Application):
        app.router.add_get("/app", self.page)
        app.router.add_get("/app/", self.page)
        app.router.add_get("/static/{name}", self.static)
        for name in ("dash", "status", "accounts/add", "accounts/code", "accounts/remove", "accounts/relogin",
                     "accounts/link", "accounts/toggle", "accounts/pause", "accounts/resume", "worker", "settings", "apikey/save", "apikey/test",
                     "apikey/reset", "services"):
            app.router.add_post(f"/api/{name}", self.handler(name))

    async def page(self, _req):
        html = (STATIC / "app.html").read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache", "X-Frame-Options": "ALLOWALL"})

    async def static(self, req):
        name = req.match_info["name"]
        p = (STATIC / name).resolve()
        if p.parent != STATIC.resolve() or not p.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})

    async def _auth(self, req):
        try:
            body = await req.json()
        except Exception:  # noqa: BLE001
            body = {}
        user = verify_init_data(body.get("initData", ""), config.TELEGRAM_BOT_TOKEN)
        if not user:
            return None, body
        if not self.core.is_owner(user.get("id", 0)):
            return None, body
        return user, body

    def handler(self, name):
        async def h(req):
            user, body = await self._auth(req)
            if not user:
                return web.json_response({"ok": False, "error": "Private bot: open it from your owner account."},
                                         status=403)
            try:
                return web.json_response(await self.route(name, body))
            except Exception as e:  # noqa: BLE001
                log.exception("api %s failed", name)
                return web.json_response({"ok": False, "error": f"Server error ({e.__class__.__name__})"},
                                         status=500)
        return h

    async def route(self, name: str, b: dict) -> dict:
        c = self.core
        if name == "dash":
            return {"ok": True, **(await c.snapshot(refresh=bool(b.get("refresh"))))}
        if name == "status":
            return {"ok": True, "now": __import__("core").iso(), "status": c.worker_status(),
                    "worker": {"on": bool(c.state.get("worker_on"))}}
        if name == "services":
            await c.refresh_services(force=True)
            return {"ok": True, "services": (await c.snapshot())["services"]}
        if name == "accounts/add":
            u = str(b.get("username", "")).strip().lstrip("@").lower()
            pw = str(b.get("password", ""))
            if not u or not pw:
                return {"ok": False, "error": "Username and password are needed."}
            if len(u) > 30 or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789._" for ch in u):
                return {"ok": False, "error": "That isn't a valid Instagram username."}
            if c.jobs.get(u, {}).get("stage") in ("login", "code", "verifying", "profile", "linking"):
                return {"ok": False, "error": "This account is already being added."}
            c.jobs[u] = {"stage": "login", "error": "", "started": ""}
            self.create_task(c.add_account(u, pw, (b.get("proxy") or "").strip() or None))
            return {"ok": True, "username": u}
        if name == "accounts/code":
            who = c.submit_code(str(b.get("username", "")).lower() or None, str(b.get("code", "")))
            return {"ok": bool(who), "error": None if who else "No login is waiting for a code."}
        if name == "accounts/remove":
            u = str(b.get("username", "")).lower()
            if not c.acc(u):
                return {"ok": False, "error": "Unknown account."}
            r = await c.remove_account(u)
            if r.get("checking"):
                return {"ok": False, "error": "PR.SOCIAL is checking this account first. Try again in a few minutes."}
            if r.get("return_needed"):
                return {"ok": False, "error": "PR.SOCIAL wants this gone account's earnings returned first "
                                              "(Developer area → Return)."}
            return {"ok": True}
        if name == "accounts/relogin":
            u = str(b.get("username", "")).lower()
            a = c.acc(u)
            if not a:
                return {"ok": False, "error": "Unknown account."}
            if b.get("password"):
                import secure
                a["pw_enc"] = secure.enc(str(b["password"]))
            a["status"] = "logging_in"
            c.jobs[u] = {"stage": "login", "error": ""}
            self.create_task(c._login_and_link(u, fresh=bool(b.get("password"))))
            return {"ok": True}
        if name == "accounts/link":
            u = str(b.get("username", "")).lower()
            if not c.acc(u):
                return {"ok": False, "error": "Unknown account."}
            c.jobs[u] = {"stage": "login", "error": ""}
            self.create_task(c._login_and_link(u, fresh=False))
            return {"ok": True}
        if name == "accounts/toggle":
            u = str(b.get("username", "")).lower()
            await c.set_account_enabled(u, bool(b.get("enabled")))
            return {"ok": True}
        if name == "accounts/pause":
            ok = await c.owner_pause(str(b.get("username", "")).lower())
            return {"ok": ok, "error": None if ok else "Unknown account."}
        if name == "accounts/resume":
            ok = await c.owner_resume(str(b.get("username", "")).lower())
            return {"ok": ok, "error": None if ok else "Unknown account."}
        if name == "worker":
            return await self.worker.set_on(bool(b.get("on")))
        if name == "settings":
            if b.get("patch"):
                return {"ok": True, "settings": await c.update_settings(b["patch"])}
            return {"ok": True, "settings": c.settings()}
        if name == "apikey/save":
            return await c.set_key(str(b.get("key", "")))
        if name == "apikey/test":
            t = await c.test_key(str(b.get("key", "")) or None)
            if not b.get("key"):
                c.state["api_key_test"] = t
                await c.save()
            return {"ok": True, "test": t, "info": c.api_key_info()}
        if name == "apikey/reset":
            return {"ok": True, **(await c.reset_key())}
        return {"ok": False, "error": "unknown"}
