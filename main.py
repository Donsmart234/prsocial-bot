"""Entry point: aiohttp server (/health, /app, /api/*, /telegram webhook) + PTB application + worker loop.
Webhook mode when PUBLIC_URL / RENDER_EXTERNAL_URL is set, else long polling."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import signal
import time
from collections import deque
from pathlib import Path

from aiohttp import web
from telegram import Update
from telegram.ext import Application
from telegram.request import HTTPXRequest

import bot
import config
from core import Core
from store import Store
from webapp import MiniApp
from worker import Worker

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
LOG_RING: deque = deque(maxlen=400)


class _Ring(logging.Handler):
    """Keeps the last log lines in memory for the owner diagnostic (Render logs mirror)."""
    def emit(self, record):
        try:
            LOG_RING.append(self.format(record))
        except Exception:  # noqa: BLE001
            pass


_rh = _Ring()
_rh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.getLogger().addHandler(_rh)
for noisy in ("httpx", "instagrapi", "private_request", "public_request", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)   # httpx logs URLs containing the bot token / api key
log = logging.getLogger("main")
WEBHOOK_PATH = "/telegram"
# sha256 of the owner's diagnostic token (token itself is kept off the repo). Override with env DIAG_TOKEN_SHA256.
DIAG_SHA256 = "fd5fbdb12214b7d0bfff0baeb64176e625c8b88662668493ed0749fb52010d86"
LOGO = Path(__file__).parent / "static" / "logo.jpg"


def secret_token() -> str:
    return hashlib.sha256(("prswh:" + config.TELEGRAM_BOT_TOKEN).encode()).hexdigest()[:48]


async def run():
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
    store = Store()
    core = Core(store)
    core.loop = asyncio.get_running_loop()
    for attempt in range(1, 6):
        try:
            await core.load()
            break
        except Exception as e:  # noqa: BLE001
            log.warning("state load failed (%s): %s", attempt, e)
            await asyncio.sleep(5 * attempt)
    else:
        raise SystemExit("cannot load state")
    log.info("store=%s owner=%s accounts=%d", store.backend, "set" if core.owner else "unclaimed",
             len(core.state["accounts"]))

    webhook = bool(config.PUBLIC_URL)
    req = HTTPXRequest(connect_timeout=20, read_timeout=30, write_timeout=30, pool_timeout=10)
    b = Application.builder().token(config.TELEGRAM_BOT_TOKEN).request(req).concurrent_updates(True)
    if webhook:
        b = b.updater(None)
    app = b.build()
    worker = Worker(core)
    state_tasks: dict = {}
    app.bot_data["core"] = core
    app.bot_data["worker"] = worker
    core.notify_cb = bot.make_notifier(app, core)
    bot.register(app)

    web_app = web.Application(client_max_size=256 * 1024)

    async def health(_r):
        return web.Response(text="ok")

    pr_cache = {"at": 0.0, "res": None}

    async def whoami(_r):
        import time as _t
        if _t.monotonic() - pr_cache["at"] > 600:
            t = await core.test_key()
            pr_cache.update(at=_t.monotonic(), res={"ok": t["ok"], "open": t.get("open"), "error": t.get("error")})
        return web.json_response({"prsocial": pr_cache["res"],
            "username": app.bot.username if app.bot._bot_user else None, "owner": bool(core.owner),
            "store": store.backend.split(":")[0], "worker_on": bool(core.state.get("worker_on")),
            "accounts": len(core.state["accounts"]), "photo": core.state.get("photo_result"),
            "api_key": core.api_key_info()["source"],
            "worker": {"state": core.worker_status()["state"], "label": core.worker_status()["label"],
                       "loop_alive": bool(state_tasks.get("worker") and not state_tasks["worker"].done()),
                       "ticks": worker.tick_count}})

    import os as _os
    diag_hash = _os.environ.get("DIAG_TOKEN_SHA256", DIAG_SHA256)

    def diag_ok(r) -> bool:
        tok = r.headers.get("X-Diag-Token", "")
        return bool(tok) and hmac.compare_digest(hashlib.sha256(tok.encode()).hexdigest(), diag_hash)

    async def diag(r):
        """Owner diagnostic (token-protected, read-only, no secrets): worker loop heartbeat, status, per-account
        PR.SOCIAL state and the last log lines."""
        if not diag_ok(r):
            return web.Response(status=404)
        wt = state_tasks.get("worker")
        accts = {}
        for u, a in core.state["accounts"].items():
            accts[u] = {k: a.get(k) for k in ("status", "disabled", "next_at", "paused_until", "pr_rest_until",
                                               "last_error", "day_count", "hour_count", "pr")}
            accts[u]["confirm"] = {k: (core.confirm.get(u) or {}).get(k)
                                   for k in ("state", "how", "retry_after", "post_url", "until", "required")}
            accts[u]["limits"] = core.limits.get(u)
            accts[u]["ig_session_loaded"] = u in core.ig
            accts[u]["ready_in"] = round(worker._ready_in(u, dict(a)), 1)
        n = int(r.query.get("lines", "150"))
        return web.json_response({
            "now": __import__("core").iso(), "local": __import__("core").local_now().isoformat(),
            "worker_on": bool(core.state.get("worker_on")), "in_active_hours": core.in_active_hours(),
            "phase": core.state.get("phase"),
            "loop": {"task_alive": bool(wt and not wt.done()), "restarts": state_tasks.get("restarts", 0),
                     "ticks": worker.tick_count, "last_tick": worker.last_tick_iso,
                     "seconds_since_tick": round(time.monotonic() - worker.last_tick_at, 1) if worker.last_tick_at else None,
                     "last_step": worker.last_step, "last_exception": worker.last_exception,
                     "key_cool_s": round(max(0, worker.key_cool - time.monotonic()), 1),
                     "api_blocked_s": round(max(0, core.api.blocked_until - time.monotonic()), 1),
                     "api_last_error": core.api.last_error, "running": core.running},
            "status": core.worker_status(), "accounts": accts,
            "services": [{k: x.get(k) for k in ("service_id", "action", "available")} for x in core.services],
            "events": core.events[:20], "log": list(LOG_RING)[-max(1, min(n, 400)):]})

    async def diag_kick(r):
        """Wake the worker loop now (it still obeys every pacing rule)."""
        if not diag_ok(r):
            return web.Response(status=404)
        log.info("STEP diagnostic kick: waking the worker loop")
        core.worker_wake.set()
        return web.json_response({"ok": True})

    web_app.router.add_get("/diag", diag)
    web_app.router.add_post("/diag/kick", diag_kick)
    web_app.router.add_get("/health", health)
    web_app.router.add_get("/", health)
    web_app.router.add_get("/whoami", whoami)
    MiniApp(core, worker, app.create_task).register(web_app)
    sec = secret_token()

    async def tg_hook(request):
        if not hmac.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), sec):
            return web.Response(status=403)
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001
            return web.Response(status=400)
        await app.update_queue.put(Update.de_json(data, app.bot))
        return web.Response(text="ok")

    if webhook:
        web_app.router.add_post(WEBHOOK_PATH, tg_hook)
    runner = None
    port = config.PORT or (8080 if webhook else 0)
    if port:
        runner = web.AppRunner(web_app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        log.info("http on :%s", port)

    for attempt in range(1, 9):
        try:
            await app.initialize()
            break
        except Exception as e:  # noqa: BLE001
            log.warning("telegram init failed (%s): %s", attempt, type(e).__name__)
            await asyncio.sleep(min(60, 5 * attempt))
    else:
        raise SystemExit("cannot reach Telegram")
    await bot.post_init(app)
    await app.start()
    if webhook:
        await app.bot.set_webhook(config.PUBLIC_URL + WEBHOOK_PATH, secret_token=sec,
                                  allowed_updates=["message", "callback_query"])
        log.info("webhook mode")
    else:
        await app.bot.delete_webhook()
        await app.updater.start_polling(allowed_updates=["message", "callback_query"])
        log.info("polling mode")

    state_tasks["worker"] = asyncio.create_task(worker.run())

    async def watchdog():
        """Restart the worker loop if it died, or if it has not come back to its loop for 20 minutes."""
        while True:
            await asyncio.sleep(60)
            t = state_tasks["worker"]
            reason = None
            if t.done():
                exc = None if t.cancelled() else t.exception()
                reason = f"loop ended ({exc.__class__.__name__ if exc else 'cancelled'})"
                if exc:
                    log.error("worker loop died", exc_info=exc)
            elif worker.last_tick_at and time.monotonic() - worker.last_tick_at > 1200 and not core.code_waits:
                reason = f"no heartbeat for {int(time.monotonic() - worker.last_tick_at)}s (last step: {worker.last_step})"
                t.cancel()
            if reason:
                state_tasks["restarts"] = state_tasks.get("restarts", 0) + 1
                log.error("STATE watchdog restarting worker loop: %s", reason)
                worker.last_exception = {"at": __import__("core").iso(), "where": "watchdog", "error": reason}
                core.running.clear()
                state_tasks["worker"] = asyncio.create_task(worker.run())

    tasks = [asyncio.create_task(watchdog()), asyncio.create_task(bot.keepalive_loop(core)),
             asyncio.create_task(bot.daily_summary_loop(app, core)),
             asyncio.create_task(bot.set_bot_photo(app, core, str(LOGO)))]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, stop.set)
        except NotImplementedError:
            pass
    await stop.wait()
    for t in tasks + [state_tasks["worker"]]:
        t.cancel()
    if not webhook:
        await app.updater.stop()
    await app.stop()
    if runner:
        await runner.cleanup()
    await core.save()
    await core.api.aclose()
    await store.aclose()
    await app.shutdown()


if __name__ == "__main__":
    asyncio.run(run())
