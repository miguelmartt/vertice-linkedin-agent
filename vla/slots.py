"""Horas para programar un post: los próximos huecos y lo que escribes a mano («mañana 10:15»).

LinkedIn no programa posts por API: la hora la guarda el agente y publica él cuando llega.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import List, Optional, Sequence, Tuple

from .scheduler import WEEKDAYS, ScheduleError
from .util import strip_accents

DAY_NAMES = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
LONG_NAMES = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")
RELATIVE = ("hoy", "manana", "pasado manana")
LEAD = timedelta(minutes=10)    # un hueco más cercano que esto ya no se ofrece
MAX_AHEAD = timedelta(days=60)  # lo que dura el permiso de LinkedIn

_WHEN_RE = re.compile(r"(?:(?P<day>pasado manana|[a-z]{3,9}|\d{1,2}/\d{1,2}(?:/\d{4})?)(?:\s*,\s*|\s+))?"
                      r"(?P<at>a las?\s+)?(?P<hour>\d{1,2})(?:[:.h](?P<minute>\d{2}))?(?P<h>\s*h)?")


def parse_times(spec: str) -> List[Tuple[int, int]]:
    """«09:00,13:00» → [(9, 0), (13, 0)], en orden."""
    times = set()
    for part in filter(None, (p.strip() for p in spec.split(","))):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", part)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise ScheduleError(f"Hora no válida: {part!r}")
        times.add((int(m.group(1)), int(m.group(2))))
    if not times:
        raise ScheduleError("falta al menos una hora")
    return sorted(times)


def next_slots(now: datetime, times: Sequence[Tuple[int, int]], taken: Sequence[datetime] = (),
               count: int = 6) -> List[datetime]:
    """Los próximos huecos libres de lunes a viernes. `taken` son las horas que ya tienen un post."""
    slots: List[datetime] = []
    for days in range(30):
        day = now + timedelta(days=days)
        if day.weekday() >= 5:
            continue
        for hour, minute in times:
            slot = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if slot >= now + LEAD and slot not in taken:
                slots.append(slot)
                if len(slots) == count:
                    return slots
    return slots


def parse_when(text: str, now: datetime) -> Optional[datetime]:
    """«18:30», «hoy 18:30», «mañana a las 9», «jueves 10:00» o «24/12 9:00». None si no se entiende, ya ha
    pasado o queda demasiado lejos."""
    clean = re.sub(r"\s+", " ", strip_accents(text.lower())).strip(" .")
    m = _WHEN_RE.fullmatch(re.sub(r"^(?:para )?(?:el |este )?", "", clean))
    if not m:
        return None
    day, hour, minute = m["day"], int(m["hour"]), int(m["minute"] or 0)
    if hour > 23 or minute > 59 or not (day or m["at"] or m["minute"] or m["h"]):
        return None  # un número suelto no es una hora
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day is None:
        at = at if at > now else at + timedelta(days=1)
    elif day in RELATIVE:
        at += timedelta(days=RELATIVE.index(day))
    elif "/" in day:
        parts = [int(p) for p in day.split("/")]
        try:
            at = at.replace(day=parts[0], month=parts[1], year=parts[2] if len(parts) == 3 else now.year)
            if len(parts) == 2 and at <= now:
                at = at.replace(year=now.year + 1)
        except ValueError:  # 31/02
            return None
    elif day in WEEKDAYS or day in LONG_NAMES:
        at += timedelta(days=(WEEKDAYS[day[:3]] - now.weekday()) % 7)
        at = at if at > now else at + timedelta(days=7)
    else:
        return None
    return at if now < at <= now + MAX_AHEAD else None


def label(at: datetime, now: datetime) -> str:
    """«hoy 13:00», «mañana 09:00» o «jue 24/12 09:00»."""
    days = (at.date() - now.date()).days
    if days in (0, 1):
        return f"{('hoy', 'mañana')[days]} {at:%H:%M}"
    return f"{DAY_NAMES[at.weekday()]} {at:%d/%m %H:%M}"
