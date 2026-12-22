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
import re
import sys
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import List, Tuple

ROOT_DIR = Path(__file__).resolve().parent
MAP_SYNC_SCRIPTS = ROOT_DIR / "scripts" / "map_sync"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(MAP_SYNC_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(MAP_SYNC_SCRIPTS))

from hashutil import opaque_hash, salt_from_env  # noqa: E402
from match import build_match_index, match_rows  # noqa: E402
from oblast import (  # noqa: E402
    build_oblast_queue_index,
    build_oblast_status,
    norm_oblast_key,
    strip_settlement_prefix,
)
from normalize import street_key  # noqa: E402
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
        sub, _ = _sub_and_type(doc)
        if sub == 2:
            return True
        if sub in (1, 3):
            return False
        koment = (doc.get("koment") or doc.get("comment") or "").upper()
        if "ГПВ" in koment:
            return True
        type_name = doc.get("type_name") or doc.get("typeName") or doc.get("typeOffName") or ""
        if isinstance(type_name, str):
            tn = type_name.lower()
            if "погодин" in tn or "гпв" in tn:
                return True
        return False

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
        cand = strip_settlement_prefix(norm_oblast_key(city.get("name") or ""))
        target = strip_settlement_prefix(norm_oblast_key(city_name))
        return bool(cand and cand == target)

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


def _parse_dt(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _wall_kyiv(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None).replace(tzinfo=KYIV)


def _doc_is_gpv(doc: dict) -> bool:
    try:
        sub = int(doc.get("switchSubReason") or 0)
    except (TypeError, ValueError):
        sub = 0
    if sub == 2:
        return True
    if sub in (1, 3):
        return False
    koment = (doc.get("koment") or doc.get("comment") or "").upper()
    if "ГПВ" in koment:
        return True
    type_name = doc.get("type_name") or doc.get("typeName") or doc.get("typeOffName") or ""
    if isinstance(type_name, str):
        tn = type_name.lower()
        if "погодин" in tn or "гпв" in tn:
            return True
    return False


def _doc_is_accident(doc: dict) -> bool:
    if _doc_is_gpv(doc):
        return False
    try:
        sub = int(doc.get("switchSubReason") or 0)
    except (TypeError, ValueError):
        sub = 0
    try:
        type_off = int(doc.get("typeOff")) if doc.get("typeOff") is not None else -1
    except (TypeError, ValueError):
        type_off = -1
    if sub in (1, 3):
        return True
    if sub > 0:
        return False
    return type_off == 1


def _doc_is_repair(doc: dict) -> bool:
    if _doc_is_gpv(doc):
        return False
    src = (doc.get("_source") or doc.get("source") or "").lower()
    if src in ("planeds", "pw_accident_planeds", "planned"):
        return True
    return not _doc_is_accident(doc)


def _doc_is_target_city(doc: dict, city_name: str) -> bool:
    if not city_name:
        return False
    city = doc.get("city") or {}
    if not isinstance(city, dict):
        return False
    cand = strip_settlement_prefix(norm_oblast_key(city.get("name") or ""))
    target = strip_settlement_prefix(norm_oblast_key(city_name))
    return bool(cand and cand == target)


def _doc_format_period(doc: dict) -> str:
    start = _parse_dt(doc.get("dateEvent"))
    if start is None:
        return "період невідомий"
    start = _wall_kyiv(start)
    end = _parse_dt(doc.get("datePlanIn"))
    if end is None:
        return f"з {start.strftime('%H:%M %d.%m.%Y')}"
    end = _wall_kyiv(end)
    if start.date() == end.date():
        return f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')} {start.strftime('%d.%m.%Y')}"
    return f"{start.strftime('%H:%M %d.%m')} – {end.strftime('%H:%M %d.%m.%Y')}"


def _doc_is_currently_active(doc: dict, now: datetime) -> bool:
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    now_utc = now.astimezone(timezone.utc)
    start = _parse_dt(doc.get("dateEvent"))
    end = _parse_dt(doc.get("datePlanIn"))
    if start is None:
        return False
    if _wall_kyiv(start).astimezone(timezone.utc) > now_utc:
        return False
    if end is None:
        return True
    return _wall_kyiv(end).astimezone(timezone.utc) >= now_utc


def collect_api_gpv_rows(accidents: List[dict], now: datetime) -> List[dict]:
    """Збирає активні зараз записи ГПВ з /pw_accidents лише для CITY_NAME."""
    city_name = (os.getenv("CITY_NAME") or "").strip()
    if not city_name:
        return []
    seen: set[Tuple[str, str, str]] = set()
    rows: List[dict] = []
    for doc in accidents:
        if not _doc_is_target_city(doc, city_name):
            continue
        if not _doc_is_gpv(doc):
            continue
        if not _doc_is_currently_active(doc, now):
            continue
        raw_b = (doc.get("buildingNames") or "").strip()
        buildings = "" if raw_b in ("", "0", "-", "—") else raw_b
        if not buildings:
            continue
        street_obj = doc.get("street") or {}
        street = (
            (street_obj.get("name") or "").strip()
            if isinstance(street_obj, dict)
            else ""
        ) or (doc.get("streetName") or doc.get("street_name") or "").strip()
        if not street:
            continue
        period = _doc_format_period(doc)
        key = (street.casefold(), buildings, period)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "kind": "v",
                "street": street,
                "buildings": buildings,
                "period": period,
                "koment": (doc.get("koment") or doc.get("comment") or "").strip(),
                "_skip_report": True,
            }
        )
    return rows


