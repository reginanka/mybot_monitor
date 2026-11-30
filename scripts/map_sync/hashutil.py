"""Непрозорий ключ h = sha1(MAP_SALT + key)[:10]. Сіль у публічні файли не пишеться."""

from __future__ import annotations

import hashlib
import os


def opaque_hash(salt: str, key: str) -> str:
    if not salt:
        raise ValueError("MAP_SALT is empty")
    return hashlib.sha1(f"{salt}{key}".encode("utf-8")).hexdigest()[:10]


def salt_from_env() -> str:
    salt = (os.getenv("MAP_SALT") or "").strip()
    if not salt:
        raise SystemExit("немає MAP_SALT")
    return salt
