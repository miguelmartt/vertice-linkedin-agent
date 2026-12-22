"""De «Publicar» a LinkedIn: aprobar, programar, enviar una sola vez y saber qué ha pasado.

Con el permiso de esta app se publica, pero no se leen posts. Si LinkedIn recibe uno y no contesta, no hay
forma de comprobar desde aquí si ha salido. La regla es no repetirlo nunca por cuenta propia: el post queda
«sin confirmar» y lo decides tú. Por eso se apunta que va a salir (`sent_at`) justo antes de enviarlo:
si el agente se para en ese momento, al volver sabe que hay una duda.

La otra regla: sale justo lo que has visto (el texto, los archivos guardados al enseñártelo y la tarjeta como
estaba) o no sale. Si algo falta o LinkedIn no lo acepta, el post vuelve a tu mano.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

from . import card, http
from .buttons import post_version
from .db import EDITABLE
from .linkedin import Duplicate, LinkedInError, Unconfirmed, post_url, to_little
from .telegram import TelegramError
from .util import parse_date

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger("vla.publisher")

LATE = timedelta(hours=1)  # más tarde que esto, un post programado vuelve a preguntarte
DOCUMENT_WAITS = (10, 20)  # segundos: LinkedIn tarda un poco en procesar un PDF recién subido
REFUSED = (400, 404, 413, 415, 422)  # LinkedIn no acepta el post así
APPROVABLE = (*EDITABLE, "scheduled", "unconfirmed")
CARRIES = {card.CAROUSEL: "el carrusel", card.LINK: "la tarjeta del enlace"}  # el resto son imágenes


class NeedsAuth(Exception):
    """Falta el permiso de LinkedIn o ha caducado."""


class AskAgain(Exception):
    """El post no puede salir como lo has aprobado: se te enseña cómo quedaría. Con `without`, solo con el texto."""

    def __init__(self, note: str, without: bool = False):
        super().__init__(note)
        self.without = without


class Publisher:
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db
        self.li = app.li

    # --- aprobar --------------------------------------------------------------

    def approve(self, pid: int, version: str, status: str = "publishing", at: Optional[datetime] = None) -> bool:
        """Aprueba la versión exacta que has visto. False si el post ya no está en tu mano o ha cambiado.

        El estado cambia antes de mirar la versión: desde ese momento nada puede tocar el borrador, y un
        segundo clic ya no encuentra nada que aprobar.
        """
        before = self.db.post(pid)
        when = at.isoformat() if at else None
        if not before or not self.db.move_post(pid, self.app.now(), APPROVABLE, status, publish_at=when):
            return False
        post = self.db.post(pid)
        if post and post_version(post) == version:
            return True
        self.db.move_post(pid, self.app.now(), (status,), before["status"], publish_at=before["publish_at"])
        return False

    def publish_due(self, now: datetime) -> None:
        """Publica lo programado cuya hora ha llegado. Si el agente estaba parado y es tarde, te pregunta."""
        for post in self.db.posts_in("scheduled"):
            at = parse_date(post["publish_at"])
            if at is None or at > now:
                continue
            pid = post["id"]
            if now - at > LATE:
                if self.db.move_post(pid, now, ("scheduled",), "review", publish_at=None, message_id=None,
                                     touched=now.isoformat()):
                    self.app.tg.edit_buttons(post["message_id"])
                    note = f"⏰ Tenía que salir el {at.astimezone(now.tzinfo):%d/%m a las %H:%M} y yo estaba parado. ¿Lo publico?"
                    self.app.enqueue(f"enseñar #{pid}", self.app.show, pid, note)
            elif self.db.move_post(pid, now, ("scheduled",), "publishing"):
                self.enqueue(pid)

    def enqueue(self, pid: int) -> None:
        """Lo pone a publicar. Entra siempre: quien lo pide ya ha cambiado el estado, y el trabajo del intento
        anterior puede estar aún contándote que ha fallado."""
        self.app.enqueue(f"publicar #{pid}", self.publish, pid, again=True)

    def recover(self) -> None:
        """Al arrancar: lo que se quedó a medias. Si llegó a salir, no se sabe si se ha publicado; si no, se
        puede reintentar. Nunca se vuelve a enviar solo."""
        for post in self.db.posts_in("publishing"):
            # Sin `shown`, lo aprobaste con la 0.1.0, que no apuntaba si lo había enviado: también es una duda.
            sent = post["sent_at"] or (None if post["shown"] else post["updated"])
            log.warning("El post %s se quedó a medias (%s)", post["id"], "enviado" if sent else "sin enviar")
            self.db.move_post(post["id"], self.app.now(), ("publishing",), "unconfirmed" if sent else "failed",
                              message_id=None, sent_at=sent, last_error="el agente se paró " +
                              ("justo al enviarlo" if sent else "antes de enviarlo"))

    def confirm(self, pid: int) -> bool:
        """Has mirado en LinkedIn y el post está."""
        post = self.db.post(pid)
        if not post or not self.db.move_post(pid, self.app.now(), ("unconfirmed",), "published", last_error=None,
                                             published_at=post["sent_at"] or self.app.now().isoformat()):
            return False
        self.db.set_item_status(post["item_id"], "used")
        return True

    # --- publicar -------------------------------------------------------------

    def publish(self, pid: int) -> None:
        post = self.db.post(pid)
        item = self.db.item(post["item_id"]) if post else None
        if not post or not item or post["status"] != "publishing":
            return
        earlier = post["sent_at"]  # un intento anterior del que LinkedIn no dijo nada
        note = " (simulado: VLA_DRY_RUN está activado)" if self.app.cfg.dry_run else ""
        try:
            urn = self._send(post, item)
        except AskAgain as exc:
            log.warning("El post %s vuelve a tu mano: %s", pid, http.redact(str(exc))[:300])
            self._ask_again(pid, exc)
            return
        except Exception as exc:
            error = http.redact(str(exc))[:500]
            if isinstance(exc, Duplicate) and earlier:
                urn, note = exc.urn, " (el primer intento sí había llegado)"
            elif isinstance(exc, (Duplicate, Unconfirmed)):
                log.warning("No sé si el post %s se ha publicado: %s", pid, error)
                self._stop(pid, "unconfirmed", error, linkedin_urn=getattr(exc, "urn", None))
                return
            else:
                log.warning("No he podido publicar el post %s: %s", pid, error)
                self._stop(pid, "failed", error + self._hint(exc))
                return
        now = self.app.now()
        self.db.move_post(pid, now, ("publishing",), "published", linkedin_urn=urn or None,
                          published_at=now.isoformat(), last_error=None)
        self.db.set_item_status(item["id"], "used")
        self.app.tg.edit_buttons(post["message_id"])  # los de «sale a las 18:00», si estaba programado
        lines = [f"✅ Publicado en LinkedIn{note}.",
                 post_url(urn) if urn else "LinkedIn no me ha dado su enlace: lo tienes en tu perfil."]
        if post["first_text"] and post["first_text"] != post["text"]:
            lines.append("Me quedo con cómo lo has cambiado, para los próximos borradores.")
        self.app.tell("\n".join(lines))

    def _stop(self, pid: int, status: str, error: str, **fields: Any) -> None:
        self.db.move_post(pid, self.app.now(), ("publishing",), status, last_error=error, **fields)
        self._show(pid)

    def _ask_again(self, pid: int, exc: "AskAgain") -> None:
        now = self.app.now()
        if self.db.move_post(pid, now, ("publishing",), "review", publish_at=None, sent_at=None, message_id=None,
                             touched=now.isoformat()):
            if exc.without:
                self.app.text_only(pid)
            self._show(pid, str(exc))

    def _show(self, pid: int, note: str = "") -> None:
        try:
            self.app.show(pid, note)
        except TelegramError as exc:  # lo reenvía `tick`; que no llegue el aviso no es un fallo al publicar
            log.warning("No he podido avisarte de cómo ha quedado el post %s: %s", pid, http.redact(str(exc))[:200])

    @staticmethod
    def _hint(exc: Exception) -> str:
        status = exc.status if isinstance(exc, LinkedInError) else 0
        if isinstance(exc, NeedsAuth) or status == 401:
            return ". Renueva el permiso con /linkedin y pulsa «Reintentar»"
        if status == 426:
            return ". Esa versión de la API ya no existe: pon una más nueva en VLA_LINKEDIN_VERSION"
        if status == 429:
            return ". Has llegado al límite de LinkedIn por hoy: reinténtalo mañana"
        return ""

    def _send(self, post: Dict[str, Any], item: Dict[str, Any]) -> str:
        """Publica el post tal como lo has aprobado y devuelve su URN. Si no puede salir así, AskAgain: no se
        cambia por otra cosa sin que la veas."""
        if self.app.cfg.dry_run:
            return "urn:li:share:dry-run"
        token, author = self.session()
        spec = post.get("card")
        what = CARRIES.get(spec["layout"] if spec else card.LINK, "la imagen")
        files = self.app.files(post, item)
        if files is None:
            raise AskAgain(f"No lo he publicado: ya no tengo {what} que aprobaste. Ahora saldría así:")
        try:
            content = self._upload(token, author, item, spec, files)
            waits = list(DOCUMENT_WAITS) if "pdf" in files else []
            while True:
                try:
                    return self._create(post["id"], token, author, to_little(post["text"]), content)
                except LinkedInError as exc:
                    # LinkedIn puede seguir procesando un PDF recién subido: se le da un momento.
                    if not waits or not self._refused(exc):
                        raise
                    if self.app.stop.wait(waits.pop(0)):
                        raise LinkedInError(0, "me he parado mientras LinkedIn procesaba el carrusel") from None
        except LinkedInError as exc:
            if not spec or not self._refused(exc):
                raise
            raise AskAgain(f"No lo he publicado. {exc}. Puede ser por {what}. Con el texto solo saldría así:",
                           without=True) from None

    @staticmethod
    def _refused(exc: LinkedInError) -> bool:
        """Un «no» de LinkedIn a cómo es el post, no a ti ni a la conexión."""
        return exc.status in REFUSED and not isinstance(exc, Duplicate)

    def _upload(self, token: str, author: str, item: Dict[str, Any], spec: Optional[Dict[str, Any]],
                files: Dict[str, bytes]) -> Dict[str, Any]:
        """Sube lo que acompaña al texto y devuelve cómo va en el post."""
        if not spec:
            return {}
        if spec["layout"] == card.LINK:  # LinkedIn no genera la tarjeta por API: título, descripción e imagen van aquí
            thumbnail = self.li.upload_image(token, author, files["thumb"]) if files else None
            return {"article": {"source": item["url"], "title": spec["title"], "description": spec["body"],
                                "thumbnail": thumbnail}}
        if "pdf" in files:
            return {"media": {"id": self.li.upload_document(token, author, files["pdf"]), "title": spec["title"]}}
        return {"media": {"id": self.li.upload_image(token, author, files["png"]), "altText": card.alt_text(spec)}}

    def _create(self, pid: int, token: str, author: str, text: str, content: Dict[str, Any]) -> str:
        """Envía el post, apuntándolo antes. Lo que no sea un «no» claro de LinkedIn se queda en duda."""
        self.db.update_post(pid, self.app.now(), sent_at=self.app.now().isoformat())
        try:
            return self.li.create_post(token, author, text, **content)
        except (Unconfirmed, Duplicate):
            raise
        except LinkedInError:
            self.db.update_post(pid, self.app.now(), sent_at=None)
            raise
        except Exception as exc:
            raise Unconfirmed(0, f"fallo al enviar el post: {exc}") from exc

    def session(self) -> Tuple[str, str]:
        """(token, URN del autor) o NeedsAuth si no hay permiso o ha caducado."""
        token = self.db.get_meta("li_token") or {}
        profile = self.db.get_meta("li_profile") or {}
        if not token.get("access_token") or not profile.get("sub"):
            raise NeedsAuth("LinkedIn no está conectado")
        expires = parse_date(token.get("expires_at"))
        if expires and expires <= self.app.now():
            raise NeedsAuth("El permiso de LinkedIn ha caducado")
        return token["access_token"], f"urn:li:person:{profile['sub']}"
