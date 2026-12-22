"""Los teclados de Telegram y lo que lleva cada botón.

Cada botón lleva el id del post. Los que aprueban, y los que llevan a ellos, llevan además la huella de la
versión que tenías delante: un botón de un borrador anterior no aprueba el nuevo.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Sequence, Tuple

from . import slots
from .util import fingerprint

Rows = List[List[Tuple[str, str]]]

# Cambios de un toque: (botón, lo que se le pide a Claude).
QUICK = {
    "corto": ("✂️ Más corto", "Hazlo más corto: quédate con lo esencial, unos 500 caracteres."),
    "inicio": ("🪝 Otro arranque", "Cambia la primera línea por otra más concreta y con más gancho. El resto, igual."),
    "empresa": ("🏢 Para empresas", "Enfócalo a alguien de empresa que no programa: para qué le sirve, sin jerga."),
    "tecnico": ("🔧 Más técnico", "Dale más detalle técnico: cómo funciona por dentro, solo con lo que hay en el material."),
}
STAMP = "%Y%m%d%H%M"


def post_version(post: Dict[str, Any]) -> str:
    """Lo que apruebas: el texto y la imagen exactos que tenías delante."""
    image = json.dumps(post.get("card"), ensure_ascii=False, sort_keys=True)
    return fingerprint(post["text"] + "\n" + image)


def review(post: Dict[str, Any], images: bool = False, undo: bool = False, seen: bool = True) -> Rows:
    """Los de un borrador. Si no te ha llegado entero (`seen`), no se puede aprobar: solo volver a verlo."""
    pid, version = post["id"], post_version(post)
    rows: Rows = [[("🚀 Publicar", f"publish:{pid}:{version}"), ("🕒 Programar", f"when:{pid}:{version}")] if seen else
                  [("🔄 Enseñármelo otra vez", f"show:{pid}")]]
    changes = [("✏️ Cambios", f"changes:{pid}")]
    if images:
        rows.append(changes + [("🎨 Otra imagen", f"image:{pid}")])
        rows.append([("📑 Carrusel", f"carousel:{pid}"), ("🔀 Otro tema", f"other:{pid}")])
    else:
        rows.append(changes + [("🔀 Otro tema", f"other:{pid}")])
    rows.append(([("↩️ Versión anterior", f"undo:{pid}")] if undo else []) + [("🗑 Descartar", f"discard:{pid}")])
    return rows


def times(post: Dict[str, Any], options: Sequence[datetime], now: datetime) -> Rows:
    """Los huecos para programar, de dos en dos."""
    pid, version = post["id"], post_version(post)
    slot = [(slots.label(at, now), f"at:{pid}:{version}:{at:{STAMP}}") for at in options]
    rows = [slot[i:i + 2] for i in range(0, len(slot), 2)]
    return rows + [[("✍️ Otra hora", f"hour:{pid}:{version}"), ("↩️ Volver", f"back:{pid}:{version}")]]


def scheduled(post: Dict[str, Any]) -> Rows:
    pid = post["id"]
    return [[("🚀 Publicar ya", f"publish:{pid}:{post_version(post)}"), ("❌ Quitar de la cola", f"unschedule:{pid}")]]


def retry(post: Dict[str, Any]) -> Rows:
    pid = post["id"]
    return [[("🔁 Reintentar", f"publish:{pid}:{post_version(post)}"), ("✏️ Cambios", f"changes:{pid}")],
            [("🗑 Descartar", f"discard:{pid}")]]


def doubt(post: Dict[str, Any]) -> Rows:
    pid = post["id"]
    return [[("✅ Sí, está publicado", f"yes:{pid}")],
            [("🔁 No está: publícalo", f"publish:{pid}:{post_version(post)}")],
            [("🗑 No está y ya no lo quiero", f"discard:{pid}")]]


def quick(post: Dict[str, Any]) -> Rows:
    items = [(label, f"quick:{post['id']}:{key}") for key, (label, _) in QUICK.items()]
    return [items[i:i + 2] for i in range(0, len(items), 2)]


def revive(post: Dict[str, Any]) -> Rows:
    return [[("♻️ Recuperar este borrador", f"revive:{post['id']}")]]
