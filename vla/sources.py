"""De dónde salen los temas: modelos de Hugging Face, repos en auge de GitHub, Hacker News, los blogs de
los laboratorios de IA, las versiones de los repos que sigues, tus propios repos y tu blog, y lo que
pides tú: un enlace o una idea.

Todo lo que llega de fuera es contenido no fiable: se guarda como datos, se recorta y nunca se
ejecuta. Las URL que no son de una API conocida se piden con `http.fetch_public` (solo hosts
públicos). Cada función recibe cómo pedir las cosas (`get`, `fetch`) para probarla sin red.

Cada tema lleva una puntuación de 0 a 1 que solo sirve para ordenar dentro de su tipo:
la tendencia en Hugging Face, las estrellas al día en GitHub o los puntos en Hacker News.
"""

from __future__ import annotations

import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from xml.parsers import expat

from . import http
from .util import fingerprint, fmt_num, parse_date, shorten

KIND_LABEL = {
    "model": "Modelo de IA",
    "ai": "Novedad de IA",
    "repo": "Repo en auge",
    "release": "Versión nueva",
    "news": "Noticia tech",
    "own": "Repo propio",
    "article": "Artículo tuyo",
    "link": "Enlace tuyo",
    "idea": "Idea tuya",
}
KIND_PLURAL = {
    "model": "modelos de IA",
    "ai": "novedades de IA",
    "repo": "repos en auge",
    "release": "versiones nuevas",
    "news": "noticias",
    "own": "repos tuyos",
    "article": "artículos tuyos",
}
# Tipos de fuera, en el orden en que se reparten los huecos de la lista corta.
OUTSIDE_KINDS = ("model", "ai", "repo", "release", "news")
OWN_KINDS = ("own", "article")

GITHUB_API = "https://api.github.com"
HF_API = "https://huggingface.co/api/models"
HN_API = "https://hn.algolia.com/api/v1/search_by_date"
FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"

Item = Dict[str, Any]
GetJson = Callable[..., Any]
Fetch = Callable[..., http.Response]


# Lo que es de IA o de desarrollo pesa más al ordenar: la portada de Hacker News y las estrellas
# de GitHub también suben por cosas que no le interesan a quien te sigue en LinkedIn.
TECH_RE = re.compile(
    r"\b(ai|ia|llms?|gpt|agents?|agentic|mcp|rag|models?|ml|machine learning|deep learning|neural|transformers?|"
    r"inference|open[- ]?source|github|python|rust|typescript|javascript|golang|linux|kubernetes|docker|"
    r"databases?|postgres(?:ql)?|sqlite|apis?|sdks?|cli|devtools|frameworks?|compilers?|security|"
    r"vulnerabilit(?:y|ies)|backdoors?|exploits?|cve|claude|anthropic|openai|gemini|deepmind|mistral|llama|"
    r"qwen|deepseek|hugging ?face|copilot|cursor|vs ?code|automation|self-hosted|programming|developers?)\b",
    re.I,
)
TECH_BOOST = 1.5
RELEASE_CHARS = 3000  # las notas de una versión son el mejor material para contarla
OFF_TOPIC = 0.4  # en Hacker News, lo que no es tech casi nunca es material de LinkedIn


def is_tech(text: str) -> bool:
    return bool(TECH_RE.search(text or ""))


def github_headers(token: str = "") -> Dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def public_label(item: Item) -> str:
    """El tema, dicho para quien ve la imagen en LinkedIn."""
    if item["kind"] == "own":
        return "Versión nueva" if "@" in item["key"] else "Código abierto"
    return {"article": "En el blog", "link": "Lectura", "idea": "Apunte"}.get(item["kind"]) or KIND_LABEL[item["kind"]]


def clean_url(url: str) -> str:
    """URL comparable: sin fragmento, sin parámetros utm_ y sin barra final."""
    parts = urllib.parse.urlsplit(url.strip())
    query = urllib.parse.urlencode(
        [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if not k.startswith("utm_")]
    )
    path = parts.path.rstrip("/") if parts.path not in ("", "/") else ""
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def absolute_url(url: Optional[str], base: str = "") -> str:
    """La URL completa, o "" si falta o está mal escrita: un enlace roto en una página ajena no para lo demás."""
    try:
        full = urllib.parse.urljoin(base, url.strip()) if url else ""
        urllib.parse.urlsplit(full)
        return full
    except ValueError:
        return ""


