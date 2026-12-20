#!/usr/bin/env python3
"""
Публікація status.json у публічний репозиторій через GitHub Contents API.

Пуш лише якщо змінилися s або b. Інакше updated_at не частіше ніж раз на годину.
Токен і сіль лише зі змінних оточення.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
HEARTBEAT = timedelta(hours=1)


def _parse_ts(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KYIV)
    return dt


_OPTIONAL_DICT_KEYS = ("d", "bd", "sa", "sr", "sg", "sv", "o", "rm")
_OPTIONAL_LIST_KEYS = ("ba", "br", "bg", "bv", "pl")


def decide_publish(previous: dict | None, fresh: dict, now: datetime) -> str:
    """create | changed | heartbeat | skip."""
    if previous is None:
        return "create"
    if previous.get("s") != fresh.get("s") or previous.get("b") != fresh.get("b"):
        return "changed"
    for key in _OPTIONAL_DICT_KEYS:
        if (previous.get(key) or {}) != (fresh.get(key) or {}):
            return "changed"
    for key in _OPTIONAL_LIST_KEYS:
        if (previous.get(key) or []) != (fresh.get(key) or []):
            return "changed"
    prev_ts = _parse_ts(str(previous.get("updated_at") or ""))
    if prev_ts is None or now - prev_ts >= HEARTBEAT:
        return "heartbeat"
    return "skip"


def payload_for(action: str, previous: dict | None, fresh: dict) -> dict:
    source = previous if action == "heartbeat" and previous is not None else fresh
    out: dict[str, Any] = {
        "updated_at": fresh["updated_at"],
        "s": source.get("s") or {},
        "b": source.get("b") or [],
    }
    for key in (*_OPTIONAL_DICT_KEYS, *_OPTIONAL_LIST_KEYS):
        if source.get(key):
            out[key] = source[key]
    return out


def github_get_file(repo: str, path: str, token: str, branch: str = "main") -> dict | None:
    import base64

    import httpx

    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=30) as client:
        response = client.get(url, headers=headers, params={"ref": branch})
    if response.status_code == 404:
        return None
    response.raise_for_status()
    body = response.json()
    raw = base64.b64decode(body.get("content") or b"")
    try:
        data = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        data = None
    return {"sha": body.get("sha"), "json": data}


def github_put_file(
    repo: str,
    path: str,
    token: str,
    content: dict,
    sha: str | None,
    branch: str = "main",
) -> None:
    import base64

    import httpx

    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    serialized = json.dumps(content, ensure_ascii=False, indent=2)
    if len(serialized.encode("utf-8")) > 700_000:
        serialized = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    encoded = base64.b64encode(serialized.encode("utf-8")).decode("ascii")
    body: dict[str, Any] = {
        "message": "status",
        "content": encoded,
        "branch": branch,
    }
    if sha:
        body["sha"] = sha
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=30) as client:
        response = client.put(url, headers=headers, json=body)
        if response.status_code == 404 and sha is None and "branch" in body:
            fallback_body = {k: v for k, v in body.items() if k != "branch"}
            response = client.put(url, headers=headers, json=fallback_body)
    response.raise_for_status()


def _normalize_repo_slug(raw: str) -> str:
    slug = raw.strip()
    for prefix in ("https://github.com/", "http://github.com/"):
        if slug.startswith(prefix):
            slug = slug[len(prefix):]
            break
    slug = slug.strip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    return slug


def publish_status(fresh: dict, now: datetime) -> str:
    """Повертає дію. Без репо або токена нічого не шле."""
    repo = _normalize_repo_slug(os.getenv("MAP_FEED_GITHUB_REPO") or "")
    token = (os.getenv("MAP_FEED_GITHUB_TOKEN") or os.getenv("MAP_GITHUB_TOKEN") or "").strip()
    path = (os.getenv("MAP_FEED_GITHUB_PATH") or "status.json").strip().lstrip("/")
    branch = (os.getenv("MAP_FEED_GITHUB_BRANCH") or "main").strip() or "main"
    if os.getenv("DRY_RUN") == "1" or not repo or not token:
        return "dry"
    remote = github_get_file(repo, path, token, branch=branch)
    previous = remote["json"] if remote else None
    action = decide_publish(previous if isinstance(previous, dict) else None, fresh, now)
    if action == "skip":
        return action
    body = payload_for(action, previous if isinstance(previous, dict) else None, fresh)
    github_put_file(repo, path, token, body, remote["sha"] if remote else None, branch=branch)
    return action
