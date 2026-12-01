#!/usr/bin/env python3
"""
Агрегація відключень по області з непрозорим хешуванням (sha1(MAP_SALT + key)[:10]).

Не містить захардкоджених назв міст або районів — довідник знаменників
завантажується з MAP_DATA_DIR/oblast_totals.json.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Set, Tuple
from zoneinfo import ZoneInfo

from hashutil import opaque_hash

KYIV = ZoneInfo("Europe/Kyiv")
_APOS_RE = re.compile(r"[\u2019\u2018\u02bc\u02bb\u2032`]")
_SETTLEMENT_PREFIX_RE = re.compile(r"^(?:с\.|село|місто|м\.|селище|смт\.?)\s+", re.IGNORECASE)


def norm_oblast_key(raw: str) -> str:
    s = _APOS_RE.sub("'", str(raw or "")).casefold()
    return re.sub(r"\s+", " ", s).strip()


def strip_settlement_prefix(norm_name: str) -> str:
    return _SETTLEMENT_PREFIX_RE.sub("", norm_name).strip()


def norm_rem_name(name: str) -> str:
    s = re.sub(r"\s+(?:рем|район)$", "", str(name or "").strip(), flags=re.IGNORECASE)
    return s.strip()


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
    koment = (doc.get("koment") or doc.get("comment") or "").upper()
    if "ГПВ" in koment:
        return True
    type_name = doc.get("type_name") or doc.get("typeName") or doc.get("typeOffName") or ""
    if isinstance(type_name, str):
        tn = type_name.lower()
        if "погодин" in tn or "гпв" in tn:
            return True
    try:
        return int(doc.get("switchSubReason") or 0) == 2
    except (TypeError, ValueError):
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


def _aggregate_slice(
    records: List[dict],
    salt: str,
    totals_cfg: Dict[str, Any],
    per_city_streets: Dict[int, int] | None,
    city_votes: Dict[int, Dict[str, int]],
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
    oblast_total_streets = sum(rem_streets_cfg.values())

    all_streets: Set[Any] = set()
    all_cities: Set[Any] = set()
    rem_buckets: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "streets": set(),
            "cities": set(),
            "city_streets": defaultdict(set),
            "city_ids": defaultdict(set),
        }
    )

    for doc in records:
        street = doc.get("street") or {}
        oname, cname, cid = _resolve_place(doc, city_votes, city_to_rem)
        sid = street.get("id") if isinstance(street, dict) else None
        sname = street.get("name") if isinstance(street, dict) else None

        street_key = sid if sid is not None else (cname, sname)
        city_key = cid if cid is not None else cname

        all_streets.add(street_key)
        all_cities.add(city_key)

        rem_short = norm_rem_name(oname)
        if rem_short:
            rem_buckets[rem_short]["streets"].add(street_key)
            rem_buckets[rem_short]["cities"].add(city_key)
            rem_buckets[rem_short]["city_streets"][cname].add(street_key)
            if cid is not None:
                rem_buckets[rem_short]["city_ids"][cname].add(cid)
        elif cname and cname != "?":
            rem_buckets[""]["city_streets"][cname].add(street_key)
            if cid is not None:
                rem_buckets[""]["city_ids"][cname].add(cid)

    total_streets = len(all_streets)
    total_cities = len(all_cities)
    off_percent = (
        round(min(100.0, 100.0 * total_streets / oblast_total_streets), 1)
        if oblast_total_streets > 0
        else 0.0
    )

    raions_hashed: Dict[str, Dict[str, Any]] = {}
    settlements_hashed: Dict[str, float] = {}

    for rem_short, bucket in rem_buckets.items():
        streets_n = len(bucket["streets"])
        cities_n = len(bucket["cities"])

        rem_street_denom = max(rem_streets_cfg.get(rem_short, 0), streets_n)
        rem_city_denom = max(rem_cities_cfg.get(rem_short, 0), cities_n)

        if rem_short and streets_n > 0:
            rem_pct = (
                round(min(100.0, 100.0 * streets_n / rem_street_denom), 1)
                if rem_street_denom > 0
                else 0.0
            )
            rem_cities_pct = (
                round(min(100.0, 100.0 * cities_n / rem_city_denom), 1)
                if rem_city_denom > 0
                else 0.0
            )
            rh = opaque_hash(salt, f"zh|r|{norm_oblast_key(rem_short)}")
            raions_hashed[rh] = {
                "p": rem_pct,
                "s": streets_n,
                "c": cities_n,
                "cp": rem_cities_pct,
            }

        for cname, s_keys in bucket["city_streets"].items():
            cnt_i = len(s_keys)
            if cnt_i <= 0 or not cname or cname == "?":
                continue
            own_pct: float | None = None
            if per_city_streets:
                cids = bucket["city_ids"].get(cname) or set()
                city_total = sum(int(per_city_streets.get(cid) or 0) for cid in cids)
                if city_total > 0:
                    own_pct = min(100.0, 100.0 * cnt_i / city_total)
            if own_pct is None and rem_street_denom > 0:
                own_pct = min(100.0, 100.0 * cnt_i / rem_street_denom)
            if own_pct is None or own_pct <= 0:
                continue

            sk = strip_settlement_prefix(norm_oblast_key(cname))
            if not sk:
                continue
            sh = opaque_hash(salt, f"zh|s|{sk}")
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
) -> List[Dict[str, Any]]:
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)
    now_kyiv = now.astimezone(KYIV)
    today = now_kyiv.date()
    max_date = today + timedelta(days=days_ahead)

    grouped: Dict[Tuple[str, str, str], List[dict]] = defaultdict(list)
    seen: Set[Tuple[str, str, str]] = set()

    def take(doc: dict) -> None:
        if not is_repair(doc):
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
            if is_currently_active(doc, now):
                end_wall = datetime.combine(today, time(23, 59, 59), tzinfo=KYIV)
            else:
                return
        if end_wall is None and start_wall.date() < today:
            if is_currently_active(doc, now):
                end_wall = datetime.combine(today, time(23, 59, 59), tzinfo=KYIV)
            else:
                return

        from_iso = start_wall.replace(second=0, microsecond=0).isoformat(timespec="seconds")
        to_iso = (
            end_wall.replace(second=0, microsecond=0).isoformat(timespec="seconds")
            if end_wall is not None
            else ""
        )
        period = _format_period(doc)
        dk = (from_iso, to_iso, _dedup_key(doc))
        if dk in seen:
            return
        seen.add(dk)
        grouped[(from_iso, to_iso, period)].append(doc)

    def take_accident(doc: dict) -> None:
        if not is_real_accident(doc):
            return
        if not is_currently_active(doc, now):
            return
        start = _parse_dt(doc.get("dateEvent"))
        if start is None:
            return
        start_wall = _wall_kyiv(start)
        end = _parse_dt(doc.get("datePlanIn"))
        end_wall = _wall_kyiv(end) if end is not None else None
        if end_wall is None or end_wall <= now_kyiv or end_wall.date() < today:
            end_wall = datetime.combine(today, time(23, 59, 59), tzinfo=KYIV)

        from_iso = start_wall.replace(second=0, microsecond=0).isoformat(timespec="seconds")
        to_iso = end_wall.replace(second=0, microsecond=0).isoformat(timespec="seconds")
        period = _format_period(doc)
        dk = (from_iso, to_iso, _dedup_key(doc))
        if dk in seen:
            return
        seen.add(dk)
        grouped[(from_iso, to_iso, period)].append(doc)

    for doc in planeds:
        take(doc)
    for doc in accidents:
        if is_real_accident(doc):
            take_accident(doc)
        else:
            take(doc)

    out: List[Dict[str, Any]] = []
    for (from_iso, to_iso, period), docs in sorted(grouped.items()):
        out.append({"from": from_iso, "to": to_iso, "p": period, "docs": docs})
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

    combined_seen: Set[str] = set()
    active_all: List[dict] = []
    for doc in active_accidents + active_repairs:
        k = _dedup_key(doc)
        if k in combined_seen:
            continue
        combined_seen.add(k)
        active_all.append(doc)

    rem_streets_cfg = totals_cfg.get("rem_streets") or {}
    rem_cities_cfg = totals_cfg.get("rem_cities") or {}
    total_streets_cfg = sum(int(v or 0) for v in rem_streets_cfg.values())
    total_cities_cfg = sum(int(v or 0) for v in rem_cities_cfg.values())

    all_slice = _aggregate_slice(active_all, salt, totals_cfg, per_city_streets, city_votes)
    acc_slice = _aggregate_slice(active_accidents, salt, totals_cfg, per_city_streets, city_votes)
    rep_slice = _aggregate_slice(active_repairs, salt, totals_cfg, per_city_streets, city_votes)

    planned_windows = collect_oblast_planned_windows(
        accidents, planeds, now, days_ahead=days_ahead
    )
    planned_slots: List[Dict[str, Any]] = []
    for win in planned_windows:
        sl = _aggregate_slice(win["docs"], salt, totals_cfg, per_city_streets, city_votes)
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
        planned_slots.append(slot)

    result: Dict[str, Any] = {
        "ts": total_streets_cfg,
        "tc": total_cities_cfg,
        "all": all_slice,
        "a": acc_slice,
        "r": rep_slice,
    }
    if planned_slots:
        result["pl"] = planned_slots
    return result
