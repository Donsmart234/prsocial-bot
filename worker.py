"""Background worker: takes PR.SOCIAL orders one account at a time (single-order flow), performs the follow/like on
Instagram with that account, and reports it. Conservative by design: our own gap/hour/day caps and active hours on top
of PR.SOCIAL's pace caps, strict retry_after handling, and any Instagram warning pauses the account."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime, timedelta

import ig
from core import Core, iso, local_now, utcnow

log = logging.getLogger("worker")


def _parse(ts):
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


class Worker:
    def __init__(self, core: Core):
        self.core = core
        self.cool: dict[tuple, float] = {}     # (account, service_id) -> monotonic time it may ask again
        self.key_cool = 0.0
        self.err_streak: dict[str, int] = {}
        self.backoff = 0
        self.last_tick_at: float = 0.0          # monotonic heartbeat of the loop
        self.last_tick_iso: str | None = None
        self.tick_count = 0
        self.last_step = "not started"
        self.last_exception: dict | None = None
        self.requeue_at: dict[str, float] = {}  # account -> monotonic time we may re-queue its PR.SOCIAL check
        core.worker_ref = self

    def step(self, text: str):
        """Every loop step goes to the Render log so idle time is never silent."""
        self.last_step = text
        log.info("STEP %s", text)

    # ---- control -----------------------------------------------------------------------------------
    async def set_on(self, on: bool, by_owner: bool = True) -> dict:
        c = self.core
        if on:
            t = await c.test_key()
            if not t["ok"]:
                return {"ok": False, "error": f"PR.SOCIAL key problem: {t['error']}"}
            if not any(a.get("status") == "active" and not a.get("disabled") for a in c.state["accounts"].values()):
                return {"ok": False, "error": "Add and link an Instagram account first."}
        c.state["worker_on"] = bool(on)
        c.state["worker_since"] = iso() if on else None
        c.state["worker_note"] = ""
        c.state["phase"] = ("awake" if c.in_active_hours() else "asleep") if on else None
        log.info("STATE worker switched %s (%s)", "ON" if on else "OFF",
                 c.state["phase"] or "off")
        await c.save()
        c.event("Worker started" if on else "Worker stopped", "ok" if on else "info")
        c.worker_wake.set()
        return {"ok": True, "on": bool(on)}

    # ---- loop --------------------------------------------------------------------------------------------
    async def run(self):
        c = self.core
        log.info("STATE worker loop started (worker_on=%s)", bool(c.state.get("worker_on")))
        while True:
            self.last_tick_at = time.monotonic()
            self.last_tick_iso = iso()
            self.tick_count += 1
            try:
                wait = await self.tick()
            except asyncio.CancelledError:
                log.warning("STATE worker loop cancelled")
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("worker tick crashed")
                self.last_exception = {"at": iso(), "where": "tick", "error": f"{e.__class__.__name__}: {str(e)[:200]}"}
                c.event(f"Worker error: {e.__class__.__name__}", "error")
                wait = 60
            wait = max(3, min(float(wait or 0), 120))
            c.next_check_at = iso(utcnow() + timedelta(seconds=wait))
            self._log_status_change()
            self.last_tick_at = time.monotonic()
            c.worker_wake.clear()
            try:
                await asyncio.wait_for(c.worker_wake.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    def _log_status_change(self):
        c = self.core
        try:
            st = c.worker_status()
        except Exception as e:  # noqa: BLE001
            log.warning("status failed: %s", e)
            return
        key = st["state"]
        if key != c.last_status_state:
            log.info("STATE status %s -> %s (%s%s)", c.last_status_state, key, st["label"],
                     f"; {st['reason'] or st['detail']}" if (st.get("reason") or st.get("detail")) else "")
            c.last_status_state = key

    async def _phase(self, awake: bool):
        """Wake / sleep transitions while the worker is on: log + tell the owner once per change."""
        c = self.core
        new = "awake" if awake else "asleep"
        old = c.state.get("phase")
        if old == new:
            return
        c.state["phase"] = new
        s = c.state["settings"]
        if awake:
            log.info("STATE woke up (active hours %02d:00-%02d:00 WAT)", s["active_from"], s["active_to"] % 24)
            c.activity("Woke up for active hours")
            c.event("Worker woke up", "ok")
            if old is not None:
                await c.notify(f"☀️ Worker woke up. Active until {s['active_to'] % 24:02d}:00 WAT; "
                               f"I'll take orders at the safe pace.")
        else:
            log.info("STATE going to sleep (outside active hours; wakes %02d:00 WAT)", s["active_from"])
            c.activity("Went to sleep (outside active hours)")
            c.event("Worker going to sleep", "info")
            if old is not None:
                d = (await c.snapshot())["earnings"]["today"] if c.state["accounts"] else None
                extra = f" Today: {d['done']} tasks." if d else ""
                await c.notify(f"🌙 Worker going to sleep. Wakes at {s['active_from']:02d}:00 WAT.{extra}")
        await c.save()

    async def tick(self) -> float:
        c = self.core
        if not c.state.get("worker_on"):
            self.step("tick: worker is off")
            return 60
        if not c.in_active_hours():
            c.state["worker_note"] = "Resting outside active hours"
            await self._phase(False)
            to_wake = (c.next_wake() - local_now()).total_seconds()
            self.step(f"tick: sleeping, local {local_now().strftime('%H:%M')} WAT, wakes in {int(to_wake)}s")
            return max(3.0, min(300.0, to_wake + 2))
        await self._phase(True)
        c.state["worker_note"] = ""
        now = time.monotonic()
        if now < self.key_cool or now < c.api.blocked_until:
            w = max(self.key_cool, c.api.blocked_until) - now
            self.step(f"tick: PR.SOCIAL cooldown, {int(w)}s left")
            return w
        await c.refresh_services()
        await c.refresh_accounts_meta()
        open_ = {s.get("action"): int(s.get("available") or 0) for s in c.services
                 if s.get("platform") == "instagram"}
        self.step(f"tick #{self.tick_count}: awake, open orders {open_ or 'none (services not loaded)'}"
                  + (f", PR.SOCIAL last error {c.api.last_error}" if c.api.last_error else ""))
        soonest = 120.0
        for u, a in list(c.state["accounts"].items()):
            if not c.state.get("worker_on"):
                break
            ready_in = self._ready_in(u, a)
            if ready_in > 0:
                why = self._why_not_ready(u, a)
                self.step(f"@{u}: not ready for {int(ready_in)}s ({why})")
                soonest = min(soonest, ready_in)
                continue
            try:
                await asyncio.wait_for(self.work_one(u, a), timeout=900)
            except asyncio.TimeoutError:
                log.error("STEP @%s: work_one timed out after 900 s; moving on", u)
                self.last_exception = {"at": iso(), "where": f"work_one @{u}", "error": "timeout 900s"}
                c.running.pop(u, None)
                a["next_at"] = iso(utcnow() + timedelta(seconds=300))
            soonest = min(soonest, max(5.0, self._ready_in(u, a)))
        return soonest

    def _why_not_ready(self, u: str, a: dict) -> str:
        if a.get("disabled"):
            return "disabled"
        if a.get("status") not in ("active", "paused"):
            return f"status {a.get('status')}"
        pu = _parse(a.get("paused_until"))
        if pu and pu > utcnow():
            return f"paused: {a.get('last_error') or ''}"[:120]
        na = _parse(a.get("next_at"))
        if na and na > utcnow():
            return "pacing / waiting for next_at"
        return "own hour/day cap reached"

    def _ready_in(self, u: str, a: dict) -> float:
        if a.get("disabled") or a.get("status") not in ("active", "paused"):
            return 600
        pu = _parse(a.get("paused_until"))
        if pu and pu > utcnow():
            return (pu - utcnow()).total_seconds()
        if a.get("status") == "paused":
            a["status"] = "active"
        na = _parse(a.get("next_at"))
        if na and na > utcnow():
            return (na - utcnow()).total_seconds()
        s = self.core.state["settings"]
        day = local_now().strftime("%Y-%m-%d")
        hour = local_now().strftime("%Y-%m-%dT%H")
        if a.get("day_key") == day and a.get("day_count", 0) >= s["max_day"]:
            return 1800
        if a.get("hour_key") == hour and a.get("hour_count", 0) >= s["max_hour"]:
            return 3600 - local_now().minute * 60 - local_now().second + 5
        return 0

    def _schedule(self, a: dict, extra: float = 0):
        s = self.core.state["settings"]
        gap = s["min_gap"] + random.uniform(0, s["jitter"]) + extra
        a["next_at"] = iso(utcnow() + timedelta(seconds=gap))

    def _count(self, a: dict):
        day = local_now().strftime("%Y-%m-%d")
        hour = local_now().strftime("%Y-%m-%dT%H")
        if a.get("day_key") != day:
            a["day_key"], a["day_count"] = day, 0
        if a.get("hour_key") != hour:
            a["hour_key"], a["hour_count"] = hour, 0
        a["day_count"] += 1
        a["hour_count"] += 1

    def _pick_service(self, u: str) -> dict | None:
        c = self.core
        s = c.state["settings"]
        conf = (c.confirm.get(u) or {}).get("state")
        lim = c.limits.get(u) or {}
        now = time.monotonic()
        options = []
        for svc in c.services:
            if svc.get("platform") != "instagram":
                continue
            act = svc.get("action")
            if act == "follow" and not s["follows"]:
                continue
            if act == "like" and not s["likes"]:
                continue
            if act not in ("follow", "like"):
                continue
            if conf and conf != "confirmed" and act != "like":
                continue          # first like is the confirmation exam
            if int(svc.get("available") or 0) <= 0:
                continue
            if self.cool.get((u, svc["service_id"]), 0) > now:
                continue
            w = (lim.get(act) or {}).get("wait")
            if w:
                continue
            weight = 3.0 if act == "follow" else 1.0
            options.append((weight, svc))
        if not options:
            return None
        total = sum(w for w, _ in options)
        r = random.uniform(0, total)
        for w, svc in options:
            r -= w
            if r <= 0:
                return svc
        return options[-1][1]

    # ---- one action ---------------------------------------------------------------------------------------
    async def work_one(self, u: str, a: dict):
        c = self.core
        conf = c.confirm.get(u) or {}
        pr = a.get("pr") or {}
        self.step(f"@{u}: working (PR check {pr.get('check_status')}, IG confirm {conf.get('state')}"
                  f"{', post given' if conf.get('post_url') else ''}, logged in {u in c.ig})")
        if u not in c.ig:
            self.step(f"@{u}: restoring Instagram session")
        acct = await c.ensure_client(u)
        if acct is None:
            self.step(f"@{u}: no Instagram session available")
            if a.get("status") == "active":
                await c.pause_account(u, 6 * 3600, "No Instagram session. Tap Re-login.", status="login_failed")
            return
        # Confirmation via one of PR.SOCIAL's posts when they gave us one
        if conf.get("state") == "waiting" and conf.get("post_url") and not conf.get("_liked"):
            await self._confirm_like(u, a, acct, conf)
            return
        if conf.get("state") in ("checking",):
            ra = int(conf.get("retry_after") or 60)
            self.step(f"@{u}: first like is being checked by PR.SOCIAL; asking again in {ra}s")
            a["next_at"] = iso(utcnow() + timedelta(seconds=ra))
            c.limits_at = 0
            return
        if pr.get("check_status") in ("none", "pending"):
            await self._requeue_check(u, pr.get("check_status"))
        svc = self._pick_service(u)
        if svc is None:
            why = self._why_no_service(u)
            self.step(f"@{u}: no service to ask right now ({why})")
            unconfirmed = conf.get("state") in ("none", "failed", None) and conf.get("required", True) is not False
            if unconfirmed:
                ok = await self._ask_confirm_post(u)
                if ok:
                    c.waiting_orders = False
                    return
            c.waiting_orders = True
            if unconfirmed and "needs IG confirm" in why:
                c.waiting_reason = (f"@{u} must do its first like to be confirmed; PR.SOCIAL has no like order or "
                                    f"confirmation post for it right now. Checking every minute.")
                day = local_now().strftime("%Y-%m-%d")
                if c.state.get("unconfirmed_note_day") != day:
                    c.state["unconfirmed_note_day"] = day
                    await c.notify(f"ℹ️ @{u} can't start yet: PR.SOCIAL only gives follows after the account's "
                                   f"first like confirms it, and right now it has no like order or confirmation post "
                                   f"for @{u}. I'm checking every minute and will do that like as soon as one "
                                   f"comes (you'll get a 'First task done' message).")
                    await c.save()
            else:
                c.waiting_reason = f"No order for @{u} right now ({why}). Checking again soon."
            a["next_at"] = iso(utcnow() + timedelta(seconds=60))
            return
        sid = svc["service_id"]
        self.step(f"@{u}: asking PR.SOCIAL for a {svc.get('action')} order (service {sid}, "
                  f"{svc.get('available')} open)")
        r = await c.api.get_order(sid, u)
        err = r.get("error")
        if err:
            self.step(f"@{u}: getOrder {svc.get('action')} -> {err}"
                      + (f" retry_after {r.get('retry_after')}" if r.get("retry_after") else "")
                      + (f" limit {r.get('limit')}" if r.get("limit") else "")
                      + (f" confirm {r.get('confirm')}" if r.get("confirm") else ""))
            await self._order_error(u, a, sid, r)
            return
        order = r.get("response") or {}
        oid, url = order.get("id"), order.get("url")
        action = order.get("action") or svc.get("action")
        reward = float(order.get("reward") or svc.get("reward") or 0)
        c.waiting_orders = False
        log.info("ACTIVITY fetched 1 order #%s for @%s: %s %s ($%.5f)", oid, u, action, url, reward)
        c.activity(f"Fetched order #{oid}: @{u} {action}")
        c.running[u] = {"order_id": oid, "action": action, "url": url, "reward": reward, "since": iso()}
        try:
            await asyncio.sleep(random.uniform(3, 9))      # a human-ish pause before acting
            ok = await asyncio.wait_for(asyncio.to_thread(acct.do, action, url), timeout=300)
        except asyncio.TimeoutError:
            log.error("STEP @%s: Instagram %s timed out (order #%s); releasing it", u, action, oid)
            self.last_exception = {"at": iso(), "where": f"IG {action}", "error": "timeout 300s"}
            await c.api.ignore(oid, u)
            await c.record({"account": u, "order_id": oid, "action": action, "url": url, "reward": reward,
                            "status": "ignored", "note": "Instagram did not answer in time"})
            self._schedule(a, 120)
            return
        except ig.IGError as e:
            log.warning("STEP @%s: Instagram %s failed (%s: %s)", u, action, e.kind, str(e)[:150])
            await self._ig_error(u, a, oid, url, action, reward, e)
            return
        finally:
            c.running.pop(u, None)
        log.info("ACTIVITY did %s on Instagram as @%s (order #%s): %s", action, u, oid, "ok" if ok else "not confirmed")
        if not ok:
            await c.api.ignore(oid, u)
            await c.record({"account": u, "order_id": oid, "action": action, "url": url, "reward": reward,
                            "status": "ignored", "note": "Instagram did not confirm the action"})
            self._schedule(a, 60)
            return
        chk = await c.api.check(oid, u)
        log.info("ACTIVITY reported order #%s for @%s -> %s", oid, u,
                 chk.get("status") or ("ok" if chk.get("ok") else chk.get("error")))
        c.activity(f"@{u} {action} done and reported" if chk.get("ok") else f"@{u} report refused: {chk.get('error')}")
        self._count(a)
        self._schedule(a, 0)
        self.err_streak[u] = 0
        if chk.get("ok"):
            status = "on_check" if chk.get("status") == "on_check" else "paid"
            rw = float(chk.get("reward") or reward)
            await c.record({"account": u, "order_id": oid, "action": action, "url": url, "reward": rw,
                            "status": status})
            c.event(f"@{u} {action} done (+${rw:.5f}{' on check' if status == 'on_check' else ''})", "ok", u)
            if c.state["settings"].get("notify_each"):
                await c.notify(f"@{u} {action} done. +${rw:.5f} ({'awaiting check' if status == 'on_check' else 'paid'})")
            if conf.get("state") != "confirmed":
                c.limits_at = 0       # refresh confirm state soon
        else:
            await c.record({"account": u, "order_id": oid, "action": action, "url": url, "reward": reward,
                            "status": "failed", "note": chk.get("error")})
            c.event(f"@{u} report refused: {chk.get('error')}", "warn", u)
        await c.save()

    def _why_no_service(self, u: str) -> str:
        c = self.core
        s = c.state["settings"]
        conf = (c.confirm.get(u) or {}).get("state")
        lim = c.limits.get(u) or {}
        now = time.monotonic()
        parts = []
        for svc in c.services:
            if svc.get("platform") != "instagram" or svc.get("action") not in ("follow", "like"):
                continue
            act = svc["action"]
            if not s["follows" if act == "follow" else "likes"]:
                parts.append(f"{act} off in settings")
            elif conf and conf != "confirmed" and act != "like":
                parts.append(f"{act} needs IG confirm (state {conf})")
            elif int(svc.get("available") or 0) <= 0:
                parts.append(f"{act} 0 open")
            elif self.cool.get((u, svc["service_id"]), 0) > now:
                parts.append(f"{act} cooling {int(self.cool[(u, svc['service_id'])] - now)}s after empty")
            elif (lim.get(act) or {}).get("wait"):
                parts.append(f"{act} PR.SOCIAL pace wait {(lim.get(act) or {}).get('wait')}s")
        return "; ".join(parts) or "no Instagram services loaded"

    async def _ask_confirm_post(self, u: str) -> bool:
        """No like order for an unconfirmed account: ask PR.SOCIAL for one of its own posts (post=1)."""
        c = self.core
        nxt = getattr(self, "_confirm_ask_at", {}).get(u, 0)
        if time.monotonic() < nxt:
            return False
        self._confirm_ask_at = getattr(self, "_confirm_ask_at", {})
        self._confirm_ask_at[u] = time.monotonic() + 180
        r = await c.api.accounts_confirm([u], post=True)
        row = next((x for x in (r.get("accounts") or []) if (x.get("username") or "").lower() == u), None)
        self.step(f"@{u}: asked PR.SOCIAL for a confirmation post -> "
                  f"{r.get('error') or (row and {k: row.get(k) for k in ('state', 'how', 'retry_after', 'post_url', 'until')})}")
        if r.get("required") is False:
            c.confirm[u] = {"state": "confirmed", "required": False}
            return False
        if row:
            c.confirm[u] = row
            if row.get("post_url") and row.get("state") == "waiting":
                c.event(f"@{u} got PR.SOCIAL's confirmation post to like", "info", u)
                return True
        return False

    async def _requeue_check(self, u: str, check_status):
        """PR.SOCIAL only gives orders after its account check; re-POSTing /accounts/add re-queues a check that
        is 'none' or stuck 'pending'. At most every 30 minutes."""
        c = self.core
        if time.monotonic() < self.requeue_at.get(u, 0):
            return
        self.requeue_at[u] = time.monotonic() + 1800
        r = await c.api.accounts_add([u])
        self.step(f"@{u}: PR.SOCIAL check is {check_status}; re-queued it -> "
                  f"{r.get('error') or {k: r.get(k) for k in ('check_mode', 'check_queued', 'already_yours')}}")
        c.limits_at = 0

    async def _confirm_like(self, u, a, acct, conf):
        c = self.core
        until = _parse(conf.get("until"))
        if until and until < utcnow():
            c.confirm[u] = {"state": "none"}
            return
        self.step(f"@{u}: liking PR.SOCIAL's confirmation post {conf['post_url']}")
        try:
            await asyncio.wait_for(asyncio.to_thread(acct.like, conf["post_url"]), timeout=300)
        except asyncio.TimeoutError:
            log.error("STEP @%s: confirmation like timed out", u)
            self._schedule(a, 120)
            return
        except ig.IGError as e:
            log.warning("STEP @%s: confirmation like failed (%s)", u, e.kind)
            await self._ig_error(u, a, None, conf["post_url"], "like", 0, e)
            return
        log.info("ACTIVITY did like on PR.SOCIAL's confirmation post as @%s", u)
        c.activity(f"@{u} liked PR.SOCIAL's confirmation post")
        conf["_liked"] = True
        conf["state"] = "checking"
        conf["retry_after"] = 120
        self._count(a)
        self._schedule(a, 60)
        c.event(f"@{u} liked PR.SOCIAL's confirmation post; waiting for their check", "ok", u)
        c.limits_at = 0
        await c.save()

    async def _order_error(self, u, a, sid, r):
        c = self.core
        err = r.get("error")
        ra = int(r.get("retry_after") or 60)
        now = time.monotonic()
        if err == "empty":
            self.cool[(u, sid)] = now + max(60, ra)
            a["next_at"] = iso(utcnow() + timedelta(seconds=20))
            if not any(self.cool.get((u, s.get("service_id")), 0) <= now for s in c.services
                       if s.get("platform") == "instagram" and int(s.get("available") or 0) > 0):
                c.waiting_orders = True
                c.waiting_reason = f"PR.SOCIAL had no order for @{u} on the open services. Checking again soon."
        elif err == "flood":
            if r.get("local"):
                return
            self.cool[(u, sid)] = now + ra
            a["next_at"] = iso(utcnow() + timedelta(seconds=min(ra, 600)))
        elif err in ("account_limit", "account_paused"):
            a["next_at"] = iso(utcnow() + timedelta(seconds=ra))
            c.limits_at = 0
            if err == "account_paused":
                a["pr_rest_until"] = iso(utcnow() + timedelta(seconds=ra))
                c.event(f"@{u} resting on PR.SOCIAL for {ra // 60} min (several unseen actions)", "warn", u)
        elif err == "account_not_confirmed":
            conf = r.get("confirm") or {}
            c.confirm[u] = conf or {"state": "none"}
            a["next_at"] = iso(utcnow() + timedelta(seconds=max(30, int(conf.get("retry_after") or 30))))
            c.event(f"@{u} not confirmed on PR.SOCIAL yet ({conf.get('state') or 'none'}); "
                    f"its first like confirms it", "info", u)
        elif err == "account_check_pending":
            a["next_at"] = iso(utcnow() + timedelta(minutes=10))
            c.state["worker_note"] = "Waiting for PR.SOCIAL to check the account"
            c.event(f"@{u} waiting for PR.SOCIAL's account check (asks again in 10 min)", "warn", u)
            c.limits_at = 0
            await self._requeue_check(u, (a.get("pr") or {}).get("check_status"))
        elif err == "account_check_failed":
            await c.pause_account(u, 24 * 3600, "PR.SOCIAL's quality check failed for this account "
                                  f"({(a.get('pr') or {}).get('check_reason') or 'no reason given'}).")
        elif err == "account_not_linked":
            a["status"] = "link_failed"
            a["last_error"] = "Not linked on PR.SOCIAL any more. Tap Retry link."
            await c.notify(f"@{u} is no longer linked on PR.SOCIAL.")
        elif err == "api_token_invalid":
            c.state["worker_on"] = False
            c.state["worker_note"] = "Stopped: PR.SOCIAL rejected the API key"
            await c.notify("Worker stopped: PR.SOCIAL rejected the API key. Check it in Settings.")
        elif err == "platform_not_allowed":
            c.state["worker_on"] = False
            await c.notify("Worker stopped: this PR.SOCIAL key doesn't allow Instagram.")
        elif err == "service_id_invalid":
            c.services_at = 0
            a["next_at"] = iso(utcnow() + timedelta(seconds=30))
        else:   # service_unavailable, server_error, network, bad_response
            self.backoff = min(900, max(30, self.backoff * 2 or 30))
            self.key_cool = now + self.backoff
            c.event(f"PR.SOCIAL answered {err}; retrying in {self.backoff}s", "warn")
            return
        self.backoff = 0
        await c.save()

    async def _ig_error(self, u, a, oid, url, action, reward, e: ig.IGError):
        c = self.core
        if oid is not None:
            if e.kind in ("target", "private"):
                await c.api.cancel(oid, u)
                st = "cancelled"
            else:
                await c.api.ignore(oid, u)
                st = "ignored"
            await c.record({"account": u, "order_id": oid, "action": action, "url": url, "reward": reward,
                            "status": st, "note": f"{e.kind}: {str(e)[:120]}"})
        if e.kind in ("target", "private"):
            self._schedule(a, 0)
            return
        if e.kind == "feedback":
            await c.pause_account(u, 24 * 3600, "Instagram blocked actions for now (action block). "
                                  "Resting 24 h. Use the app normally for a while.")
        elif e.kind == "challenge":
            await c.pause_account(u, 6 * 3600, "Instagram asked for a security check. Open Instagram on your "
                                  "phone, approve it, then tap Re-login.", status="login_failed")
            c.ig.pop(u, None)
        elif e.kind == "login_required":
            c.ig.pop(u, None)
            ok = await c._login_and_link_session(u)
            if not ok:
                return
            self._schedule(a, 120)
        elif e.kind == "throttled":
            await c.pause_account(u, 2 * 3600, "Instagram asked to slow down. Resting 2 h.")
        else:
            n = self.err_streak.get(u, 0) + 1
            self.err_streak[u] = n
            if n >= 3:
                await c.pause_account(u, 3600, f"3 errors in a row ({str(e)[:80]}). Resting 1 h.")
                self.err_streak[u] = 0
            else:
                self._schedule(a, 300)
                c.event(f"@{u} {action} failed: {str(e)[:80]}", "warn", u)
        await c.save()
