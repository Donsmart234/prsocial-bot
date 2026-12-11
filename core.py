"""Shared state + business logic: owner, settings, the owner's custom API key, Instagram accounts (encrypted logins and
sessions), the earnings ledger, code requests from Instagram, and the dashboard snapshot used by chat and Mini App."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import config
import ig
import secure
from prsocial import PRSocial
from store import Store

log = logging.getLogger("core")
TZ = ZoneInfo(config.TZ)

DEFAULT_SETTINGS = {
    "min_gap": 90,          # seconds between two actions on one account (PR.SOCIAL asks 15 s; we stay well above)
    "jitter": 60,           # + random 0..jitter seconds
    "max_hour": 12,         # our own cap per account per hour (PR.SOCIAL's pace caps apply on top)
    "max_day": 80,          # our own cap per account per day
    "active_from": 7,       # local hour the worker may start acting (WAT)
    "active_to": 23,        # local hour it stops (exclusive)
    "follows": True,
    "likes": True,
    "notify_each": False,   # ping on every completed task (off: only problems + daily summary)
}
SETTING_LIMITS = {"min_gap": (20, 3600), "jitter": (0, 3600), "max_hour": (1, 60), "max_day": (1, 500),
                  "active_from": (0, 23), "active_to": (1, 24)}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat()


def local_now() -> datetime:
    return datetime.now(TZ)


def _parse_iso(ts):
    try:
        return datetime.fromisoformat(ts) if ts else None
    except (TypeError, ValueError):
        return None


class Core:
    def __init__(self, store: Store):
        self.store = store
        self.state: dict = {}
        self.api = PRSocial(self.api_key)
        self.ig: dict[str, ig.Account] = {}         # live Instagram clients
        self.code_waits: dict[str, dict] = {}        # username -> {kind, detail, future, asked}
        self.jobs: dict[str, dict] = {}              # username -> {stage, error, started}
        self.running: dict[str, dict] = {}           # username -> current task
        self.services: list = []
        self.services_at = 0.0
        self.limits: dict = {}
        self.limits_at = 0.0
        self.confirm: dict = {}
        self.events: list[dict] = []                 # recent activity (memory)
        self.notify_cb = None                        # async fn(text, **kw)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.worker_wake = asyncio.Event()
        self._save_lock = asyncio.Lock()
        self.ledger_cache: list[dict] = []
        self.ledger_at = 0.0
        self.worker_ref = None                       # Worker, set by Worker.__init__ (for its cooldowns)
        self.next_check_at: str | None = None        # when the worker loop looks again (ISO, UTC)
        self.waiting_orders = False                  # last look found no order to take
        self.waiting_reason = ""
        self.last_status_state: str | None = None

    # ---- persistence ---------------------------------------------------------------------------------
    async def load(self):
        self.state = await self.store.load_state() or {}
        self.state.setdefault("accounts", {})
        self.state.setdefault("settings", {})
        self.state.setdefault("totals", {"reported": 0.0, "count": 0, "paid": 0.0, "paid_count": 0})
        self.state.setdefault("worker_on", False)
        for k, v in DEFAULT_SETTINGS.items():
            self.state["settings"].setdefault(k, v)

    async def save(self):
        async with self._save_lock:
            await self.store.save_state(self.state)

    # ---- owner -----------------------------------------------------------------------------------------
    @property
    def owner(self) -> int | None:
        return self.state.get("owner_id")

    def is_owner(self, uid) -> bool:
        return bool(self.owner) and int(uid) == int(self.owner)

    async def claim(self, uid: int, name: str) -> bool:
        if self.owner:
            return self.is_owner(uid)
        self.state["owner_id"] = int(uid)
        self.state["owner_name"] = name
        self.state["claimed_at"] = iso()
        await self.save()
        return True

    # ---- API key ---------------------------------------------------------------------------------------
    def api_key(self) -> str:
        custom = secure.dec(self.state.get("api_key_enc"))
        return custom or config.PRSOCIAL_API_KEY

    def api_key_info(self) -> dict:
        custom = secure.dec(self.state.get("api_key_enc"))
        key = custom or config.PRSOCIAL_API_KEY
        return {"source": "custom" if custom else ("default" if config.PRSOCIAL_API_KEY else "none"),
                "masked": secure.mask_key(key), "set_at": self.state.get("api_key_set_at") if custom else None,
                "last_test": self.state.get("api_key_test")}

    async def test_key(self, key: str | None = None) -> dict:
        key = (key or "").strip() or self.api_key()
        if not key:
            return {"ok": False, "error": "no_api_key"}
        r = await self.api.services(key=key)
        if "services" in r:
            res = {"ok": True, "services": len(r["services"]),
                   "open": sum(int(s.get("available") or 0) for s in r["services"]), "at": iso()}
        else:
            res = {"ok": False, "error": r.get("error", "unknown"), "at": iso()}
        return res

    async def set_key(self, key: str) -> dict:
        key = key.strip()
        if not key.startswith("prsa_") or len(key) < 12:
            return {"ok": False, "error": "A PR.SOCIAL worker key starts with prsa_"}
        t = await self.test_key(key)
        if not t["ok"]:
            return {"ok": False, "error": f"PR.SOCIAL refused this key ({t['error']}). Not saved."}
        self.state["api_key_enc"] = secure.enc(key)
        self.state["api_key_set_at"] = iso()
        self.state["api_key_test"] = t
        self.services_at = 0
        await self.save()
        return {"ok": True, **self.api_key_info()}

    async def reset_key(self):
        self.state.pop("api_key_enc", None)
        self.state.pop("api_key_set_at", None)
        self.services_at = 0
        await self.save()
        return self.api_key_info()

    # ---- settings --------------------------------------------------------------------------------------
    def settings(self) -> dict:
        return dict(self.state["settings"])

    async def update_settings(self, patch: dict) -> dict:
        s = self.state["settings"]
        for k, v in (patch or {}).items():
            if k not in DEFAULT_SETTINGS:
                continue
            if isinstance(DEFAULT_SETTINGS[k], bool):
                s[k] = bool(v)
            else:
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    continue
                lo, hi = SETTING_LIMITS.get(k, (0, 10 ** 6))
                s[k] = max(lo, min(hi, v))
        if s["active_to"] <= s["active_from"]:
            s["active_to"] = min(24, s["active_from"] + 1)
        await self.save()
        return self.settings()

    # ---- events / notify -------------------------------------------------------------------------------
    def event(self, text: str, level: str = "info", account: str | None = None):
        self.events.insert(0, {"ts": iso(), "text": text, "level": level, "account": account})
        del self.events[60:]
        log.info("event[%s] %s", level, text)

    def activity(self, text: str):
        """Something the worker actually did: kept as 'last activity' (persisted with state) and logged."""
        self.state["last_activity"] = {"ts": iso(), "text": text}
        log.info("ACTIVITY %s", text)

    async def notify(self, text: str, **kw):
        if self.notify_cb:
            try:
                await self.notify_cb(text, **kw)
            except Exception as e:  # noqa: BLE001
                log.warning("notify failed: %s", e.__class__.__name__)

    # ---- Instagram codes (2FA / challenge) -------------------------------------------------------------
    def code_cb_for(self, username: str):
        """Return a blocking callback for instagrapi threads that asks the owner for a code and waits."""
        def cb(kind: str, detail: str) -> str:
            fut = asyncio.run_coroutine_threadsafe(self._ask_code(username, kind, detail), self.loop)
            try:
                return fut.result(timeout=630)
            except Exception:  # noqa: BLE001
                return ""
        return cb

    async def _ask_code(self, username: str, kind: str, detail: str) -> str:
        fut = self.loop.create_future()
        self.code_waits[username] = {"kind": kind, "detail": detail, "future": fut, "asked": iso()}
        self._job(username, "code", "")
        what = "a login code (2-step verification)" if kind == "2fa" else f"a security code sent to your {detail}"
        await self.notify(f"Instagram wants {what} for @{username}.\n\nReply here with just the code within 10 "
                          f"minutes (or open the app, Accounts). Send /cancel to stop.", code_for=username)
        try:
            return await asyncio.wait_for(fut, timeout=600)
        except asyncio.TimeoutError:
            await self.notify(f"No code arrived for @{username} in 10 minutes, so I stopped that login.")
            return ""
        finally:
            self.code_waits.pop(username, None)

    def submit_code(self, username: str | None, code: str) -> str | None:
        code = "".join(ch for ch in (code or "") if ch.isdigit())
        if not code:
            return None
        if username is None:
            if len(self.code_waits) != 1:
                return None
            username = next(iter(self.code_waits))
        w = self.code_waits.get(username)
        if not w or w["future"].done():
            return None
        w["future"].set_result(code)
        self._job(username, "verifying", "")
        return username

    def cancel_code(self, username: str | None = None) -> bool:
        names = [username] if username else list(self.code_waits)
        hit = False
        for n in names:
            w = self.code_waits.get(n)
            if w and not w["future"].done():
                w["future"].set_result("")
                hit = True
        return hit

    def _job(self, username, stage, error=""):
        j = self.jobs.setdefault(username, {"started": iso()})
        j.update({"stage": stage, "error": error, "at": iso()})

    # ---- accounts --------------------------------------------------------------------------------------
    def acc(self, username: str) -> dict | None:
        return self.state["accounts"].get(username)

    def proxy_for(self, a: dict) -> str | None:
        return secure.dec(a.get("proxy_enc")) or config.IG_PROXY or None

    async def add_account(self, username: str, password: str, proxy: str | None = None) -> None:
        """Background job: log in to Instagram, check it is public, link it on PR.SOCIAL. Progress in self.jobs."""
        username = username.strip().lstrip("@").lower()
        a = self.state["accounts"].get(username) or {"username": username, "added_at": iso()}
        a["pw_enc"] = secure.enc(password)
        if proxy:
            a["proxy_enc"] = secure.enc(proxy.strip())
        a["status"] = "logging_in"
        a["last_error"] = ""
        self.state["accounts"][username] = a
        await self.save()
        await self._login_and_link(username, fresh=True)

    async def _login_and_link(self, username: str, fresh: bool = False) -> bool:
        a = self.acc(username)
        if not a:
            return False
        self._job(username, "login", "")
        password = secure.dec(a.get("pw_enc")) or ""
        settings = None if fresh else secure.dec_json(a.get("session_enc"))
        acct = ig.Account(username, password, settings, self.proxy_for(a), self.code_cb_for(username))
        try:
            new_settings = await asyncio.to_thread(acct.login)
        except ig.IGError as e:
            kind = "auth" if e.kind == "target" else e.kind
            msg = {"auth": "Instagram refused the username or password.",
                   "challenge": "Instagram asked for a security check that wasn't completed.",
                   "throttled": "Instagram asked to wait a few minutes before logging in again.",
                   "network": "Couldn't reach Instagram from the server.",
                   "feedback": "Instagram blocked this login for now."}.get(kind, f"Login failed ({str(e)[:120]}).")
            a["status"] = "login_failed"
            a["last_error"] = msg
            self._job(username, "failed", msg)
            await self.save()
            self.event(f"@{username}: {msg}", "error", username)
            await self.notify(f"@{username}: {msg}")
            return False
        a["session_enc"] = secure.enc(new_settings)
        self.ig[username] = acct
        self._job(username, "profile", "")
        try:
            prof = await asyncio.to_thread(acct.profile)
        except ig.IGError as e:
            prof = None
            log.info("profile read failed: %s", e.kind)
        if prof:
            a.update({k: prof[k] for k in ("user_id", "full_name", "is_private", "followers", "following", "posts")})
            pic = await asyncio.to_thread(ig.thumb_b64, prof.get("pic_url"), 160, self.proxy_for(a))
            if pic:
                a["pic"] = pic
                a["pic_at"] = iso()
        if a.get("is_private"):
            a["status"] = "private"
            a["last_error"] = "The account is private. Make it public on Instagram, then tap Retry link."
            self._job(username, "failed", a["last_error"])
            await self.save()
            await self.notify(f"@{username} logged in, but it's private. PR.SOCIAL only works with public accounts. "
                              f"Make it public, then tap Retry link.")
            return False
        self._job(username, "linking", "")
        ok = await self.link(username)
        await self.save()
        return ok

    async def link(self, username: str) -> bool:
        a = self.acc(username)
        r = await self.api.accounts_add([username])
        if r.get("error"):
            a["status"] = "link_failed"
            a["last_error"] = f"PR.SOCIAL: {r['error']}"
            self._job(username, "failed", a["last_error"])
            await self.notify(f"Couldn't link @{username} on PR.SOCIAL ({r['error']}).")
            return False
        if username in (r.get("taken") or []):
            msg = "This account is already linked under another PR.SOCIAL key."
        elif username in (r.get("on_site") or []):
            msg = "This account is linked to a PR.SOCIAL profile on the website. Unlink it there first."
        elif username in (r.get("invalid") or []):
            msg = "PR.SOCIAL says the username is invalid."
        elif username in (r.get("limit_reached") or []):
            msg = "Your key's account limit is reached."
        else:
            msg = ""
        if msg:
            a["status"] = "link_failed"
            a["last_error"] = msg
            self._job(username, "failed", msg)
            await self.notify(f"@{username}: {msg}")
            return False
        for c in r.get("confirm") or []:
            if (c.get("username") or "").lower() == username:
                self.confirm[username] = c
        a["status"] = "active"
        a["linked_at"] = a.get("linked_at") or iso()
        a["last_error"] = ""
        a.pop("paused_until", None)
        self._job(username, "done", "")
        self.event(f"@{username} linked to PR.SOCIAL", "ok", username)
        await self.notify(f"@{username} is linked. PR.SOCIAL checks new accounts first; the first like is its "
                          f"confirmation test. Start the worker when you're ready.")
        self.limits_at = 0
        return True

    async def remove_account(self, username: str) -> dict:
        r = await self.api.accounts_unlink([username])
        out = {"unlinked": bool(r.get("unlinked")), "error": r.get("error"),
               "checking": username in (r.get("checking") or []),
               "return_needed": [x for x in (r.get("return_needed") or [])
                                 if (x.get("username") or "").lower() == username]}
        if out["checking"] or out["return_needed"]:
            return out
        self.state["accounts"].pop(username, None)
        self.ig.pop(username, None)
        self.confirm.pop(username, None)
        self.limits.pop(username, None)
        self.jobs.pop(username, None)
        await self.save()
        self.event(f"@{username} removed", "info", username)
        return out

    async def ensure_client(self, username: str) -> ig.Account | None:
        if username in self.ig and self.ig[username].cl is not None:
            return self.ig[username]
        a = self.acc(username)
        if not a or not a.get("session_enc"):
            return None
        ok = await self._login_and_link_session(username)
        return self.ig.get(username) if ok else None

    async def _login_and_link_session(self, username: str) -> bool:
        a = self.acc(username)
        acct = ig.Account(username, secure.dec(a.get("pw_enc")) or "", secure.dec_json(a.get("session_enc")),
                          self.proxy_for(a), self.code_cb_for(username))
        log.info("STEP @%s: restoring Instagram session", username)
        try:
            st = await asyncio.wait_for(asyncio.to_thread(acct.login), timeout=720)
        except asyncio.TimeoutError:
            log.error("STEP @%s: Instagram session restore timed out", username)
            await self.pause_account(username, 1800, "Instagram didn't answer the login in time. Retrying in 30 min.")
            return False
        except ig.IGError as e:
            log.warning("STEP @%s: session restore failed (%s: %s)", username, e.kind, str(e)[:150])
            await self.pause_account(username, 3600 * 6, f"Session restore failed ({e.kind}). Tap Re-login.",
                                     status="login_failed")
            return False
        log.info("STEP @%s: Instagram session restored", username)
        a["session_enc"] = secure.enc(st)
        self.ig[username] = acct
        await self.save()
        return True

    async def pause_account(self, username: str, seconds: int, reason: str, status: str = "paused",
                            notify: bool = True):
        a = self.acc(username)
        if not a:
            return
        a["status"] = status
        a["paused_until"] = iso(utcnow() + timedelta(seconds=seconds))
        a["last_error"] = reason
        await self.save()
        self.event(f"@{username} paused: {reason}", "warn", username)
        if notify:
            await self.notify(f"@{username} paused: {reason}")

    async def set_account_enabled(self, username: str, enabled: bool):
        a = self.acc(username)
        if not a:
            return
        a["disabled"] = not enabled
        if enabled and a.get("status") == "paused":
            a["status"] = "active"
            a.pop("paused_until", None)
        await self.save()

    async def owner_pause(self, username: str) -> bool:
        """Owner taps Pause: the account stops taking tasks until the owner resumes it."""
        a = self.acc(username)
        if not a:
            return False
        a["disabled"] = True
        await self.save()
        self.event(f"@{username} paused by you", "info", username)
        return True

    async def owner_resume(self, username: str) -> bool:
        """Owner taps Resume: clears the owner pause and any rest (also an Instagram rest), wakes the worker."""
        a = self.acc(username)
        if not a:
            return False
        a["disabled"] = False
        a.pop("paused_until", None)
        a["next_at"] = None
        if a.get("status") == "paused":
            a["status"] = "active"
        a["last_error"] = ""
        await self.save()
        self.event(f"@{username} resumed by you", "ok", username)
        self.worker_wake.set()
        return True

    def is_resting(self, username: str) -> bool:
        a = self.acc(username) or {}
        if a.get("disabled"):
            return True
        pu = a.get("paused_until")
        if not pu:
            return False
        try:
            p = _parse_iso(pu)
            return bool(p and p > utcnow())
        except Exception:  # noqa: BLE001
            return False

    # ---- PR.SOCIAL snapshots -----------------------------------------------------------------------------
    async def refresh_services(self, force=False):
        if not force and time.monotonic() - self.services_at < 90:
            return self.services
        r = await self.api.services()
        if "services" in r:
            self.services = r["services"]
            self.services_at = time.monotonic()
            ig_open = {x.get("action"): int(x.get("available") or 0) for x in self.services
                       if x.get("platform") == "instagram"}
            log.info("ACTIVITY fetched services: %d open orders %s", sum(ig_open.values()), ig_open)
        else:
            log.warning("services refresh failed: %s", r.get("error"))
        return self.services

    async def refresh_accounts_meta(self, force=False):
        if not force and time.monotonic() - self.limits_at < 240:
            return
        names = [u for u, a in self.state["accounts"].items() if a.get("status") not in ("login_failed",)]
        if not names:
            self.limits_at = time.monotonic()
            return
        self.limits_at = time.monotonic()
        r = await self.api.accounts()
        for row in r.get("accounts") or []:
            u = (row.get("username") or "").lower()
            a = self.acc(u)
            if not a:
                continue
            a["pr"] = {k: row.get(k) for k in ("status", "check_status", "check_reason", "followers", "posts",
                                                "tasks_completed", "last_task_at", "linked_at")}
            await self._settle_from_completed(u, row.get("tasks_completed"))
        lim = await self.api.accounts_limits(names)
        for row in lim.get("accounts") or []:
            self.limits[(row.get("username") or "").lower()] = row
        conf = await self.api.accounts_confirm(names)
        for u in names:
            a = self.acc(u) or {}
            l = self.limits.get(u) or {}
            log.info("STEP meta @%s: PR check %s (%s), confirm %s, like wait %s, follow wait %s, rest_until %s, "
                     "completed %s", u, (a.get("pr") or {}).get("check_status"),
                     (a.get("pr") or {}).get("check_reason"),
                     next((x.get("state") for x in (conf.get("accounts") or [])
                           if (x.get("username") or "").lower() == u), conf.get("error") or "-"),
                     (l.get("like") or {}).get("wait"), (l.get("follow") or {}).get("wait"), l.get("rest_until"),
                     (a.get("pr") or {}).get("tasks_completed"))
        if conf.get("required") is False:
            for u in names:
                self.confirm[u] = {"state": "confirmed", "required": False}
        for row in conf.get("accounts") or []:
            self.confirm[(row.get("username") or "").lower()] = row
        await self.save()

    async def _settle_from_completed(self, username: str, completed):
        """PR.SOCIAL counts completions per account; when the count grows, mark that many of our oldest
        'on_check' ledger rows for the account as paid."""
        if completed is None:
            return
        a = self.acc(username)
        seen = a.get("completed_seen")
        if seen is None:
            a["completed_seen"] = int(completed)
            return
        grow = int(completed) - int(seen)
        if grow <= 0:
            return
        a["completed_seen"] = int(completed)
        rows = [r for r in await self.store.ledger_since(iso(utcnow() - timedelta(days=4)))
                if r.get("account") == username and r.get("status") == "on_check"]
        for r in rows[:grow]:
            r["status"] = "paid"
            r["paid_at"] = iso()
            rid = r.pop("_id")
            await self.store.update_ledger(rid, r)
            self.state["totals"]["paid"] = round(self.state["totals"]["paid"] + float(r.get("reward") or 0), 6)
            self.state["totals"]["paid_count"] += 1
        self.ledger_at = 0

    # ---- ledger ------------------------------------------------------------------------------------------
    async def record(self, entry: dict) -> str:
        entry.setdefault("ts", iso())
        rid = await self.store.add_ledger(entry)
        if entry.get("status") in ("on_check", "paid"):
            day = local_now().strftime("%Y-%m-%d")
            if self.state.get("first_done_day") != day:
                self.state["first_done_day"] = day
                log.info("STATE first task of the day done (@%s %s)", entry.get("account"), entry.get("action"))
                await self.notify(f"✅ First task done today: @{entry.get('account')} {entry.get('action')} "
                                  f"(+${float(entry.get('reward') or 0):.5f}, "
                                  f"{'awaiting check' if entry['status'] == 'on_check' else 'paid'}).")
            t = self.state["totals"]
            t["reported"] = round(t["reported"] + float(entry.get("reward") or 0), 6)
            t["count"] += 1
            if entry["status"] == "paid":
                t["paid"] = round(t["paid"] + float(entry.get("reward") or 0), 6)
                t["paid_count"] += 1
        self.ledger_at = 0
        return rid

    async def ledger(self) -> list[dict]:
        if time.monotonic() - self.ledger_at > 20:
            try:
                self.ledger_cache = await self.store.ledger_since(iso(utcnow() - timedelta(days=8)))
                self.ledger_at = time.monotonic()
            except Exception as e:  # noqa: BLE001
                log.warning("ledger read failed: %s", e)
        return self.ledger_cache

    # ---- dashboard -----------------------------------------------------------------------------------------
    async def snapshot(self, refresh: bool = False) -> dict:
        await self.refresh_services(force=refresh)
        rows = await self.ledger()
        now_l = local_now()
        start_today = now_l.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        start_7 = start_today - timedelta(days=6)

        def summ(since):
            out = {"earned": 0.0, "pending": 0.0, "done": 0, "failed": 0}
            for r in rows:
                try:
                    ts = datetime.fromisoformat(r["ts"])
                except (KeyError, ValueError):
                    continue
                if ts < since:
                    continue
                st = r.get("status")
                if st == "paid":
                    out["earned"] += float(r.get("reward") or 0)
                    out["done"] += 1
                elif st == "on_check":
                    out["pending"] += float(r.get("reward") or 0)
                    out["done"] += 1
                elif st in ("failed", "ignored", "cancelled"):
                    out["failed"] += 1
            out["earned"] = round(out["earned"], 5)
            out["pending"] = round(out["pending"], 5)
            return out

        t = self.state["totals"]
        accounts = []
        for u, a in sorted(self.state["accounts"].items()):
            lim = self.limits.get(u) or {}
            conf = self.confirm.get(u) or {}
            accounts.append({
                "username": u, "full_name": a.get("full_name", ""), "pic": a.get("pic", ""),
                "status": a.get("status"), "disabled": bool(a.get("disabled")),
                "last_error": a.get("last_error", ""), "paused_until": a.get("paused_until"),
                "followers": a.get("followers"), "posts": a.get("posts"), "is_private": a.get("is_private"),
                "check_status": (a.get("pr") or {}).get("check_status"),
                "check_reason": (a.get("pr") or {}).get("check_reason"),
                "tasks_completed": (a.get("pr") or {}).get("tasks_completed"),
                "confirm": {k: conf.get(k) for k in ("state", "how", "retry_after", "post_url", "until",
                                                      "confirmed_at")},
                "limits": {k: lim.get(k) for k in ("like", "follow", "warmup", "rest_until")},
                "today": a.get("day_count", 0) if a.get("day_key") == now_l.strftime("%Y-%m-%d") else 0,
                "next_at": a.get("next_at"), "logged_in": u in self.ig,
                "job": self.jobs.get(u), "code_wait": ({"kind": self.code_waits[u]["kind"],
                                                         "detail": self.code_waits[u]["detail"]}
                                                        if u in self.code_waits else None),
            })
        services = [{"service_id": s.get("service_id"), "name": s.get("name"), "action": s.get("action"),
                     "platform": s.get("platform"), "reward": s.get("reward"), "available": s.get("available"),
                     "slots": s.get("slots"), "queued": s.get("queued"), "delay": s.get("delay"),
                     "rates": s.get("rates")} for s in self.services]
        return {
            "now": iso(), "owner": self.state.get("owner_name"),
            "worker": {"on": bool(self.state.get("worker_on")), "since": self.state.get("worker_since"),
                       "in_hours": self.in_active_hours(), "note": self.state.get("worker_note", "")},
            "earnings": {"today": summ(start_today), "week": summ(start_7),
                         "total": {"earned": round(t["paid"], 5),
                                   "pending": round(max(0.0, t["reported"] - t["paid"]), 5),
                                   "done": t["count"]}},
            "running": [dict(v, account=k) for k, v in self.running.items()],
            "accounts": accounts, "services": services,
            "recent": [r for r in sorted(rows, key=lambda r: r.get("ts", ""), reverse=True)[:25]],
            "events": self.events[:25], "settings": self.settings(), "api_key": self.api_key_info(),
            "api_error": self.api.last_error, "status": self.worker_status(),
        }

    def in_active_hours(self) -> bool:
        s = self.state["settings"]
        h = local_now().hour
        return s["active_from"] <= h < s["active_to"]

    def next_wake(self) -> datetime:
        """Next local start of active hours (today if still ahead, else tomorrow), as aware local datetime."""
        n = local_now()
        w = n.replace(hour=self.state["settings"]["active_from"], minute=0, second=0, microsecond=0)
        if w <= n:
            w = (w + timedelta(days=1)).replace(hour=self.state["settings"]["active_from"])
        return w

    def next_sleep(self) -> datetime:
        n = local_now()
        to = self.state["settings"]["active_to"]
        if to >= 24:
            return (n + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return n.replace(hour=to, minute=0, second=0, microsecond=0)

    def worker_status(self) -> dict:
        """One clear answer to 'is the worker awake?': off | sleeping | paused | working | pacing | waiting."""
        s = self.state["settings"]
        now = utcnow()
        la = self.state.get("last_activity") or {}
        out = {"state": "off", "label": "Off", "detail": "", "task": None, "since": self.state.get("worker_since"),
               "last_activity_at": la.get("ts"), "last_activity": la.get("text", ""),
               "next_check_at": None, "next_action_at": None, "wakes_at": None, "sleeps_at": None,
               "paused_until": None, "reason": "",
               "active_hours": f"{s['active_from']:02d}:00–{s['active_to'] % 24:02d}:00"}
        if not self.state.get("worker_on"):
            out["detail"] = self.state.get("worker_note") or "Worker is switched off"
            return out
        out["next_check_at"] = self.next_check_at
        if not self.in_active_hours():
            w = self.next_wake()
            out.update(state="sleeping", label=f"Sleeping · wakes {w.strftime('%H:%M')}", wakes_at=iso(w),
                       detail=f"Outside active hours ({out['active_hours']} WAT)", next_check_at=iso(w))
            return out
        out["sleeps_at"] = iso(self.next_sleep())
        if self.running:
            u, t = next(iter(self.running.items()))
            out.update(state="working", label="Awake · working",
                       task={"account": u, "action": t.get("action"), "url": t.get("url"),
                             "reward": t.get("reward"), "since": t.get("since")},
                       detail=f"@{u} · {t.get('action')}")
            return out
        wk = self.worker_ref
        mono = time.monotonic()
        cool = max(self.api.blocked_until, getattr(wk, "key_cool", 0.0)) - mono
        if cool > 1:
            until = now + timedelta(seconds=cool)
            out.update(state="paused", label="Paused", paused_until=iso(until),
                       reason="PR.SOCIAL asked to slow down / was unavailable", detail="Retrying automatically")
            return out
        workable, paused, ready = [], [], []
        for u, a in self.state["accounts"].items():
            if a.get("disabled") or a.get("status") not in ("active", "paused"):
                continue
            workable.append(u)
            ends, why = [], []
            pu = _parse_iso(a.get("paused_until"))
            if pu and pu > now:
                ends.append(pu)
                why.append(a.get("last_error") or "Instagram warning")
            ru = _parse_iso(a.get("pr_rest_until"))
            if ru and ru > now:
                ends.append(ru)
                why.append("account_paused on PR.SOCIAL (resting)")
            lr = _parse_iso((self.limits.get(u) or {}).get("rest_until"))
            if lr and lr > now:
                ends.append(lr)
                why.append("PR.SOCIAL rest period")
            if ends:
                paused.append((max(ends), u, why[0]))
                continue
            if wk is not None:
                ready.append((wk._ready_in(u, a), u))
            else:
                na = _parse_iso(a.get("next_at"))
                ready.append((max(0.0, (na - now).total_seconds()) if na else 0.0, u))
        if not workable:
            out.update(state="paused", label="Paused", reason="No Instagram account is ready (add or re-login one)")
            out["detail"] = out["reason"]
            return out
        if not ready:
            end, u, why = min(paused)
            out.update(state="paused", label="Paused", paused_until=iso(end), reason=f"@{u}: {why}",
                       detail=f"Resumes {end.astimezone(TZ).strftime('%H:%M')} WAT")
            return out
        secs, u = min(ready)
        if self.waiting_orders:
            out.update(state="waiting", label="Awake · waiting for orders",
                       detail=self.waiting_reason or "No open order right now; checking again soon")
            return out
        if secs > 1:
            out.update(state="pacing", label=f"Pacing · next action in {int(secs)}s",
                       next_action_at=iso(now + timedelta(seconds=secs)), detail=f"@{u} next")
            return out
        out.update(state="waiting", label="Awake · waiting for orders", detail="Looking for the next order")
        return out
