"""PR.SOCIAL Worker API client (https://api.pr.social/docs/worker). Business errors come back as {"error": ...} with
HTTP 200; this client returns the parsed dict and never raises for them. Requests are spaced so one key stays under
60/min, and a 'flood' / HTTP 429 answer blocks every call until its retry_after has passed."""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

import config

log = logging.getLogger("prsocial")
MIN_GAP = 1.2          # seconds between requests -> at most 50/min


class PRSocial:
    def __init__(self, key_getter):
        self._key_getter = key_getter
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._last = 0.0
        self.blocked_until = 0.0
        self.last_error = ""
        self.calls = 0

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=config.PRSOCIAL_BASE, timeout=httpx.Timeout(25.0),
                                             headers={"User-Agent": "prsocial-owner-bot/1.0"})
        return self._client

    async def aclose(self):
        if self._client:
            await self._client.aclose()

    async def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None,
                   key: str | None = None, respect_block: bool = True) -> dict:
        key = key or self._key_getter()
        if not key:
            return {"error": "no_api_key"}
        async with self._lock:
            now = time.monotonic()
            if respect_block and self.blocked_until > now:
                return {"error": "flood", "retry_after": int(self.blocked_until - now) + 1, "local": True}
            wait = self._last + MIN_GAP - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            q = dict(params or {})
            q["api_token"] = key
            try:
                if method == "GET":
                    r = await self._http().get(path, params=q)
                else:
                    r = await self._http().post(path, params=q, json=body or {})
            except httpx.HTTPError as e:
                self.last_error = e.__class__.__name__
                return {"error": "network", "detail": e.__class__.__name__}
            try:
                data = r.json()
            except ValueError:
                data = {"error": "bad_response", "status": r.status_code}
            if r.status_code == 429:
                ra = int(r.headers.get("Retry-After") or (data or {}).get("retry_after") or 60)
                data = {"error": "flood", "retry_after": ra}
            elif r.status_code >= 500 and "error" not in data:
                data = {"error": "server_error"}
            if isinstance(data, dict) and data.get("error") == "flood":
                ra = int(data.get("retry_after") or 30)
                # only a key-wide flood (no account-specific context) blocks every call
                if not (params or {}).get("account_identity"):
                    self.blocked_until = time.monotonic() + ra
            if isinstance(data, dict) and data.get("error"):
                self.last_error = str(data.get("error"))
            return data if isinstance(data, dict) else {"error": "bad_response"}

    # ---- endpoints ---------------------------------------------------------------------------------
    async def health(self):
        try:
            r = await self._http().get("/health")
            return r.json()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": e.__class__.__name__}

    async def services(self, key=None):
        return await self.call("GET", "/services", key=key, respect_block=key is None)

    async def accounts(self, platform="instagram", status=None):
        p = {"platform": platform, "limit": 500}
        if status:
            p["status"] = status
        return await self.call("GET", "/accounts", params=p)

    async def accounts_add(self, usernames, platform="instagram"):
        return await self.call("POST", "/accounts/add", body={"platform": platform, "usernames": usernames})

    async def accounts_unlink(self, usernames, platform="instagram"):
        return await self.call("POST", "/accounts/unlink", body={"platform": platform, "usernames": usernames})

    async def accounts_confirm(self, usernames=None, post=False, fresh=False):
        p = {}
        if usernames:
            p["usernames"] = ",".join(usernames)
        if post:
            p["post"] = 1
        if fresh:
            p["fresh"] = 1
        return await self.call("GET", "/accounts/confirm", params=p)

    async def accounts_limits(self, usernames=None):
        p = {"usernames": ",".join(usernames)} if usernames else {}
        return await self.call("GET", "/accounts/limits", params=p)

    async def get_order(self, service_id: int, account: str):
        return await self.call("GET", "/getOrder", params={"service_id": service_id, "account_identity": account})

    async def check(self, order_id, account: str):
        return await self.call("GET", "/check", params={"order_id": order_id, "account_identity": account},
                               respect_block=False)

    async def ignore(self, order_id, account: str):
        return await self.call("GET", "/ignore", params={"order_id": order_id, "account_identity": account},
                               respect_block=False)

    async def cancel(self, order_id, account: str):
        return await self.call("GET", "/cancel", params={"order_id": order_id, "account_identity": account},
                               respect_block=False)