def _age_days(created: Optional[datetime], now: datetime) -> float:
    if not created:
        return 30.0
    return max(0.5, (now - created).total_seconds() / 86400)


# --- Hugging Face -------------------------------------------------------------

def huggingface(now: datetime, min_likes: int, max_age_days: int = 21, get: GetJson = http.request_json) -> List[Item]:
    """Modelos en tendencia publicados hace poco y con un mínimo de likes."""
    models = get("GET", HF_API, params={"sort": "trendingScore", "limit": 50}) or []
    items: List[Item] = []
    for m in models:
        model_id = m.get("id") or m.get("modelId")
        created = parse_date(m.get("createdAt"))
        likes = int(m.get("likes") or 0)
        if not model_id or not created or likes < min_likes or now - created > timedelta(days=max_age_days):
            continue
        tags = m.get("tags") or []
        license_ = next((t.split(":", 1)[1] for t in tags if isinstance(t, str) and t.startswith("license:")), None)
        trending = float(m.get("trendingScore") or 0)
        items.append({
            "key": f"hf:{model_id.lower()}",
            "kind": "model",
            "source": "Hugging Face",
            "title": model_id,
            "url": f"https://huggingface.co/{model_id}",
            "summary": " · ".join(p for p in (m.get("pipeline_tag"), f"licencia {license_}" if license_ else None) if p),
            "metrics": {"likes": likes, "downloads": int(m.get("downloads") or 0), "trending": trending,
                        "pipeline": m.get("pipeline_tag"), "license": license_},
            "score": round(trending / 800, 3),
            "published": created.isoformat(),
        })
    return items


# --- GitHub -------------------------------------------------------------------

def github_trending(now: datetime, min_stars: int, exclude_owners: Sequence[str] = (), token: str = "",
                    max_age_days: int = 10, get: GetJson = http.request_json) -> List[Item]:
    """Repos creados en los últimos días que ya acumulan estrellas; puntúa las estrellas al día."""
    since = (now - timedelta(days=max_age_days)).date().isoformat()
    data = get("GET", f"{GITHUB_API}/search/repositories",
               params={"q": f"created:>{since} stars:>{min_stars}", "sort": "stars", "order": "desc", "per_page": 30},
               headers=github_headers(token)) or {}
    skip = {o.lower() for o in exclude_owners}
    items: List[Item] = []
    for repo in data.get("items") or []:
        full = repo.get("full_name") or ""
        owner = (repo.get("owner") or {}).get("login") or full.split("/")[0]
        if not full or repo.get("fork") or repo.get("archived") or owner.lower() in skip:
            continue
        created = parse_date(repo.get("created_at"))
        stars = int(repo.get("stargazers_count") or 0)
        per_day = stars / _age_days(created, now)
        if not repo.get("description"):
            continue  # sin descripción no hay de qué escribir (y suele ser relleno)
        topical = is_tech(" ".join([full, repo.get("description") or "", " ".join(repo.get("topics") or [])]))
        items.append({
            "key": f"gh:{full.lower()}",
            "kind": "repo",
            "source": "GitHub",
            "title": full,
            "url": clean_url(repo.get("html_url") or f"https://github.com/{full}"),
            "summary": shorten(repo.get("description"), 300),
            "metrics": {"stars": stars, "stars_per_day": round(per_day), "language": repo.get("language"),
                        "topics": (repo.get("topics") or [])[:6],
                        "license": (repo.get("license") or {}).get("spdx_id")},
            "score": round(per_day / 400 * (TECH_BOOST if topical else 1), 3),
            "published": created.isoformat() if created else None,
        })
    return items


