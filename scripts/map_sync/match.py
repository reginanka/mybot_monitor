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
    off_buildings: set[str] = set()
    missing: list[str] = []
    special: list[str] = []
    new_spellings: list[str] = []
    seen_new: set[str] = set()

    for row in rows:
        raw_street = row.get("street") or ""
        dir_key, osm_key = _resolve_street(raw_street, street_map)
        buildings_raw = row.get("buildings") or ""
        if dir_key is None or osm_key is None:
            if buildings_raw.strip():
                special.append(buildings_raw)
            continue

        in_directory = osm_key in street_totals
        if not in_directory and dir_key not in street_map and raw_street not in seen_new:
            seen_new.add(raw_street)
            new_spellings.append(raw_street)

        for part in buildings_raw.replace(";", ",").split(","):
            part = part.strip()
            if part and is_special_house(part):
                special.append(part)

        for number in split_buildings_field(buildings_raw):
            api_numbers[osm_key].add(number)
            found = False
            for candidate in house_match_candidates(number):
                hits = (match_index.get(osm_key) or {}).get(candidate) or []
                if hits:
                    off_buildings.update(hits)
                    found = True
                    break
            if not found:
                missing.append(f"{osm_key}|{number}")

    street_pct: dict[str, float] = {}
    for osm_key, numbers in api_numbers.items():
        total = street_totals.get(osm_key)
        if not total:
            pct = 100.0 if numbers else 0.0
        else:
            pct = 100.0 * len(numbers) / total
        pct = max(0.0, min(100.0, round(pct, 1)))
        if pct > 0:
            street_pct[osm_key] = pct

    updated = now.astimezone(KYIV).isoformat(timespec="seconds")
    public = {
        "updated_at": updated,
        "s": {opaque_hash(salt, key): pct for key, pct in sorted(street_pct.items())},
        "b": sorted(off_buildings),
    }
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
