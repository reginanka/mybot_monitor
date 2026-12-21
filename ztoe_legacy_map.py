#!/usr/bin/env python3
"""
Підготовка та відправка даних старої мапи (`outages.json`) через GitHub Contents API.

Винесено з ztoe_accidents_summary.py в окремий модуль, щоб:
1) у ztoe_accidents_summary.py достатньо було закоментувати один рядок
   `run_legacy_map_update(stats, city_street_totals)` для вимкнення старої мапи;
2) за потреби цей файл можна запускати і самостійно: `python3 ztoe_legacy_map.py`.

Потрібні секрети:
  MAP_GITHUB_REPO, MAP_GITHUB_TOKEN, MAP_GITHUB_PATH
  (і ZTOE_API_BASE для завантаження /pw_accident_planeds)
"""

from __future__ import annotations

import base64
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Set, Tuple

import httpx

try:
    from zoneinfo import ZoneInfo
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:
    import pytz
    KYIV = pytz.timezone("Europe/Kyiv")


def _default_log(msg: str) -> None:
    print(msg, flush=True)


def _default_norm_rem_name(name: str) -> str:
    s = (name or "").strip()
    return s.replace(" РЕМ", "").replace(" рем", "").strip()


def _parse_api_dt(s: Any) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _kyiv_wall(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None).replace(tzinfo=KYIV)


def _default_is_currently_active(doc: dict, now: datetime | None = None) -> bool:
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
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


def _default_is_real_accident(doc: dict) -> bool:
    koment = (doc.get("koment") or doc.get("comment") or "").upper()
    if "ГПВ" in koment:
        return False
    type_name = (
        doc.get("type_name")
        or doc.get("typeName")
        or doc.get("typeOffName")
        or ""
    )
    if isinstance(type_name, str):
        tn = type_name.lower()
        if "погодин" in tn or "гпв" in tn:
            return False
    try:
        sub = int(doc.get("switchSubReason") or 0)
    except (TypeError, ValueError):
        sub = 0
    try:
        t = int(doc.get("typeOff")) if doc.get("typeOff") is not None else -1
    except (TypeError, ValueError):
        t = -1
    if sub == 2:
        return False
    if sub in (1, 3):
        return True
    if sub > 0:
        return False
    return t == 1


def is_repair(
    doc: dict,
    is_real_accident_fn: Callable[[dict], bool] | None = None,
) -> bool:
    """Ремонтне/планове відключення: не ГПВ і не аварія (ГАВ/СГАВ)."""
    koment = (doc.get("koment") or doc.get("comment") or "").upper()
    if "ГПВ" in koment:
        return False
    type_name = (
        doc.get("type_name")
        or doc.get("typeName")
        or doc.get("typeOffName")
        or ""
    )
    if isinstance(type_name, str):
        tn = type_name.lower()
        if "погодин" in tn or "гпв" in tn:
            return False
    try:
        sub = int(doc.get("switchSubReason") or 0)
    except (TypeError, ValueError):
        sub = 0
    if sub == 2:
        return False  # ГПВ
    src = (doc.get("_source") or doc.get("source") or "").lower()
    if src in ("planeds", "pw_accident_planeds", "planned"):
        return True
    acc_fn = is_real_accident_fn or _default_is_real_accident
    return not acc_fn(doc)


def _repair_dedup_key(doc: dict) -> str:
    """Унікальність для мапи: місто + вулиця + день + інтервал."""
    city = doc.get("city") or {}
    street = doc.get("street") or {}
    cid = city.get("id") if isinstance(city, dict) else ""
    sid = street.get("id") if isinstance(street, dict) else ""
    de = str(doc.get("dateEvent") or "")[:16]
    dp = str(doc.get("datePlanIn") or "")[:16]
    bld = str(doc.get("buildingNames") or "")[:80]
    return f"{cid}|{sid}|{de}|{dp}|{bld}"