def _releases(full: str, token: str, now: datetime, days: int, get: GetJson) -> List[Dict[str, Any]]:
    """Las versiones estables de un repo en los últimos `days` días, de la más nueva a la más antigua."""
    found = []
    for rel in get("GET", f"{GITHUB_API}/repos/{full}/releases", params={"per_page": 10},
                   headers=github_headers(token)) or []:
        published = parse_date(rel.get("published_at"))
        if rel.get("draft") or rel.get("prerelease") or not published or now - published > timedelta(days=days):
            continue
        tag = rel.get("tag_name") or ""
        name = " ".join(str(rel.get("name") or tag).split())
        found.append({
            "tag": tag, "published": published, "summary": shorten(rel.get("body"), RELEASE_CHARS),
            # «repo v1.2.0», sin repetir el nombre cuando el título de la versión ya lo trae
            "title": name if full.split("/")[-1].lower() in name.lower() else f"{full} {name}".strip(),
            "url": clean_url(rel.get("html_url") or f"https://github.com/{full}/releases/tag/{tag}"),
        })
    return sorted(found, key=lambda r: r["published"], reverse=True)


def own_repos(owners: Sequence[str], token: str = "", exclude: Sequence[str] = (), now: Optional[datetime] = None,
              release_days: int = 30, get: GetJson = http.request_json) -> List[Item]:
    """Tus repos públicos (sin forks, archivados ni el del perfil) y la última versión de cada uno, si es reciente."""
    skip = {e.lower() for e in exclude}
    now = now or datetime.now(timezone.utc)
    items: List[Item] = []
    for owner in owners:
        repos = get("GET", f"{GITHUB_API}/users/{urllib.parse.quote(owner)}/repos",
                    params={"type": "owner", "sort": "pushed", "per_page": 100}, headers=github_headers(token)) or []
        for repo in repos:
            name = repo.get("name") or ""
            full = repo.get("full_name") or f"{owner}/{name}"
            if (not name or repo.get("fork") or repo.get("archived") or repo.get("private")
                    or name.lower() == owner.lower() or name.lower() in skip or full.lower() in skip):
                continue
            metrics = {"stars": int(repo.get("stargazers_count") or 0), "language": repo.get("language"),
                       "topics": (repo.get("topics") or [])[:6],
                       "license": (repo.get("license") or {}).get("spdx_id")}
            items.append({
                "key": f"own:{full.lower()}",
                "kind": "own",
                "source": "GitHub (tuyo)",
                "title": full,
                "url": clean_url(repo.get("html_url") or f"https://github.com/{full}"),
                "summary": shorten(repo.get("description"), 300),
                "metrics": metrics,
                "score": 0.9,
                "published": repo.get("created_at"),
            })
            pushed = parse_date(repo.get("pushed_at"))
            if pushed and now - pushed > timedelta(days=release_days):
                continue  # sin cambios recientes no puede haber una versión nueva
            for rel in _releases(full, token, now, release_days, get)[:1]:
                items.append({
                    "key": f"own:{full.lower()}@{rel['tag']}",
                    "kind": "own",
                    "source": "GitHub (tuyo)",
                    "title": rel["title"],
                    "url": rel["url"],
                    "summary": rel["summary"],
                    "metrics": {**metrics, "tag": rel["tag"]},
                    "score": 1.0,
                    "published": rel["published"].isoformat(),
                })
    return items


def watched_releases(repos: Sequence[str], now: datetime, token: str = "", days: int = 5,
                     get: GetJson = http.request_json) -> List[Item]:
    """Versiones nuevas de los repos de otros que sigues. Las de parche (1.2.3) no son noticia."""
    items: List[Item] = []
    for full in repos:
        for rel in _releases(full, token, now, days, get):
            numbers = re.search(r"\d+(?:\.\d+)?(?:\.(\d+))?", rel["tag"])
            if not numbers or int(numbers.group(1) or 0):  # sin número es una etiqueta que se mueve («stable»)
                continue
            items.append({
                "key": f"release:{full.lower()}@{rel['tag']}",
                "kind": "release",
                "source": "GitHub",
                "title": rel["title"],
                "url": rel["url"],
                "summary": rel["summary"],
                "metrics": {"tag": rel["tag"]},
                "score": 0.8,
                "published": rel["published"].isoformat(),
            })
            break
    return items


# --- Hacker News --------------------------------------------------------------

