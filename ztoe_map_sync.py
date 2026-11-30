#!/usr/bin/env python3
"""
Точка входу крону для оновлення status.json у публічному фід-репозиторії.

- Імпортує fetch_sources, collect_rows, KYIV із ztoe_city_addresses.py
- НЕ викликає send_to_log із ztoe_city_addresses.py
- Зіставляє рядки через match.match_rows і пушить status.json через push.publish_status
- У stdout — лише лічильники, без міста, вулиць, номерів і адрес
- Довідники (street_map.json, street_totals.json, match_index.json) беруться з MAP_DATA_DIR
  (підтягуються з приватного репо під час запуску крону, у публічне репо не комітяться)

Env:
  ZTOE_API_BASE
  CITY_NAME                 (з секрету)
  MAP_SALT
  MAP_DATA_DIR              (течка зі street_map.json, street_totals.json, match_index.json)
  MAP_FEED_GITHUB_REPO      (публічний фід-репо лише зі status.json; окремо від MAP_GITHUB_REPO для zh-map)
  MAP_FEED_GITHUB_TOKEN     (опційно; якщо не задано — береться існуючий MAP_GITHUB_TOKEN)
  MAP_FEED_GITHUB_PATH      (типово status.json)
  MAP_FEED_GITHUB_BRANCH    (типово main)
  ZTOE_BOT_TOKEN            (опційно, для приватного звіту missing/special)
  TELEGRAM_LOG_CHANNEL_ID   (опційно)
  MAP_LOG_THREAD_ID         (опційно)
  DRY_RUN=1                 (не пушити в GitHub і не слати в Telegram)
  PRIVATE_OUT_PATH          (опційно, шлях для локального private.json)
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
MAP_SYNC_SCRIPTS = ROOT_DIR / "scripts" / "map_sync"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(MAP_SYNC_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(MAP_SYNC_SCRIPTS))

from ztoe_city_addresses import KYIV, collect_rows, fetch_sources  # noqa: E402
from hashutil import salt_from_env  # noqa: E402
from match import build_match_index, match_rows  # noqa: E402
from push import publish_status  # noqa: E402


def status_line(msg: str) -> None:
    """Лише службові лічильники. Адреси та вулиці сюди заборонені."""
    print(msg, flush=True)


def _send_private_report(private_data: dict, now: datetime) -> None:
    """Надсилає лише незіставлені списки власниці в Telegram, якщо є що звітувати."""
    missing = private_data.get("missing") or []
    special = private_data.get("special") or []
    new_streets = private_data.get("new_street_spellings") or []
    if not (missing or special or new_streets):
        return

    token = (os.getenv("ZTOE_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_LOG_CHANNEL_ID") or "").strip()
    if not token or not chat_id:
        return

    import httpx

    lines = [
        f"map-sync · приватний звіт ({now.astimezone(KYIV).strftime('%H:%M %d.%m.%Y')})",
        f"new_street_spellings: {len(new_streets)}",
        f"missing: {len(missing)}",
        f"special: {len(special)}",
    ]
    if new_streets:
        lines.append("\nНові написання вулиць:")
        lines.extend(f"- {item}" for item in new_streets[:40])
    if missing:
        lines.append("\nБудинки не знайдені в OSM:")
        lines.extend(f"- {item}" for item in missing[:60])
    if special:
        lines.append("\nСпеціальні записи:")
        lines.extend(f"- {item}" for item in special[:40])

    text = "\n".join(lines)
    thread_raw = (os.getenv("MAP_LOG_THREAD_ID") or os.getenv("TELEGRAM_LOG_THREAD_ID") or "").strip()
    data: dict[str, object] = {
        "chat_id": chat_id,
        "text": text[:3800],
        "disable_web_page_preview": "true",
    }
    if thread_raw.isdigit():
        data["message_thread_id"] = int(thread_raw)

    with httpx.Client(timeout=30) as client:
        resp = client.post(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        if resp.status_code != 200:
            status_line(f"ztoe_map_sync: private report http={resp.status_code}")


def _resolve_buildings_path(data_dir: Path) -> Path | None:
    direct = data_dir / "buildings.geojson"
    if direct.is_file():
        return direct
    return next(data_dir.glob("*_buildings.geojson"), None)


def main() -> int:
    data_dir = Path(os.getenv("MAP_DATA_DIR") or (ROOT_DIR / "data" / "map_sync"))
    salt = salt_from_env()
    now = datetime.now(KYIV)

    try:
        accidents, planeds = fetch_sources()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        status_line(f"ztoe_map_sync: fetch failed {type(exc).__name__}")
        return 1

    rows = collect_rows(accidents, planeds, now)

    try:
        street_map = json.loads((data_dir / "street_map.json").read_text(encoding="utf-8"))
        totals_raw = json.loads((data_dir / "street_totals.json").read_text(encoding="utf-8"))
        totals = {k: int(v) for k, v in totals_raw.items()}

        match_index_path = data_dir / "match_index.json"
        if match_index_path.is_file():
            match_index = json.loads(match_index_path.read_text(encoding="utf-8"))
        else:
            buildings_path = _resolve_buildings_path(data_dir)
            if buildings_path is None:
                raise FileNotFoundError("match_index.json")
            buildings_fc = json.loads(buildings_path.read_text(encoding="utf-8"))
            match_index = build_match_index(buildings_fc)
    except Exception as exc:  # noqa: BLE001
        status_line(f"ztoe_map_sync: load data failed {type(exc).__name__}")
        return 1

    result = match_rows(rows, street_map, match_index, totals, salt, now=now)
    fresh_status = result["status"]

    private_out_path = (os.getenv("PRIVATE_OUT_PATH") or "").strip()
    if private_out_path:
        Path(private_out_path).write_text(
            json.dumps(
                {
                    "missing": result["missing"],
                    "special": result["special"],
                    "new_street_spellings": result["new_street_spellings"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    if os.getenv("DRY_RUN") == "1":
        out_path = (os.getenv("OUT_PATH") or "").strip()
        if out_path:
            Path(out_path).write_text(
                json.dumps(fresh_status, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        action = "dry"
    else:
        try:
            action = publish_status(fresh_status, now)
        except Exception as exc:  # noqa: BLE001
            status_line(f"ztoe_map_sync: push failed {type(exc).__name__}")
            return 1
        try:
            _send_private_report(result, now)
        except Exception as exc:  # noqa: BLE001
            status_line(f"ztoe_map_sync: report failed {type(exc).__name__}")

    status_line(
        f"ztoe_map_sync: ok rows={len(rows)} "
        f"streets={len(fresh_status['s'])} buildings={len(fresh_status['b'])} "
        f"missing={len(result['missing'])} special={len(result['special'])} "
        f"new_streets={len(result['new_street_spellings'])} action={action}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
