"""Utilidades de fechas, texto y entorno."""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from datetime import date, datetime, timezone, tzinfo
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

# Lo que necesita cualquier proceso hijo para funcionar (las de Windows, para desarrollo local).
BASE_ENV = {
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PATHEXT", "COMSPEC",
}


def child_env(*extra: str, prefixes: Tuple[str, ...] = ()) -> Dict[str, str]:
    """Entorno mínimo para un subproceso: sin los tokens del agente que no le hacen falta."""
    keys = BASE_ENV | set(extra)
    return {k: v for k, v in os.environ.items() if k.upper() in keys or k.startswith(prefixes)}


def zone_known(tz: str) -> bool:
    """Si el sistema conoce esa zona horaria (en Windows no trae la base de datos)."""
    try:
        ZoneInfo(tz)
        return True
    except Exception:
        return False


def zone(tz: str) -> tzinfo:
    """Zona horaria; si el sistema no trae la base de datos (Windows), la local."""
    try:
        return ZoneInfo(tz)
    except Exception:
        return datetime.now().astimezone().tzinfo or timezone.utc


def now(tz: str) -> datetime:
    return datetime.now(zone(tz))


def today(tz: str) -> date:
    return now(tz).date()


def parse_date(value: Optional[str]) -> Optional[datetime]:
    """Fecha ISO 8601 (con «Z») o RFC 822 de un feed, siempre con zona (UTC si no trae)."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def shorten(text: Optional[str], limit: int) -> str:
    """Espacios colapsados y, si no cabe, cortado en la última palabra con «…»."""
    clean = re.sub(r"\s+", " ", text or "").strip()
    if len(clean) <= limit:
        return clean
    cut = clean[: limit - 1].rsplit(" ", 1)[0]
    return (cut or clean[: limit - 1]) + "…"


_VARIATION_RE = re.compile("[\ufe00-\ufe0d\U000e0100-\U000e01ef]")  # los dos que faltan (FE0E y FE0F) son de los emojis


def visible(text: str) -> str:
    """Sin los caracteres que no se ven y esconden o cambian lo que se lee: controles, ancho cero, sentido de
    la escritura y etiquetas Unicode. Se queda el que une los emojis compuestos."""
    return "".join(ch for ch in text if ch in "\n\t\u200d" or not (
        unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs") or _VARIATION_RE.match(ch)))


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def fingerprint(text: Optional[str]) -> str:
    """Huella corta de un texto: el «Publicar» de un borrador anterior no publica el que lo sustituye."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def fmt_num(value: float) -> str:
    """Número con formato español: 1.234."""
    return f"{int(round(value)):,}".replace(",", ".")


# --- mensajes largos de Telegram ------------------------------------------------

_TAG_RE = re.compile(r"<(/?)([a-z][a-z0-9-]*)[^>]*>")
_HALF_RE = re.compile(r"<[^>]*$|&[#\w]{0,9}$")  # una etiqueta o una entidad que el corte dejaría a medias


def _cut(block: str, limit: int) -> int:
    """Dónde cortar una línea más larga que `limit`: nunca dentro de una etiqueta ni de una entidad."""
    half = _HALF_RE.search(block, 0, limit)
    return half.start() if half and half.start() else limit


def split_message(text: str, limit: int = 3900) -> List[str]:
    """Trocea un mensaje HTML largo por líneas para no pasar del límite de Telegram. Las etiquetas que
    un corte deja abiertas se cierran y se vuelven a abrir en el trozo siguiente: si no, Telegram lo rechaza."""
    if len(text) <= limit:
        return [text]
    parts: List[str] = []
    current = ""
    for block in text.split("\n"):
        candidate = f"{current}\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            parts.append(current)
        while len(block) > limit:
            at = _cut(block, limit)
            parts.append(block[:at])
            block = block[at:]
        current = block
    if current:
        parts.append(current)

    out: List[str] = []
    open_tags: List[Tuple[str, str]] = []  # (nombre, etiqueta tal cual), de fuera adentro
    for part in parts:
        prefix = "".join(tag for _, tag in open_tags)
        for m in _TAG_RE.finditer(part):
            if not m.group(1):
                open_tags.append((m.group(2), m.group(0)))
            elif open_tags and open_tags[-1][0] == m.group(2):
                open_tags.pop()
        out.append(prefix + part + "".join(f"</{name}>" for name, _ in reversed(open_tags)))
    return out