def hackernews(now: datetime, min_points: int, hours: int = 48, get: GetJson = http.request_json) -> List[Item]:
    """Historias de las últimas horas con muchos puntos (portada de Hacker News)."""
    since = int((now - timedelta(hours=hours)).timestamp())
    data = get("GET", HN_API, params={"tags": "story", "hitsPerPage": 50,
                                      "numericFilters": f"points>={min_points},created_at_i>={since}"}) or {}
    items: List[Item] = []
    for hit in data.get("hits") or []:
        url, title, story_id = absolute_url(hit.get("url")), hit.get("title"), hit.get("objectID")
        if not title or not story_id or not url.startswith(("http://", "https://")):
            continue
        points = int(hit.get("points") or 0)
        items.append({
            "key": f"hn:{story_id}",
            "kind": "news",
            "source": "Hacker News",
            "title": shorten(title, 200),
            "url": clean_url(url),
            "summary": "",
            "metrics": {"points": points, "comments": int(hit.get("num_comments") or 0),
                        "hn_url": f"https://news.ycombinator.com/item?id={story_id}"},
            "score": round(points / 700 * (TECH_BOOST if is_tech(title) else OFF_TOPIC), 3),
            "published": hit.get("created_at"),
        })
    return items


# --- Feeds RSS y Atom ---------------------------------------------------------

def _text(el: Optional[ET.Element]) -> str:
    return "".join(el.itertext()).strip() if el is not None else ""


def _refuse_entities(raw: bytes) -> None:
    """Un feed con entidades propias no se lee: es la forma de hacer que unos pocos bytes ocupen gigas. Lo dice
    el propio analizador de XML, antes de usarlas y sea cual sea la codificación."""
    def declared(*_: Any) -> None:
        raise ValueError("el feed define entidades XML propias")

    parser = expat.ParserCreate()
    parser.EntityDeclHandler = declared
    try:
        parser.Parse(raw, True)
    except expat.ExpatError:
        pass  # cortado por tamaño o mal escrito: hasta ahí, no define ninguna


def _feed_root(raw: bytes) -> ET.Element:
    """El árbol del feed. Uno cortado por tamaño vale hasta donde llegue."""
    _refuse_entities(raw)
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        parser = ET.XMLPullParser(events=("start",))
        parser.feed(raw)
        try:
            _, root = next(parser.read_events())
        except (StopIteration, ET.ParseError):
            root = None
        if root is None or (root.find(".//item") is None and root.find(".//{*}entry") is None):
            raise
        return root


def parse_feed(raw: bytes) -> Tuple[str, List[Dict[str, Any]]]:
    """Título del feed y sus entradas (RSS 2.0 o Atom): título, enlace, fecha, resumen e imagen."""
    root = _feed_root(raw)
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    channel = root.find("channel")
    channel = channel if channel is not None else root
    entries = list(root.iter("item")) or list(root.iter("entry"))
    out: List[Dict[str, Any]] = []
    for entry in entries:
        link = ""
        for link_el in entry.findall("link"):
            if link_el.get("href") and link_el.get("rel", "alternate") == "alternate":
                link = link_el.get("href", "")
                break
            if (link_el.text or "").strip():
                link = link_el.text.strip()  # type: ignore[union-attr]
                break
        date = next((_text(entry.find(t)) for t in ("pubDate", "published", "updated", "date")
                     if _text(entry.find(t))), "")
        summary = next((_text(entry.find(t)) for t in ("description", "summary", "content", "encoded")
                        if _text(entry.find(t))), "")
        image = None
        for tag in ("content", "thumbnail", "enclosure"):
            for media in entry.findall(tag):
                url = media.get("url")
                kind = media.get("type") or media.get("medium") or ("image" if tag == "thumbnail" else "")
                if url and kind.startswith("image"):
                    image = url
                    break
            if image:
                break
        out.append({"title": _text(entry.find("title")), "link": link, "date": date,
                    "summary": html_to_text(summary), "image": image})
    return _text(channel.find("title")), out


def feed(url: str, now: datetime, days: int = 4, kind: str = "ai", fetch: Fetch = http.fetch_public) -> List[Item]:
    """Entradas recientes de un feed: el blog de un laboratorio de IA, un medio («news») o el tuyo («article»)."""
    resp = fetch(url, max_bytes=3_000_000, accept=FEED_ACCEPT)
    channel, entries = parse_feed(resp.body)
    source = shorten(channel, 60) or urllib.parse.urlsplit(url).netloc
    items: List[Item] = []
    for entry in entries:
        published = parse_date(entry["date"])
        link = absolute_url(entry["link"], url)
        if not entry["title"] or not link.startswith("https://") or not published:
            continue
        age = now - published
        if age > timedelta(days=days):
            continue
        score = 0.75 if age <= timedelta(days=2) else 0.55
        if kind == "news":
            score = round(score * (1 if is_tech(entry["title"] + " " + entry["summary"]) else OFF_TOPIC), 3)
        items.append({
            "key": f"feed:{clean_url(link)}",
            "kind": kind,
            "source": source,
            "title": shorten(entry["title"], 200),
            "url": clean_url(link),
            "summary": shorten(entry["summary"], 500),
            "image": entry["image"],
            "metrics": {"feed": source},
            "score": score,
            "published": published.isoformat(),
        })
    return items


