"""Lo que hace Claude: elegir el tema, escribir el post, proponer la imagen y montar el carrusel.

Claude no tiene herramientas: recibe el material como datos y devuelve un JSON con un esquema fijo. Aquí se
valida. Si no cumple, tiene una segunda oportunidad sabiendo qué ha fallado.
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import card, facts, http, sources, variety
from .db import COUNTED
from .linkedin import MAX_COMMENTARY
from .llm import LLMError
from .sources import KIND_LABEL, OWN_KINDS
from .util import parse_date, shorten, strip_accents, visible

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger("vla.writer")

PROMPTS = Path(__file__).parent / "prompts"
POST_SCHEMA = {
    "type": "object",
    "properties": {
        "item_id": {"type": "integer"},
        "text": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "why": {"type": "string"},
        "image": card.SCHEMA,
    },
    "required": ["item_id", "text", "hashtags", "why", "image"],
    "additionalProperties": False,
}

FRESH_DAYS = 5              # un tema de fuera vale como novedad durante 5 días
OWN_FRESH_DAYS = 30         # una versión o un artículo tuyo, durante 30
SAME_REPO_DAYS = 60         # entre dos borradores del mismo repo
SAME_REPO_RELEASE_DAYS = 14  # salvo que haya una versión nueva que contar
PER_KIND = 3                # candidatos de cada tipo en la lista corta
MATERIAL_CHARS = 3500       # texto de cada candidato que recibe Claude
ONE_MATERIAL_CHARS = 12000  # cuando solo hay uno
MIN_CHARS, MAX_CHARS = 300, 2600
# Lo que no impide publicar: si a la segunda sigue mal, el borrador sale igual.
MINOR = ("imagen:", "estilo:")


def clean_tag(tag: str) -> str:
    return re.sub(r"[^\w]", "", strip_accents(str(tag).lstrip("#")))[:40]


def clean_body(text: str) -> str:
    """Lo que devuelve Claude, en texto plano: sin markdown ni URL (el enlace lo pone el agente)."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", visible(text))
    text = re.sub(r"(?m)^#+\s+", "", text)
    text = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def compose(body: str, link: str, hashtags: Sequence[str]) -> str:
    """El post final: texto, enlace y hashtags, en párrafos separados."""
    tags = " ".join("#" + t for t in (clean_tag(h) for h in list(hashtags)[:3]) if t)
    return "\n\n".join(part for part in (body.strip(), link, tags) if part)


def first_line(post: Dict[str, Any], limit: int = 140) -> str:
    return shorten(post["text"].split("\n", 1)[0], limit)