def collect_repairs(
    records: List[dict],
    now: datetime,
    is_real_accident_fn: Callable[[dict], bool] | None = None,
    is_currently_active_fn: Callable[[dict, datetime | None], bool] | None = None,
    log_fn: Callable[[str], None] = _default_log,
) -> List[dict]:
    """Збирає активні ремонти з /pw_accidents (не аварії/ГПВ)."""
    active_fn = is_currently_active_fn or _default_is_currently_active
    try:
        repairs = [
            x for x in records
            if is_repair(x, is_real_accident_fn) and active_fn(x, now)
        ]
        log_fn(f"Ремонти з accidents (активні, не аварії/ГПВ): {len(repairs)}")
        return repairs
    except Exception as e:
        log_fn(f"⚠️ Збір ремонтів не вдався: {e}")
        return []


def merge_repairs(
    repairs: List[dict],
    extra: List[dict],
    now: datetime,
    is_real_accident_fn: Callable[[dict], bool] | None = None,
    is_currently_active_fn: Callable[[dict, datetime | None], bool] | None = None,
    log_fn: Callable[[str], None] = _default_log,
) -> List[dict]:
    """Додає активні ремонти з planeds (або іншого джерела) без дублів."""
    active_fn = is_currently_active_fn or _default_is_currently_active
    out = list(repairs)
    try:
        seen = {_repair_dedup_key(x) for x in out}
        added = 0
        for x in extra:
            if not (is_repair(x, is_real_accident_fn) and active_fn(x, now)):
                continue
            k = _repair_dedup_key(x)
            if k in seen:
                continue
            seen.add(k)
            out.append(x)
            added += 1
        log_fn(
            f"Ремонти +planeds: +{added} (усього активних для мапи: {len(out)})"
        )
    except Exception as e:
        log_fn(f"⚠️ Merge planeds repairs не вдався: {e}")
    return out


def fetch_all_planeds(
    api_base: str | None = None,
    log_fn: Callable[[str], None] = _default_log,
) -> List[dict]:
    """
    Усі записи /pw_accident_planeds (планові/ремонтні).
    Лише для блоку repairs на мапі — бот/аварії їх не бачать.
    """
    base = (api_base if api_base is not None else os.getenv("ZTOE_API_BASE") or "").rstrip("/")
    if not base:
        return []
    headers = {
        "Accept": "application/ld+json",
        "User-Agent": "ztoe-accidents-summary/1.4-map-repairs",
    }
    items: List[dict] = []
    with httpx.Client(timeout=60, headers=headers) as client:
        try:
            r = client.get(
                f"{base}/pw_accident_planeds",
                params={"pagination": "false"},
            )
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                items = data
            else:
                batch = list(data.get("hydra:member") or [])
                view = data.get("hydra:view") or {}
                if batch and not view.get("hydra:next"):
                    items = batch
                else:
                    items = []
        except Exception as e:
            log_fn(f"⚠️ planeds pagination=false failed: {e} — сторінки")
            items = []

        if not items:
            page = 1
            while page <= 200:
                r = client.get(
                    f"{base}/pw_accident_planeds",
                    params={"page": page, "itemsPerPage": 100},
                )
                r.raise_for_status()
                data = r.json()
                if isinstance(data, list):
                    items.extend(data)
                    break
                batch = data.get("hydra:member") or []
                items.extend(batch)
                if not (data.get("hydra:view") or {}).get("hydra:next") or not batch:
                    break
                page += 1
            log_fn(f"API planeds: по сторінках → {len(items)} (сторінок: {page})")
        else:
            log_fn(f"API planeds: {len(items)} записів (pagination=false)")

    for p in items:
        p["_source"] = "planeds"
    return items