def _normalize_schedule_ymd(raw: object) -> str:
    text = str(raw or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _parse_hhmm_minutes(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    if ":" in text:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
        if not m:
            return None
        hh, mm = int(m.group(1)), int(m.group(2))
    elif re.fullmatch(r"\d{4}", text):
        hh, mm = int(text[:2]), int(text[2:])
    else:
        return None
    if mm > 59 or hh > 24 or (hh == 24 and mm != 0):
        return None
    return hh * 60 + mm


def _parse_schedule_span(raw_span: object) -> Tuple[int, int] | None:
    span = str(raw_span or "").strip()
    if "-" not in span:
        return None
    left, right = span.split("-", 1)
    start_m = _parse_hhmm_minutes(left)
    end_m = _parse_hhmm_minutes(right)
    if start_m is None or end_m is None:
        return None
    if end_m == 0 and start_m > 0:
        end_m = 24 * 60
    if end_m <= start_m:
        return None
    return start_m, end_m


def _fmt_minutes_hhmm(total: int) -> str:
    if total >= 24 * 60:
        return "24:00"
    return f"{total // 60:02d}:{total % 60:02d}"


def _resolve_current_json_path() -> Path | None:
    env_path = (os.getenv("GPV_CURRENT_PATH") or "").strip()
    if env_path:
        p = Path(env_path)
        return p if p.is_file() else None
    for candidate in (
        Path("data/current.json"),
        ROOT_DIR / "data" / "current.json",
        ROOT_DIR.parent / "data" / "current.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def _resolve_addresses_dir_path() -> Path | None:
    env_path = (os.getenv("ADDRESSES_DIR") or "").strip()
    if env_path:
        p = Path(env_path)
        return p if p.exists() else None
    for candidate in (
        Path("data/addresses_directory"),
        ROOT_DIR / "data" / "addresses_directory",
        ROOT_DIR.parent / "data" / "addresses_directory",
    ):
        if (candidate / "shards").is_dir():
            return candidate
    return None


def collect_schedule_gpv_rows(
    schedules: dict,
    queue_index: dict,
    now: datetime,
) -> List[dict]:
    """Збирає активні зараз реальні відключення за графіком черг (data/current.json)."""
    if not isinstance(schedules, dict) or not isinstance(queue_index, dict):
        return []
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    now_kyiv = now.astimezone(KYIV)
    today_ymd = now_kyiv.strftime("%Y-%m-%d")
    today_ddmmyyyy = now_kyiv.strftime("%d.%m.%Y")
    now_min = now_kyiv.hour * 60 + now_kyiv.minute

    rows: List[dict] = []
    for queue_key, records in schedules.items():
        if not isinstance(records, list):
            continue
        streets_map = queue_index.get(str(queue_key).strip())
        if not isinstance(streets_map, dict) or not streets_map:
            continue

        red_spans: List[Tuple[int, int]] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if str(rec.get("color") or "").strip().lower() != "red":
                continue
            if _normalize_schedule_ymd(rec.get("date")) != today_ymd:
                continue
            parsed = _parse_schedule_span(rec.get("span"))
            if parsed is not None:
                red_spans.append(parsed)

        if not red_spans:
            continue

        red_spans.sort()
        merged: List[List[int]] = [[red_spans[0][0], red_spans[0][1]]]
        for a, b in red_spans[1:]:
            if a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])

        active_window: Tuple[int, int] | None = None
        for a, b in merged:
            if a <= now_min < b:
                active_window = (a, b)
                break
        if active_window is None:
            continue

        period = f"{_fmt_minutes_hhmm(active_window[0])}–{_fmt_minutes_hhmm(active_window[1])} {today_ddmmyyyy}"
        for osm_key, numbers in streets_map.items():
            if not isinstance(numbers, list) or not numbers:
                continue
            rows.append(
                {
                    "kind": "ГПВ",
                    "osm_key": str(osm_key),
                    "numbers": [str(n) for n in numbers if str(n).strip()],
                    "period": period,
                    "_skip_report": True,
                }
            )
    return rows


def collect_planned_gpv_windows(
    schedules: dict,
    queue_index: dict,
    now: datetime,
    days_ahead: int = 2,
) -> List[dict]:
    """Збирає прогнозовані вікна ГПВ з data/current.json на сьогодні + days_ahead днів уперед для 'Планові'."""
    if not isinstance(schedules, dict) or not isinstance(queue_index, dict):
        return []
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    now_kyiv = now.astimezone(KYIV)
    today = now_kyiv.date()
    max_date = today + timedelta(days=days_ahead)

    grouped: dict[Tuple[str, str, str], List[dict]] = defaultdict(list)

    for queue_key, records in schedules.items():
        if not isinstance(records, list):
            continue
        streets_map = queue_index.get(str(queue_key).strip())
        if not isinstance(streets_map, dict) or not streets_map:
            continue

        spans_by_date: dict[str, List[Tuple[int, int]]] = defaultdict(list)
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if str(rec.get("color") or "").strip().lower() != "red":
                continue
            ymd = _normalize_schedule_ymd(rec.get("date"))
            if not ymd:
                continue
            try:
                d_obj = datetime.strptime(ymd, "%Y-%m-%d").date()
            except ValueError:
                continue
            if d_obj < today or d_obj > max_date:
                continue
            parsed = _parse_schedule_span(rec.get("span"))
            if parsed is not None:
                spans_by_date[ymd].append(parsed)

        for ymd, spans in spans_by_date.items():
            if not spans:
                continue
            spans.sort()
            merged: List[List[int]] = [[spans[0][0], spans[0][1]]]
            for a, b in spans[1:]:
                if a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])

            try:
                dt_obj = datetime.strptime(ymd, "%Y-%m-%d")
                ddmmyyyy = dt_obj.strftime("%d.%m.%Y")
            except ValueError:
                ddmmyyyy = ymd

            for start_m, end_m in merged:
                from_iso = f"{ymd}T{_fmt_minutes_hhmm(start_m)}:00+02:00"
                to_iso = (
                    f"{ymd}T23:59:59+02:00"
                    if end_m >= 24 * 60
                    else f"{ymd}T{_fmt_minutes_hhmm(end_m)}:00+02:00"
                )
                period = f"{_fmt_minutes_hhmm(start_m)}–{_fmt_minutes_hhmm(end_m)} {ddmmyyyy}"

                for osm_key, numbers in streets_map.items():
                    if not isinstance(numbers, list) or not numbers:
                        continue
                    grouped[(from_iso, to_iso, period)].append(
                        {
                            "kind": "ГПВ",
                            "osm_key": str(osm_key),
                            "numbers": [str(n) for n in numbers if str(n).strip()],
                            "period": period,
                            "_skip_report": True,
                        }
                    )

    windows: List[dict] = []
    for (from_iso, to_iso, period), rows in sorted(grouped.items()):
        windows.append(
            {
                "from": from_iso,
                "to": to_iso,
                "p": period,
                "rows": rows,
            }
        )
    return windows