class Writer:
    def __init__(self, app: "App"):
        self.app = app
        self.cfg = app.cfg
        self.db = app.db
        rules = (PROMPTS / "image_rules.md").read_text(encoding="utf-8")
        self.prompts = {name: (PROMPTS / f"{name}.md").read_text(encoding="utf-8").replace("{{image_rules}}", rules)
                        for name in ("post", "image", "carousel")}

    # --- elegir -------------------------------------------------------------

    def own_allowed(self) -> bool:
        """Como mucho VLA_OWN_PER_WEEK posts de lo tuyo en 7 días: promoción sí, monotema no."""
        since = (self.app.now() - timedelta(days=7)).isoformat()
        return sum(1 for p in self.db.recent_posts(since, COUNTED) if p["kind"] in OWN_KINDS) < self.cfg.own_per_week

    def own_pick(self, cands: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Lo tuyo que toca: primero lo que es noticia (una versión o un artículo recientes) y luego los repos.
        Entre iguales, el repo que lleva más tiempo sin salir. Ninguno se repite a los pocos días."""
        now = self.app.now()
        never = datetime(1970, 1, 1, tzinfo=timezone.utc)
        last = self.db.last_drafts()
        options = []
        for c in cands:
            if c["kind"] not in OWN_KINDS:
                continue
            news = c["kind"] == "article" or "@" in c["key"]
            published = parse_date(c.get("published")) or never
            if news and now - published > timedelta(days=OWN_FRESH_DAYS):
                continue
            before = parse_date(last.get(c["key"].split("@")[0])) if c["kind"] == "own" else None
            if before and now - before < timedelta(days=SAME_REPO_RELEASE_DAYS if news else SAME_REPO_DAYS):
                continue
            options.append((not news, before or never, -published.timestamp(), c["id"], c))
        return min(options)[-1] if options else None

    def shortlist(self, allow_own: bool = True) -> List[Dict[str, Any]]:
        """Los candidatos del próximo post. Si toca algo tuyo, solo eso; si no, los mejores de cada tipo."""
        cands = self.db.candidates(self.app.fresh_since())
        own = self.own_pick(cands) if allow_own and self.own_allowed() else None
        if own:
            return [own]
        picked: List[Dict[str, Any]] = []
        for kind in sources.OUTSIDE_KINDS:
            picked += [c for c in cands if c["kind"] == kind][:PER_KIND]
        return picked

    # --- preguntar a Claude -------------------------------------------------

    def fill(self, template: str) -> str:
        return template.replace("{{owner}}", self.cfg.owner).replace("{{about}}", self.cfg.about)

    def ask(self, task: str, prompt: str, payload: Dict[str, Any], schema: Dict[str, Any],
            check: Callable[[Dict[str, Any]], Tuple[Any, List[str]]]) -> Tuple[Any, List[str]]:
        """Una petición y, si `check` encuentra problemas, otra contándoselos. Devuelve lo último y lo que siga mal."""
        base = json.dumps(payload, ensure_ascii=False, indent=1)
        result, problems = check(self.app.llm.run(task, self.fill(prompt), base, schema, self.cfg.model))
        if problems:
            log.info("%s: segunda oportunidad (%s)", task, "; ".join(problems)[:300])
            again = f"{base}\n\nTu respuesta anterior no valía: {'; '.join(problems)}. Corrígelo."
            result, problems = check(self.app.llm.run(task, self.fill(prompt), again, schema, self.cfg.model))
        return result, problems

    def material(self, item: Dict[str, Any], limit: int = MATERIAL_CHARS) -> Dict[str, Any]:
        """Lo que Claude sabe de un candidato: sus datos y el texto de su página o su README."""
        extra = {"text": item.get("note") or "", "description": "", "image": ""}  # una idea tuya: lo que has escrito
        if item["url"]:
            try:
                extra = sources.details(item, self.cfg.github_token, limit, fetch=self.app.fetch,
                                        request=self.app.request)
            except Exception as exc:  # sin material extra se puede redactar igual con el resumen
                log.warning("Sin detalles de %s: %s", item["url"], http.redact(str(exc))[:200])
                extra = {"text": "", "description": "", "image": ""}
            if extra.get("image") and not item.get("image"):
                self.db.set_item_image(item["id"], extra["image"])
                item["image"] = extra["image"]
        out = {
            "id": item["id"],
            "tipo": KIND_LABEL.get(item["kind"], item["kind"]),
            "fuente": item["source"],
            "titulo": item["title"],
            "url": item["url"],
            "fecha": (item.get("published") or "")[:10],
            "cifras": sources.metrics_line(item),
            "resumen": item.get("summary") or "",
            "descripcion": extra.get("description") or "",
            "material": (extra.get("text") or "")[:limit],
        }
        if item.get("note") and item["url"]:
            out["nota"] = item["note"]
        return {k: v for k, v in out.items() if v or k in ("id", "material")}

    # --- redactar -----------------------------------------------------------

    def validate(self, result: Dict[str, Any], items: Sequence[Dict[str, Any]],
                 habits: Optional[variety.Habits] = None) -> Tuple[Dict[str, Any], List[str]]:
        problems: List[str] = []
        ids = [i["id"] for i in items]
        try:
            item_id: Optional[int] = int(result.get("item_id"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            item_id = None
        if item_id not in ids:
            if len(ids) == 1:
                item_id = ids[0]
            else:
                problems.append(f"item_id {result.get('item_id')!r} no es ninguno de los candidatos")
        body = clean_body(str(result.get("text") or ""))
        if len(body) < MIN_CHARS:
            problems.append(f"el texto tiene {len(body)} caracteres y el mínimo es {MIN_CHARS}")
        if len(body) > MAX_CHARS:
            problems.append(f"el texto tiene {len(body)} caracteres y el máximo es {MAX_CHARS}")
        hashtags = [t for t in (clean_tag(h) for h in (result.get("hashtags") or [])) if t][:3]
        why = shorten(str(result.get("why") or ""), 200)
        image, image_problems = card.clean_spec(result.get("image"))
        problems += [f"imagen: {p}" for p in image_problems]
        if habits:
            problems += [f"estilo: {p}" for p in habits.problems(body, image.get("layout"))]
        return {"item_id": item_id, "text": body, "hashtags": hashtags, "why": why, "image": image}, problems

    def context(self) -> Tuple[Dict[str, Any], variety.Habits]:
        """Lo que Claude tiene que saber además del tema: lo que ya has publicado, lo que se repite, lo que no
        quisiste y cómo te gusta. Devuelve también las costumbres, para comprobar que las ha cambiado."""
        now = self.app.now()
        recent = self.db.recent_posts((now - timedelta(days=30)).isoformat(), COUNTED)[:10]
        for p in recent:
            if (p["card"] or {}).get("layout") == card.LINK:  # no es un diseño que se pueda repetir
                p["card"] = None
        habits = variety.habits(recent)
        dropped = self.db.recent_posts((now - timedelta(days=30)).isoformat(), ("discarded", "expired"))[:8]
        payload = {
            "hoy": self.app.today().isoformat(),
            "posts_recientes": [
                {"fecha": p["created"][:10], "tipo": KIND_LABEL.get(p["kind"], p["kind"]), "tema": p["item_title"],
                 "inicio": first_line(p), "cierre": shorten((variety.body(p["text"]) or [""])[-1], 140),
                 "imagen": " ".join(str((p.get("card") or {}).get(k, "")) for k in ("layout", "theme")).strip()}
                for p in recent],
            "para_variar": habits.instructions(),
            "temas_descartados": [f"{KIND_LABEL.get(p['kind'], p['kind'])}: {p['item_title']}" for p in dropped],
            "reglas_de_estilo": [r["text"] for r in self.db.rules()],
            "correcciones_recientes": [
                {"borrador": p["first_text"], "comentarios": p.get("feedback") or [], "publicado": p["text"]}
                for p in self.db.corrections()],
        }
        return {k: v for k, v in payload.items() if v}, habits

    def write(self, items: Sequence[Dict[str, Any]], feedback: Optional[List[str]] = None,
              previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Claude elige un candidato y escribe el post, o rehace `previous` con tus comentarios. Devuelve
        también las cifras que no están en la fuente."""
        limit = ONE_MATERIAL_CHARS if len(items) == 1 else MATERIAL_CHARS
        with ThreadPoolExecutor(max_workers=6) as pool:
            material = list(pool.map(lambda item: self.material(item, limit), items))
        if len(items) == 1 and items[0]["kind"] == "link" and len(material[0]["material"]) < MIN_CHARS:
            raise LLMError("esa página no deja leer su texto. Cuéntamelo tú con /idea y lo redacto")
        payload, habits = self.context()
        if feedback:  # lo que pides para este post manda sobre no repetirse
            payload.pop("para_variar", None)
            habits = variety.Habits()
            payload["comentarios"] = feedback
        if previous:
            payload["borrador_anterior"] = previous["text"]
            if (previous.get("card") or {}).get("layout") in card.LAYOUTS:
                payload["imagen_anterior"] = previous["card"]
        payload["candidatos"] = material
        result, problems = self.ask("post", self.prompts["post"], payload, POST_SCHEMA,
                                    lambda raw: self.validate(raw, items, habits))
        if any(not p.startswith(MINOR) for p in problems):
            raise LLMError("el borrador de Claude no cumple las reglas: " + "; ".join(problems))
        if any(p.startswith("imagen:") for p in problems):
            # El texto vale: sale sin imagen (con la tarjeta del enlace) antes que sin post.
            log.warning("Imagen descartada: %s", "; ".join(problems))
            result["image"] = None
        chosen = next(m for m in material if m["id"] == result["item_id"])
        result["checks"] = self.check_facts(result["text"], result["image"], [chosen, feedback])
        return result

    def check_facts(self, text: Optional[str], image: Optional[Dict[str, Any]], known: Sequence[Any]) -> Dict[str, List[str]]:
        """Las cifras del post y de su imagen que no están en lo que ha leído Claude."""
        sources_text = [json.dumps({x: v for x, v in k.items() if x != "id"} if isinstance(k, dict) else k,
                                   ensure_ascii=False) for k in known if k]
        found = {"texto": facts.unverified(text or "", sources_text, self.app.today()),
                 "imagen": facts.unverified(card.plain_text(image), sources_text, self.app.today())}
        return {k: v for k, v in found.items() if v}

    # --- imagen y carrusel --------------------------------------------------

    def _about(self, post: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
        return {"hoy": self.app.today().isoformat(), "post": post["text"],
                "tema": self.material(item, ONE_MATERIAL_CHARS)}

    def image(self, post: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
        """Otra imagen para el mismo post: otro diseño u otro titular."""
        payload = self._about(post, item)
        if (post.get("card") or {}).get("layout", card.LINK) != card.LINK:
            payload["imagen_anterior"] = post["card"]
        spec, problems = self.ask("imagen", self.prompts["image"], payload, card.SCHEMA, card.clean_spec)
        if problems:
            raise LLMError("la imagen de Claude no cumple las reglas: " + "; ".join(problems))
        return {"image": spec, "checks": self.check_facts(None, spec, [payload["tema"], post["text"]])}

    def carousel(self, post: Dict[str, Any], item: Dict[str, Any],
                 feedback: Optional[List[str]] = None) -> Dict[str, Any]:
        """El mismo post, contado en un carrusel. Con comentarios, rehace el que tenía."""
        payload = self._about(post, item)
        if (post.get("card") or {}).get("layout") == card.CAROUSEL:
            payload["carrusel_anterior"] = post["card"]
        if feedback:
            payload["comentarios"] = feedback
        spec, problems = self.ask("carrusel", self.prompts["carousel"], payload, card.CAROUSEL_SCHEMA, card.clean_carousel)
        if problems:
            raise LLMError("el carrusel de Claude no cumple las reglas: " + "; ".join(problems))
        return {"image": spec, "checks": self.check_facts(None, spec, [payload["tema"], post["text"]])}


def too_long(text: str) -> int:
    """Cuántos caracteres le sobran a un post para LinkedIn."""
    return max(0, len(text) - MAX_COMMENTARY)
