"""Dobles de Telegram, Claude Code, LinkedIn y las fuentes, para probar sin red."""

from __future__ import annotations

import json
import shutil
import sqlite3
import struct
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest import mock

from vla import linkedin, sources
from vla.app import App
from vla.bot import Bot
from vla.config import Config
from vla.http import HttpError, Response
from vla.telegram import TelegramError

CHAT = "42"
FEED_URL = "https://feeds.example.com/ai.xml"
OWN_URL = "https://github.com/miguelmartt/demo-agent"

POST_TEXT = (
    "Un agente que redacta tus posts y no publica nada sin tu visto bueno (eso es lo importante).\n\n"
    "Busca novedades en Hugging Face, GitHub y Hacker News, elige una y escribe el borrador con Claude. "
    "Te lo manda a Telegram y solo lo publica si pulsas el botón.\n\n"
    "→ Sin dependencias: librería estándar de Python.\n"
    "→ Sin puertos abiertos: long polling.\n\n"
    "¿Lo usarías para tu empresa o prefieres escribir cada post a mano?"
)


CARD = {
    "layout": "lista", "theme": "claro", "title": "Un agente que publica solo si tú quieres",
    "highlight": "solo si tú quieres", "body": "",
    "points": ["Busca novedades cada tres horas", "Redacta el post con Claude", "Publica cuando pulsas el botón"],
    "stat": {"value": "", "label": ""},
}
ALT_CARD = {
    "layout": "frase", "theme": "oscuro", "title": "Nada se publica sin tu visto bueno",
    "highlight": "tu visto bueno", "body": "Un agente de LinkedIn con freno de mano.",
    "points": [], "stat": {"value": "", "label": ""},
}
CAROUSEL = {
    "theme": "oscuro", "title": "Un agente con freno de mano", "highlight": "freno de mano",
    "slides": [
        {"title": "Busca", "body": "Recoge novedades cada tres horas de fuentes públicas."},
        {"title": "Redacta", "body": "Claude elige una y escribe el borrador con su imagen."},
        {"title": "Pregunta", "body": "Te lo manda a Telegram y espera a que decidas tú."},
    ],
    "closing": "Automatiza el trabajo, no la decisión.",
}
# Cabecera de un PNG de 1080 × 1350: lo único que mira el agente de la captura.
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1080, 1350) + b"resto"


_connect = sqlite3.connect


def _quick(*args: Any, **kwargs: Any) -> sqlite3.Connection:
    """Las bases de datos de los tests son de usar y tirar: no hace falta esperar al disco."""
    conn = _connect(*args, **kwargs)
    conn.execute("PRAGMA synchronous = OFF")
    return conn


mock.patch("sqlite3.connect", _quick).start()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def rss() -> bytes:
    fresh = format_datetime(now_utc() - timedelta(hours=5))
    old = format_datetime(now_utc() - timedelta(days=20))
    return f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel><title>Lab News</title>
