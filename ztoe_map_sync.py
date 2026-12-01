#!/usr/bin/env python3
"""
Точка входу крону для оновлення status.json у публічному фід-репозирії.

- Використовує fetch_sources, collect_rows, KYIV із ztoe_city_addresses.py (якщо є поруч)
  або вбудовану реалізацію (працює і без ztoe_city_addresses.py)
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
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Tuple

ROOT_DIR = Path(__file__).resolve().parent
MAP_SYNC_SCRIPTS = ROOT_DIR / "scripts" / "map_sync"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(MAP_SYNC_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(MAP_SYNC_SCRIPTS))

from hashutil import salt_from_env  # noqa: E402
from match import build_match_index, match_rows  # noqa: E402
from push import publish_status  # noqa: E402

try:
    from ztoe_city_addresses import KYIV, collect_rows, fetch_sources  # noqa: E402
except ModuleNotFoundError:
    from zoneinfo import ZoneInfo

    KYIV = ZoneInfo("Europe/Kyiv")
    _KIND_ACCIDENT = "Аварія"
    _KIND_REPAIR = "Ремонт"

    def _parse_api_dt(value: object) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None

    def _kyiv_wall(dt: datetime) -> datetime:
        return dt.replace(tzinfo=None).replace(tzinfo=KYIV)

    def _is_currently_active(doc: dict, now: datetime) -> bool:
        if now.tzinfo is None:
            now = now.replace(tzinfo=KYIV)
        now_utc = now.astimezone(timezone.utc)
        start = _parse_api_dt(doc.get("dateEvent"))
        end = _parse_api_dt(doc.get("datePlanIn"))
        if start is None:
            return False
        if _kyiv_wall(start).astimezone(timezone.utc) > now_utc:
            return False
        if end is None:
            return True
        return _kyiv_wall(end).astimezone(timezone.utc) >= now_utc

    def _sub_and_type(doc: dict) -> Tuple[int, int]:
        try:
            sub = int(doc.get("switchSubReason") or 0)
        except (TypeError, ValueError):
            sub = 0
        try:
            type_off = int(doc.get("typeOff")) if doc.get("typeOff") is not None else -1
        except (TypeError, ValueError):
            type_off = -1
        return sub, type_off

    def _is_gpv(doc: dict) -> bool:
        koment = (doc.get("koment") or doc.get("comment") or "").upper()
        if "ГПВ" in koment:
            return True
        type_name = doc.get("type_name") or doc.get("typeName") or doc.get("typeOffName") or ""
        if isinstance(type_name, str):
            tn = type_name.lower()
            if "погодин" in tn or "гпв" in tn:
                return True
        sub, _ = _sub_and_type(doc)
        return sub == 2

    def _is_real_accident(doc: dict) -> bool:
        if _is_gpv(doc):
            return False
        sub, type_off = _sub_and_type(doc)
        if sub in (1, 3):
            return True
        if sub > 0:
            return False
        return type_off == 1

    def _is_repair(doc: dict) -> bool:
        if _is_gpv(doc):
            return False
        src = (doc.get("_source") or doc.get("source") or "").lower()
        if src in ("planeds", "pw_accident_planeds", "planned"):
            return True
        return not _is_real_accident(doc)

    def _is_target_city(doc: dict, city_name: str) -> bool:
        if not city_name:
            return False
        city = doc.get("city") or {}
        if not isinstance(city, dict):
            return False
        return (city.get("name") or "").strip().casefold() == city_name.casefold()

    def _load_collection(client: object, api_base: str, path: str) -> List[dict]:
        response = client.get(f"{api_base}/{path}", params={"pagination": "false"})  # type: ignore[attr-defined]
        response.raise_for_status()
        data = response.json()
        if isinstance(data, list):
            return data
        batch = list(data.get("hydra:member") or [])
        view = data.get("hydra:view") or {}
        if batch and not view.get("hydra:next"):
            return batch

        items: List[dict] = []
        page = 1
        while page <= 200:
            response = client.get(
                f"{api_base}/{path}",
                params={"page": page, "itemsPerPage": 100},
            )  # type: ignore[attr-defined]
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                items.extend(data)
                break
            batch = data.get("hydra:member") or []
            items.extend(batch)
            if not (data.get("hydra:view") or {}).get("hydra:next") or not batch:
                break
            page += 1
        return items

    def fetch_sources() -> Tuple[List[dict], List[dict]]:
        import httpx

        api_base = (os.getenv("ZTOE_API_BASE") or "").rstrip("/")
        if not api_base:
            raise SystemExit("Немає ZTOE_API_BASE")
        headers = {
            "Accept": "application/ld+json",
            "User-Agent": "ztoe-map-sync/1.0",
        }
        with httpx.Client(timeout=90, headers=headers) as client:
            accidents = _load_collection(client, api_base, "pw_accidents")
            planeds = _load_collection(client, api_base, "pw_accident_planeds")
        for item in planeds:
            item["_source"] = "planeds"
        return accidents, planeds

    def _format_period(doc: dict) -> str:
        start = _parse_api_dt(doc.get("dateEvent"))
        if start is None:
            return "період невідомий"
        start = _kyiv_wall(start)
        end = _parse_api_dt(doc.get("datePlanIn"))
        if end is None:
            return f"з {start.strftime('%H:%M %d.%m.%Y')}"
        end = _kyiv_wall(end)
        if start.date() == end.date():
            return f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')} {start.strftime('%d.%m.%Y')}"
        return f"{start.strftime('%H:%M %d.%m')} – {end.strftime('%H:%M %d.%m.%Y')}"

    def collect_rows(accidents: List[dict], planeds: List[dict], now: datetime) -> List[dict]:
        city_name = (os.getenv("CITY_NAME") or "").strip()
        if not city_name:
            raise SystemExit("Немає CITY_NAME")
        seen: set[Tuple[str, str, str, str]] = set()
        rows: List[dict] = []
        kind_order = {_KIND_ACCIDENT: 0, _KIND_REPAIR: 1}

        def take(doc: dict, kind: str) -> None:
            if not _is_target_city(doc, city_name) or not _is_currently_active(doc, now):
                return
            street_obj = doc.get("street") or {}
            street = (
                (street_obj.get("name") or "").strip()
                if isinstance(street_obj, dict)
                else ""
            ) or (doc.get("streetName") or doc.get("street_name") or "").strip()
            raw_b = (doc.get("buildingNames") or "").strip()
            buildings = "" if raw_b in ("", "0", "-", "—") else raw_b
            period = _format_period(doc)
            key = (kind, street.casefold(), buildings, period)
            if not street or key in seen:
                return
            seen.add(key)
            start = _parse_api_dt(doc.get("dateEvent"))
            rows.append(
                {
                    "kind": kind,
                    "street": street,
                    "buildings": buildings,
                    "period": period,
                    "koment": (doc.get("koment") or doc.get("comment") or "").strip(),
                    "_sort_start": _kyiv_wall(start) if start else now,
                }
            )

        for doc in accidents:
            if _is_real_accident(doc):
                take(doc, _KIND_ACCIDENT)
            elif _is_repair(doc):
                take(doc, _KIND_REPAIR)
        for doc in planeds:
            if _is_repair(doc):
                take(doc, _KIND_REPAIR)
        rows.sort(
            key=lambda row: (
                kind_order.get(row["kind"], 9),
                row["_sort_start"],
                row["period"],
                row["street"].casefold(),
            )
        )
        for row in rows:
            row.pop("_sort_start", None)
        return rows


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
            resp = getattr(exc, "response", None)
            req = getattr(exc, "request", None)
            if resp is not None:
                method = getattr(req, "method", "?")
                status_line(f"ztoe_map_sync: push failed HTTP {resp.status_code} ({method})")
            else:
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
