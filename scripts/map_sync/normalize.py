"""
Спільна нормалізація вулиць і номерів будинків для довідника ЖОЕ, API і OSM.

Правила — розділ 4 ТЗ. Усі edge-case з п. 1.4 мають проходити тести.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

# Латинські літери-двійники → кирилиця (у кириличних словах)
_LATIN_TO_CYR = str.maketrans(
    {
        "a": "а",
        "c": "с",
        "e": "е",
        "i": "і",
        "o": "о",
        "p": "р",
        "x": "х",
        "k": "к",
        "m": "м",
        "h": "н",
        "t": "т",
        "A": "А",
        "C": "С",
        "E": "Е",
        "I": "І",
        "O": "О",
        "P": "Р",
        "X": "Х",
        "K": "К",
        "M": "М",
        "H": "Н",
        "T": "Т",
    }
)

# Літера корпусу/літери в номері будинку
_HOUSE_LATIN_TO_CYR = str.maketrans(
    {
        "a": "а",
        "b": "в",
        "c": "с",
        "e": "е",
        "h": "н",
        "k": "к",
        "m": "м",
        "o": "о",
        "p": "р",
        "t": "т",
        "x": "х",
        "i": "і",
        "A": "а",
        "B": "в",
        "C": "с",
        "E": "е",
        "H": "н",
        "K": "к",
        "M": "м",
        "O": "о",
        "P": "р",
        "T": "т",
        "X": "х",
        "I": "і",
    }
)

# Апострофи → '
_APOSTROPHES = {
    "\u2019": "'",  # ’
    "\u02bc": "'",  # ʼ
    "\u00b4": "'",  # ´
    "`": "'",
    "\u2018": "'",  # ‘
}

# Тип об'єкта → канонічний type
_TYPE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(вул|вулиця)\b\.?", re.I), "вул"),
    (re.compile(r"^(пров|провулок|пр-к|пр\.?\s*к)\b\.?", re.I), "пров"),
    (re.compile(r"^(площа|пл)\b\.?", re.I), "пл"),
    (re.compile(r"^(шосе)\b\.?", re.I), "шосе"),
    (re.compile(r"^(бульв|бульвар)\b\.?", re.I), "бульв"),
    (re.compile(r"^(просп|проспект)\b\.?", re.I), "просп"),
]

# Спеціальні — не йдуть на карту
_SPECIAL_STREET = re.compile(
    r"(автошлях|садове\s+товариство|садово[-\s]?городн|км\b|\bмг\b)",
    re.I,
)

_SPECIAL_HOUSE = re.compile(
    r"(ктп|зтп|гараж|сарай|дача|б/?н|приміщення|в\s+районі|^\s*[-*]\s*$)",
    re.I,
)

_ORDINAL = re.compile(r"^(\d+)(?:-?(?:й|ий|а|я|е|є))?$", re.I)


def _fold_apostrophes(text: str) -> str:
    for src, dst in _APOSTROPHES.items():
        text = text.replace(src, dst)
    return text


def _collapse_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def normalize_street_raw(name: str) -> str:
    """Базова очистка рядка вулиці (без виділення type)."""
    if not name:
        return ""
    s = name.casefold()
    s = _fold_apostrophes(s)
    s = s.replace("_", " ")
    s = s.replace(".", " ")
    s = _collapse_spaces(s)
    # Латиниця-двійник у кириличних словах
    s = s.translate(_LATIN_TO_CYR)
    return s


def is_special_street(name: str) -> bool:
    return bool(_SPECIAL_STREET.search(name or ""))


# Токени типу, які викидаємо з ключа (після нормалізації)
_TYPE_TOKENS = frozenset(
    {
        "вул",
        "вулиця",
        "пров",
        "провулок",
        "пр-к",
        "пр",
        "к",
        "площа",
        "пл",
        "шосе",
        "бульв",
        "бульвар",
        "просп",
        "проспект",
    }
)

# Російська орфографія + зближення і/и, є/е для ключа порівняння
_RU_FOLD = str.maketrans(
    {
        "ы": "и",
        "э": "е",
        "ъ": "",
        "ё": "е",
        "і": "и",
        "ї": "и",
        "є": "е",
        "ґ": "г",
    }
)


def street_tokens(name: str) -> frozenset[str]:
    """
    Множина токенів для порівняння (порядок не важливий).
    Нумеровані провулки: «1-й пров. X» і «пр-к 1 X_» → один ключ.
    """
    s = normalize_street_raw(name)
    if not s or is_special_street(s):
        return frozenset()

    s = s.translate(_RU_FOLD)
    s = s.replace("ие", "ии")
    s = s.replace("ь", "")
    s = s.replace("пр-к", " ")
    s = _collapse_spaces(s)

    tokens: list[str] = []
    for part in s.split():
        if part in _TYPE_TOKENS:
            continue
        m = _ORDINAL.match(part)
        if m:
            tokens.append(m.group(1))
        else:
            # зняти типові закінчення прізвищ/прикметників
            stem = re.sub(
                r"(ськ|ск)?(ая|а|я|ий|и|ева|ова|ка|ко)$",
                "",
                part,
            )
            stem = re.sub(r"(ев|ов|ів|ьов)$", "", stem)
            tokens.append(stem if stem else part)
    return frozenset(t for t in tokens if t)


def street_key(name: str) -> str | None:
    """
    Ключ порівняння вулиці: відсортовані токени через '|'.
    None — спеціальний об'єкт, на карту не йде.
    """
    if is_special_street(name or ""):
        return None
    toks = street_tokens(name)
    if not toks:
        return None
    return "|".join(sorted(toks))


def street_type(name: str) -> str | None:
    """Канонічний type: вул / пров / пл / шосе / бульв / просп або None."""
    s = normalize_street_raw(name)
    for pat, typ in _TYPE_PATTERNS:
        if pat.search(s):
            return typ
    return None


# ---------------------------------------------------------------------------
# Номери будинків
# ---------------------------------------------------------------------------


def is_special_house(raw: str) -> bool:
    if not raw or not raw.strip():
        return True
    return bool(_SPECIAL_HOUSE.search(raw))


def normalize_house_number(raw: str) -> str | None:
    """
    Один номер → нормалізований рядок (напр. «10а», «30/4»).
    None — спеціальний / сміття.
    """
    if is_special_house(raw):
        return None
    s = raw.casefold().strip()
    s = s.replace(" ", "")
    s = s.replace(".", "")
    # 10-а → 10а
    s = re.sub(r"(\d)-([а-яa-z])", r"\1\2", s, flags=re.I)
    s = s.translate(_HOUSE_LATIN_TO_CYR)
    if not s or s in ("-", "*", "б/н", "бн"):
        return None
    return s


def expand_house_range(raw: str) -> list[str]:
    """
    «6-8» → ['6','7','8']; «231-249» (одна парність) → крок 2.
    Якщо різниця > 30 — не розгортати, повернути як є (спірний діапазон).
    """
    s = (raw or "").strip()
    m = re.match(r"^(\d+)\s*[-–—]\s*(\d+)$", s)
    if not m:
        one = normalize_house_number(s)
        return [one] if one else []

    a, b = int(m.group(1)), int(m.group(2))
    if a > b:
        a, b = b, a
    if b - a > 30:
        # спірний — лишаємо як один «сирий» ключ
        return [f"{a}-{b}"]

    same_parity = (a % 2) == (b % 2)
    step = 2 if same_parity else 1
    return [str(n) for n in range(a, b + 1, step)]


def split_buildings_field(buildings: str) -> list[str]:
    """
    Рядок API «10, 10 А, 10-а, 6-8» → список нормалізованих номерів.
    Спеціальні відкидаються.
    """
    if not buildings or not buildings.strip():
        return []
    parts = re.split(r"[,;]", buildings)
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        part = part.strip()
        if not part:
            continue
        # діапазон?
        if re.match(r"^\d+\s*[-–—]\s*\d+$", part):
            for n in expand_house_range(part):
                if n and n not in seen:
                    seen.add(n)
                    result.append(n)
            continue
        n = normalize_house_number(part)
        if n and n not in seen:
            seen.add(n)
            result.append(n)
    return result


def house_match_candidates(normalized: str) -> list[str]:
    """
    Кандидати для пошуку в індексі: точний номер + частина до '/'.
    «30/4» → ['30/4', '30']
    """
    if not normalized:
        return []
    out = [normalized]
    if "/" in normalized:
        base = normalized.split("/", 1)[0]
        if base and base not in out:
            out.append(base)
    return out