<item><title>Nuevo modelo Lab-2</title><link>https://lab.example.com/lab-2</link><pubDate>{fresh}</pubDate>
<description>&lt;p&gt;Un modelo &lt;b&gt;más rápido&lt;/b&gt;.&lt;/p&gt;</description>
<media:content url="https://img.example.com/lab2.png" medium="image"/></item>
<item><title>Algo antiguo</title><link>https://lab.example.com/old</link><pubDate>{old}</pubDate></item>
</channel></rss>""".encode("utf-8")


PAGE = (b'<html><head><title>Demo</title><meta property="og:image" content="https://img.example.com/card.png">'
        b'<meta property="og:description" content="La descripcion de la pagina"></head>'
        b'<body><nav>Menu</nav><article><p>Texto del articulo.</p></article><script>var x=1;</script></body></html>')


def fake_get_json(method: str, url: str, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
    created = (now_utc() - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    if url == sources.HF_API:
        return [
            {"id": "acme/Acme-7B", "createdAt": created, "likes": 500, "downloads": 1234,
             "trendingScore": 400, "pipeline_tag": "text-generation", "tags": ["license:apache-2.0"]},
            {"id": "old/Old-Model", "createdAt": "2025-01-01T00:00:00Z", "likes": 9000, "trendingScore": 900},
        ]
    if url.endswith("/search/repositories"):
        return {"items": [
            {"full_name": "dev/fast-db", "owner": {"login": "dev"}, "html_url": "https://github.com/dev/fast-db",
             "description": "A fast embedded database in Rust", "stargazers_count": 1200, "created_at": created,
             "language": "Rust", "topics": ["database"]},
            {"full_name": "miguelmartt/demo-agent", "owner": {"login": "miguelmartt"},
             "html_url": OWN_URL, "description": "mío", "stargazers_count": 500, "created_at": created},
        ]}
    if url == sources.HN_API:
        return {"hits": [
            {"objectID": "1", "title": "Show HN: An open-source LLM router", "url": "https://router.example.com/",
             "points": 420, "num_comments": 90, "created_at": created},
            {"objectID": "2", "title": "Ask HN: anything", "url": None, "points": 900},
        ]}
    if "/users/miguelmartt/repos" in url:
        return [
            {"name": "demo-agent", "full_name": "miguelmartt/demo-agent", "html_url": OWN_URL,
             "description": "Agente de demostración", "stargazers_count": 3, "language": "Python",
             "created_at": created, "pushed_at": created},
            {"name": "miguelmartt", "full_name": "miguelmartt/miguelmartt", "html_url": "https://github.com/miguelmartt/miguelmartt"},
            {"name": "a-fork", "full_name": "miguelmartt/a-fork", "fork": True},
        ]
    if url.endswith("/releases"):
        return []
    raise AssertionError(f"URL inesperada: {url}")


def fake_fetch(url: str, max_bytes: int = 0, accept: str = "") -> Response:
    if url.startswith("https://img.example.com/"):
        return Response(200, {"content-type": "image/png"}, b"\x89PNG\r\n\x1a\nfake")
    if url == FEED_URL:
        return Response(200, {"content-type": "application/rss+xml"}, rss())
    return Response(200, {"content-type": "text/html; charset=utf-8"}, PAGE)


def fake_request(method: str, url: str, **kwargs: Any) -> Response:
    if url.endswith("/contents/README.es.md"):
        return Response(200, {"content-type": "text/plain"}, "# demo-agent\n\nQué hace, en castellano.".encode("utf-8"))
    return Response(200, {"content-type": "text/plain"}, b"# README\n\nWhat it does.")


class FakeTG:
    """Un chat de Telegram de mentira. Los botones viven en su mensaje, y se pueden cambiar o quitar."""

    def __init__(self) -> None:
        self.messages: List[tuple] = []
        self.keyboards: Dict[int, Any] = {}
        self.deleted: List[int] = []
        self.photos: List[tuple] = []
        self.documents: List[tuple] = []
        self.toasts: List[str] = []
        self.down = False

    def send(self, text, buttons=None):
        if self.down:
            raise TelegramError("Telegram no contesta")
        self.messages.append((text, buttons))
        self.keyboards[len(self.messages)] = buttons
        return len(self.messages)

    def send_photo(self, photo, caption=""):
        self.photos.append((photo, caption))
        return self.send(f"[imagen] {caption}")

    def send_document(self, content, filename, caption="", content_type="application/pdf"):
        self.documents.append((content, filename, caption))
        return self.send(f"[archivo] {filename} {caption}")

    def edit_buttons(self, message_id, buttons=None):
        if message_id in self.keyboards and not self.down:
            self.keyboards[message_id] = buttons

    def answer(self, callback_id, text=""):
        self.toasts.append(text)

    def delete(self, message_id):
        self.deleted.append(message_id)
        return True

    def set_commands(self, *args, **kwargs):
        pass

    def text(self) -> str:
        return "\n".join(m for m, _ in self.messages)

    def find(self, prefix: str) -> Optional[tuple]:
        """El botón visible más reciente que empieza así: (id del mensaje, dato)."""
        for message_id in sorted(self.keyboards, reverse=True):
            for row in self.keyboards[message_id] or []:
                for _, data in row:
                    if data.startswith(prefix):
                        return message_id, data
        return None

    def button(self, prefix: str) -> str:
        found = self.find(prefix)
        if not found:
            raise AssertionError(f"no hay botón {prefix}")
        return found[1]


class FakeClaude:
    """Elige el primer candidato y devuelve los textos e imágenes que le pongas (o POST_TEXT y CARD).

    A «Otra imagen» le contesta con las de `alt_images` (o ALT_CARD), y a «Carrusel», con CAROUSEL.
    """

    def __init__(self, texts: Optional[List[str]] = None, pick: Optional[str] = None,
                 images: Optional[List[Any]] = None, alt_images: Optional[List[Any]] = None) -> None:
        self.prompts: List[str] = []
        self.texts = list(texts or [])
        self.images = list(images or [])
        self.alt_images = list(alt_images or [])
        self.pick = pick

    def __call__(self, cmd, input, **kwargs):  # noqa: A002 - firma de subprocess.run
        self.prompts.append(input)
        payload = json.loads(input.split("\n\nTu respuesta anterior")[0])
        if "candidatos" not in payload:  # «Otra imagen» o «Carrusel»
            slides = '"slides"' in cmd[cmd.index("--json-schema") + 1]
            out = CAROUSEL if slides else self.alt_images.pop(0) if self.alt_images else ALT_CARD
            stdout = json.dumps({"subtype": "success", "is_error": False, "structured_output": out, "total_cost_usd": 0})
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        cands = payload["candidatos"]
        chosen = next((c for c in cands if self.pick and self.pick in c["titulo"]), cands[0])
        out = {"item_id": chosen["id"], "text": self.texts.pop(0) if self.texts else POST_TEXT,
               "hashtags": ["IA", "#Open Source", "Automatización"], "why": "Es útil para empresas",
               "image": self.images.pop(0) if self.images else CARD}
        stdout = json.dumps({"subtype": "success", "is_error": False, "structured_output": out, "total_cost_usd": 0})
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


class FakeLinkedIn:
    def __init__(self) -> None:
        self.calls: List[tuple] = []
        self.reject_article = False
        self.reject_media = False
        self.status = 0
        self.lost = 0            # posts que recibe y publica sin llegar a contestar
        self.offline = False
        self.duplicate_of = ""
        self.active = True
        self.expires_at: Optional[int] = None

    def __call__(self, method: str, url: str, **kwargs: Any) -> Response:
        self.calls.append((method, url, kwargs))
        if self.offline:
            raise HttpError(0, "sin conexión", url, sent=False)
        if self.status:
            raise HttpError(self.status, '{"message": "Acceso revocado"}', url)
        if url == linkedin.INTROSPECT_URL:
            info = {"active": self.active, "status": "active" if self.active else "revoked"}
            if self.expires_at:
                info["expires_at"] = self.expires_at
            return Response(200, {}, json.dumps(info).encode())
        if url == linkedin.DOCUMENTS_URL:
            return Response(200, {}, json.dumps({"value": {"uploadUrl": "https://www.linkedin.com/dms-uploads/up2",
                                                           "document": "urn:li:document:DOC1"}}).encode())
        if url == linkedin.TOKEN_URL:
            return Response(200, {}, json.dumps({"access_token": "AQ" + "x" * 60, "expires_in": 5184000,
                                                 "scope": "openid,profile,w_member_social"}).encode())
        if url == linkedin.USERINFO_URL:
            return Response(200, {}, b'{"sub": "abc123", "name": "Miguel"}')
        if url == linkedin.IMAGES_URL:
            return Response(200, {}, json.dumps({"value": {"uploadUrl": "https://www.linkedin.com/dms-uploads/up1",
                                                           "image": "urn:li:image:IMG1"}}).encode())
        if url.startswith("https://www.linkedin.com/dms-uploads/"):
            return Response(201, {}, b"")
        if url == linkedin.POSTS_URL:
            content = kwargs["json_body"].get("content") or {}
            if self.duplicate_of:
                raise HttpError(422, json.dumps({"message": f"Content is a duplicate of {self.duplicate_of}"}), url)
            if self.lost:
                self.lost -= 1
                raise HttpError(0, "se ha agotado el tiempo de espera", url, sent=True)
            if self.reject_media and "media" in content:
                raise HttpError(400, '{"message": "Invalid media"}', url)
            if self.reject_article and "article" in content:
                raise HttpError(400, '{"message": "Invalid thumbnail"}', url)
            return Response(201, {"x-restli-id": "urn:li:share:777"}, b"")
        raise AssertionError(f"URL inesperada: {url}")

    def posts(self) -> List[Dict[str, Any]]:
        return [kw["json_body"] for m, url, kw in self.calls if url == linkedin.POSTS_URL]


class FakeRenderer:
    """Chromium de mentira: guarda la página y devuelve un PNG o un PDF (o falla si `fail`)."""

    def __init__(self) -> None:
        self.pages: List[str] = []
        self.fail = False

    def __call__(self, page: str) -> bytes:
        self.pages.append(page)
        if self.fail:
            raise RuntimeError("Chromium se ha caído")
        return FAKE_PNG + str(len(self.pages)).encode()

    def pdf(self, page: str) -> bytes:
        self(page)
        return b"%PDF-1.7 " + b"/Type /Page " * page.count('<div class="card">')


def make_app(owners: str = "miguelmartt", **overrides: str) -> App:
    state = tempfile.mkdtemp(prefix="vla-test-")
    env = {
        "VLA_STATE_DIR": state,
        "VLA_TELEGRAM_TOKEN": "",
        "VLA_TELEGRAM_CHAT_ID": CHAT,
        "VLA_LINKEDIN_CLIENT_ID": "client-id",
        "VLA_LINKEDIN_CLIENT_SECRET": "client-secret-value",
        "VLA_LINKEDIN_REDIRECT_URI": "https://verticedev.es/linkedin/callback",
        "VLA_OWNER": "Miguel",
        "VLA_ABOUT": "Desarrollador",
        "VLA_GITHUB_OWNERS": owners,
        "VLA_FEEDS": FEED_URL,
        "VLA_CHROMIUM": sys.executable,  # algo que existe: así no lo busca por todo el PATH
        **overrides,
    }
    app = App(Config.from_env(env))
    app.tg = FakeTG()  # type: ignore[assignment]
    app.llm.runner = FakeClaude()
    app.li.request = FakeLinkedIn()
    app.get_json = fake_get_json
    app.fetch = fake_fetch
    app.request = fake_request
    if app.cfg.images:
        app.chromium = "/usr/bin/chromium-de-prueba"
        app.render_png = FakeRenderer()
        app.render_pdf = app.render_png.pdf
    app._state = state  # type: ignore[attr-defined]
    return app


def cleanup(app: App) -> None:
    app.db.conn().close()
    shutil.rmtree(app._state, ignore_errors=True)  # type: ignore[attr-defined]


def connect(app: App, days: int = 60) -> None:
    app.db.set_meta("li_token", {"access_token": "AQ" + "t" * 60,
                                 "expires_at": (app.now() + timedelta(days=days)).isoformat()})
    app.db.set_meta("li_profile", {"sub": "abc123", "name": "Miguel"})


def make_older(app: App, pid: int, hours: float) -> None:
    """Como si el post se hubiera preparado hace esas horas."""
    created = (app.now() - timedelta(hours=hours)).isoformat()
    app.db.execute("UPDATE posts SET created = ?, updated = ? WHERE id = ?", (created, created, pid))


def bot_for(app: App) -> Bot:
    return Bot(app)


def click(bot: Bot, data: str, user: str = CHAT, message_id: Optional[int] = None) -> None:
    """Pulsa un botón: `data` es lo que lleva, o cómo empieza el más reciente que se ve («publish:»)."""
    if data.endswith(":"):
        found = bot.tg.find(data)
        if not found:
            raise AssertionError(f"no hay botón {data}")
        message_id, data = found
    if message_id is None:
        message_id = next((mid for mid, rows in bot.tg.keyboards.items()
                           if any(d == data for row in rows or [] for _, d in row)), 1)
    bot.handle({"update_id": 1, "callback_query": {
        "id": "cb", "data": data, "from": {"id": int(user)},
        "message": {"message_id": message_id, "chat": {"id": int(user), "type": "private"}}}})


def say(bot: Bot, text: str, user: str = CHAT, chat: Optional[str] = None, message_id: int = 9,
        reply_to: Optional[int] = None) -> None:
    message = {"message_id": message_id, "text": text, "from": {"id": int(user)},
               "chat": {"id": int(chat or user), "type": "private"}}
    if reply_to:
        message["reply_to_message"] = {"message_id": reply_to}
    bot.handle({"update_id": 2, "message": message})


def drain(app: App) -> None:
    while not app.tasks.empty():
        name, fn, args = app.tasks.get()
        app.run_task(name, fn, *args)