def build_map_payload(
    stats: Dict[str, Any],
    city_street_totals: Dict[Tuple[str, str], int] | None = None,
    *,
    city_prefix: Set[str] | None = None,
    oblast_street_total: int = 0,
    norm_rem_name_fn: Callable[[str], str] = _default_norm_rem_name,
    rem_street_denominator_fn: Callable[[str, int], int | None] | None = None,
    rem_streets_pct_fn: Callable[[str, int], float | None] | None = None,
    rem_cities_pct_fn: Callable[[str, int], float | None] | None = None,
) -> Tuple[Dict[str, float], Dict[str, Any], List[Dict[str, Any]]]:
    """
    Готує дані для карти з поточного stats.
    Повертає (outages_data, summary_data, raions_data).
    """
    outages_data: Dict[str, float] = {}
    major = {
        n.lower()
        for n in (
            city_prefix
            or {"Житомир", "Звягель", "Бердичів", "Овруч", "Коростень", "Малин"}
        )
    }
    for rem_name, st in (stats.get("rem") or {}).items():
        rem_key = norm_rem_name_fn(rem_name)
        city_streets = st.get("city_streets") or {}
        if not isinstance(city_streets, dict):
            continue
        for cname, cnt in city_streets.items():
            cnt_i = int(cnt or 0)
            if cnt_i <= 0:
                continue
            key = (cname or "").strip().lower()
            if not key:
                continue
            own_pct: float | None = None
            if city_street_totals:
                total = city_street_totals.get((rem_key, (cname or "").strip()))
                if total and int(total) > 0:
                    own_pct = min(100.0, 100.0 * cnt_i / int(total))
            if own_pct is None and rem_street_denominator_fn is not None:
                rem_total = rem_street_denominator_fn(rem_name, int(st.get("streets") or 0))
                if rem_total and rem_total > 0:
                    own_pct = min(100.0, 100.0 * cnt_i / rem_total)
            if own_pct is not None and (key in major or own_pct >= 5.0):
                prev = outages_data.get(key)
                if prev is None or own_pct > prev:
                    outages_data[key] = round(own_pct, 1)

    total_streets = int(stats.get("total_streets") or 0)
    total_cities = int(stats.get("total_cities") or 0)
    oblast_streets = int(oblast_street_total or 0)
    off_percent = (
        round(min(100.0, 100.0 * total_streets / oblast_streets), 1)
        if oblast_streets > 0
        else 0.0
    )
    summary_data: Dict[str, Any] = {
        "off_percent": off_percent,
        "off_streets": total_streets,
        "total_streets": oblast_streets or total_streets,
        "off_settlements": total_cities,
    }

    raions_data: List[Dict[str, Any]] = []
    for rem_name, st in (stats.get("rem") or {}).items():
        streets = int(st.get("streets") or 0)
        if streets <= 0:
            continue
        cities = int(st.get("cities") or 0)
        short = norm_rem_name_fn(rem_name)
        cov = st.get("coverage_pct")
        if cov is None:
            cov = st.get("streets_pct")
        try:
            off_pct = float(cov) if cov is not None else None
        except (TypeError, ValueError):
            off_pct = None
        if off_pct is None:
            off_pct = (rem_streets_pct_fn(rem_name, streets) if rem_streets_pct_fn else None) or 0.0
        cities_pct = st.get("cities_pct")
        try:
            cities_pct_f = float(cities_pct) if cities_pct is not None else None
        except (TypeError, ValueError):
            cities_pct_f = None
        if cities_pct_f is None:
            cities_pct_f = (rem_cities_pct_fn(rem_name, cities) if rem_cities_pct_fn else None) or 0.0

        raions_data.append(
            {
                "name": short,
                "off_percent": round(min(float(off_pct), 100.0), 1),
                "off_streets": streets,
                "off_settlements": cities,
                "off_settlements_percent": round(min(float(cities_pct_f), 100.0), 1),
            }
        )
    raions_data.sort(
        key=lambda r: (-float(r.get("off_percent") or 0), -int(r.get("off_streets") or 0))
    )

    return outages_data, summary_data, raions_data