# --- Páginas ------------------------------------------------------------------

class _PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "aside", "template", "button"}
    INLINE = {"a", "abbr", "b", "cite", "code", "em", "font", "i", "kbd", "mark", "q", "s", "small", "span", "strong",
              "sub", "sup", "time", "u", "var", "wbr"}  # van a mitad de frase
    REAL_TEXT = 500  # caracteres a partir de los que una zona es el contenido de la página

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: Dict[str, str] = {}
        self.title = ""
        self._in_title = False
        self._skip = 0
        self._closed = False  # lo último ha sido cerrar una etiqueta
        self._depth = {"article": 0, "main": 0}
        self.chunks: Dict[str, List[str]] = {"article": [], "main": [], "body": []}

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "meta":
            a = dict(attrs)
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"] or ""
            return
        self.gap(tag, self._closed)
        if tag == "title" and not self._skip:  # el de un icono SVG no es el de la página
            self._in_title = True
        if tag in self.SKIP:
            self._skip += 1
        if tag in self._depth:
            self._depth[tag] += 1

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "meta":
            self.handle_starttag(tag, attrs)
        self.gap(tag)

    def handle_endtag(self, tag: str) -> None:
        self.gap(tag)
        self._closed = True
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag in self._depth and self._depth[tag]:
            self._depth[tag] -= 1

    def handle_data(self, data: str) -> None:
        self._closed = False
        if self._in_title:
            self.title += data
            return
        if self._skip:
            return
        for zone_name in ("body", *(name for name, depth in self._depth.items() if depth)):
            self.chunks[zone_name].append(data)

    def gap(self, tag: str, closed: bool = False) -> None:
        """Separa los bloques y las etiquetas seguidas («<b>3</b><i>días</i>»). A mitad de frase, no toca nada."""
        if (closed or tag not in self.INLINE) and not self._in_title:
            self.handle_data(" ")

    def text(self, *zones: str) -> str:
        """Lo que se lee en la primera de esas zonas que tenga contenido: en algunas webs, los <article> son solo
        las tarjetas de «artículos relacionados»."""
        found = [" ".join("".join(self.chunks[zone_name]).split()) for zone_name in zones]
        return next((text for text in found if len(text) >= self.REAL_TEXT), next(filter(None, found), ""))


def html_to_text(fragment: str) -> str:
    parser = _PageParser()
    try:
        parser.feed(fragment)
        parser.close()
    except Exception:  # HTML roto: mejor sin resumen que sin tema
        return ""
    return shorten(parser.text("body"), 5000)


def page_meta(html_text: str, base_url: str = "", limit: int = 5000) -> Dict[str, str]:
    """Título, descripción, imagen (og:image) y texto principal de una página."""
    parser = _PageParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    meta = parser.meta
    image = meta.get("og:image") or meta.get("twitter:image") or ""
    return {
        "title": shorten(meta.get("og:title") or parser.title, 200),
        "description": shorten(meta.get("og:description") or meta.get("description"), 400),
        "image": absolute_url(image, base_url),
        "text": shorten(parser.text("article", "main", "body"), limit),
    }


def _decode(resp: http.Response) -> str:
    m = re.search(r"charset=([\w-]+)", resp.headers.get("content-type", ""), re.I)
    try:
        return resp.body.decode(m.group(1) if m else "utf-8", errors="replace")
    except LookupError:
        return resp.body.decode("utf-8", errors="replace")