def collect_planned_windows(
    accidents: List[dict],
    planeds: List[dict],
    now: datetime,
    days_ahead: int = 2,
) -> List[dict]:
    """Збирає планові ремонти на сьогодні + days_ahead днів уперед, згруповані за часовими вікнами."""
    city_name = (os.getenv("CITY_NAME") or "").strip()
    if not city_name:
        return []
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    today = now.astimezone(KYIV).date()
    max_date = today + timedelta(days=days_ahead)

    grouped: dict[Tuple[str, str, str], List[dict]] = defaultdict(list)
    seen: set[Tuple[str, str, str, str, str]] = set()

    def take(doc: dict) -> None:
        if not _doc_is_target_city(doc, city_name) or not _doc_is_repair(doc):
            return
        start = _parse_dt(doc.get("dateEvent"))
        if start is None:
            return
        start_wall = _wall_kyiv(start)
        end = _parse_dt(doc.get("datePlanIn"))
        end_wall = _wall_kyiv(end) if end is not None else None
        if start_wall.date() > max_date:
            return
        if end_wall is not None and end_wall.date() < today:
            return
        if end_wall is None and start_wall.date() < today and not _doc_is_currently_active(doc, now):
            return

        street_obj = doc.get("street") or {}
        street = (
            (street_obj.get("name") or "").strip()
            if isinstance(street_obj, dict)
            else ""
        ) or (doc.get("streetName") or doc.get("street_name") or "").strip()
        if not street:
            return
        raw_b = (doc.get("buildingNames") or "").strip()
        buildings = "" if raw_b in ("", "0", "-", "—") else raw_b

        from_iso = start_wall.isoformat(timespec="seconds")
        to_iso = end_wall.isoformat(timespec="seconds") if end_wall is not None else ""
        period = _doc_format_period(doc)
        dedup_key = (from_iso, to_iso, period, street.casefold(), buildings)
        if dedup_key in seen:
            return
        seen.add(dedup_key)

        grouped[(from_iso, to_iso, period)].append(
            {
                "kind": "Ремонт",
                "street": street,
                "buildings": buildings,
                "period": period,
            }
        )

    for doc in planeds:
        take(doc)
    for doc in accidents:
        if not _doc_is_accident(doc):
            take(doc)

    windows: List[dict] = []
    for (from_iso, to_iso, period), rows in sorted(grouped.items()):
        windows.append(
            {
                "from": from_iso,
                "to": to_iso,
                "p": period,
                "rows": rows,
            }
        )
    return windows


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
        "message_thread_id": int(thread_raw) if thread_raw.isdigit() else 154,
    }

    with httpx.Client(timeout=30) as client:
        resp = client.post(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        if resp.status_code != 200:
            status_line(f"ztoe_map_sync: private report http={resp.status_code}")


def _resolve_buildings_path(data_dir: Path) -> Path | None:
    direct = data_dir / "buildings.geojson"
    if direct.is_file():
        return direct
    return next(data_dir.glob("*_buildings.geojson"), None)


def _ref_int_id(value: object) -> int | None:
    if isinstance(value, dict):
        value = value.get("id") if value.get("id") is not None else value.get("@id")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value:
        tail = value.rstrip("/").rsplit("/", 1)[-1]
        try:
            return int(tail)
        except ValueError:
            return None
    return None


def fetch_per_city_streets() -> dict[int, int] | None:
    """Завантажує кількість вулиць по кожному city id з /pw_streets (для % нас. пункту в області)."""
    if (os.getenv("SKIP_OBLAST_STREETS") or "").strip() == "1":
        return None
    api_base = (os.getenv("ZTOE_API_BASE") or "").rstrip("/")
    if not api_base:
        return None
    import httpx

    headers = {
        "Accept": "application/ld+json",
        "User-Agent": "ztoe-map-sync/1.1",
    }
    with httpx.Client(timeout=120, headers=headers) as client:
        resp = client.get(f"{api_base}/pw_streets", params={"pagination": "false"})
        resp.raise_for_status()
        data = resp.json()
        streets = data if isinstance(data, list) else list(data.get("hydra:member") or [])

    per_city: dict[int, int] = defaultdict(int)
    for st in streets:
        if not isinstance(st, dict):
            continue
        cid = _ref_int_id(st.get("city"))
        if cid is not None:
            per_city[cid] += 1
    return dict(per_city) if per_city else None


def collect_active_windows(
    accidents: List[dict],
    now: datetime,
    days_ahead: int = 2,
) -> List[dict]:
    """Збирає активні та заплановані наперед аварії й API ГПВ з /pw_accidents для прогнозу."""
    city_name = (os.getenv("CITY_NAME") or "").strip()
    if not city_name:
        return []
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    now_kyiv = now.astimezone(KYIV)
    today = now_kyiv.date()
    max_date = today + timedelta(days=days_ahead)

    grouped: dict[Tuple[str, str, str], List[dict]] = defaultdict(list)
    seen: set[Tuple[str, str, str, str, str]] = set()

    for doc in accidents:
        if not _doc_is_target_city(doc, city_name):
            continue
        is_gpv_doc = _doc_is_gpv(doc)
        if not is_gpv_doc and not _doc_is_accident(doc):
            continue

        start = _parse_dt(doc.get("dateEvent"))
        if start is None:
            continue
        start_wall = _wall_kyiv(start)
        end = _parse_dt(doc.get("datePlanIn"))
        raw_end_wall = _wall_kyiv(end) if end is not None else None

        is_active = _doc_is_currently_active(doc, now)
        if not is_active:
            if start_wall <= now_kyiv or start_wall.date() > max_date:
                continue
            if raw_end_wall is not None and raw_end_wall <= now_kyiv:
                continue

        raw_b = (doc.get("buildingNames") or "").strip()
        buildings = "" if raw_b in ("", "0", "-", "—") else raw_b
        if is_gpv_doc and not buildings:
            continue
        street_obj = doc.get("street") or {}
        street = (
            (street_obj.get("name") or "").strip()
            if isinstance(street_obj, dict)
            else ""
        ) or (doc.get("streetName") or doc.get("street_name") or "").strip()
        if not street:
            continue

        if raw_end_wall is not None and raw_end_wall > now_kyiv and raw_end_wall.date() >= today:
            end_wall = raw_end_wall
        else:
            end_day = today if start_wall.date() < today else min(max_date, start_wall.date())
            end_wall = datetime.combine(end_day, time(23, 59, 59), tzinfo=KYIV)

        from_iso = start_wall.isoformat(timespec="seconds")
        to_iso = end_wall.isoformat(timespec="seconds")
        period = _doc_format_period(doc)
        kind = "v" if is_gpv_doc else "Аварія"
        dedup_key = (from_iso, to_iso, period, street.casefold(), buildings)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        grouped[(from_iso, to_iso, period)].append(
            {
                "kind": kind,
                "street": street,
                "buildings": buildings,
                "period": period,
                "_skip_report": True,
            }
        )

    windows: List[dict] = []
    for (from_iso, to_iso, period), rows in sorted(grouped.items()):
        windows.append(
            {
                "from": from_iso,
                "to": to_iso,
                "p": period,
                "rows": rows,
            }
        )
    return windows


def collect_30min_aggregated_planned_slots(
    accidents: List[dict],
    planeds: List[dict],
    current_schedules: dict,
    queue_index: dict,
    street_map: dict,
    match_index: dict,
    totals: dict[str, int],
    salt: str,
    now: datetime,
    days_ahead: int = 2,
) -> List[dict]:
    """Збирає планові ремонти, ГПВ та активні/заплановані аварії на кілька днів уперед у форматі pl."""
    repair_windows = collect_planned_windows(accidents, planeds, now, days_ahead=days_ahead)
    gpv_windows = collect_planned_gpv_windows(current_schedules, queue_index, now, days_ahead=days_ahead)
    active_windows = collect_active_windows(accidents, now, days_ahead=days_ahead)

    combined: dict[Tuple[str, str, str], List[dict]] = defaultdict(list)
    for w in [*repair_windows, *gpv_windows, *active_windows]:
        key = (w.get("from", ""), w.get("to", ""), w.get("p", ""))
        for r in (w.get("rows") or []):
            combined[key].append(r)

    result_slots: List[dict] = []
    total_city_streets = len(totals)
    for (from_iso, to_iso, period), rows in sorted(combined.items()):
        if not rows:
            continue
        res = match_rows(rows, street_map, match_index, totals, salt, now=now)
        st_status = res.get("status", {})
        s_dict = st_status.get("s", {})
        b_list = st_status.get("b", [])
        if s_dict or b_list:
            slot: dict = {
                "from": from_iso,
                "to": to_iso,
                "p": period,
                "pct": _compute_city_off_pct(s_dict, total_city_streets),
                "s": s_dict,
                "b": b_list,
            }
            for extra_key in ("sa", "sr", "sg", "sv", "ba", "br", "bg", "bv"):
                extra_val = st_status.get(extra_key)
                if extra_val:
                    slot[extra_key] = extra_val
            result_slots.append(slot)
    return result_slots


def _compute_city_off_pct(streets_pct: dict, total_streets: int) -> float:
    if total_streets <= 0 or not isinstance(streets_pct, dict) or not streets_pct:
        return 0.0
    total = 0.0
    for raw in streets_pct.values():
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            total += min(100.0, val)
    return min(100.0, round(total / total_streets, 1))


def _filter_city_streets_by_kind(fresh_status: dict, target: str) -> dict[str, float]:
    explicit_key = {"a": "sa", "r": "sr", "g": "sg", "v": "sv"}[target]
    explicit = fresh_status.get(explicit_key)
    if isinstance(explicit, dict):
        return explicit
    details = fresh_status.get("d") or {}
    out: dict[str, float] = {}
    for sh, pct in (fresh_status.get("s") or {}).items():
        det = details.get(sh)
        kind = str(det.get("k") or "").lower() if isinstance(det, dict) else ""
        if target in kind:
            out[sh] = pct
    return out


def _sync_city_pct_in_oblast(
    fresh_status: dict,
    oblast_status: dict,
    total_city_streets: int,
    salt: str,
    city_name: str,
) -> None:
    """Вирівнює відсоток цільового міста в o.{all,a,r,g,pl}.d з міським підрахунком."""
    city_sk = strip_settlement_prefix(norm_oblast_key(city_name))
    if not city_sk or total_city_streets <= 0 or not isinstance(oblast_status, dict):
        return
    h_city = opaque_hash(salt, f"zh|s|{city_sk}")

    def _apply_to_slice(sl: object, city_pct: float) -> None:
        if not isinstance(sl, dict):
            return
        d = sl.get("d")
        if not isinstance(d, dict):
            d = {}
        had = h_city in d
        if city_pct > 0:
            d[h_city] = city_pct
            sl["d"] = d
            if not had:
                sl["oc"] = max(int(sl.get("oc") or 0) + 1, len(d))
        elif had:
            d.pop(h_city, None)
            sl["oc"] = max(0, int(sl.get("oc") or 0) - 1)

    _apply_to_slice(
        oblast_status.get("all"),
        _compute_city_off_pct(fresh_status.get("s") or {}, total_city_streets),
    )
    for kind_code in ("a", "r", "g", "v"):
        _apply_to_slice(
            oblast_status.get(kind_code),
            _compute_city_off_pct(
                _filter_city_streets_by_kind(fresh_status, kind_code),
                total_city_streets,
            ),
        )

    city_pl = fresh_status.get("pl") or []
    oblast_pl = oblast_status.get("pl") or []
    if isinstance(oblast_pl, list):
        parsed_city_pl = []
        for win in city_pl:
            if not isinstance(win, dict):
                continue
            cf = _parse_dt(win.get("from"))
            if cf is None:
                continue
            ct = _parse_dt(win.get("to"))
            per_kind = {
                kc: (win.get(f"s{kc}") or {})
                for kc in ("a", "r", "g", "v")
            }
            parsed_city_pl.append((cf, ct, win.get("s") or {}, per_kind))

        total_oblast_streets = int(oblast_status.get("ts") or 0)
        for o_slot in oblast_pl:
            if not isinstance(o_slot, dict):
                continue
            sf = _parse_dt(o_slot.get("from"))
            if sf is None:
                continue
            st = _parse_dt(o_slot.get("to"))
            probe = sf + (st - sf) / 2 if (st is not None and st > sf) else sf

            merged_s: dict[str, float] = {}
            merged_by_kind: dict[str, dict[str, float]] = {
                kc: {} for kc in ("a", "r", "g", "v")
            }
            for cf, ct, s_map, per_kind in parsed_city_pl:
                if probe < cf:
                    continue
                if ct is not None:
                    inclusive_end = (ct == cf) or (ct.second == 59)
                    if (probe > ct) if inclusive_end else (probe >= ct):
                        continue
                for sh, raw_pct in s_map.items():
                    try:
                        val = max(0.0, min(100.0, float(raw_pct)))
                    except (TypeError, ValueError):
                        continue
                    if val > merged_s.get(sh, 0.0):
                        merged_s[sh] = val
                for kc in ("a", "r", "g", "v"):
                    k_dest = merged_by_kind[kc]
                    for sh, raw_pct in (per_kind.get(kc) or {}).items():
                        try:
                            val = max(0.0, min(100.0, float(raw_pct)))
                        except (TypeError, ValueError):
                            continue
                        if val > k_dest.get(sh, 0.0):
                            k_dest[sh] = val

            _apply_to_slice(o_slot, _compute_city_off_pct(merged_s, total_city_streets))
            k_container = o_slot.get("k")
            for kc in ("a", "r", "g", "v"):
                city_kc_pct = _compute_city_off_pct(merged_by_kind[kc], total_city_streets)
                if isinstance(k_container, dict) and kc in k_container:
                    _apply_to_slice(k_container[kc], city_kc_pct)
                elif city_kc_pct > 0:
                    if not isinstance(k_container, dict):
                        k_container = {}
                        o_slot["k"] = k_container
                    os_city = len(merged_by_kind[kc])
                    pct_oblast = (
                        min(100.0, round(100.0 * os_city / total_oblast_streets, 1))
                        if total_oblast_streets > 0
                        else 0.0
                    )
                    k_container[kc] = {
                        "pct": pct_oblast,
                        "os": os_city,
                        "oc": 1,
                        "d": {h_city: city_kc_pct},
                    }


def _norm_rem_sid(raw_city: str) -> str:
    return strip_settlement_prefix(norm_oblast_key(raw_city))


def build_rem_streets_status(
    accidents: List[dict],
    planeds: List[dict],
    rem_street_map: dict,
    salt: str,
    now: datetime,
    current_schedules: dict | None = None,
    rem_queue_index: dict | None = None,
    city_name: str = "",
) -> dict | None:
    """Формує status.json['rm'] з хешами rm|{sid}|{key} для сіл Коростенського РЕМ."""
    by_sid: dict[str, dict[str, str]] = defaultdict(dict)
    for sk in rem_street_map:
        if "|" not in sk:
            continue
        sid, key = sk.split("|", 1)
        by_sid[sid][key] = sk
    if not by_sid:
        return None

    target_city_sid = _norm_rem_sid(city_name) if city_name else ""

    s_all: dict[str, float] = {}
    s_a: dict[str, float] = {}
    s_r: dict[str, float] = {}
    s_g: dict[str, float] = {}
    s_v: dict[str, float] = {}
    details: dict[str, dict] = {}
    kinds_by_h: dict[str, set[str]] = defaultdict(set)

    def mark(h: str, kind_code: str, period: str, pct: float = 100.0) -> None:
        s_all[h] = max(s_all.get(h, 0.0), pct)
        if kind_code == "a":
            s_a[h] = max(s_a.get(h, 0.0), pct)
        elif kind_code == "r":
            s_r[h] = max(s_r.get(h, 0.0), pct)
        elif kind_code == "g":
            s_g[h] = max(s_g.get(h, 0.0), pct)
        elif kind_code == "v":
            s_v[h] = max(s_v.get(h, 0.0), pct)
        kinds_by_h[h].add(kind_code)
        if h not in details or (period and not details[h].get("p")):
            details[h] = {"p": period} if period else {}

    def process(doc: dict, kind_code: str) -> None:
        if not _doc_is_currently_active(doc, now):
            return
        city_obj = doc.get("city") or {}
        raw_city = (city_obj.get("name") or "").strip() if isinstance(city_obj, dict) else ""
        sid = _norm_rem_sid(raw_city)
        if not sid or sid == target_city_sid or sid not in by_sid:
            return
        st_obj = doc.get("street") or {}
        st_name = (
            (st_obj.get("name") or "").strip() if isinstance(st_obj, dict) else ""
        ) or (doc.get("streetName") or doc.get("street_name") or "").strip()
        sk = street_key(st_name)
        if not sk or sk not in by_sid[sid]:
            return
        h = opaque_hash(salt, f"rm|{sid}|{sk}")
        mark(h, kind_code, _doc_format_period(doc), 100.0)

    for doc in accidents:
        if _doc_is_gpv(doc):
            process(doc, "v")
        elif _doc_is_accident(doc):
            process(doc, "a")
        elif _doc_is_repair(doc):
            process(doc, "r")

    for doc in planeds:
        if _doc_is_repair(doc):
            process(doc, "r")

    # Активні зараз ГПВ із data/current.json (rem_queue_index з ключем "sid|key")
    if isinstance(current_schedules, dict) and isinstance(rem_queue_index, dict) and rem_queue_index:
        now_kyiv = now.astimezone(KYIV) if now.tzinfo else now.replace(tzinfo=KYIV)
        today_ymd = now_kyiv.strftime("%Y-%m-%d")
        today_ddmmyyyy = now_kyiv.strftime("%d.%m.%Y")
        now_min = now_kyiv.hour * 60 + now_kyiv.minute

        active_queues: dict[str, str] = {}
        for q_key, records in current_schedules.items():
            if not isinstance(records, list):
                continue
            spans: List[Tuple[int, int]] = []
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                if str(rec.get("color") or "").strip().lower() != "red":
                    continue
                if _normalize_schedule_ymd(rec.get("date")) != today_ymd:
                    continue
                parsed = _parse_schedule_span(rec.get("span"))
                if parsed is not None:
                    spans.append(parsed)
            if not spans:
                continue
            spans.sort()
            merged: List[List[int]] = [[spans[0][0], spans[0][1]]]
            for a, b in spans[1:]:
                if a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            for a, b in merged:
                if a <= now_min < b:
                    active_queues[str(q_key).strip()] = (
                        f"{_fmt_minutes_hhmm(a)}–{_fmt_minutes_hhmm(b)} {today_ddmmyyyy}"
                    )
                    break

        if active_queues:
            for sk_full, q_raw in rem_queue_index.items():
                if "|" not in sk_full:
                    continue
                q_parts = [p.strip() for p in str(q_raw).split(",")]
                hit_period = next((active_queues[q] for q in q_parts if q in active_queues), None)
                if not hit_period:
                    continue
                sid, key = sk_full.split("|", 1)
                if sid in by_sid and key in by_sid[sid]:
                    mark(opaque_hash(salt, f"rm|{sid}|{key}"), "g", hit_period, 100.0)

    for h, ks in kinds_by_h.items():
        details[h]["k"] = "".join(c for c in ("a", "r", "g", "v") if c in ks)

    if not s_all:
        return None
    return {"s": s_all, "sa": s_a, "sr": s_r, "sg": s_g, "sv": s_v, "d": details}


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

        queue_index_path = data_dir / "queue_index.json"
        queue_index = (
            json.loads(queue_index_path.read_text(encoding="utf-8"))
            if queue_index_path.is_file()
            else {}
        )
    except Exception as exc:  # noqa: BLE001
        status_line(f"ztoe_map_sync: load data failed {type(exc).__name__}")
        return 1

    current_schedules: dict = {}
    current_json_path = _resolve_current_json_path()
    if current_json_path is not None:
        try:
            loaded_schedules = json.loads(current_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded_schedules, dict):
                current_schedules = loaded_schedules
        except Exception as exc:  # noqa: BLE001
            status_line(f"ztoe_map_sync: current.json skipped {type(exc).__name__}")

    schedule_gpv_rows = collect_schedule_gpv_rows(current_schedules, queue_index, now)
    api_gpv_rows = collect_api_gpv_rows(accidents, now)
    all_rows = [*rows, *schedule_gpv_rows, *api_gpv_rows]

    result = match_rows(all_rows, street_map, match_index, totals, salt, now=now)
    fresh_status = result["status"]

    planned_slots = collect_30min_aggregated_planned_slots(
        accidents,
        planeds,
        current_schedules,
        queue_index,
        street_map,
        match_index,
        totals,
        salt,
        now=now,
        days_ahead=2,
    )
    if planned_slots:
        fresh_status["pl"] = planned_slots

    oblast_totals_path = data_dir / "oblast_totals.json"
    oblast_all_c = 0
    oblast_pl_count = 0
    if oblast_totals_path.is_file():
        try:
            oblast_totals = json.loads(oblast_totals_path.read_text(encoding="utf-8"))
            oblast_queue_index_path = data_dir / "oblast_queue_index.json"
            oblast_queue_index: dict | None = None
            if oblast_queue_index_path.is_file():
                loaded_oqi = json.loads(oblast_queue_index_path.read_text(encoding="utf-8"))
                if isinstance(loaded_oqi, dict):
                    oblast_queue_index = loaded_oqi
            else:
                addr_dir = _resolve_addresses_dir_path()
                if addr_dir is not None:
                    oblast_queue_index = build_oblast_queue_index(addr_dir)

            per_city_streets: dict[int, int] | None = None
            try:
                per_city_streets = fetch_per_city_streets()
            except Exception as exc:  # noqa: BLE001
                status_line(f"ztoe_map_sync: pw_streets skipped {type(exc).__name__}")
            oblast_status = build_oblast_status(
                accidents,
                planeds,
                oblast_totals,
                salt,
                now,
                per_city_streets=per_city_streets,
                days_ahead=2,
                current_schedules=current_schedules,
                oblast_queue_index=oblast_queue_index,
            )
            if oblast_status:
                city_name = (os.getenv("CITY_NAME") or "").strip()
                total_city_streets = int(oblast_totals.get("city_streets_count") or 0) or len(totals)
                _sync_city_pct_in_oblast(
                    fresh_status,
                    oblast_status,
                    total_city_streets,
                    salt,
                    city_name,
                )
                fresh_status["o"] = oblast_status
                oblast_all_c = int((oblast_status.get("all") or {}).get("oc") or 0)
                oblast_pl_count = len(oblast_status.get("pl") or [])
        except Exception as exc:  # noqa: BLE001
            status_line(f"ztoe_map_sync: oblast skipped {type(exc).__name__}")

    rem_streets_count = 0
    rem_map_path = data_dir / "rem_street_map.json"
    if rem_map_path.is_file():
        try:
            rem_street_map = json.loads(rem_map_path.read_text(encoding="utf-8"))
            rem_qi_path = data_dir / "rem_queue_index.json"
            rem_qi = (
                json.loads(rem_qi_path.read_text(encoding="utf-8"))
                if rem_qi_path.is_file()
                else {}
            )
            rem_status = build_rem_streets_status(
                accidents,
                planeds,
                rem_street_map,
                salt,
                now,
                current_schedules=current_schedules,
                rem_queue_index=rem_qi,
                city_name=(os.getenv("CITY_NAME") or "").strip(),
            )
            if rem_status:
                fresh_status["rm"] = rem_status
                rem_streets_count = len(rem_status.get("s") or {})
        except Exception as exc:  # noqa: BLE001
            status_line(f"ztoe_map_sync: rem skipped {type(exc).__name__}")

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

    gpv_streets_count = len(fresh_status.get("sg") or {})
    gpv_buildings_count = len(fresh_status.get("bg") or [])
    status_line(
        f"ztoe_map_sync: ok rows={len(rows)} "
        f"gpv_rows={len(schedule_gpv_rows) + len(api_gpv_rows)} "
        f"gpv_streets={gpv_streets_count} gpv_buildings={gpv_buildings_count} "
        f"streets={len(fresh_status['s'])} buildings={len(fresh_status['b'])} "
        f"planned_slots={len(planned_slots)} "
        f"oblast_cities={oblast_all_c} oblast_pl={oblast_pl_count} "
        f"rem_streets={rem_streets_count} "
        f"missing={len(result['missing'])} special={len(result['special'])} "
        f"new_streets={len(result['new_street_spellings'])} action={action}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
