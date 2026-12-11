"""Encryption at rest for Instagram logins/sessions and the owner's custom API key (Fernet, AES-128-CBC + HMAC).
Key = MASTER_KEY env when set, else derived from the bot token (so nothing extra has to be configured)."""
from __future__ import annotations

import base64
import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken

import config


def _fernet() -> Fernet:
    seed = config.MASTER_KEY or ("prs-v1:" + config.TELEGRAM_BOT_TOKEN)
    key = base64.urlsafe_b64encode(hashlib.sha256(seed.encode()).digest())
    return Fernet(key)


def enc(value) -> str:
    raw = value if isinstance(value, str) else json.dumps(value)
    return _fernet().encrypt(raw.encode()).decode()


def dec(token: str | None):
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return None


def dec_json(token: str | None):
    raw = dec(token)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def mask_key(key: str) -> str:
    if not key:
        return ""
    head = key[:5] if key.startswith("prsa_") else key[:2]
    return f"{head}{'•' * 8}{key[-4:]}"
