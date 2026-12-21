#!/usr/bin/env python3
"""
Агрегація відключень по області з непрозорим хешуванням (sha1(MAP_SALT + key)[:10]).

Підтримує:
  - аварії та ремонти з API ЖОЕ (по вулицях або конкретних будинках);
  - ГПВ за графіком черг (data/current.json) + довідником адрес області (oblast_queue_index);
  - об'єднання множин будинків без подвійного підрахунку, коли на одній вулиці
    накладаються ГПВ, аварії та/або ремонти;
  - прогнозні таймлайн-слоти (o.pl) без перекриттів на сьогодні + days_ahead днів.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple
from zoneinfo import ZoneInfo

from hashutil import opaque_hash
from normalize import split_buildings_field, street_key, street_type

KYIV = ZoneInfo("Europe/Kyiv")
_APOS_RE = re.compile(r"[\u2019\u2018\u02bc\u02bb\u2032`]")
_SETTLEMENT_PREFIX_RE = re.compile(r"^(?:с\.|село|місто|м\.|селище|смт\.?)\s+", re.IGNORECASE)
_LEADING_ZERO_RE = re.compile(r"^0+(\d)")

_NO_GPV_MARKERS = (
    "не вимикається",
    "не вимикають",
    "не відключається",
    "не відключають",
    "без відключень",
)


def norm_oblast_key(raw: str) -> str:
    s = _APOS_RE.sub("'", str(raw or "")).casefold()
    return re.sub(r"\s+", " ", s).strip()


def strip_settlement_prefix(norm_name: str) -> str:
    return _SETTLEMENT_PREFIX_RE.sub("", norm_name).strip()


def norm_rem_name(name: str) -> str:
    s = re.sub(r"\s+(?:рем|район)$", "", str(name or "").strip(), flags=re.IGNORECASE)
    return s.strip()


def canonical_street_id(raw_street: str) -> Tuple[str, str]:
    """Повертає (typ:street_key, street_key) для розрізнення вул./пров. у межах н.п."""
    sk = street_key(raw_street) or ""
    if not sk:
        return "", ""
    typ = street_type(raw_street) or ""
    return f"{typ}:{sk}", sk


def _norm_house_num(raw: str) -> str:
    return _LEADING_ZERO_RE.sub(r"\1", raw)


def extract_queue_status(raw_q: object, raw_sq: object) -> Tuple[str | None, bool]:
    """Повертає (номер_черги або None, is_no_gpv)."""
    q = str(raw_q or "").strip()
    sq = str(raw_sq or "").strip()
    combined_low = f"{q} {sq}".casefold()
    if any(m in combined_low for m in _NO_GPV_MARKERS):
        return None, True
    if not q:
        return None, False
    q_clean = q.replace("|", ".")
    if "." in q_clean and re.fullmatch(r"\d+\.\d+", q_clean):
        major, minor = q_clean.split(".", 1)
        return f"{int(major)}.{int(minor)}", False
    if re.fullmatch(r"\d+", q_clean):
        if re.fullmatch(r"\d+", sq):
            return f"{int(q_clean)}.{int(sq)}", False
        return str(int(q_clean)), False
    return None, False


def build_oblast_queue_index(addresses_path: Path) -> Dict[str, Any]:
    """
    Будує компактний обласний індекс черг із data/addresses_directory (shards/*.json):
      {
        rem_key: {
          city_sk: {
            "ts": <усього унікальних вулиць н.п. у довіднику>,
            "s": {
              "вул:грушевского": {
                "t": <усього відомих будинків на вулиці>,
                "q": {"1.1": ["1", "2"], ...}
              }
            }
          }
        }
      }
    """
    if addresses_path.is_file():
        files = [addresses_path]
    else:
        shards_dir = addresses_path / "shards"
        target_dir = shards_dir if shards_dir.is_dir() else addresses_path
        files = sorted(
            p for p in target_dir.glob("*.json")
            if p.is_file() and p.name != "index.json"
        )

    city_all_streets: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
    all_houses: Dict[str, Dict[str, Dict[str, Set[str]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(set))
    )
    queue_houses: Dict[str, Dict[str, Dict[str, Dict[str, Set[str]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    )

    for shard_file in files:
        try:
            payload = json.loads(shard_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(payload, dict):
            continue
        for ck, rows in payload.items():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                rem_key = norm_oblast_key(norm_rem_name(str(row.get("r") or "")))
                city_sk = strip_settlement_prefix(norm_oblast_key(str(row.get("c") or ck)))
                st_id, _ = canonical_street_id(str(row.get("st") or ""))
                if not rem_key or not city_sk or not st_id:
                    continue

                city_all_streets[rem_key][city_sk].add(st_id)
                q_label, is_no_gpv = extract_queue_status(row.get("q"), row.get("sq"))
                if not q_label and not is_no_gpv:
                    continue

                raw_h = row.get("h")
                blob = (
                    ",".join(str(x) for x in raw_h if x is not None)
                    if isinstance(raw_h, list)
                    else str(raw_h or "")
                )
                nums = split_buildings_field(blob)
                if not nums:
                    continue
                for n in nums:
                    nn = _norm_house_num(n)
                    all_houses[rem_key][city_sk][st_id].add(nn)
                    if q_label:
                        queue_houses[rem_key][city_sk][st_id][q_label].add(nn)

    out: Dict[str, Any] = {}
    for rem_key in sorted(queue_houses):
        rem_dict: Dict[str, Any] = {}
        for city_sk in sorted(queue_houses[rem_key]):
            s_dict: Dict[str, Any] = {}
            for st_id in sorted(queue_houses[rem_key][city_sk]):
                q_map = queue_houses[rem_key][city_sk][st_id]
                total_h = len(all_houses[rem_key][city_sk].get(st_id) or ())
                if not q_map or total_h <= 0:
                    continue
                s_dict[st_id] = {
                    "t": total_h,
                    "q": {ql: sorted(nums) for ql, nums in sorted(q_map.items())},
                }
            if s_dict:
                rem_dict[city_sk] = {
                    "ts": len(city_all_streets[rem_key].get(city_sk) or s_dict),
                    "s": s_dict,
                }
        if rem_dict:
            out[rem_key] = rem_dict
    return out


def _ref_id(value: Any) -> int | None:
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


def _is_oblenergo(otg_name: str) -> bool:
    s = (otg_name or "").casefold()
    return bool(s) and "рем" not in s


def _parse_dt(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _wall_kyiv(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None).replace(tzinfo=KYIV)


def _is_gpv(doc: dict) -> bool:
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


def is_real_accident(doc: dict) -> bool:
    if _is_gpv(doc):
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


def is_repair(doc: dict) -> bool:
    if _is_gpv(doc):
        return False
    src = (doc.get("_source") or doc.get("source") or "").lower()
    if src in ("planeds", "pw_accident_planeds", "planned"):
        return True
    return not is_real_accident(doc)


def is_currently_active(doc: dict, now: datetime) -> bool:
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


def _dedup_key(doc: dict) -> str:
    city = doc.get("city") or {}
    street = doc.get("street") or {}
    cid = city.get("id") if isinstance(city, dict) else ""
    sid = street.get("id") if isinstance(street, dict) else ""
    de = str(doc.get("dateEvent") or "")[:16]
    dp = str(doc.get("datePlanIn") or "")[:16]
    bld = str(doc.get("buildingNames") or "")[:80]
    return f"{cid}|{sid}|{de}|{dp}|{bld}"


def _format_period(doc: dict) -> str:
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


def _format_interval_period(start_dt: datetime, end_dt: datetime) -> str:
    start = start_dt.astimezone(KYIV)
    end = end_dt.astimezone(KYIV)
    end_str = "24:00" if (end.hour == 23 and end.minute == 59 and end.second == 59) else end.strftime("%H:%M")
    if start.date() == end.date():
        return f"{start.strftime('%H:%M')}–{end_str} {start.strftime('%d.%m.%Y')}"
    return f"{start.strftime('%H:%M %d.%m')} – {end_str} {end.strftime('%d.%m.%Y')}"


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


def extract_active_gpv_queues(
    current_schedules: Dict[str, Any] | None,
    now: datetime,
) -> Set[str]:
    """Повертає множину черг (напр. {'1.1', '4.2'}), у яких зараз 'red' у current.json."""
    if not isinstance(current_schedules, dict) or not current_schedules:
        return set()
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    now_kyiv = now.astimezone(KYIV)
    today_ymd = now_kyiv.strftime("%Y-%m-%d")
    now_min = now_kyiv.hour * 60 + now_kyiv.minute

    active: Set[str] = set()
    for queue_key, records in current_schedules.items():
        if not isinstance(records, list):
            continue
        q_clean = str(queue_key).strip()
        if not q_clean:
            continue
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if str(rec.get("color") or "").strip().lower() != "red":
                continue
            if _normalize_schedule_ymd(rec.get("date")) != today_ymd:
                continue
            parsed = _parse_schedule_span(rec.get("span"))
            if parsed is not None and parsed[0] <= now_min < parsed[1]:
                active.add(q_clean)
                break
    return active


def collect_oblast_gpv_intervals(
    current_schedules: Dict[str, Any] | None,
    now: datetime,
    days_ahead: int = 2,
) -> List[Tuple[datetime, datetime, str]]:
    """Збирає об'єднані червоні вікна ГПВ з current.json на сьогодні + days_ahead днів."""
    if not isinstance(current_schedules, dict) or not current_schedules:
        return []
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    today = now.astimezone(KYIV).date()
    max_date = today + timedelta(days=days_ahead)

    intervals: List[Tuple[datetime, datetime, str]] = []
    for queue_key, records in current_schedules.items():
        if not isinstance(records, list):
            continue
        q_clean = str(queue_key).strip()
        if not q_clean:
            continue

        spans_by_date: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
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

            d_obj = datetime.strptime(ymd, "%Y-%m-%d").date()
            day_start = datetime.combine(d_obj, time(0, 0), tzinfo=KYIV)
            day_end = datetime.combine(d_obj, time(23, 59, 59), tzinfo=KYIV)
            for start_m, end_m in merged:
                s_dt = day_start + timedelta(minutes=start_m)
                e_dt = day_end if end_m >= 24 * 60 else day_start + timedelta(minutes=end_m)
                if e_dt > s_dt:
                    intervals.append((s_dt, e_dt, q_clean))
    return intervals


def _collect_city_votes(records: List[dict]) -> Dict[int, Dict[str, int]]:
    votes: Dict[int, Dict[str, int]] = {}
    for doc in records:
        city = doc.get("city") or {}
        otg = doc.get("otg") or {}
        cid = _ref_id(city)
        if cid is None:
            continue
        oname = (otg.get("name") or "").strip() if isinstance(otg, dict) else ""
        if not oname:
            continue
        bucket = votes.setdefault(cid, {})
        bucket[oname] = bucket.get(oname, 0) + 1
    return votes


def _prefer_real_rem(votes: Dict[str, int]) -> str | None:
    if not votes:
        return None
    real = [(n, c) for n, c in votes.items() if n and not _is_oblenergo(n)]
    pool = real or [(n, c) for n, c in votes.items() if n]
    if not pool:
        return None
    pool.sort(key=lambda x: (-x[1], x[0]))
    return pool[0][0]


def _resolve_place(
    doc: dict,
    city_votes: Dict[int, Dict[str, int]],
    city_to_rem: Dict[str, str],
) -> Tuple[str, str, int | None]:
    city = doc.get("city") or {}
    otg = doc.get("otg") or {}
    cname = (city.get("name") or "").strip() if isinstance(city, dict) else ""
    cname = cname or "?"
    cid = _ref_id(city)
    oname = (otg.get("name") or "").strip() if isinstance(otg, dict) else ""
    oname = oname or "?"
    if _is_oblenergo(oname):
        mapped: str | None = None
        if cid is not None:
            winner = _prefer_real_rem(city_votes.get(cid) or {})
            if winner and not _is_oblenergo(winner):
                mapped = winner
        if not mapped:
            mapped = city_to_rem.get(cname)
        oname = mapped if mapped else ""
    return oname, cname, cid


def _resolve_dir_street_key(
    sname: str | None,
    sid: Any,
    dir_streets: Dict[str, Any],
) -> str:
    raw = str(sname or "").strip()
    st_id, sk = canonical_street_id(raw)
    if st_id and dir_streets:
        if st_id in dir_streets:
            return st_id
        if st_id.startswith(":"):
            вул_cand = f"вул:{sk}"
            if вул_cand in dir_streets:
                return вул_cand
            matches = [k for k in dir_streets if k.endswith(f":{sk}")]
            if len(matches) == 1:
                return matches[0]
    if st_id:
        return st_id
    if sid is not None:
        return f"id:{sid}"
    return f"raw:{norm_oblast_key(raw)}"


def _aggregate_slice(
    records: List[dict],
    salt: str,
    totals_cfg: Dict[str, Any],
    per_city_streets: Dict[int, int] | None,
    city_votes: Dict[int, Dict[str, int]],
    *,
    active_queues: Set[str] | None = None,
    oblast_queue_index: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    rem_streets_cfg: Dict[str, int] = {
        norm_rem_name(k): int(v) for k, v in (totals_cfg.get("rem_streets") or {}).items()
    }
    rem_cities_cfg: Dict[str, int] = {
        norm_rem_name(k): int(v) for k, v in (totals_cfg.get("rem_cities") or {}).items()
    }
    city_to_rem: Dict[str, str] = {
        str(k).strip(): str(v).strip() for k, v in (totals_cfg.get("city_to_rem") or {}).items()
    }
    rem_display_by_key: Dict[str, str] = {
        norm_oblast_key(k): k for k in rem_streets_cfg
    }
    oblast_total_streets = sum(rem_streets_cfg.values())

    # rem_key -> city_sk -> {
    #   "city_ids": set[int],
    #   "streets": dict[st_key, {"whole": bool, "houses": set[str], "total_h": int}]
    # }
    rem_buckets: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(
        lambda: defaultdict(
            lambda: {
                "city_ids": set(),
                "streets": {},
            }
        )
    )

    def _street_slot(rem_key: str, city_sk: str, st_key: str, total_h: int) -> Dict[str, Any]:
        c_entry = rem_buckets[rem_key][city_sk]
        slot = c_entry["streets"].get(st_key)
        if slot is None:
            slot = {"whole": False, "houses": set(), "total_h": total_h}
            c_entry["streets"][st_key] = slot
        elif total_h > slot["total_h"]:
            slot["total_h"] = total_h
        return slot

    q_idx = oblast_queue_index if isinstance(oblast_queue_index, dict) else {}

    for doc in records:
        street = doc.get("street") or {}
        oname, cname, cid = _resolve_place(doc, city_votes, city_to_rem)
        sid = street.get("id") if isinstance(street, dict) else None
        sname = street.get("name") if isinstance(street, dict) else None

        rem_short = norm_rem_name(oname)
        rem_key = norm_oblast_key(rem_short) if rem_short else ""
        city_sk = strip_settlement_prefix(norm_oblast_key(cname))
        if not city_sk or city_sk == "?":
            if cid is None:
                continue
            city_sk = f"__cid_{cid}"

        dir_city = (q_idx.get(rem_key) or {}).get(city_sk) if rem_key else None
        dir_streets = (dir_city or {}).get("s") or {}
        st_key = _resolve_dir_street_key(sname, sid, dir_streets)
        dir_st = dir_streets.get(st_key)
        total_h = int(dir_st.get("t") or 0) if isinstance(dir_st, dict) else 0

        if cid is not None:
            rem_buckets[rem_key][city_sk]["city_ids"].add(cid)

        slot = _street_slot(rem_key, city_sk, st_key, total_h)
        raw_bld = str(doc.get("buildingNames") or "").strip()
        nums = split_buildings_field(raw_bld) if raw_bld and raw_bld not in ("0", "-", "—") else []
        if nums and total_h > 0:
            slot["houses"].update(_norm_house_num(n) for n in nums)
        else:
            slot["whole"] = True

    if active_queues and q_idx:
        for rem_key, cities_map in q_idx.items():
            if not isinstance(cities_map, dict):
                continue
            for city_sk, city_entry in cities_map.items():
                if not isinstance(city_entry, dict):
                    continue
                dir_streets = city_entry.get("s") or {}
                if not isinstance(dir_streets, dict):
                    continue
                for st_key, st_entry in dir_streets.items():
                    if not isinstance(st_entry, dict):
                        continue
                    q_map = st_entry.get("q") or {}
                    if not isinstance(q_map, dict):
                        continue
                    hit_houses: Set[str] = set()
                    for q in active_queues:
                        q_nums = q_map.get(q)
                        if isinstance(q_nums, list) and q_nums:
                            hit_houses.update(str(n) for n in q_nums)
                    if not hit_houses:
                        continue
                    total_h = int(st_entry.get("t") or 0)
                    slot = _street_slot(rem_key, city_sk, st_key, total_h)
                    if total_h > 0:
                        slot["houses"].update(hit_houses)
                    else:
                        slot["whole"] = True

    def _street_weight(slot: Dict[str, Any]) -> float:
        if slot["whole"] or slot["total_h"] <= 0:
            return 1.0
        n_off = len(slot["houses"])
        if n_off <= 0:
            return 0.0
        denom = max(slot["total_h"], n_off)
        return min(1.0, n_off / denom)

    # Об'єднані ваги по всій області (щоб не дублювати вулицю, якщо запис в кількох РЕМ або без РЕМ)
    all_street_weights: Dict[Tuple[str, str, str], float] = {}
    all_cities_set: Set[Tuple[str, str]] = set()
    for rem_key, cities_map in rem_buckets.items():
        for city_sk, c_entry in cities_map.items():
            c_weight = 0.0
            for st_key, slot in c_entry["streets"].items():
                w = _street_weight(slot)
                if w <= 0:
                    continue
                c_weight += w
                g_key = (rem_key, city_sk, st_key)
                prev_w = all_street_weights.get(g_key, 0.0)
                if w > prev_w:
                    all_street_weights[g_key] = w
            if c_weight > 0:
                all_cities_set.add((rem_key, city_sk))

    total_off_weight = sum(all_street_weights.values())
    total_streets = max(1, round(total_off_weight)) if total_off_weight > 0 else 0
    total_cities = len(all_cities_set)
    off_percent = (
        round(min(100.0, 100.0 * total_off_weight / oblast_total_streets), 1)
        if oblast_total_streets > 0 and total_off_weight > 0
        else 0.0
    )

    raions_hashed: Dict[str, Dict[str, Any]] = {}
    settlements_hashed: Dict[str, float] = {}

    for rem_key, cities_map in rem_buckets.items():
        rem_display = rem_display_by_key.get(rem_key, rem_key)
        rem_off_weight = 0.0
        rem_cities_n = 0

        city_weights: Dict[str, float] = {}
        for city_sk, c_entry in cities_map.items():
            cw = sum(_street_weight(slot) for slot in c_entry["streets"].values())
            if cw > 0:
                city_weights[city_sk] = cw
                rem_off_weight += cw
                rem_cities_n += 1

        rem_streets_n = max(1, round(rem_off_weight)) if rem_off_weight > 0 else 0
        rem_street_denom = max(rem_streets_cfg.get(rem_display, 0), rem_streets_n)
        rem_city_denom = max(rem_cities_cfg.get(rem_display, 0), rem_cities_n)

        if rem_key and rem_off_weight > 0:
            rem_pct = (
                round(min(100.0, 100.0 * rem_off_weight / rem_street_denom), 1)
                if rem_street_denom > 0
                else 0.0
            )
            rem_cities_pct = (
                round(min(100.0, 100.0 * rem_cities_n / rem_city_denom), 1)
                if rem_city_denom > 0
                else 0.0
            )
            rh = opaque_hash(salt, f"zh|r|{rem_key}")
            raions_hashed[rh] = {
                "p": rem_pct,
                "s": rem_streets_n,
                "c": rem_cities_n,
                "cp": rem_cities_pct,
            }

        for city_sk, cw in city_weights.items():
            if cw <= 0 or not city_sk or city_sk.startswith("__cid_"):
                continue
            c_entry = cities_map[city_sk]
            own_pct: float | None = None

            api_total = 0
            if per_city_streets:
                cids = c_entry["city_ids"]
                api_total = sum(int(per_city_streets.get(cid) or 0) for cid in cids)
            dir_city = (q_idx.get(rem_key) or {}).get(city_sk) if rem_key else None
            dir_ts = int((dir_city or {}).get("ts") or 0)
            city_total = max(api_total, dir_ts) if (api_total > 0 or dir_ts > 0) else 0

            if city_total > 0:
                own_pct = min(100.0, 100.0 * cw / city_total)
            elif rem_street_denom > 0:
                own_pct = min(100.0, 100.0 * cw / rem_street_denom)

            if own_pct is None or own_pct <= 0:
                continue

            sh = opaque_hash(salt, f"zh|s|{city_sk}")
            rounded = round(own_pct, 1)
            if rounded <= 0:
                rounded = 0.1
            prev = settlements_hashed.get(sh)
            if prev is None or rounded > prev:
                settlements_hashed[sh] = rounded

    out: Dict[str, Any] = {
        "pct": off_percent,
        "os": total_streets,
        "oc": total_cities,
    }
    if raions_hashed:
        out["r"] = raions_hashed
    if settlements_hashed:
        out["d"] = settlements_hashed
    return out


def collect_oblast_planned_windows(
    accidents: List[dict],
    planeds: List[dict],
    now: datetime,
    days_ahead: int = 2,
    *,
    current_schedules: Dict[str, Any] | None = None,
) -> List[Dict[str, Any]]:
    """
    Будує неперетинні таймлайн-вікна (from, to, p, docs, queues) на сьогодні + days_ahead днів.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    now_kyiv = now.astimezone(KYIV)
    today = now_kyiv.date()
    max_date = today + timedelta(days=days_ahead)
    horizon_start = datetime.combine(today, time(0, 0), tzinfo=KYIV)
    horizon_end = datetime.combine(max_date, time(23, 59, 59), tzinfo=KYIV)

    doc_intervals: List[Tuple[datetime, datetime, dict]] = []
    seen: Set[Tuple[str, str, str]] = set()

    def take_repair(doc: dict) -> None:
        if not is_repair(doc):
            return
        start = _parse_dt(doc.get("dateEvent"))
        if start is None:
            return
        start_wall = _wall_kyiv(start).replace(second=0, microsecond=0)
        end = _parse_dt(doc.get("datePlanIn"))
        end_wall = _wall_kyiv(end).replace(second=0, microsecond=0) if end is not None else None
        if start_wall.date() > max_date:
            return
        if end_wall is not None and end_wall.date() < today:
            if is_currently_active(doc, now):
                end_wall = datetime.combine(today, time(23, 59, 59), tzinfo=KYIV)
            else:
                return
        if end_wall is None:
            if start_wall.date() < today and not is_currently_active(doc, now):
                return
            end_day = today if start_wall.date() < today else start_wall.date()
            end_wall = datetime.combine(end_day, time(23, 59, 59), tzinfo=KYIV)

        s_clamped = max(horizon_start, start_wall)
        e_clamped = min(horizon_end, end_wall)
        if e_clamped <= s_clamped:
            return
        dk = (s_clamped.isoformat(), e_clamped.isoformat(), _dedup_key(doc))
        if dk in seen:
            return
        seen.add(dk)
        doc_intervals.append((s_clamped, e_clamped, doc))

    def take_active_doc(doc: dict) -> None:
        if not (is_real_accident(doc) or _is_gpv(doc)):
            return
        start = _parse_dt(doc.get("dateEvent"))
        if start is None:
            return
        start_wall = _wall_kyiv(start).replace(second=0, microsecond=0)
        end = _parse_dt(doc.get("datePlanIn"))
        end_wall = _wall_kyiv(end).replace(second=0, microsecond=0) if end is not None else None
        if not is_currently_active(doc, now):
            if start_wall <= now_kyiv or start_wall.date() > max_date:
                return
            if end_wall is not None and end_wall <= now_kyiv:
                return
        if end_wall is None or end_wall <= now_kyiv or end_wall.date() < today:
            end_day = today if start_wall.date() < today else min(max_date, start_wall.date())
            end_wall = datetime.combine(end_day, time(23, 59, 59), tzinfo=KYIV)

        s_clamped = max(horizon_start, start_wall)
        e_clamped = min(horizon_end, end_wall)
        if e_clamped <= s_clamped:
            return
        dk = (s_clamped.isoformat(), e_clamped.isoformat(), _dedup_key(doc))
        if dk in seen:
            return
        seen.add(dk)
        doc_intervals.append((s_clamped, e_clamped, doc))

    for doc in planeds:
        take_repair(doc)
    for doc in accidents:
        if is_real_accident(doc) or _is_gpv(doc):
            take_active_doc(doc)
        else:
            take_repair(doc)

    gpv_intervals = collect_oblast_gpv_intervals(current_schedules, now, days_ahead=days_ahead)

    if not doc_intervals and not gpv_intervals:
        return []

    boundaries: Set[datetime] = set()
    for s_dt, e_dt, _ in doc_intervals:
        boundaries.add(s_dt)
        boundaries.add(e_dt)
    for s_dt, e_dt, _ in gpv_intervals:
        boundaries.add(s_dt)
        boundaries.add(e_dt)

    pts = sorted(boundaries)
    raw_segments: List[Tuple[datetime, datetime, Tuple[int, ...], frozenset[str]]] = []
    for i in range(len(pts) - 1):
        t0, t1 = pts[i], pts[i + 1]
        if t1 <= t0:
            continue
        active_doc_ids = tuple(
            idx for idx, (s_dt, e_dt, _) in enumerate(doc_intervals)
            if s_dt <= t0 and t1 <= e_dt
        )
        active_qs = frozenset(
            q for s_dt, e_dt, q in gpv_intervals
            if s_dt <= t0 and t1 <= e_dt
        )
        if not active_doc_ids and not active_qs:
            continue
        if (
            raw_segments
            and raw_segments[-1][1] == t0
            and raw_segments[-1][2] == active_doc_ids
            and raw_segments[-1][3] == active_qs
        ):
            prev_s, _, _, _ = raw_segments[-1]
            raw_segments[-1] = (prev_s, t1, active_doc_ids, active_qs)
        else:
            raw_segments.append((t0, t1, active_doc_ids, active_qs))

    out: List[Dict[str, Any]] = []
    for s_dt, e_dt, doc_ids, q_set in raw_segments:
        out.append(
            {
                "from": s_dt.isoformat(timespec="seconds"),
                "to": e_dt.isoformat(timespec="seconds"),
                "p": _format_interval_period(s_dt, e_dt),
                "docs": [doc_intervals[idx][2] for idx in doc_ids],
                "queues": set(q_set),
            }
        )
    return out


def build_oblast_status(
    accidents: List[dict],
    planeds: List[dict],
    totals_cfg: Dict[str, Any],
    salt: str,
    now: datetime,
    *,
    per_city_streets: Dict[int, int] | None = None,
    days_ahead: int = 2,
    current_schedules: Dict[str, Any] | None = None,
    oblast_queue_index: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    if not totals_cfg:
        return {}
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)

    all_raw = list(accidents) + list(planeds)
    city_votes = _collect_city_votes(all_raw)

    active_accidents = [
        doc for doc in accidents if is_real_accident(doc) and is_currently_active(doc, now)
    ]

    repairs_seen: Set[str] = set()
    active_repairs: List[dict] = []
    for doc in all_raw:
        if not (is_repair(doc) and is_currently_active(doc, now)):
            continue
        k = _dedup_key(doc)
        if k in repairs_seen:
            continue
        repairs_seen.add(k)
        active_repairs.append(doc)

    gpv_seen: Set[str] = set()
    active_api_gpv: List[dict] = []
    for doc in accidents:
        if not (_is_gpv(doc) and is_currently_active(doc, now)):
            continue
        k = _dedup_key(doc)
        if k in gpv_seen:
            continue
        gpv_seen.add(k)
        active_api_gpv.append(doc)

    combined_seen: Set[str] = set()
    active_all: List[dict] = []
    for doc in active_accidents + active_repairs + active_api_gpv:
        k = _dedup_key(doc)
        if k in combined_seen:
            continue
        combined_seen.add(k)
        active_all.append(doc)

    active_queues = extract_active_gpv_queues(current_schedules, now)

    rem_streets_cfg = totals_cfg.get("rem_streets") or {}
    rem_cities_cfg = totals_cfg.get("rem_cities") or {}
    total_streets_cfg = sum(int(v or 0) for v in rem_streets_cfg.values())
    total_cities_cfg = sum(int(v or 0) for v in rem_cities_cfg.values())

    all_slice = _aggregate_slice(
        active_all,
        salt,
        totals_cfg,
        per_city_streets,
        city_votes,
        active_queues=active_queues,
        oblast_queue_index=oblast_queue_index,
    )
    acc_slice = _aggregate_slice(
        active_accidents,
        salt,
        totals_cfg,
        per_city_streets,
        city_votes,
        oblast_queue_index=oblast_queue_index,
    )
    rep_slice = _aggregate_slice(
        active_repairs,
        salt,
        totals_cfg,
        per_city_streets,
        city_votes,
        oblast_queue_index=oblast_queue_index,
    )
    gpv_slice = _aggregate_slice(
        [],
        salt,
        totals_cfg,
        per_city_streets,
        city_votes,
        active_queues=active_queues,
        oblast_queue_index=oblast_queue_index,
    )
    surges_slice = _aggregate_slice(
        active_api_gpv,
        salt,
        totals_cfg,
        per_city_streets,
        city_votes,
        oblast_queue_index=oblast_queue_index,
    )

    planned_windows = collect_oblast_planned_windows(
        accidents,
        planeds,
        now,
        days_ahead=days_ahead,
        current_schedules=current_schedules,
    )
    planned_slots: List[Dict[str, Any]] = []
    for win in planned_windows:
        docs = win["docs"]
        q_set = win.get("queues") or set()
        sl = _aggregate_slice(
            docs,
            salt,
            totals_cfg,
            per_city_streets,
            city_votes,
            active_queues=q_set,
            oblast_queue_index=oblast_queue_index,
        )
        if not sl.get("os") and not sl.get("d"):
            continue
        slot: Dict[str, Any] = {
            "from": win["from"],
            "pct": sl["pct"],
            "os": sl["os"],
            "oc": sl["oc"],
        }
        if win["to"]:
            slot["to"] = win["to"]
        if win["p"]:
            slot["p"] = win["p"]
        if sl.get("r"):
            slot["r"] = sl["r"]
        if sl.get("d"):
            slot["d"] = sl["d"]

        docs_a = [doc for doc in docs if is_real_accident(doc)]
        docs_r = [doc for doc in docs if is_repair(doc)]
        docs_v = [doc for doc in docs if _is_gpv(doc)]
        kind_slices: Dict[str, Any] = {}
        for k_code, k_docs, k_queues in (
            ("a", docs_a, set()),
            ("r", docs_r, set()),
            ("g", [], q_set),
            ("v", docs_v, set()),
        ):
            if not k_docs and not k_queues:
                continue
            k_sl = _aggregate_slice(
                k_docs,
                salt,
                totals_cfg,
                per_city_streets,
                city_votes,
                active_queues=k_queues,
                oblast_queue_index=oblast_queue_index,
            )
            if k_sl.get("os") or k_sl.get("d"):
                kind_slices[k_code] = k_sl
        if kind_slices:
            slot["k"] = kind_slices

        planned_slots.append(slot)

    result: Dict[str, Any] = {
        "ts": total_streets_cfg,
        "tc": total_cities_cfg,
        "all": all_slice,
        "a": acc_slice,
        "r": rep_slice,
        "g": gpv_slice,
        "v": surges_slice,
    }
    if planned_slots:
        result["pl"] = planned_slots
    return result
