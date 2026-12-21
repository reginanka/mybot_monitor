#!/usr/bin/env python3
"""
Рядки аварій/ремонтів → приватний розбір і публічний status.json.

У status.json лише updated_at, хеші вулиць з pct>0 і хеші будинків без світла.
Назви вулиць і номери в stdout не друкуються.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from hashutil import opaque_hash, salt_from_env
from normalize import house_match_candidates, is_special_house, split_buildings_field, street_key

KYIV = ZoneInfo("Europe/Kyiv")


def status_line(msg: str) -> None:
    print(msg, flush=True)


def build_match_index(buildings_fc: dict) -> dict[str, dict[str, list[str]]]:
    """sk → номер → список h будівель."""
    index: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for feat in buildings_fc.get("features") or []:
        props = feat.get("properties") or {}
        if props.get("a") != 1:
            continue
        sk = props.get("sk") or ""
        hn_raw = props.get("hn") or ""
        h = props.get("h") or ""
        if not sk or not hn_raw or not h:
            continue
        for number in split_buildings_field(hn_raw) or [hn_raw]:
            bucket = index[sk][number]
            if h not in bucket:
                bucket.append(h)
    return {sk: dict(numbers) for sk, numbers in index.items()}


def _resolve_street(raw: str, street_map: dict[str, str]) -> tuple[str | None, str | None]:
    """Повертає (ключ довідника/нормалізації, ключ OSM або той самий ключ)."""
    key = street_key(raw)
    if not key:
        return None, None
    return key, street_map.get(key, key)


def _kind_code(raw_kind: object) -> str | None:
    text = str(raw_kind or "").strip().casefold()
    if not text:
        return None
    if text in ("a", "accident") or "авар" in text:
        return "a"
    if text in ("r", "repair", "planned") or "рем" in text or "план" in text:
        return "r"
    if text in ("v", "surge", "surges") or "стриб" in text or "напруг" in text:
        return "v"
    if text in ("g", "gpv") or "гпв" in text or "погод" in text:
        return "g"
    return None


def _combine_kind_codes(codes: set[str]) -> str | None:
    code = "".join(ch for ch in ("a", "r", "g", "v") if ch in codes)
    return code or None


def _combine_periods(periods: list[str]) -> str | None:
    unique: list[str] = []
    for raw in periods:
        p = raw.strip()
        if p and p not in unique:
            unique.append(p)
    if len(unique) > 1:
        known = [p for p in unique if p != "період невідомий"]
        if known:
            unique = known
    if not unique:
        return None
    return "; ".join(unique)


def _format_detail(codes: set[str], periods: list[str]) -> dict[str, str] | None:
    k = _combine_kind_codes(codes)
    p = _combine_periods(periods)
    if not k and not p:
        return None
    detail: dict[str, str] = {}
    if k:
        detail["k"] = k
    if p:
        detail["p"] = p
    return detail


def match_rows(
    rows: list[dict],
    street_map: dict[str, str],
    match_index: dict[str, dict[str, list[str]]],
    street_totals: dict[str, int],
    salt: str,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(KYIV)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KYIV)

    api_numbers: dict[str, set[str]] = defaultdict(set)
    api_numbers_a: dict[str, set[str]] = defaultdict(set)
    api_numbers_r: dict[str, set[str]] = defaultdict(set)
    api_numbers_g: dict[str, set[str]] = defaultdict(set)
    api_numbers_v: dict[str, set[str]] = defaultdict(set)
    whole_streets: set[str] = set()
    whole_streets_a: set[str] = set()
    whole_streets_r: set[str] = set()
    whole_streets_v: set[str] = set()
    street_kinds: dict[str, set[str]] = defaultdict(set)
    street_periods: dict[str, list[str]] = defaultdict(list)
    building_kinds: dict[str, set[str]] = defaultdict(set)
    building_periods: dict[str, list[str]] = defaultdict(list)
    building_street_hash: dict[str, str] = {}

    off_buildings: set[str] = set()
    off_buildings_a: set[str] = set()
    off_buildings_r: set[str] = set()
    off_buildings_g: set[str] = set()
    off_buildings_v: set[str] = set()
    missing: list[str] = []
    special: list[str] = []
    new_spellings: list[str] = []
    seen_new: set[str] = set()

    for row in rows:
        skip_report = bool(row.get("_skip_report"))
        raw_osm_key = str(row.get("osm_key") or "").strip()
        raw_street = str(row.get("street") or "")
        if raw_osm_key:
            dir_key = raw_osm_key
            osm_key = street_map.get(raw_osm_key, raw_osm_key)
        else:
            dir_key, osm_key = _resolve_street(raw_street, street_map)

        raw_numbers = row.get("numbers")
        buildings_raw = str(row.get("buildings") or "")
        if dir_key is None or osm_key is None:
            if not skip_report and buildings_raw.strip():
                special.append(buildings_raw)
            continue

        row_kind = _kind_code(row.get("kind"))
        row_period = str(row.get("period") or "").strip()

        in_directory = osm_key in street_totals
        if (
            not skip_report
            and not raw_osm_key
            and not in_directory
            and dir_key not in street_map
            and raw_street
            and raw_street not in seen_new
        ):
            seen_new.add(raw_street)
            new_spellings.append(raw_street)

        b_clean = buildings_raw.strip().casefold()
        is_whole_street_marker = (
            not isinstance(raw_numbers, list)
            and row_kind != "g"
            and b_clean in ("", "0", "-", "—", "всі", "усі", "вся", "вся вулиця")
        )

        if isinstance(raw_numbers, list):
            row_numbers = split_buildings_field(
                ",".join(str(n) for n in raw_numbers if str(n).strip())
            )
        elif is_whole_street_marker:
            row_numbers = []
        else:
            if not skip_report:
                for part in buildings_raw.replace(";", ",").split(","):
                    part = part.strip()
                    if part and is_special_house(part):
                        special.append(part)
            row_numbers = split_buildings_field(buildings_raw)

        if row_numbers or is_whole_street_marker:
            if row_kind:
                street_kinds[osm_key].add(row_kind)
            if row_period:
                street_periods[osm_key].append(row_period)

        street_h = opaque_hash(salt, osm_key)
        if is_whole_street_marker:
            whole_streets.add(osm_key)
            if row_kind == "a":
                whole_streets_a.add(osm_key)
            elif row_kind == "r":
                whole_streets_r.add(osm_key)
            elif row_kind == "v":
                whole_streets_v.add(osm_key)
            street_buckets = match_index.get(osm_key) or {}
            for hits in street_buckets.values():
                if not hits:
                    continue
                off_buildings.update(hits)
                if row_kind == "a":
                    off_buildings_a.update(hits)
                elif row_kind == "r":
                    off_buildings_r.update(hits)
                elif row_kind == "v":
                    off_buildings_v.update(hits)
                for b_hash in hits:
                    building_street_hash.setdefault(b_hash, street_h)
                    if row_kind:
                        building_kinds[b_hash].add(row_kind)
                    if row_period:
                        building_periods[b_hash].append(row_period)
            continue

        for number in row_numbers:
            api_numbers[osm_key].add(number)
            if row_kind == "a":
                api_numbers_a[osm_key].add(number)
            elif row_kind == "r":
                api_numbers_r[osm_key].add(number)
            elif row_kind == "g":
                api_numbers_g[osm_key].add(number)
            elif row_kind == "v":
                api_numbers_v[osm_key].add(number)
            found = False
            for candidate in house_match_candidates(number):
                hits = (match_index.get(osm_key) or {}).get(candidate) or []
                if hits:
                    off_buildings.update(hits)
                    if row_kind == "a":
                        off_buildings_a.update(hits)
                    elif row_kind == "r":
                        off_buildings_r.update(hits)
                    elif row_kind == "g":
                        off_buildings_g.update(hits)
                    elif row_kind == "v":
                        off_buildings_v.update(hits)
                    for b_hash in hits:
                        building_street_hash.setdefault(b_hash, street_h)
                        if row_kind:
                            building_kinds[b_hash].add(row_kind)
                        if row_period:
                            building_periods[b_hash].append(row_period)
                    found = True
                    break
            if not found and not skip_report:
                missing.append(f"{osm_key}|{number}")

    def _compute_street_pct(
        numbers_map: dict[str, set[str]],
        whole_set: set[str] | None = None,
    ) -> dict[str, float]:
        out_pct: dict[str, float] = {}
        all_keys = set(numbers_map.keys()) | (whole_set or set())
        for osm_key in all_keys:
            if whole_set and osm_key in whole_set:
                out_pct[osm_key] = 100.0
                continue
            numbers = numbers_map.get(osm_key) or set()
            total = street_totals.get(osm_key)
            if not total:
                pct = 100.0 if numbers else 0.0
            else:
                pct = 100.0 * len(numbers) / total
            pct = max(0.0, min(100.0, round(pct, 1)))
            if pct > 0:
                out_pct[osm_key] = pct
        return out_pct

    street_pct = _compute_street_pct(api_numbers, whole_streets)
    street_pct_a = _compute_street_pct(api_numbers_a, whole_streets_a)
    street_pct_r = _compute_street_pct(api_numbers_r, whole_streets_r)
    street_pct_g = _compute_street_pct(api_numbers_g)
    street_pct_v = _compute_street_pct(api_numbers_v, whole_streets_v)

    street_details: dict[str, dict[str, str]] = {}
    street_hash_map: dict[str, str] = {}
    for osm_key in sorted(street_pct):
        s_hash = opaque_hash(salt, osm_key)
        street_hash_map[osm_key] = s_hash
        detail = _format_detail(street_kinds[osm_key], street_periods[osm_key])
        if detail:
            street_details[s_hash] = detail

    building_details: dict[str, dict[str, str]] = {}
    for b_hash in sorted(off_buildings):
        b_detail = _format_detail(building_kinds[b_hash], building_periods[b_hash])
        if not b_detail:
            continue
        s_hash = building_street_hash.get(b_hash, "")
        if street_details.get(s_hash) != b_detail:
            building_details[b_hash] = b_detail

    updated = now.astimezone(KYIV).isoformat(timespec="seconds")
    public: dict = {
        "updated_at": updated,
        "s": {street_hash_map[key]: pct for key, pct in sorted(street_pct.items())},
        "b": sorted(off_buildings),
    }
    if street_details:
        public["d"] = street_details
    if building_details:
        public["bd"] = building_details
    if street_pct_a:
        public["sa"] = {
            street_hash_map.get(key) or opaque_hash(salt, key): pct
            for key, pct in sorted(street_pct_a.items())
        }
    if street_pct_r:
        public["sr"] = {
            street_hash_map.get(key) or opaque_hash(salt, key): pct
            for key, pct in sorted(street_pct_r.items())
        }
    if street_pct_g:
        public["sg"] = {
            street_hash_map.get(key) or opaque_hash(salt, key): pct
            for key, pct in sorted(street_pct_g.items())
        }
    if street_pct_v:
        public["sv"] = {
            street_hash_map.get(key) or opaque_hash(salt, key): pct
            for key, pct in sorted(street_pct_v.items())
        }
    if off_buildings_a:
        public["ba"] = sorted(off_buildings_a)
    if off_buildings_r:
        public["br"] = sorted(off_buildings_r)
    if off_buildings_g:
        public["bg"] = sorted(off_buildings_g)
    if off_buildings_v:
        public["bv"] = sorted(off_buildings_v)
    return {
        "status": public,
        "streets": street_pct,
        "off_buildings": sorted(off_buildings),
        "missing": missing,
        "special": special,
        "new_street_spellings": new_spellings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Match outages to status.json")
    parser.add_argument("--rows", type=Path, required=True)
    parser.add_argument("--street-map", type=Path, required=True)
    parser.add_argument("--buildings", type=Path, required=True)
    parser.add_argument("--street-totals", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--private-out", type=Path, default=None)
    parser.add_argument("--salt", default="")
    args = parser.parse_args()
    salt = args.salt.strip() or salt_from_env()
    try:
        rows = json.loads(args.rows.read_text(encoding="utf-8"))
        street_map = json.loads(args.street_map.read_text(encoding="utf-8"))
        buildings = json.loads(args.buildings.read_text(encoding="utf-8"))
        totals_raw = json.loads(args.street_totals.read_text(encoding="utf-8"))
        totals = {key: int(value) for key, value in totals_raw.items()}
        index = build_match_index(buildings)
        result = match_rows(rows, street_map, index, totals, salt)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(result["status"], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if args.private_out:
            private = {
                "missing": result["missing"],
                "special": result["special"],
                "new_street_spellings": result["new_street_spellings"],
            }
            args.private_out.write_text(
                json.dumps(private, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        status_line(
            f"match: ok streets={len(result['status']['s'])} "
            f"buildings={len(result['status']['b'])}"
        )
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        status_line(f"match: failed {type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
