"""Que un post no parezca calcado del anterior.

Con las mismas reglas, Claude acaba escribiendo siempre con el mismo molde: la misma coletilla
(«Mi criterio: …»), la misma lista de flechas, el mismo tamaño y el mismo diseño de imagen. Aquí se mira
qué se repite en los últimos posts, se convierte en instrucciones para el siguiente y se comprueba que
las ha seguido.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from .util import strip_accents

LOOK_BACK = 6        # posts que se miran
LONG = 1000          # caracteres a partir de los que un post es largo
SHORTER = (400, 800)
ARROW = "→"

_LABEL_RE = re.compile(r"([^:.,;]{3,40}):\s")


def body(text: str) -> List[str]:
    """Los párrafos del post, sin el enlace ni los hashtags del final."""
    return [p for p in text.split("\n\n") if p.strip() and not re.fullmatch(r"\s*(https?://\S+|(#\w+\s*)+)\s*", p)]


def _words(text: str) -> List[str]:
    return re.sub(r"[^\w\s]", " ", strip_accents(text.lower())).split()


def openers(text: str) -> Dict[str, str]:
    """Cómo empieza cada frase, sin contar la primera línea ni las listas: {clave: como se lee}. La clave de
    una etiqueta con dos puntos («Mi criterio: …») acaba en «:»."""
    out: Dict[str, str] = {}
    lines = [line for p in body(text) for line in p.split("\n")][1:]
    for line in lines:
        if line.lstrip().startswith(ARROW):
            continue
        for sentence in re.split(r"(?<=[.!?…])\s+", line.strip()):
            words = _words(sentence)
            if len(words) < 3:
                continue
            out.setdefault(" ".join(words[:2]), " ".join(sentence.split()[:2]).rstrip(".,:;"))
            label = _LABEL_RE.match(sentence + " ")
            if label and len(label.group(1).split()) <= 5:
                out.setdefault(" ".join(_words(label.group(1))) + ":", label.group(1).strip() + ":")
    return out


@dataclass
class Habits:
    """Lo que se repite en los últimos posts."""

    tags: Dict[str, str] = field(default_factory=dict)  # coletillas: {clave: como se lee}
    lists: bool = False             # los dos últimos llevan lista de flechas
    long: bool = False              # los tres últimos son largos
    layout: Optional[str] = None    # los dos últimos llevan este diseño de imagen

    def instructions(self) -> List[str]:
        """Lo que tiene que cambiar el próximo post, para Claude."""
        out = []
        if self.tags:
            out.append("No empieces ninguna frase con: " + ", ".join(f"«{t}»" for t in self.tags.values())
                       + ". Ya salen en varios posts recientes.")
        if self.lists:
            out.append(f"Los últimos posts llevan una lista con «{ARROW}»: escribe este en prosa, sin lista.")
        if self.long:
            out.append(f"Los últimos posts pasan de {LONG} caracteres: haz este más corto, entre {SHORTER[0]} y {SHORTER[1]}.")
        if self.layout:
            out.append(f"Las últimas imágenes usan el diseño «{self.layout}»: elige otro.")
        return out

    def problems(self, text: str, layout: Optional[str]) -> List[str]:
        """Las instrucciones que un borrador no ha seguido."""
        out = [f"empieza una frase con «{self.tags[key]}», que ya sale en varios posts recientes"
               for key in openers(text) if key in self.tags]
        if self.lists and ARROW in text:
            out.append("lleva una lista con flechas y tocaba escribir en prosa")
        if self.long and len(text) > LONG:
            out.append(f"tiene {len(text)} caracteres y tocaba uno más corto ({SHORTER[0]}-{SHORTER[1]})")
        if self.layout and layout == self.layout:
            out.append(f"la imagen repite el diseño «{layout}»")
        return out


def habits(recent: Sequence[Dict[str, Any]]) -> Habits:
    """Lo que se repite en `recent`, los últimos posts del más nuevo al más antiguo."""
    recent = list(recent)[:LOOK_BACK]
    seen: Counter = Counter()
    label: Dict[str, str] = {}
    for post in recent:
        for key, text in openers(post["text"]).items():
            seen[key] += 1
            label.setdefault(key, text)
    # Una etiqueta con dos puntos canta más que dos palabras sueltas: basta con verla dos veces.
    tags = {key: label[key] for key, n in seen.most_common() if n >= (2 if key.endswith(":") else 3)}
    for key in [k for k in tags if k.endswith(":")]:
        if " ".join(key[:-1].split()[:2]) in tags:  # «Mi criterio» ya incluye «Mi criterio:»
            del tags[key]
    layouts = [(post.get("card") or {}).get("layout") for post in recent[:2]]
    return Habits(
        tags=dict(list(tags.items())[:8]),
        lists=len(recent) >= 2 and all(ARROW in post["text"] for post in recent[:2]),
        long=len(recent) >= 3 and all(len(" ".join(body(post["text"]))) > LONG - 100 for post in recent[:3]),
        layout=layouts[0] if len(layouts) == 2 and layouts[0] == layouts[1] else None,
    )
