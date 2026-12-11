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
        await c.save()
        c.event("Worker started" if on else "Worker stopped", "ok" if on else "info")
        c.worker_wake.set()
        return {"ok": True, "on": bool(on)}

    # ---- loop --------------------------------------------------------------------------------------------
    async def run(self):
        c = self.core
        while True:
            try:
                wait = await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("worker tick crashed")
                c.event(f"Worker error: {e.__class__.__name__}", "error")
                wait = 60
            c.worker_wake.clear()
            try:
                await asyncio.wait_for(c.worker_wake.wait(), timeout=max(3, min(wait, 120)))
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> float:
        c = self.core
        if not c.state.get("worker_on"):
            return 60
        if not c.in_active_hours():
            c.state["worker_note"] = "Resting outside active hours"
            return 300
        c.state["worker_note"] = ""
        now = time.monotonic()
        if now < self.key_cool or now < c.api.blocked_until:
            return max(self.key_cool, c.api.blocked_until) - now
        await c.refresh_services()
        await c.refresh_accounts_meta()
        soonest = 120.0
        for u, a in list(c.state["accounts"].items()):
            if not c.state.get("worker_on"):
                break
            ready_in = self._ready_in(u, a)
            if ready_in > 0:
                soonest = min(soonest, ready_in)
                continue
            await self.work_one(u, a)
            soonest = min(soonest, max(5.0, self._ready_in(u, a)))
        return soonest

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
        acct = await c.ensure_client(u)
        if acct is None:
            if a.get("status") == "active":
                await c.pause_account(u, 6 * 3600, "No Instagram session. Tap Re-login.", status="login_failed")
            return
        # Confirmation via one of PR.SOCIAL's posts when they gave us one
        if conf.get("state") == "waiting" and conf.get("post_url") and not conf.get("_liked"):
            await self._confirm_like(u, a, acct, conf)
            return
        if conf.get("state") in ("checking",):
            a["next_at"] = iso(utcnow() + timedelta(seconds=int(conf.get("retry_after") or 60)))
            return
        svc = self._pick_service(u)
        if svc is None:
            if conf.get("state") in ("none", "failed") and not (conf.get("retry_after") or 0) > 0:
                r = await c.api.accounts_confirm([u], post=True)
                for row in r.get("accounts") or []:
                    if (row.get("username") or "").lower() == u:
                        c.confirm[u] = row
                if c.confirm.get(u, {}).get("post_url"):
                    return
            a["next_at"] = iso(utcnow() + timedelta(seconds=60))
            return
        sid = svc["service_id"]
        r = await c.api.get_order(sid, u)
        err = r.get("error")
        if err:
            await self._order_error(u, a, sid, r)
            return
        order = r.get("response") or {}
        oid, url = order.get("id"), order.get("url")
        action = order.get("action") or svc.get("action")
        reward = float(order.get("reward") or svc.get("reward") or 0)
        c.running[u] = {"order_id": oid, "action": action, "url": url, "reward": reward, "since": iso()}
        try:
            await asyncio.sleep(random.uniform(3, 9))      # a human-ish pause before acting
            ok = await asyncio.to_thread(acct.do, action, url)
        except ig.IGError as e:
            await self._ig_error(u, a, oid, url, action, reward, e)
            return
        finally:
            c.running.pop(u, None)
        if not ok:
            await c.api.ignore(oid, u)
            await c.record({"account": u, "order_id": oid, "action": action, "url": url, "reward": reward,
                            "status": "ignored", "note": "Instagram did not confirm the action"})
            self._schedule(a, 60)
            return
        chk = await c.api.check(oid, u)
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

    async def _confirm_like(self, u, a, acct, conf):
        c = self.core
        until = _parse(conf.get("until"))
        if until and until < utcnow():
            c.confirm[u] = {"state": "none"}
            return
        try:
            await asyncio.to_thread(acct.like, conf["post_url"])
        except ig.IGError as e:
            await self._ig_error(u, a, None, conf["post_url"], "like", 0, e)
            return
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
        elif err == "flood":
            if r.get("local"):
                return
            self.cool[(u, sid)] = now + ra
            a["next_at"] = iso(utcnow() + timedelta(seconds=min(ra, 600)))
        elif err in ("account_limit", "account_paused"):
            a["next_at"] = iso(utcnow() + timedelta(seconds=ra))
            c.limits_at = 0
            if err == "account_paused":
                c.event(f"@{u} resting on PR.SOCIAL for {ra // 60} min (several unseen actions)", "warn", u)
        elif err == "account_not_confirmed":
            conf = r.get("confirm") or {}
            c.confirm[u] = conf or {"state": "none"}
            a["next_at"] = iso(utcnow() + timedelta(seconds=max(30, int(conf.get("retry_after") or 30))))
        elif err == "account_check_pending":
            a["next_at"] = iso(utcnow() + timedelta(minutes=10))
            c.state["worker_note"] = "Waiting for PR.SOCIAL to check the account"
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