def build_repairs_block(
    repairs: List[dict],
    *,
    per_city_streets: Dict[int, int] | None,
    city_street_totals_from_fn: Callable[[List[dict], Dict[int, int]], Dict[Tuple[str, str], int]],
    fetch_city_street_totals_fn: Callable[[List[dict]], Dict[Tuple[str, str], int]],
    aggregate_fn: Callable[[List[dict], Dict[Tuple[str, str], int] | None], Dict[str, Any]],
    city_prefix: Set[str] | None = None,
    oblast_street_total: int = 0,
    norm_rem_name_fn: Callable[[str], str] = _default_norm_rem_name,
    rem_street_denominator_fn: Callable[[str, int], int | None] | None = None,
    rem_streets_pct_fn: Callable[[str, int], float | None] | None = None,
    rem_cities_pct_fn: Callable[[str, int], float | None] | None = None,
    log_fn: Callable[[str], None] = _default_log,
) -> Dict[str, Any] | None:
    """
    Блок `repairs` для outages.json (та сама структура, що й корінь):
    updated_at, summary, raions, data. Якщо ремонтів немає — порожні
    data/raions і summary з нулями. При помилці повертає None
    (тоді блок просто не додається, аварійний режим не страждає).
    """
    try:
        rep_list = list(repairs)
        totals: Dict[Tuple[str, str], int] = {}
        if rep_list:
            if per_city_streets:
                totals = city_street_totals_from_fn(rep_list, per_city_streets)
            else:
                totals = fetch_city_street_totals_fn(rep_list)
        stats = aggregate_fn(rep_list, totals or None)
        outages, summary, raions = build_map_payload(
            stats,
            totals or None,
            city_prefix=city_prefix,
            oblast_street_total=oblast_street_total,
            norm_rem_name_fn=norm_rem_name_fn,
            rem_street_denominator_fn=rem_street_denominator_fn,
            rem_streets_pct_fn=rem_streets_pct_fn,
            rem_cities_pct_fn=rem_cities_pct_fn,
        )
        log_fn(
            f"🛠 repairs для карти: records={stats['total_records']} "
            f"streets={stats['total_streets']} cities={stats['total_cities']} "
            f"н.п. у data={len(outages)} районів={len(raions)}"
        )
        return {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "summary": summary,
            "raions": raions,
            "data": outages,
        }
    except Exception as e:
        log_fn(f"⚠️ Блок repairs не сформовано: {e}")
        return None


def push_outages_to_github(
    outages_data: dict,
    summary_data: dict | None = None,
    raions_data: list | None = None,
    repairs_data: dict | None = None,
    log_fn: Callable[[str], None] = _default_log,
) -> None:
    """
    Оновлює файл через GitHub Contents API.
    Працює незалежно від рівня CRITICAL — синхронізує стан з мапою.
    Потрібні секрети: MAP_GITHUB_REPO, MAP_GITHUB_TOKEN, MAP_GITHUB_PATH.
    """
    repo = (os.getenv("MAP_GITHUB_REPO") or "").strip()
    token = (os.getenv("MAP_GITHUB_TOKEN") or "").strip()
    path = (os.getenv("MAP_GITHUB_PATH") or "").strip()

    if not repo or not token or not path:
        log_fn(
            "⚠️ MAP_GITHUB_REPO / MAP_GITHUB_TOKEN / MAP_GITHUB_PATH "
            "не налаштовані — оновлення карти пропущено"
        )
        return

    payload: Dict[str, Any] = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "data": outages_data or {},
    }
    if summary_data:
        payload["summary"] = summary_data
    if raions_data:
        payload["raions"] = raions_data
    if repairs_data is not None:
        payload["repairs"] = repairs_data

    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ztoe-accidents-summary/1.3",
    }

    try:
        with httpx.Client(timeout=25, headers=headers) as client:
            res = client.get(url)
            sha = None
            if res.status_code == 200:
                try:
                    sha = (res.json() or {}).get("sha")
                except Exception:
                    sha = None

            json_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            encoded_content = base64.b64encode(json_bytes).decode("ascii")

            body: Dict[str, Any] = {
                "message": (
                    "chore(data): автоматичне оновлення карти від бота "
                    f"({datetime.now(timezone.utc).strftime('%H:%M %d.%m')})"
                ),
                "content": encoded_content,
            }
            if sha:
                body["sha"] = sha

            put_res = client.put(url, json=body)
            if put_res.status_code in (200, 201):
                log_fn("✅ Дані відключень успішно оновлені на GitHub Pages")
            else:
                log_fn(
                    f"❌ GitHub map update HTTP {put_res.status_code}: {put_res.text[:300]}"
                )
    except Exception as e:
        log_fn(f"❌ Помилка оновлення карти через GitHub API: {e}")


