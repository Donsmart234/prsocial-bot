"""Entry point: aiohttp server (/health, /app, /api/*, /telegram webhook) + PTB application + worker loop.
Webhook mode when PUBLIC_URL / RENDER_EXTERNAL_URL is set, else long polling."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import signal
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
for noisy in ("httpx", "instagrapi", "private_request", "public_request", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)   # httpx logs URLs containing the bot token / api key
log = logging.getLogger("main")
WEBHOOK_PATH = "/telegram"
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
            "api_key": core.api_key_info()["source"]})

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

    tasks = [asyncio.create_task(worker.run()), asyncio.create_task(bot.keepalive_loop(core)),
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
    for t in tasks:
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