def read_page(url: str, limit: int = 5000, fetch: Fetch = http.fetch_public) -> Dict[str, str]:
    """`page_meta` de una URL. Lanza HttpError si no se puede leer o si no es una página (un PDF, un vídeo…)."""
    resp = fetch(url, max_bytes=1_500_000, accept="text/html, application/xhtml+xml;q=0.9, text/plain;q=0.5")
    kind = resp.headers.get("content-type", "text/html").split(";")[0].strip().lower()
    if kind not in ("text/html", "application/xhtml+xml", "text/plain", "text/markdown"):
        raise http.HttpError(resp.status, f"no es una página web ({kind})", url)
    return page_meta(_decode(resp), url, limit)


def details(item: Item, token: str = "", limit: int = 6000, fetch: Fetch = http.fetch_public,
            request: Callable[..., http.Response] = http.request) -> Dict[str, str]:
    """Material para redactar: el texto de la página o el README, su descripción y su imagen."""
    url = item["url"]
    out = {"text": "", "description": "", "image": item.get("image") or ""}
    try:
        page = read_page(url, limit, fetch)
        out.update(text=page["text"], description=page["description"], image=out["image"] or page["image"])
    except http.HttpError:
        pass

    def raw(api_url: str, headers: Optional[Dict[str, str]] = None) -> str:
        try:
            return _decode(request("GET", api_url, headers=headers, timeout=20, retries=1,
                                   max_bytes=400_000, truncate=True))
        except http.HttpError:
            return ""

    readme = ""
    gh = re.match(r"https://github\.com/([\w.-]+/[\w.-]+)(?:/releases/|/?$)", url)
    hf = re.match(r"https://huggingface\.co/([\w.-]+/[\w.-]+)$", url)
    if gh:
        headers = {**github_headers(token), "Accept": "application/vnd.github.raw"}
        if item["kind"] == "own":  # tus repos tienen README en castellano: mejor material para el post
            readme = raw(f"{GITHUB_API}/repos/{gh.group(1)}/contents/README.es.md", headers)
        readme = readme or raw(f"{GITHUB_API}/repos/{gh.group(1)}/readme", headers)
    elif hf:
        readme = raw(f"https://huggingface.co/{hf.group(1)}/raw/main/README.md")
        readme = re.sub(r"\A---\n.*?\n---\n", "", readme, flags=re.S)  # metadatos YAML de la ficha
    if readme.strip():
        if item["kind"] in ("own", "release") and "@" in item["key"] and item.get("summary"):
            readme = f"Notas de la versión: {item['summary']}\n\nREADME:\n{readme}"
        out["text"] = readme.strip()[:limit]
    return out


def link_item(url: str, fetch: Fetch = http.fetch_public) -> Item:
    """Un enlace que has pegado tú, con el título de su página. Si no se puede leer, lanza HttpError."""
    clean = clean_url(absolute_url(url))
    host = urllib.parse.urlsplit(clean).netloc
    page = read_page(clean, fetch=fetch)
    return {"key": f"link:{clean}", "kind": "link", "source": host.removeprefix("www."), "title": page["title"] or clean,
            "url": clean, "summary": page["description"], "image": page["image"] or None, "metrics": {}, "score": 1.0}


def idea_item(text: str) -> Item:
    """Una idea tuya, sin enlace: el material es lo que has escrito."""
    first = next((line for line in text.split("\n") if line.strip()), text)
    return {"key": f"idea:{fingerprint(text)}", "kind": "idea", "source": "Idea tuya", "title": shorten(first, 120),
            "url": "", "summary": "", "note": text, "metrics": {}, "score": 1.0}


def metrics_line(item: Item) -> str:
    m = item.get("metrics") or {}
    kind = item["kind"]
    if kind == "model":
        parts = [f"{fmt_num(m.get('likes') or 0)} likes", f"{fmt_num(m.get('downloads') or 0)} descargas",
                 m.get("pipeline")]
    elif kind in ("repo", "own"):
        parts = [f"★ {fmt_num(m.get('stars') or 0)}",
                 f"{fmt_num(m['stars_per_day'])} estrellas al día" if m.get("stars_per_day") else None,
                 m.get("language"), m.get("tag")]
    elif kind == "news" and "points" in m:
        parts = [f"{fmt_num(m.get('points') or 0)} puntos y {fmt_num(m.get('comments') or 0)} comentarios en Hacker News"]
    elif kind == "release":
        parts = [m.get("tag")]
    else:
        parts = [item.get("source")]
    return " · ".join(str(p) for p in parts if p)
