"""Las cifras del post que no aparecen en la fuente.

Claude tiene prohibido inventar números, pero una regla en un prompt no es una garantía. Aquí se busca
cada cifra del post y de la imagen en el material del que sale, y las que no están se señalan en el
borrador para que las mires antes de publicar. No bloquea nada: puede ser un redondeo o una cuenta.

Entiende 1.234, 1,234 y 1234, los decimales con coma o con punto, «4,2k», «8B» o «3 millones», los
redondeos y un 0,998 contado como 99,8 %. Las cifras escritas con letra no se comprueban.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Iterable, List, Set

SCALES = {
    "k": 1e3, "mil": 1e3, "thousand": 1e3,
    "m": 1e6, "millon": 1e6, "millón": 1e6, "millones": 1e6, "million": 1e6, "millions": 1e6,
    "b": 1e9, "bn": 1e9, "mil millones": 1e9, "billion": 1e9, "billions": 1e9,
    "billon": 1e12, "billón": 1e12, "billones": 1e12, "trillion": 1e12, "trillions": 1e12,
}
NUMBER_RE = re.compile(
    r"(?<![\w.,/])(?P<num>\d+(?:[.,]\d+)*)"
    r"(?:(?P<unit>[kmb]|bn)(?![\w])|\s?(?P<word>mil millones|millones|mill[oó]n|mil|billones|bill[oó]n|"
    r"thousand|millions?|billions?|trillions?)\b|\s?(?P<pct>%))?", re.I)
URL_RE = re.compile(r"https?://\S+")
IDIOMS_RE = re.compile(r"\b24/7\b|\b100 ?%")


def values(number: str) -> Set[float]:
    """Lo que puede valer un número escrito: «1.234» es mil y pico en español y uno y pico en inglés."""
    if "." in number and "," in number:
        decimal = max(number.rfind("."), number.rfind(","))
        return {float(re.sub(r"[.,]", "", number[:decimal]) + "." + number[decimal + 1:])}
    parts = re.split(r"[.,]", number)
    joined = float("".join(parts))
    if len(parts) == 1:
        return {joined}
    grouped = all(len(p) == 3 for p in parts[1:]) and len(parts[0]) <= 3
    if len(parts) > 2:
        return {joined} if grouped else set()  # 1.234.567, o una versión (2.1.0)
    decimal = float(f"{parts[0]}.{parts[1]}")
    return {joined, decimal} if grouped else {decimal}


def _amounts(m: "re.Match[str]") -> Set[float]:
    scale = SCALES[(m["unit"] or m["word"] or "").lower()] if m["unit"] or m["word"] else 1
    return {v * scale for v in values(m["num"])}


def _rounds_to(claim: float, digits: int, fact: float) -> bool:
    """Si `claim` es `fact` redondeado o truncado a sus cifras significativas: «1.200» de 1.234."""
    if not fact:
        return False
    unit = 10.0 ** (len(str(int(abs(fact)))) - digits) if abs(fact) >= 1 else 10.0 ** -digits
    return any(abs(claim - n * unit) < unit * 1e-6 for n in (round(fact / unit), int(fact / unit)))


def unverified(text: str, sources: Iterable[str], today: date) -> List[str]:
    """Las cifras de `text` que no están en `sources`, tal como se leen. Ni los números de contar (hasta 10)
    ni el año en curso cuentan."""
    facts: Set[float] = set()
    for source in sources:
        for m in NUMBER_RE.finditer(source or ""):
            facts |= _amounts(m) | values(m["num"])
    out: List[str] = []
    for m in NUMBER_RE.finditer(IDIOMS_RE.sub(" ", URL_RE.sub(" ", text or ""))):
        claims = _amounts(m)
        if m["pct"]:
            claims |= {c / 100 for c in claims}
        plain = not (m["unit"] or m["word"] or m["pct"])
        if not claims or (plain and any(c <= 10 and c == int(c) or c == today.year for c in claims)):
            continue
        digits = len(re.sub(r"\D", "", m["num"]).strip("0")) or 1
        if any(abs(c - f) <= 1e-9 * max(1.0, abs(f)) or _rounds_to(c, digits, f) for c in claims for f in facts):
            continue
        found = re.sub(r"\s+", " ", m.group(0)).strip()
        if found not in out:
            out.append(found)
    return out
