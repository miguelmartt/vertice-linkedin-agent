"""El agente: recoger novedades, preparar borradores, enseñártelos en Telegram y llevar la cuenta de todo.

Lo que hace Claude está en `writer` y lo que va a LinkedIn, en `publisher`. Lo que tarda (Claude, Chromium,
LinkedIn y las fuentes) lo hace un único hilo de trabajo, de uno en uno; el bot contesta al momento.
"""

from __future__ import annotations

import logging
import queue
import re
import secrets
import threading
import urllib.parse
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import __version__, buttons, card, http, scheduler, slots, sources
from .buttons import post_version
from .config import Config
from .db import BY_HAND, CLOSED, DB, EDITABLE, times_by_hand
from .linkedin import IMAGE_TYPES, LinkedIn, LinkedInError, parse_callback, post_url
from .llm import LLM
from .publisher import Publisher
from .sources import KIND_LABEL, KIND_PLURAL
from .telegram import Telegram, TelegramError, esc
from .util import now as tz_now, parse_date, shorten
from .writer import FRESH_DAYS, OWN_FRESH_DAYS, PER_KIND, SAME_REPO_DAYS, Writer, compose, first_line

log = logging.getLogger("vla")

RETIRE_DAYS = 30          # después de un mes sin usarse, un tema de fuera deja de ser candidato
AUTH_TTL = timedelta(minutes=30)
TOKEN_WARNINGS = (7, 2)   # días antes de que caduque el permiso de LinkedIn
SOURCE_ALERT_AFTER = 3    # recogidas seguidas fallando antes de avisar
CARD_DAYS = 60            # las imágenes de posts cerrados se borran a los dos meses
MAX_THUMBNAIL = 5_000_000
RECENT_DRAFT = timedelta(hours=12)    # un borrador que has tocado hace menos no caduca en el turno siguiente
REMIND_AFTER = timedelta(hours=20)
RESEND_EVERY = timedelta(minutes=10)  # lo que no te ha llegado por Telegram se vuelve a mandar
STOP_WAIT = 20            # segundos para acabar lo que haya entre manos al parar
OPEN = ("review", "scheduled", "publishing", "failed", "unconfirmed")  # posts que siguen vivos
JOBS = {"collect": "la búsqueda de cada pocas horas", "draft": "el borrador del día", "daily": "el repaso diario"}


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = DB(cfg.db_path)
        self.db.init()
        self.tg = Telegram(cfg.telegram_token, cfg.telegram_chat_id, dry_run=not cfg.telegram_token)
        self.llm = LLM(cfg.claude_bin, cfg.sandbox_dir, self.db, cfg.timezone,
                       cfg.llm_max_calls_per_day, cfg.llm_timeout)
        self.li = LinkedIn(cfg.linkedin_client_id, cfg.linkedin_client_secret, cfg.linkedin_redirect_uri,
                           cfg.linkedin_version)
        self.writer = Writer(self)
        self.publisher = Publisher(self)
        # Cómo se piden las cosas de fuera (los tests las sustituyen por dobles).
        self.get_json: Callable[..., Any] = http.request_json
        self.fetch: Callable[..., http.Response] = http.fetch_public
        self.request: Callable[..., http.Response] = http.request
        self.chromium = card.find_chromium(cfg.chromium) if cfg.images else None
        self.render_png: Callable[[str], bytes] = lambda page: card.render(page, self.chromium or "")
        self.render_pdf: Callable[[str], bytes] = lambda page: card.render_pdf(page, self.chromium or "")
        self.tasks: "queue.Queue[Tuple[str, Callable[..., Any], tuple]]" = queue.Queue()
        self.pending: Set[Tuple[str, tuple]] = set()  # lo que está en la cola o haciéndose
        self.lock = threading.Lock()
        self.unfinished: Dict[str, Optional[datetime]] = {}  # trabajos programados sin acabar: su turno anterior
        self.stop = threading.Event()
        self.busy: Optional[str] = None
        self.resent = self.now()

    # --- utilidades ---------------------------------------------------------

    def now(self) -> datetime:
        return tz_now(self.cfg.timezone)

    def today(self) -> date:
        return self.now().date()

    def fresh_since(self) -> str:
        """Desde cuándo vale un tema como novedad."""
        return (self.now() - timedelta(days=FRESH_DAYS)).isoformat()

    @property
    def images_on(self) -> bool:
        return bool(self.cfg.images and self.chromium)

    def tell(self, text: str, keys: Optional[buttons.Rows] = None) -> Optional[int]:
        """Te lo dice por Telegram. Si Telegram no contesta, queda en el registro y el trabajo sigue."""
        try:
            return self.tg.send(text, keys)
        except TelegramError as exc:
            log.warning("No he podido avisarte por Telegram: %s", http.redact(str(exc))[:200])
            return None

    def enqueue(self, name: str, fn: Callable[..., Any], *args: Any, again: bool = False) -> bool:
        """Pone un trabajo en la cola. False si ese mismo ya está esperando o haciéndose. Con `again` entra
        igual: es para lo que se protege de otra manera y no se puede perder."""
        key = (name, args)
        with self.lock:
            if key in self.pending and not again:
                return False
            self.pending.add(key)
        log.info("En cola: %s", name)
        self.tasks.put((name, fn, args))
        return True

    def doing(self, name: str, *args: Any) -> bool:
        """Si ese trabajo está en la cola o haciéndose."""
        with self.lock:
            return (name, args) in self.pending

    def run_task(self, name: str, fn: Callable[..., Any], *args: Any) -> None:
        self.busy = name
        cut = False
        try:
            fn(*args)
        except Exception as exc:  # el servicio no se cae por un trabajo
            error = http.redact(str(exc))
            cut = self.stop.is_set()  # al parar, lo que se corta a medias no es un fallo: ver save_unfinished()
            if cut:
                log.info("Parada a medias de %s (%s)", name, error[:200])
            else:
                log.exception("Error en %s", name)
                self.db.log_event(self.now(), "error", {"task": name, "error": error[:500]})
                self.tell(f"⚠️ No he podido con <b>{esc(name)}</b>: {esc(error[:800])}")
        finally:
            self.busy = None
            if not cut:
                with self.lock:
                    self.pending.discard((name, args))

    def worker_loop(self) -> None:
        while not self.stop.is_set():
            try:
                name, fn, args = self.tasks.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.run_task(name, fn, *args)
            except Exception:
                log.exception("Fallo inesperado del trabajador en %s", name)

    # --- recoger ------------------------------------------------------------

    def source_list(self, current: datetime) -> List[Tuple[str, Callable[[], List[Dict[str, Any]]]]]:
        """Todas las fuentes configuradas: (nombre, cómo pedirle sus temas)."""
        cfg = self.cfg
        steps: List[Tuple[str, Callable[[], List[Dict[str, Any]]]]] = [
            ("Hugging Face", partial(sources.huggingface, current, cfg.hf_min_likes, get=self.get_json)),
            ("GitHub", partial(sources.github_trending, current, cfg.github_min_stars, cfg.github_owners,
                               cfg.github_token, get=self.get_json)),
            ("Hacker News", partial(sources.hackernews, current, cfg.hn_min_points, get=self.get_json)),
        ]
        for urls, kind, days in ((cfg.feeds, "ai", 4), (cfg.tech_feeds, "news", 4),
                                 (cfg.own_feeds, "article", OWN_FRESH_DAYS)):
            for url in urls:
                parts = urllib.parse.urlsplit(url)
                repeated = any(name == parts.netloc for name, _ in steps)
                steps.append((parts.netloc + parts.path if repeated else parts.netloc,
                              partial(sources.feed, url, current, days, kind, fetch=self.fetch)))
        if cfg.watch_repos:
            steps.append(("repos que sigues", partial(sources.watched_releases, cfg.watch_repos, current,
                                                      cfg.github_token, get=self.get_json)))
        if cfg.github_owners:
            steps.append(("tus repos", partial(sources.own_repos, cfg.github_owners, cfg.github_token,
                                               cfg.own_exclude, current, get=self.get_json)))
        return steps

    def collect(self) -> Dict[str, int]:
        """Pasa por todas las fuentes y guarda los temas nuevos. Una fuente caída no para a las demás."""
        current = self.now()
        steps = self.source_list(current)
        names = {name for name, _ in steps}
        before = self.db.get_meta("source_failures") or {}
        failures: Dict[str, int] = {name: n for name, n in before.items() if name in names}
        alerted = set(self.db.get_meta("source_alerted") or []) & names
        new: Dict[str, int] = {}
        errors: Dict[str, str] = {}
        news: List[str] = []
        for name, fn in steps:
            try:
                items = fn()
            except Exception as exc:
                errors[name] = http.redact(str(exc))[:200]
                failures[name] = failures.get(name, 0) + 1
                log.warning("Fuente %s: %s", name, errors[name])
                if failures[name] >= SOURCE_ALERT_AFTER and name not in alerted:
                    alerted.add(name)
                    news.append(f"⚠️ La fuente <b>{esc(name)}</b> lleva {failures[name]} búsquedas fallando: "
                                f"{esc(errors[name])}\nSigo con las demás.")
                continue
            failures.pop(name, None)
            if name in alerted:
                alerted.discard(name)
                news.append(f"✅ La fuente <b>{esc(name)}</b> vuelve a funcionar.")
            for item in items:
                _, is_new = self.db.upsert_item(item, current)
                if is_new:
                    new[item["kind"]] = new.get(item["kind"], 0) + 1
                if "@" in item["key"] and item["kind"] in ("own", "release"):
                    self.db.retire_releases(item["key"].split("@")[0], keep=item["key"])
        self.db.set_meta("source_failures", failures)
        self.db.set_meta("source_alerted", sorted(alerted))
        self.db.set_meta("last_collect", {"at": current.isoformat(), "new": new, "errors": errors})
        log.info("Búsqueda: %s temas nuevos, %s fuentes con error", sum(new.values()), len(errors))
        for text in news:
            self.tell(text)
        return new

    # --- preparar un borrador -------------------------------------------------

    def draft(self, manual: bool = False, allow_own: bool = True, item_id: Optional[int] = None,
              replace: Optional[int] = None) -> None:
        """Prepara un post y te lo manda para revisar: el del turno, el que pides (`manual`), el de un tema
        concreto (`item_id`) o el que ocupa el sitio de otro borrador (`replace`).

        El que ya tenías no se toca hasta que el nuevo está listo: si algo falla, no te quedas sin ninguno.
        """
        waiting = self.db.posts_in("review")
        if waiting and item_id is None and replace is None:
            if manual:
                self.present(waiting[-1], "Tienes un borrador sin decidir.")
                return
            if any(self.age(post) < RECENT_DRAFT for post in waiting):
                log.info("Ya tienes un borrador reciente: no preparo otro")
                return
        item = self.db.item(item_id) if item_id is not None else None
        items = [item] if item else [] if item_id is not None else self.writer.shortlist(allow_own)
        if not items:
            self.tell("🤷 No tengo temas nuevos que merezcan un post. Lo vuelvo a intentar en el próximo turno. "
                      "También puedes buscar ahora con /recoger, contarme algo con /idea o pegarme un enlace.")
            return
        result = self.writer.write(items)
        item = next(i for i in items if i["id"] == result["item_id"])
        spec, files = self.dress(result["image"], item)
        checks = result["checks"] if spec is result["image"] else only(result["checks"], "texto")
        text = compose(result["text"], item["url"], result["hashtags"])
        pid = self.db.add_post(self.now(), item["id"], text, result["why"], card=spec, checks=checks,
                               asked=item_id is not None)
        self.store(pid, files)
        self.db.set_item_status(item["id"], "drafted")

        note = ""
        if replace is not None:
            old = self.db.post(replace)
            if old:
                self.close(old, "discarded")
        elif not manual:
            gone = [post for post in self.db.posts_in("review") if self.expire(post["id"])]
            if gone:
                note = f"El borrador anterior («{first_line(gone[-1], 70)}») ha caducado: puedes recuperarlo en su mensaje."
        self.present(self.db.post(pid), note)  # type: ignore[arg-type]

    def expire(self, pid: int) -> bool:
        """Caduca un borrador del turno que has tenido delante y no has tocado. Se mira como está ahora: mientras
        Claude escribía el nuevo has podido ponerte con él."""
        post = self.db.post(pid)
        if not post or post["asked"] or self.pending_to_show(post) or self.age(post) < RECENT_DRAFT:
            return False
        return self.close(post, "expired")

    def age(self, post: Dict[str, Any]) -> timedelta:
        """Cuánto lleva un borrador esperando: desde que se preparó o desde lo último que has hecho con él."""
        return self.now() - (parse_date(post["touched"] or post["created"]) or self.now())

    def other_topic(self, pid: int) -> None:
        """Otro tema de fuera en el sitio de este borrador."""
        self.draft(manual=True, allow_own=False, replace=pid)

    def draft_link(self, url: str, note: str = "") -> None:
        """Un post sobre un enlace que has pegado, con lo que hayas escrito al lado como indicación."""
        item = self.db.item_by_url(sources.clean_url(url))
        if not item:
            try:
                found = sources.link_item(url, fetch=self.fetch)
            except http.HttpError as exc:
                self.tell(f"No he podido leer esa página ({esc(http.redact(str(exc))[:200])}). "
                          "Cuéntame tú de qué va con /idea y lo redacto.")
                return
            item_id, _ = self.db.upsert_item(found, self.now())
            item = self.db.item(item_id) if item_id else self.db.item_by_url(found["url"])
        self.db.set_item_note(item["id"], note)  # type: ignore[index]
        self.draft(manual=True, item_id=item["id"])  # type: ignore[index]

    def draft_idea(self, text: str) -> None:
        """Un post sobre algo que cuentas tú, sin enlace."""
        found = sources.idea_item(text)
        item_id, _ = self.db.upsert_item(found, self.now())
        self.draft(manual=True, item_id=item_id)

    # --- cambiar un borrador ----------------------------------------------------

    def redo(self, pid: int, feedback: str, by_hand: int) -> None:
        """Rehace el borrador con tus comentarios: el mismo tema y, si era un carrusel, también el carrusel.
        `by_hand` son las veces que habías escrito tú el texto al pedirlo: si ahora son más, manda el tuyo."""
        post, item = self.editable(pid)
        if not post or not item:
            return
        if times_by_hand(post) > by_hand:
            self.tell(f"Has escrito tú el texto después de pedirme «{esc(shorten(feedback, 60))}»: lo dejo como está.")
            return
        notes = list(post.get("feedback") or []) + [feedback]
        result = self.writer.write([item], feedback=notes, previous=post)
        text = compose(result["text"], item["url"], result["hashtags"])
        spec, checks = result["image"], result["checks"]
        if (post.get("card") or {}).get("layout") == card.CAROUSEL and self.images_on:
            again = self.writer.carousel({**post, "text": text}, item, feedback=notes)
            spec, checks = again["image"], {**only(checks, "texto"), **again["checks"]}
        dressed, files = self.dress(spec, item)
        if not self.db.change_draft(pid, self.now(), base=post["text"], text=text, feedback=notes, card=dressed,
                                    checks=checks if dressed is spec else only(checks, "texto")):
            self.tell("Mientras lo rehacía, ese borrador ha cambiado o ya no está en tu mano: lo dejo como está.")
            return
        self.store(pid, files)
        self.show(pid)

    def replace_text(self, pid: int, text: str) -> bool:
        """Tu texto, tal cual, en lugar del borrador."""
        post = self.db.post(pid)
        if not post:
            return False
        notes = list(post.get("feedback") or []) + [BY_HAND]
        return self.db.change_draft(pid, self.now(), text=text.strip(), feedback=notes,
                                    checks=only(post.get("checks"), "imagen"))

    def new_image(self, pid: int) -> None:
        self._new_card(pid, self.writer.image)

    def carousel(self, pid: int) -> None:
        self._new_card(pid, self.writer.carousel)

    def _new_card(self, pid: int, make: Callable[..., Dict[str, Any]]) -> None:
        """Otra imagen, o un carrusel, para el mismo texto. Si no se puede pintar, se queda la que había."""
        post, item = self.editable(pid)
        if not post or not item:
            return
        result = make(post, item)
        files = self.paint(result["image"], item)
        if not files:
            self.tell("⚠️ No he podido pintar la imagen nueva: el borrador se queda como estaba.")
            return
        checks = {**only(post.get("checks"), "texto"), **result["checks"]}
        if self.db.change_draft(pid, self.now(), card=result["image"], checks=checks):
            self.store(pid, files)
            self.show(pid)

    def text_only(self, pid: int) -> None:
        """Deja el borrador solo con su texto. Lo que llevaba se recupera con «Versión anterior»."""
        post = self.db.post(pid)
        if post and self.db.change_draft(pid, self.now(), card=None, checks=only(post.get("checks"), "texto")):
            self.store(pid, {})

    def undo(self, pid: int) -> None:
        """Vuelve a la versión anterior del borrador, con su imagen."""
        if not self.db.undo_draft(pid, self.now()):
            self.tell("Ese borrador no tiene una versión anterior.")
            return
        self.store(pid, {})  # la imagen es de la versión que se va: se vuelve a pintar la de antes
        self.show(pid)

    def editable(self, pid: int) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """El borrador y su tema, si aún puedes cambiarlo. Si no, te lo dice."""
        post = self.db.post(pid)
        if post and post["status"] in EDITABLE:
            return post, self.db.item(post["item_id"])
        if post:
            self.tell(f"«{esc(first_line(post, 70))}» ya no está en tu mano: lo dejo como estaba.")
        return None, None

    def close(self, post: Dict[str, Any], status: str, expected: Sequence[str] = EDITABLE,
              message_id: Optional[int] = None) -> bool:
        """Descarta o caduca un borrador. El botón para recuperarlo queda en `message_id`, el mensaje que has
        tocado, o en el del borrador."""
        if not self.db.move_post(post["id"], self.now(), expected, status):
            return False
        self.db.set_item_status(post["item_id"], "skipped")
        current = (self.db.post(post["id"]) or post)["message_id"]  # puede ser otro desde que se leyó
        if message_id and message_id != current:
            self.tg.edit_buttons(current)
            self.db.update_post(post["id"], self.now(), message_id=message_id)
        self.tg.edit_buttons(message_id or current, buttons.revive(post))
        return True

    def revive(self, post: Dict[str, Any]) -> bool:
        """Vuelve a poner en tu mano un borrador que descartaste o que caducó. Falta enseñártelo."""
        if not self.db.move_post(post["id"], self.now(), CLOSED, "review", publish_at=None, message_id=None):
            return False
        self.db.set_item_status(post["item_id"], "drafted")
        return True

    # --- lo que acompaña al texto ---------------------------------------------

    def card_path(self, pid: int, ext: str = "png") -> Path:
        return self.cfg.cards_dir / f"post-{pid}.{ext}"

    def dress(self, spec: Optional[Dict[str, Any]], item: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Dict[str, bytes]]:
        """Lo que va a acompañar al texto y sus archivos: la imagen o el carrusel; si no se pueden pintar, la
        tarjeta del enlace; y si no hay enlace, nada."""
        files = self.paint(spec, item) if spec and spec["layout"] != card.LINK else {}
        if files:
            return spec, files
        if not item["url"]:
            return None, {}
        link = spec if spec and spec["layout"] == card.LINK else card.link_spec(item)
        thumb = self.thumbnail(link["image"])
        return ({**link, "image": link["image"] if thumb else ""}, {"thumb": thumb} if thumb else {})

    def thumbnail(self, url: str) -> bytes:
        """La imagen de la página, para la tarjeta de su enlace. Vacía si no tiene o LinkedIn no la admite."""
        if not url:
            return b""
        try:
            resp = self.fetch(url, max_bytes=MAX_THUMBNAIL, accept=", ".join(sorted(IMAGE_TYPES)))
        except Exception as exc:  # la tarjeta vale igual sin imagen
            log.warning("Sin imagen para la tarjeta: %s", http.redact(str(exc))[:200])
            return b""
        kind = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind in IMAGE_TYPES and len(resp.body) < MAX_THUMBNAIL:
            return resp.body
        log.info("Imagen de la tarjeta descartada (%s, %s bytes)", kind, len(resp.body))
        return b""

    def paint(self, spec: Optional[Dict[str, Any]], item: Dict[str, Any]) -> Dict[str, bytes]:
        """La imagen ({"png": …}) y, si es un carrusel, también el documento ({"pdf": …}). Vacío si no se
        puede."""
        if not spec or not self.images_on:
            return {}
        page = card.html_for(spec, eyebrow=sources.public_label(item), source=card.short_source(item["url"]),
                             brand=self.cfg.card_brand, site=self.cfg.site_host, day=self.today())
        try:
            files = {"png": self.render_png(page)}
            if spec["layout"] == card.CAROUSEL:
                files["pdf"] = self.render_pdf(page)
            return files
        except Exception as exc:
            log.warning("No he podido pintar la imagen: %s", http.redact(str(exc))[:300])
            return {}

    def store(self, pid: int, files: Dict[str, bytes]) -> None:
        """Guarda los archivos del post, que son los que se publican. Los de la versión anterior desaparecen."""
        for ext in card.FILES:
            path = self.card_path(pid, ext)
            if ext in files:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(files[ext])
            elif path.exists():
                path.unlink()

    def files(self, post: Dict[str, Any], item: Dict[str, Any]) -> Optional[Dict[str, bytes]]:
        """Los archivos guardados del post: los que has visto. None si falta alguno."""
        if not post["card"] and not post["shown"] and item["url"]:
            return None  # de la 0.1.0: iba con la tarjeta de su enlace, que entonces no se guardaba
        paths = {ext: self.card_path(post["id"], ext) for ext in card.files_of(post.get("card"))}
        if not all(path.exists() for path in paths.values()):
            return None
        return {ext: path.read_bytes() for ext, path in paths.items()}

    def media(self, post: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, bytes]:
        """Los archivos del post, para enseñártelo. Si faltan se vuelven a hacer; si ya no se puede, el
        borrador se queda con la tarjeta del enlace."""
        files = self.files(post, item)
        if files is None:
            spec, files = self.dress(post["card"], item)
            self.store(post["id"], files)
            self.set_card(post, spec)
        return files

    def set_card(self, post: Dict[str, Any], spec: Optional[Dict[str, Any]]) -> None:
        """Lo que acompaña a un borrador que te estoy enseñando. A uno ya aprobado no se le toca."""
        if spec != post["card"]:
            self.db.move_post(post["id"], self.now(), ("review",), "review", card=spec)
            post["card"] = spec

    # --- enseñarte un post ----------------------------------------------------

    def show(self, pid: int, note: str = "") -> None:
        post = self.db.post(pid)
        if post:
            self.present(post, note)

    def present(self, post: Dict[str, Any], note: str = "") -> None:
        """Te manda el post con los botones que tocan según cómo está, y quita los de su mensaje anterior."""
        pid, status = post["id"], post["status"]
        first = esc(first_line(post, 120))
        if status == "review":
            item = self.db.item(post["item_id"]) or {"kind": "", "key": "", "url": "", "title": "", "source": ""}
            how, seen = self.send_media(post, item)
            lines = self.review_lines(post, item, how)
            keys = buttons.review(post, self.images_on, self.db.has_versions(pid), seen)
        elif status == "scheduled":
            at = parse_date(post["publish_at"]) or self.now()
            lines = [f"🕒 <b>Sale {slots.label(at.astimezone(self.now().tzinfo), self.now())}</b>",
                     f"<blockquote expandable>{esc(post['text'])}</blockquote>"]
            keys = buttons.scheduled(post)
        elif status == "failed":
            lines = [f"❌ <b>No se ha publicado</b> · «{first}»", esc(post.get("last_error") or "")]
            keys = buttons.retry(post)
        elif status == "unconfirmed":
            lines, keys = [self.doubt_text(post, first)], buttons.doubt(post)
        elif status in CLOSED:  # se ha cerrado justo antes de que te lo enseñara
            lines = [f"🗑 {'Caducado' if status == 'expired' else 'Descartado'}: «{first}»"]
            keys = buttons.revive(post)
        else:
            return
        if note:
            lines = [esc(note), "", *lines]
        # Sin mensaje mientras se manda: si Telegram falla aquí, `tick` lo vuelve a intentar.
        old = post.get("message_id")
        self.db.update_post(pid, self.now(), message_id=None)
        message_id = self.tg.send("\n".join(lines), keys)
        self.db.update_post(pid, self.now(), message_id=message_id, shown=post_version(post))
        self.tg.edit_buttons(old)
        if (self.db.post(pid) or post)["status"] in CLOSED:  # lo has descartado mientras te lo mandaba
            self.tg.edit_buttons(message_id, buttons.revive(post))

    def review_lines(self, post: Dict[str, Any], item: Dict[str, Any], how: str) -> List[str]:
        """El borrador entero, de dónde sale y lo que conviene mirar."""
        label = KIND_LABEL.get(item["kind"], "")
        lines = [f"📝 <b>Borrador para LinkedIn</b> · {esc(label)}"]
        if item["url"]:
            lines.append(f"Fuente: <a href=\"{esc(item['url'])}\">{esc(shorten(item['title'], 120))}</a>")
        metrics = sources.metrics_line(item)
        if metrics and metrics != label:
            lines.append(esc(metrics))
        if post.get("why"):
            lines.append(f"Por qué: {esc(post['why'])}")
        lines += ["", f"<blockquote>{esc(post['text'])}</blockquote>", f"{len(post['text'])} caracteres · {how}"]
        spec = post.get("card") or {}
        if spec.get("layout") == card.LINK:
            lines.append(f"🔗 <b>{esc(spec['title'])}</b>" + (f"\n{esc(spec['body'])}" if spec["body"] else ""))
        for where, figures in (post.get("checks") or {}).items():
            lines.append(f"🔎 {'En el texto' if where == 'texto' else 'En la imagen'} hay cifras que no encuentro en la "
                         f"fuente: <b>{esc(', '.join(figures))}</b>. Míralas antes de publicar.")
        return lines

    def send_media(self, post: Dict[str, Any], item: Dict[str, Any]) -> Tuple[str, bool]:
        """Te manda lo que acompaña al texto. Devuelve cómo va a salir el post y si lo has podido ver."""
        files, spec = self.media(post, item), post["card"]
        if not spec:
            return "solo texto", True
        try:
            if "pdf" in files:
                pages = card.pdf_pages(files["pdf"])
                self.tg.send_photo(files["png"], "🖼 Portada del carrusel")
                self.tg.send_document(files["pdf"], f"carrusel-{post['id']}.pdf", f"📑 El carrusel, {pages} páginas")
                return f"con el carrusel de arriba ({pages} páginas)", True
            if "png" in files:
                layout = esc(spec["layout"])
                self.tg.send_photo(files["png"], f"🖼 Imagen del post · diseño «{layout}»")
                return f"con la imagen de arriba (diseño «{layout}»)", True
            if "thumb" in files:
                self.tg.send_photo(files["thumb"], "🔗 Imagen de la tarjeta del enlace")
                return "con la tarjeta de su enlace y la imagen de arriba:", True
        except TelegramError as exc:
            log.warning("No he podido mandar la imagen por Telegram: %s", http.redact(str(exc))[:200])
            if spec["layout"] != card.LINK:
                return "⚠️ no te ha llegado su imagen. Vuelve a pedírmela: sin verla no se puede publicar", False
            self.store(post["id"], {})  # la imagen es de otra web y puede que Telegram no la quiera: sale sin ella
            self.set_card(post, {**spec, "image": ""})
        return "con la tarjeta de su enlace, sin imagen:", True

    @staticmethod
    def doubt_text(post: Dict[str, Any], first: str) -> str:
        if post.get("linkedin_urn"):
            return (f"❓ <b>¿Está ya publicado?</b> · «{first}»\n"
                    f"LinkedIn dice que ya tienes un post igual:\n{esc(post_url(post['linkedin_urn']))}")
        return (f"❓ <b>No sé si se ha publicado</b> · «{first}»\n"
                f"{esc(post.get('last_error') or 'LinkedIn no ha contestado')}.\n"
                "LinkedIn no me deja comprobarlo y, si lo repito, puede salir dos veces. Mira dentro de un minuto "
                "si está en <a href=\"https://www.linkedin.com/in/me/\">tu perfil</a> y dímelo.")

    @staticmethod
    def pending_to_show(post: Dict[str, Any]) -> bool:
        """Si un post, tal como está ahora, no te ha llegado: Telegram falló o me paré justo entonces."""
        return not post["message_id"] or bool(post["shown"] and post["shown"] != post_version(post))

    def resend(self, pid: int) -> None:
        """Vuelve a mandarte un post que no te llegó."""
        post = self.db.post(pid)
        if post and self.pending_to_show(post):
            self.present(post)

    def tick(self, current: datetime) -> None:
        """Cada medio minuto: publica lo programado y, de vez en cuando, te reenvía lo que no te ha llegado."""
        self.publisher.publish_due(current)
        if self.cfg.telegram_token and current - self.resent >= RESEND_EVERY:
            self.resent = current
            for post in self.db.posts_in("review", "failed", "unconfirmed"):
                if self.pending_to_show(post):
                    self.enqueue(f"reenviar #{post['id']}", self.resend, post["id"])

    # --- permiso de LinkedIn -------------------------------------------------

    def start_auth(self) -> str:
        """URL para dar permiso. El `state` aleatorio ata la respuesta a esta petición."""
        missing = self.cfg.missing("linkedin")
        if missing:
            raise RuntimeError("faltan variables de LinkedIn: " + ", ".join(missing))
        state = secrets.token_urlsafe(24)
        self.db.set_meta("li_auth", {"state": state, "at": self.now().isoformat()})
        return self.li.auth_url(state)

    def finish_auth(self, text: str) -> None:
        before = self.db.get_meta("li_token")
        self.tg.send(self.connect(text))
        if self.db.get_meta("li_token") != before:
            for post in self.db.posts_in("failed"):
                self.show(post["id"], "🔁 Este se quedó sin publicar. Con el permiso nuevo ya puedo.")

    def connect(self, text: str) -> str:
        """Cambia el código de la URL de vuelta por el token y guarda quién eres. Devuelve el mensaje."""
        pending = self.db.get_meta("li_auth")
        code, state, error = parse_callback(text)
        if error:
            self.db.set_meta("li_auth", None)
            return f"❌ LinkedIn no ha dado el permiso: {esc(error)}. Vuelve a intentarlo con /linkedin."
        if not code:
            return "No veo el código en lo que me has pegado: copia la dirección entera de la página a la que te ha llevado LinkedIn."
        if not pending or not state or not secrets.compare_digest(str(state), str(pending.get("state"))):
            return "❌ Esa respuesta no es del último enlace que te he dado (o ya la has usado). Pide otro con /linkedin."
        started = parse_date(pending.get("at"))
        self.db.set_meta("li_auth", None)  # de un solo uso
        if not started or self.now() - started > AUTH_TTL:
            return "⌛ Ese enlace ha caducado (dura 30 minutos). Pide otro con /linkedin."
        token = self.li.exchange(code)
        access = token.get("access_token")
        if not access:
            raise LinkedInError(0, "LinkedIn no ha devuelto el token")
        info = self.li.userinfo(access)
        if not info.get("sub"):
            raise LinkedInError(0, "LinkedIn no ha dicho quién eres (falta el producto «Sign In with LinkedIn»)")
        expires_at = self.now() + timedelta(seconds=int(token.get("expires_in") or 60 * 86400))
        self.db.set_meta("li_token", {"access_token": access, "expires_at": expires_at.isoformat(),
                                      "scope": token.get("scope")})
        name = " ".join(str(info.get("name") or "").split())
        self.db.set_meta("li_profile", {"sub": info["sub"], "name": name})
        self.db.set_meta("li_warned", [])
        self.db.log_event(self.now(), "linkedin_connected", {"expires_at": expires_at.isoformat()})
        return (f"✅ Conectado a LinkedIn como <b>{esc(name or info['sub'])}</b>. "
                f"El permiso dura hasta el {expires_at:%d/%m/%Y}; te aviso antes de que caduque.")

    # --- repaso diario --------------------------------------------------------

    def daily(self) -> None:
        current = self.now()
        self.refresh_token(current)
        self.check_token(current)
        self.check_version(current)
        retired = self.db.retire_items((current - timedelta(days=RETIRE_DAYS)).isoformat())
        if retired:
            log.info("%s temas antiguos retirados", retired)
        self.db.wake_repos((current - timedelta(days=SAME_REPO_DAYS)).isoformat())
        self.prune_cards(current)
        self.remind()

    def remind(self) -> None:
        """Un único recordatorio de cada borrador que lleva casi un día esperando."""
        waiting = [post for post in self.db.posts_in("review") if not post["reminded"] and self.age(post) > REMIND_AFTER]
        for post in waiting[-1:]:
            upcoming = scheduler.next_due(scheduler.parse(self.cfg.draft_schedule), self.now())
            end = "" if post["asked"] else f" {slots.label(upcoming, self.now()).capitalize()} llega otro y este caduca."
            self.db.update_post(post["id"], self.now(), reminded=1)
            self.present(post, f"⏳ Este borrador sigue esperando.{end}")

    def prune_cards(self, current: datetime) -> None:
        """Borra las imágenes de más de dos meses, salvo las de los posts que siguen vivos."""
        keep = {self.card_path(post["id"], ext) for post in self.db.posts_in(*OPEN) for ext in card.FILES}
        limit = (current - timedelta(days=CARD_DAYS)).timestamp()
        for path in self.cfg.cards_dir.glob("post-*.*"):
            if path not in keep and path.stat().st_mtime < limit:
                path.unlink()

    def refresh_token(self, current: datetime) -> None:
        """Le pregunta a LinkedIn si el permiso sigue vivo: puedes haberlo revocado desde tu cuenta."""
        token = self.db.get_meta("li_token") or {}
        expires = parse_date(token.get("expires_at"))
        if self.cfg.dry_run or not token.get("access_token") or not expires or expires <= current:
            return
        try:
            info = self.li.introspect(token["access_token"])
        except LinkedInError as exc:
            log.warning("No he podido comprobar el permiso de LinkedIn: %s", exc)
            return
        real = expires
        if info.get("active") is False:
            real = current
        elif isinstance(info.get("expires_at"), int) and info["expires_at"] > 0:
            real = datetime.fromtimestamp(info["expires_at"], current.tzinfo)
        if abs(real - expires) > timedelta(hours=1):
            log.info("El permiso de LinkedIn vale hasta %s", real.isoformat())
            self.db.set_meta("li_token", {**token, "expires_at": real.isoformat()})

    def check_token(self, current: datetime) -> None:
        """Avisa a 7 y a 2 días de que caduque el permiso de LinkedIn, y cuando caduca."""
        expires = parse_date((self.db.get_meta("li_token") or {}).get("expires_at"))
        if not expires:
            return
        warned = set(self.db.get_meta("li_warned") or [])
        days = (expires - current).total_seconds() / 86400
        if days <= 0:
            if "expired" not in warned:
                self.tell("⚠️ El permiso de LinkedIn ha caducado o lo has retirado: no puedo publicar hasta que lo "
                          "renueves con /linkedin.")
                warned.add("expired")
        else:
            due = [limit for limit in TOKEN_WARNINGS if days <= limit and str(limit) not in warned]
            if due:
                self.tell(f"⏳ El permiso de LinkedIn caduca el {expires:%d/%m} "
                          f"(en {max(1, round(days))} días). Renuévalo con /linkedin: es un minuto.")
                warned |= {str(limit) for limit in TOKEN_WARNINGS if days <= limit}
        self.db.set_meta("li_warned", sorted(warned))

    def check_version(self, current: datetime) -> None:
        """LinkedIn retira cada versión de su API al año: avisa cuando la configurada se acerca."""
        m = re.fullmatch(r"(\d{4})(\d{2})", self.cfg.linkedin_version)
        if not m:
            return
        months = current.year * 12 + current.month - (int(m.group(1)) * 12 + int(m.group(2)))
        stamp = f"{current:%Y%m}"
        if months >= 10 and self.db.get_meta("version_warned") != stamp:
            self.db.set_meta("version_warned", stamp)
            newer = current.replace(day=1) - timedelta(days=1)  # la de este mes puede no haber salido aún
            self.tell(f"⚠️ La versión de la API de LinkedIn que uso ({esc(self.cfg.linkedin_version)}) tiene "
                      f"{months} meses y LinkedIn retira cada versión al año. Actualiza el agente o pon "
                      f"<code>VLA_LINKEDIN_VERSION={newer:%Y%m}</code> en /etc/vertice-linkedin-agent/env y reinicia "
                      "el servicio.")

    # --- textos -------------------------------------------------------------

    def next_draft(self) -> str:
        """Cuándo toca el próximo borrador, para leerlo."""
        now = self.now()
        return slots.label(scheduler.next_due(scheduler.parse(self.cfg.draft_schedule), now), now)

    def permission_until(self) -> Optional[datetime]:
        """Hasta cuándo se puede publicar. None si LinkedIn no está conectado."""
        if not (self.db.get_meta("li_profile") or {}).get("sub"):
            return None
        return parse_date((self.db.get_meta("li_token") or {}).get("expires_at"))

    def status_text(self) -> str:
        current = self.now()
        profile = self.db.get_meta("li_profile") or {}
        expires = self.permission_until()
        if expires and expires > current:
            days = int((expires - current).total_seconds() // 86400)
            linkedin = f"✅ {esc(profile.get('name') or profile['sub'])}, permiso hasta el {expires:%d/%m} ({days} días)"
        elif profile.get("sub"):
            linkedin = "❌ permiso caducado: /linkedin"
        else:
            linkedin = "❌ sin conectar: /linkedin"
        lines = [f"📊 <b>Estado</b> · versión {__version__}", f"LinkedIn: {linkedin}"]
        if self.cfg.dry_run:
            lines.append("🧪 Modo de pruebas: no publico de verdad (VLA_DRY_RUN)")
        lines.append(f"Próximo borrador: {self.next_draft()}")
        live = self.db.posts_in(*OPEN)
        count = {status: sum(1 for post in live if post["status"] == status) for status in OPEN}
        programmed = next((parse_date(post["publish_at"]) for post in live if post["status"] == "scheduled"), None)
        if count["review"]:
            lines.append(f"Borradores por decidir: {count['review']}")
        if programmed:
            lines.append(f"Programados: {count['scheduled']}, el primero {slots.label(programmed.astimezone(current.tzinfo), current)}")
        if count["failed"] or count["unconfirmed"]:
            lines.append(f"⚠️ Sin publicar por un fallo: {count['failed']} · por confirmar: {count['unconfirmed']}. /cola")
        counts = self.db.item_counts(self.fresh_since())
        if counts:
            lines.append("Temas: " + " · ".join(f"{counts[k]} {KIND_PLURAL[k]}" for k in KIND_PLURAL if counts.get(k)))
        last = self.db.get_meta("last_collect")
        if last:
            at = parse_date(last.get("at"))
            when = f"{at:%d/%m %H:%M}" if at else "?"
            lines.append(f"Última búsqueda: {when}, {sum((last.get('new') or {}).values())} temas nuevos")
            if last.get("errors"):
                lines.append("Fuentes con error: " + esc(", ".join(last["errors"])))
        published = self.db.recent_posts((current - timedelta(days=30)).isoformat())
        lines.append(f"Publicados en 30 días: {len(published)}")
        if self.images_on:
            lines.append("Imágenes: ✅ con Chromium")
        elif self.cfg.images:
            lines.append("Imágenes: ❌ falta Chromium (dnf install chromium-headless)")
        lines.append(f"Claude: {self.llm.calls_left_today()} llamadas disponibles hoy")
        if self.busy:
            lines.append(f"Ahora mismo: {esc(self.busy)}")
        return "\n".join(lines)

    def topics(self, limit: int = PER_KIND) -> List[Tuple[str, List[Dict[str, Any]]]]:
        """Los mejores temas sin usar, por tipo."""
        cands = self.db.candidates(self.fresh_since())
        groups = [(kind, [c for c in cands if c["kind"] == kind][:limit])
                  for kind in (*sources.OUTSIDE_KINDS, *sources.OWN_KINDS)]
        return [(kind, group) for kind, group in groups if group]

    # --- bucle principal ----------------------------------------------------

    def run_forever(self) -> bool:
        """Bucle del servicio. Devuelve False si un hilo ha muerto, para que systemd lo reinicie."""
        from .bot import Bot

        jobs = [
            ("collect", scheduler.parse(self.cfg.collect_schedule), self.collect),
            ("draft", scheduler.parse(self.cfg.draft_schedule), self.draft),
            ("daily", scheduler.parse(self.cfg.daily_schedule), self.daily),
        ]
        self.publisher.recover()
        self.resent = self.now() - RESEND_EVERY  # lo que quedara sin enviar o en duda, en cuanto arranque
        bot = Bot(self)
        worker = threading.Thread(target=self.worker_loop, name="worker", daemon=True)
        threads = [worker, threading.Thread(target=bot.poll_forever, name="telegram", daemon=True)]
        for t in threads:
            t.start()
        log.info("vertice-linkedin-agent %s en marcha", __version__)
        hello = f"🟢 Agente de LinkedIn {__version__} en marcha. /ayuda para ver qué puedo hacer."
        if not (self.db.get_meta("li_profile") or {}).get("sub") and not self.cfg.dry_run:
            hello += "\nAntes de nada, conéctame a tu LinkedIn con /linkedin."
        interrupted = self.db.get_meta("interrupted")
        if interrupted:
            self.db.set_meta("interrupted", None)
            hello += f"\nMe paré a medias con: {esc(', '.join(interrupted))}. Si aún lo quieres, pídemelo otra vez."
        try:
            self.tg.send(hello)
        except TelegramError as exc:
            # Lo normal es que aún no hayas abierto el chat con el bot: sigue escuchando y
            # contesta en cuanto le escribas /start.
            log.warning("No puedo escribirte por Telegram (%s). Abre el chat con el bot y pulsa Iniciar",
                        http.redact(str(exc)))
        while not self.stop.is_set():
            dead = [t.name for t in threads if not t.is_alive()]
            if dead and self.cfg.telegram_token:
                log.error("Hilos parados: %s. Salgo para que systemd me reinicie", ", ".join(dead))
                self.stop.set()
                return False
            current = self.now()
            try:
                self.tick(current)
            except Exception:
                log.exception("Error en el repaso de cada medio minuto")
            for name, schedule, fn in jobs:
                job = self.db.job(name)
                last = datetime.fromisoformat(job["last_run"]) if job and job.get("last_run") else None
                if last is None and schedule.kind != "interval":
                    self.db.set_job(name, current)
                    continue
                if scheduler.is_due(schedule, current, last):
                    self.db.set_job(name, current)
                    self.unfinished.setdefault(name, last)
                    self.enqueue(JOBS[name], self.tracked(name, fn))
            self.stop.wait(30)
        log.info("Parando")
        worker.join(timeout=STOP_WAIT)  # que no se quede un post a medio enviar
        self.save_unfinished()
        return True

    def save_unfinished(self) -> None:
        """Lo que se corta al parar: lo del horario vuelve a tocar al arrancar, y lo que pediste tú, te lo digo."""
        for name, last in list(self.unfinished.items()):
            if last:
                self.db.set_job(name, last)
        with self.lock:
            asked = sorted({name for name, _ in self.pending if name not in JOBS.values()
                            and not name.startswith(("publicar", "reenviar", "enseñar"))})
        self.db.set_meta("interrupted", asked or None)

    def tracked(self, name: str, fn: Callable[[], Any]) -> Callable[[], None]:
        def wrapper() -> None:
            started = self.now()
            try:
                fn()
            except Exception as exc:
                self.db.set_job(name, started, ok=False, error=http.redact(str(exc))[:500])
                if not self.stop.is_set():
                    self.unfinished.pop(name, None)
                raise
            self.db.set_job(name, started, ok=True)
            self.unfinished.pop(name, None)
        return wrapper


def only(checks: Optional[Dict[str, List[str]]], part: str) -> Dict[str, List[str]]:
    """De las cifras sin comprobar, las del texto o las de la imagen."""
    return {k: v for k, v in (checks or {}).items() if k == part}