def sync_legacy_map(
    stats: Dict[str, Any],
    city_street_totals: Dict[Tuple[str, str], int] | None,
    *,
    raw_accidents: List[dict],
    per_city_streets: Dict[int, int] | None,
    api_base: str,
    city_prefix: Set[str],
    oblast_street_total: int,
    is_real_accident_fn: Callable[[dict], bool],
    is_currently_active_fn: Callable[[dict, datetime | None], bool],
    norm_rem_name_fn: Callable[[str], str],
    rem_street_denominator_fn: Callable[[str, int], int | None],
    rem_streets_pct_fn: Callable[[str, int], float | None],
    rem_cities_pct_fn: Callable[[str, int], float | None],
    city_street_totals_from_fn: Callable[[List[dict], Dict[int, int]], Dict[Tuple[str, str], int]],
    fetch_city_street_totals_fn: Callable[[List[dict]], Dict[Tuple[str, str], int]],
    aggregate_fn: Callable[[List[dict], Dict[Tuple[str, str], int] | None], Dict[str, Any]],
    log_fn: Callable[[str], None] = _default_log,
) -> None:
    """Повний цикл оновлення старої мапи (`outages.json` + блок `repairs`)."""
    now_utc = datetime.now(timezone.utc)
    repairs = collect_repairs(
        raw_accidents,
        now_utc,
        is_real_accident_fn=is_real_accident_fn,
        is_currently_active_fn=is_currently_active_fn,
        log_fn=log_fn,
    )
    try:
        planeds = fetch_all_planeds(api_base=api_base, log_fn=log_fn)
        repairs = merge_repairs(
            repairs,
            planeds,
            now_utc,
            is_real_accident_fn=is_real_accident_fn,
            is_currently_active_fn=is_currently_active_fn,
            log_fn=log_fn,
        )
    except Exception as e:
        log_fn(f"⚠️ planeds для мапи: {e}")

    repairs_data = build_repairs_block(
        repairs,
        per_city_streets=per_city_streets,
        city_street_totals_from_fn=city_street_totals_from_fn,
        fetch_city_street_totals_fn=fetch_city_street_totals_fn,
        aggregate_fn=aggregate_fn,
        city_prefix=city_prefix,
        oblast_street_total=oblast_street_total,
        norm_rem_name_fn=norm_rem_name_fn,
        rem_street_denominator_fn=rem_street_denominator_fn,
        rem_streets_pct_fn=rem_streets_pct_fn,
        rem_cities_pct_fn=rem_cities_pct_fn,
        log_fn=log_fn,
    )
    outages_data, summary_data, raions_data = build_map_payload(
        stats,
        city_street_totals,
        city_prefix=city_prefix,
        oblast_street_total=oblast_street_total,
        norm_rem_name_fn=norm_rem_name_fn,
        rem_street_denominator_fn=rem_street_denominator_fn,
        rem_streets_pct_fn=rem_streets_pct_fn,
        rem_cities_pct_fn=rem_cities_pct_fn,
    )
    push_outages_to_github(
        outages_data,
        summary_data,
        raions_data,
        repairs_data=repairs_data,
        log_fn=log_fn,
    )


def main() -> int:
    """Самостійний запуск (якщо потрібно ганяти стару карту окремим кроном)."""
    root_dir = Path(__file__).resolve().parent
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))

    import ztoe_accidents_summary as summary

    try:
        accidents = summary.fetch_all_accidents()
    except Exception as e:
        summary.log_to_buffer(f"❌ ztoe_legacy_map fetch failed: {e}")
        return 1

    if accidents:
        city_street_totals = summary.fetch_city_street_totals(accidents)
        stats = summary.aggregate(accidents, city_street_totals)
    else:
        city_street_totals = None
        stats = {
            "total_records": 0,
            "total_streets": 0,
            "total_cities": 0,
            "zhytomyr_streets": 0,
            "rem": {},
        }

    sync_legacy_map(
        stats,
        city_street_totals,
        raw_accidents=summary._RAW_ACCIDENTS,
        per_city_streets=summary._PER_CITY_STREETS,
        api_base=summary.API_BASE,
        city_prefix=summary.CITY_PREFIX,
        oblast_street_total=summary._oblast_street_total(),
        is_real_accident_fn=summary.is_real_accident,
        is_currently_active_fn=summary.is_currently_active,
        norm_rem_name_fn=summary._norm_rem_name,
        rem_street_denominator_fn=summary.rem_street_denominator,
        rem_streets_pct_fn=summary.rem_streets_pct,
        rem_cities_pct_fn=summary.rem_cities_pct,
        city_street_totals_from_fn=summary.city_street_totals_from,
        fetch_city_street_totals_fn=summary.fetch_city_street_totals,
        aggregate_fn=summary.aggregate,
        log_fn=summary.log_to_buffer,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
