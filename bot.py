"""Telegram side: owner-only commands, in-chat dashboard with buttons, add-account flow, code replies, notifications."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Update,
                      WebAppInfo)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)

import config
from core import TZ, Core, local_now

log = logging.getLogger("bot")


def core_of(ctx) -> Core:
    return ctx.application.bot_data["core"]


def app_url() -> str | None:
    return f"{config.PUBLIC_URL}/app" if config.PUBLIC_URL.startswith("https://") else None


def money(x) -> str:
    x = float(x or 0)
    return f"${x:.4f}" if x < 1 else f"${x:,.2f}"


def esc(s) -> str:
    return (str(s or "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def guard(update: Update, ctx) -> bool:
    c = core_of(ctx)
    u = update.effective_user
    if u and c.is_owner(u.id):
        return True
    if update.callback_query:
        await update.callback_query.answer("Private bot.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("Sorry, this is a private bot.")
    return False


def main_kb(c: Core) -> InlineKeyboardMarkup:
    on = c.state.get("worker_on")
    rows = []
    if app_url():
        rows.append([InlineKeyboardButton("Open dashboard", web_app=WebAppInfo(app_url()))])
    rows += [
        [InlineKeyboardButton("Status", callback_data="status"),
         InlineKeyboardButton("Stop worker" if on else "Start worker", callback_data="w:off" if on else "w:on")],
        [InlineKeyboardButton("Refresh", callback_data="dash")],
        [InlineKeyboardButton("Accounts", callback_data="acc"), InlineKeyboardButton("Add account", callback_data="add")],
        [InlineKeyboardButton("Telegram accounts", callback_data="tg")],
        [InlineKeyboardButton("Services", callback_data="svc"), InlineKeyboardButton("Settings", callback_data="set")],
    ]
    return InlineKeyboardMarkup(rows)


TG_TOOLS_URL = "https://pr.social/tools"
TG_TEXT = (
    "<b>Telegram accounts</b>\n\n"
    "Telegram earning runs on PR.SOCIAL's own Telegram Web Worker, on their servers, around the clock.\n\n"
    "<b>Add a number (once per account):</b>\n"
    "1. Tap <b>Open Telegram Worker</b> (sign in to PR.SOCIAL the first time).\n"
    "2. Open the <b>Telegram Web Worker</b> tab, tap <b>Add accounts</b> → <b>By the phone number</b>.\n"
    "3. Enter the number with country code (+234…), tick the terms, tap <b>Get the code</b>.\n"
    "4. Enter the code Telegram sends you. PR.SOCIAL checks it in a few minutes, then it works by itself.\n"
    "5. Repeat for each of your numbers.\n\n"
    "<b>Progress:</b> the same page shows each account's status, tasks done and earnings. Tap the button any time to watch it.\n\n"
    "Notes: you keep 50% (rises with volume). The account will join channels, react, view posts and start bots, "
    "so use your own numbers only, ideally a spare one. PR.SOCIAL doesn't change your password or sign out your devices."
)


def tg_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Open Telegram Worker", url=TG_TOOLS_URL)],
        [InlineKeyboardButton("Back", callback_data="dash")]])


async def telegram_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    await update.effective_message.reply_text(TG_TEXT, parse_mode=ParseMode.HTML, reply_markup=tg_kb(),
                                              disable_web_page_preview=True)


async def dash_text(c: Core, refresh=False) -> str:
    s = await c.snapshot(refresh=refresh)
    e = s["earnings"]
    st = s["status"]
    lines = [f"<b>PR.SOCIAL Worker</b>  ·  {STATE_ICON.get(st['state'], '')} {esc(st['label'])}",
             f"Last activity {_ago(st.get('last_activity_at'))}", ""]
    for label, k in (("Today", "today"), ("7 days", "week")):
        d = e[k]
        lines.append(f"<b>{label}</b>: {money(d['earned'])} earned · {money(d['pending'])} awaiting check · "
                     f"{d['done']} tasks")
    lines.append(f"<b>All time</b>: {money(e['total']['earned'])} earned · {money(e['total']['pending'])} awaiting "
                 f"· {e['total']['done']} tasks")
    lines.append("")
    if s["running"]:
        for r in s["running"]:
            lines.append(f"Running: @{esc(r['account'])} {esc(r['action'])} ({money(r['reward'])})")
    else:
        lines.append("Running: nothing right now")
    if s["accounts"]:
        lines.append("")
        for a in s["accounts"]:
            conf = (a["confirm"] or {}).get("state") or "-"
            lines.append(f"@{esc(a['username'])}: {esc(a['status'])}, check {esc(a['check_status'] or '-')}, "
                         f"IG confirm {esc(conf)}, today {a['today']}")
            if a["last_error"]:
                lines.append(f"   {esc(a['last_error'])}")
    else:
        lines += ["", "No accounts yet. Tap Add account."]
    if s["services"]:
        lines.append("")
        for v in s["services"]:
            lines.append(f"{esc(v['name'])}: {money(v['reward'])}/action · {v['available']} open orders")
    lines.append("")
    lines.append("Earned = counted as completed by PR.SOCIAL. Instagram likes/follows are checked before they pay.")
    return "\n".join(lines)


STATE_ICON = {"working": "🟢", "waiting": "🟢", "pacing": "🟡", "sleeping": "🌙", "paused": "⏸", "off": "⚪"}


def _ago(ts) -> str:
    if not ts:
        return "never"
    try:
        s = (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds()
    except ValueError:
        return "?"
    if s < 60:
        return f"{int(s)}s ago"
    if s < 3600:
        return f"{int(s // 60)}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h {int(s % 3600 // 60)}m ago"
    return f"{int(s // 86400)}d ago"


def _at(ts) -> str:
    if not ts:
        return "–"
    try:
        return datetime.fromisoformat(ts).astimezone(TZ).strftime("%H:%M:%S")
    except ValueError:
        return "–"


def status_text(c: Core) -> str:
    st = c.worker_status()
    icon = STATE_ICON.get(st["state"], "•")
    label = st["label"]
    if st["state"] == "pacing" and st.get("next_action_at"):
        secs = max(0, int((datetime.fromisoformat(st["next_action_at"]) - datetime.now(timezone.utc)).total_seconds()))
        label = f"Pacing · next action in {secs}s"
    lines = [f"{icon} <b>{esc(label)}</b>"]
    if st["state"] == "working" and st.get("task"):
        t = st["task"]
        lines.append(f"Now: @{esc(t['account'])} {esc(t['action'])} ({money(t.get('reward'))})")
    if st["state"] == "paused":
        lines.append(f"Why: {esc(st.get('reason') or st.get('detail'))}")
        if st.get("paused_until"):
            lines.append(f"Resumes: {_at(st['paused_until'])} WAT")
    elif st.get("detail") and st["state"] not in ("working",):
        lines.append(esc(st["detail"]))
    lines.append("")
    lines.append(f"Last activity: {_ago(st.get('last_activity_at'))}"
                 + (f" · {esc(st['last_activity'])}" if st.get("last_activity") else ""))
    if st["state"] == "sleeping":
        lines.append(f"Wakes at: {_at(st.get('wakes_at'))} WAT")
    elif st["state"] != "off":
        lines.append(f"Next check at: {_at(st.get('next_check_at'))} WAT")
    lines.append(f"Active hours: {st['active_hours']} WAT")
    return "\n".join(lines)


def status_kb(c: Core) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("Refresh status", callback_data="status:r"),
             InlineKeyboardButton("Dashboard", callback_data="dash")]]
    if app_url():
        rows.insert(0, [InlineKeyboardButton("Open dashboard app", web_app=WebAppInfo(app_url()))])
    return InlineKeyboardMarkup(rows)


async def status_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    c = core_of(ctx)
    await update.effective_message.reply_text(status_text(c), parse_mode=ParseMode.HTML, reply_markup=status_kb(c),
                                              disable_web_page_preview=True)


# ---------------------------------------------------------------- commands
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    c = core_of(ctx)
    u = update.effective_user
    if not c.owner:
        await c.claim(u.id, u.full_name or u.username or str(u.id))
        await update.message.reply_text(
            "You're the owner now. Only you can use this bot.\n\n"
            "Next: add your Instagram account (it must be public), then start the worker.",
            reply_markup=main_kb(c))
        await set_menu(ctx.application)
        return
    if not await guard(update, ctx):
        return
    await update.message.reply_text(await dash_text(c), parse_mode=ParseMode.HTML, reply_markup=main_kb(c),
                                    disable_web_page_preview=True)


async def dash(update: Update, ctx):
    if not await guard(update, ctx):
        return
    c = core_of(ctx)
    await update.effective_message.reply_text(await dash_text(c, True), parse_mode=ParseMode.HTML,
                                              reply_markup=main_kb(c), disable_web_page_preview=True)


HELP = ("/status – is the worker awake, sleeping or paused\n/dash – dashboard\n/add – add an Instagram account\n/accounts – list accounts\n"
        "/remove username – unlink an account\n/worker on|off – start or stop\n/settings – pacing\n"
        "/setkey prsa_… – use another PR.SOCIAL API key (message is deleted)\n/defaultkey – back to the default key\n"
        "/cancel – stop the current step\n/app – open the dashboard app")


async def help_cmd(update: Update, ctx):
    if await guard(update, ctx):
        await update.message.reply_text(HELP)


async def app_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    if app_url():
        await update.message.reply_text("Dashboard:", reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Open dashboard", web_app=WebAppInfo(app_url()))]]))
    else:
        await update.message.reply_text("The app needs the bot to run on its public https address.")


async def worker_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    arg = (ctx.args[0].lower() if ctx.args else "")
    w = ctx.application.bot_data["worker"]
    if arg not in ("on", "off", "start", "stop"):
        on = core_of(ctx).state.get("worker_on")
        await update.message.reply_text(f"Worker is {'ON' if on else 'OFF'}. Use /worker on or /worker off.")
        return
    msg = await update.message.reply_text("Working on it…")
    r = await w.set_on(arg in ("on", "start"))
    await msg.edit_text(("Worker started. I'll go slowly to protect the account." if r.get("on") else "Worker stopped.")
                        if r["ok"] else r["error"])


async def accounts_text(c: Core) -> str:
    s = await c.snapshot()
    if not s["accounts"]:
        return "No accounts yet. Send /add to add one."
    out = []
    for a in s["accounts"]:
        conf = (a["confirm"] or {}).get("state") or "-"
        lim = a["limits"] or {}
        f = (lim.get("follow") or {})
        lk = (lim.get("like") or {})
        out.append(f"<b>@{esc(a['username'])}</b> {esc(a['full_name'])}\n"
                   f"status {esc(a['status'])}{' (disabled)' if a['disabled'] else ''} · PR check "
                   f"{esc(a['check_status'] or '-')} · IG confirm {esc(conf)}\n"
                   f"followers {a['followers'] if a['followers'] is not None else '-'} · done on PR.SOCIAL "
                   f"{a['tasks_completed'] if a['tasks_completed'] is not None else '-'} · today {a['today']}\n"
                   f"pace: follows {((f.get('day') or {}).get('used'))}/{((f.get('day') or {}).get('cap'))} day, "
                   f"likes {((lk.get('day') or {}).get('used'))}/{((lk.get('day') or {}).get('cap'))} day"
                   + (f"\n<i>{esc(a['last_error'])}</i>" if a["last_error"] else ""))
    return "\n\n".join(out)


def acc_kb(c: Core) -> InlineKeyboardMarkup:
    rows = []
    for u, a in sorted(c.state["accounts"].items()):
        if c.is_resting(u):
            rows.append([InlineKeyboardButton(f"▶️ Resume @{u}", callback_data=f"rs:{u}")])
        else:
            rows.append([InlineKeyboardButton(f"⏸ Pause @{u}", callback_data=f"ps:{u}")])
        rows.append([InlineKeyboardButton(f"Re-login @{u}", callback_data=f"rl:{u}"),
                     InlineKeyboardButton("Remove", callback_data=f"rm?:{u}")])
        if a.get("status") in ("private", "link_failed"):
            rows.append([InlineKeyboardButton(f"Retry link @{u}", callback_data=f"lk:{u}")])
    rows.append([InlineKeyboardButton("Add account", callback_data="add"), InlineKeyboardButton("Back", callback_data="dash")])
    return InlineKeyboardMarkup(rows)


async def accounts_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    c = core_of(ctx)
    for u, a in sorted(c.state["accounts"].items()):
        if a.get("pic", "").startswith("data:image/jpeg;base64,"):
            import base64
            import io
            try:
                await update.effective_message.reply_photo(io.BytesIO(base64.b64decode(a["pic"].split(",", 1)[1])),
                                                           caption=f"@{u}")
            except TelegramError:
                pass
    await update.effective_message.reply_text(await accounts_text(c), parse_mode=ParseMode.HTML,
                                              reply_markup=acc_kb(c), disable_web_page_preview=True)


async def add_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    ctx.user_data["flow"] = {"step": "username"}
    await update.effective_message.reply_text(
        "Send the Instagram username to add (it must be a public account you own).\n/cancel to stop.")


async def remove_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    if not ctx.args:
        await update.message.reply_text("Usage: /remove username")
        return
    await do_remove(update.message, core_of(ctx), ctx.args[0].lstrip("@").lower())


def _pick_account(c: Core, args) -> str | None:
    if args:
        return args[0].lstrip("@").lower()
    accs = list(c.state["accounts"])
    return accs[0] if len(accs) == 1 else None


async def pause_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    c = core_of(ctx)
    u = _pick_account(c, ctx.args)
    if not u:
        await update.message.reply_text("Usage: /pause username")
        return
    ok = await c.owner_pause(u)
    await update.message.reply_text(f"⏸ @{u} paused. /resume {u} to start it again." if ok else "Unknown account.")


async def resume_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    c = core_of(ctx)
    u = _pick_account(c, ctx.args)
    if not u:
        await update.message.reply_text("Usage: /resume username")
        return
    ok = await c.owner_resume(u)
    msg = (f"▶️ @{u} resumed." + ("" if c.state.get("worker_on") else " The worker is off; tap Start worker.")
           + " If Instagram blocks again, let it rest.") if ok else "Unknown account."
    await update.message.reply_text(msg)


async def do_remove(msg, c: Core, u: str):
    if not c.acc(u):
        await msg.reply_text(f"@{u} isn't in your list.")
        return
    m = await msg.reply_text(f"Unlinking @{u}…")
    r = await c.remove_account(u)
    if r.get("checking"):
        await m.edit_text(f"PR.SOCIAL is checking @{u} before it can be unlinked. Try again in a few minutes.")
    elif r.get("return_needed"):
        await m.edit_text(f"PR.SOCIAL says @{u} is gone and wants its earnings returned before unlinking "
                          f"(Developer area → Return).")
    else:
        await m.edit_text(f"@{u} removed. Its saved login was deleted." + (f" (PR.SOCIAL: {r['error']})" if r.get("error") else ""))


async def cancel_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    ctx.user_data.pop("flow", None)
    hit = core_of(ctx).cancel_code()
    await update.message.reply_text("Stopped." if hit else "Nothing to cancel.")


async def setkey_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    key = ctx.args[0] if ctx.args else ""
    try:
        await update.message.delete()
    except TelegramError:
        pass
    if not key:
        ctx.user_data["flow"] = {"step": "apikey"}
        await update.effective_chat.send_message("Send the new PR.SOCIAL API key (starts with prsa_). "
                                                 "I'll delete your message right away.")
        return
    await apply_key(update.effective_chat, core_of(ctx), key)


async def apply_key(chat, c: Core, key: str):
    m = await chat.send_message("Testing the key…")
    r = await c.set_key(key)
    if r["ok"]:
        await m.edit_text(f"Saved and working: {r['masked']}. It's stored encrypted.")
    else:
        await m.edit_text(r["error"])


async def defaultkey_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    info = await core_of(ctx).reset_key()
    await update.message.reply_text(f"Back to the default key {info['masked']}.")


def settings_text(c: Core) -> str:
    s = c.settings()
    k = c.api_key_info()
    return (f"<b>Settings</b>\nGap between actions: {s['min_gap']}s + up to {s['jitter']}s\n"
            f"Per account: max {s['max_hour']}/hour, {s['max_day']}/day\n"
            f"Active hours: {s['active_from']:02d}:00–{s['active_to']:02d}:00 WAT\n"
            f"Follows {'on' if s['follows'] else 'off'} · Likes {'on' if s['likes'] else 'off'} · "
            f"Ping each task {'on' if s['notify_each'] else 'off'}\n"
            f"API key: {esc(k['masked'])} ({k['source']})\n\n"
            "Change pacing with e.g. <code>/settings max_day 60</code> or in the app.")


async def settings_cmd(update: Update, ctx):
    if not await guard(update, ctx):
        return
    c = core_of(ctx)
    if len(ctx.args) >= 2:
        await c.update_settings({ctx.args[0]: (ctx.args[1].lower() in ("on", "true", "1", "yes"))
                                 if ctx.args[1].lower() in ("on", "off", "true", "false", "yes", "no")
                                 else ctx.args[1]})
    await update.effective_message.reply_text(settings_text(c), parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------- text + callbacks
async def on_text(update: Update, ctx):
    if not await guard(update, ctx):
        return
    c = core_of(ctx)
    text = (update.message.text or "").strip()
    flow = ctx.user_data.get("flow")
    if c.code_waits and not flow:
        parts = text.split()
        if len(parts) == 2 and any(ch.isdigit() for ch in parts[1]):
            who = c.submit_code(parts[0].lstrip("@").lower(), parts[1])
        else:
            who = c.submit_code(None, text)
        if who:
            await update.message.reply_text(f"Code sent for @{who}. Checking…")
            return
        if len(c.code_waits) > 1:
            await update.message.reply_text("Several accounts are waiting for codes. Send 'username code', "
                                            "or use the app.")
            return
    if not flow:
        await update.message.reply_text("Tap a button or send /help.", reply_markup=main_kb(c))
        return
    if flow["step"] == "username":
        name = text.lstrip("@").split("instagram.com/")[-1].strip("/").split("?")[0].lower()
        if not name or len(name) > 30 or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789._" for ch in name):
            await update.message.reply_text("That doesn't look like an Instagram username. Try again or /cancel.")
            return
        flow.update(step="password", username=name)
        await update.message.reply_text(f"Now send the password for @{name}. I'll delete your message right away "
                                        f"and store it encrypted. Instagram may then ask for a code, which I'll "
                                        f"request here.")
        return
    if flow["step"] == "password":
        pw = text
        try:
            await update.message.delete()
        except TelegramError:
            pass
        ctx.user_data.pop("flow", None)
        name = flow["username"]
        m = await update.effective_chat.send_message(f"Logging in to @{name}… this can take up to a minute.")

        async def job():
            await c.add_account(name, pw)
            a = c.acc(name) or {}
            if a.get("status") == "active":
                await m.edit_text(f"@{name} added and linked.", reply_markup=main_kb(c))
            else:
                await m.edit_text(f"@{name} not linked: {a.get('last_error') or 'unknown problem'}",
                                  reply_markup=acc_kb(c))
        ctx.application.create_task(job())
        return
    if flow["step"] == "apikey":
        try:
            await update.message.delete()
        except TelegramError:
            pass
        ctx.user_data.pop("flow", None)
        await apply_key(update.effective_chat, c, text)


async def on_cb(update: Update, ctx):
    if not await guard(update, ctx):
        return
    q = update.callback_query
    c = core_of(ctx)
    data = q.data or ""
    await q.answer()
    if data == "status":
        await q.message.reply_text(status_text(c), parse_mode=ParseMode.HTML, reply_markup=status_kb(c),
                                   disable_web_page_preview=True)
    elif data == "status:r":
        try:
            await q.edit_message_text(status_text(c), parse_mode=ParseMode.HTML, reply_markup=status_kb(c),
                                      disable_web_page_preview=True)
        except TelegramError:
            pass
    elif data == "dash":
        try:
            await q.edit_message_text(await dash_text(c, True), parse_mode=ParseMode.HTML, reply_markup=main_kb(c),
                                      disable_web_page_preview=True)
        except TelegramError:
            pass
    elif data in ("w:on", "w:off"):
        r = await ctx.application.bot_data["worker"].set_on(data == "w:on")
        if not r["ok"]:
            await q.message.reply_text(r["error"])
        try:
            await q.edit_message_text(await dash_text(c), parse_mode=ParseMode.HTML, reply_markup=main_kb(c),
                                      disable_web_page_preview=True)
        except TelegramError:
            pass
    elif data == "tg":
        await q.message.reply_text(TG_TEXT, parse_mode=ParseMode.HTML, reply_markup=tg_kb(),
                                   disable_web_page_preview=True)
    elif data == "acc":
        await accounts_cmd(update, ctx)
    elif data == "add":
        await add_cmd(update, ctx)
    elif data == "svc":
        await c.refresh_services(force=True)
        lines = [f"{esc(v.get('name'))}: {money(v.get('reward'))}/action, {v.get('available')} open orders, "
                 f"{v.get('slots')} slots" for v in c.services] or ["No services right now."]
        await q.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
    elif data == "set":
        await q.message.reply_text(settings_text(c), parse_mode=ParseMode.HTML)
    elif data.startswith("rm?:"):
        u = data[4:]
        await q.message.reply_text(f"Remove @{u}? It will be unlinked from PR.SOCIAL and its saved login deleted.",
                                   reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Yes, remove", callback_data=f"rm:{u}"),
                                                                       InlineKeyboardButton("Keep", callback_data="acc")]]))
    elif data.startswith("ps:") or data.startswith("rs:"):
        u = data[3:]
        ok = await (c.owner_pause(u) if data.startswith("ps:") else c.owner_resume(u))
        if not ok:
            await q.message.reply_text("Unknown account.")
        else:
            await q.message.reply_text(f"⏸ @{u} paused." if data.startswith("ps:") else
                                       f"▶️ @{u} resumed. If Instagram blocks again, let it rest.")
        try:
            await q.edit_message_reply_markup(reply_markup=acc_kb(c))
        except TelegramError:
            pass
    elif data.startswith("rm:"):
        await do_remove(q.message, c, data[3:])
    elif data.startswith("rl:"):
        u = data[3:]
        m = await q.message.reply_text(f"Logging in to @{u} again…")

        async def job():
            a = c.acc(u)
            if a:
                a["status"] = "logging_in"
                ok = await c._login_and_link(u, fresh=False)
                await m.edit_text(f"@{u} is back." if ok else f"@{u}: {c.acc(u).get('last_error')}")
        ctx.application.create_task(job())
    elif data.startswith("lk:"):
        u = data[3:]
        m = await q.message.reply_text(f"Linking @{u}…")

        async def job2():
            ok = await c._login_and_link(u, fresh=False)
            await m.edit_text(f"@{u} linked." if ok else f"@{u}: {c.acc(u).get('last_error')}")
        ctx.application.create_task(job2())


# ---------------------------------------------------------------- setup
async def set_menu(app: Application):
    try:
        if app_url():
            await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("Dashboard", WebAppInfo(app_url())))
    except TelegramError as e:
        log.info("menu button: %s", e)


async def post_init(app: Application):
    try:
        await app.bot.set_my_commands([BotCommand(c, d) for c, d in (
            ("status", "Worker status: awake, sleeping, paused"), ("dash", "Dashboard"),
            ("add", "Add Instagram account"), ("accounts", "Accounts"),
            ("telegram", "Add / watch Telegram accounts"),
            ("pause", "Pause an account: /pause username"), ("resume", "Resume an account now"),
            ("worker", "Start/stop: /worker on|off"), ("settings", "Pacing"), ("setkey", "Use another API key"),
            ("app", "Open the app"), ("help", "Help"), ("cancel", "Stop the current step"))])
        await app.bot.set_my_short_description("Private PR.SOCIAL earnings dashboard and worker.")
    except TelegramError as e:
        log.info("commands: %s", e)
    await set_menu(app)


def register(app: Application):
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler(["dash", "dashboard"], dash))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("app", app_cmd))
    app.add_handler(CommandHandler("worker", worker_cmd))
    app.add_handler(CommandHandler("accounts", accounts_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler(["telegram", "tg"], telegram_cmd))
    app.add_handler(CommandHandler("remove", remove_cmd))
    app.add_handler(CommandHandler("pause", pause_cmd))
    app.add_handler(CommandHandler("resume", resume_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("setkey", setkey_cmd))
    app.add_handler(CommandHandler("defaultkey", defaultkey_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))


def make_notifier(app: Application, c: Core):
    async def notify(text: str, **kw):
        if not c.owner:
            return
        log.info("NOTIFY owner: %s", text.splitlines()[0][:120])
        await app.bot.send_message(c.owner, text, disable_web_page_preview=True)
    return notify


async def daily_summary_loop(app: Application, c: Core):
    sent = None
    while True:
        await asyncio.sleep(300)
        n = local_now()
        if n.hour == 22 and sent != n.date() and c.owner and c.state["accounts"]:
            sent = n.date()
            try:
                s = await c.snapshot()
                d = s["earnings"]["today"]
                await app.bot.send_message(c.owner, f"Today: {d['done']} tasks, {money(d['earned'])} earned, "
                                                    f"{money(d['pending'])} awaiting PR.SOCIAL's check.")
            except Exception as e:  # noqa: BLE001
                log.info("summary failed: %s", e)


async def keepalive_loop(c: Core):
    """Render free sleeps after 15 min without traffic. Ping ourselves only while the worker is on."""
    if not config.PUBLIC_URL:
        return
    import httpx
    async with httpx.AsyncClient(timeout=30) as h:
        while True:
            await asyncio.sleep(540)
            if c.state.get("worker_on"):
                try:
                    await h.get(config.PUBLIC_URL + "/health")
                except Exception:  # noqa: BLE001
                    pass


async def set_bot_photo(app: Application, c: Core, path: str):
    """Bot API setMyProfilePhoto (InputProfilePhotoStatic). Done once; result kept in state."""
    if c.state.get("photo_set"):
        return
    try:
        import json

        import httpx
        with open(path, "rb") as f:
            data = f.read()
        url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/setMyProfilePhoto"
        async with httpx.AsyncClient(timeout=60) as h:
            r = await h.post(url, data={"photo": json.dumps({"type": "static", "photo": "attach://logo"})},
                             files={"logo": ("logo.jpg", data, "image/jpeg")})
        j = r.json()
        c.state["photo_result"] = {"ok": bool(j.get("ok")), "description": j.get("description", "")[:200]}
        if j.get("ok"):
            c.state["photo_set"] = True
        await c.save()
        log.info("setMyProfilePhoto: %s", c.state["photo_result"])
    except Exception as e:  # noqa: BLE001
        c.state["photo_result"] = {"ok": False, "description": e.__class__.__name__}
        log.info("setMyProfilePhoto failed: %s", e.__class__.__name__)
