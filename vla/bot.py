"""Conversación con el dueño por Telegram: comandos, botones y respuestas de texto.

Solo atiende a VLA_TELEGRAM_CHAT_ID en su chat privado con el bot: el chat y el remitente
tienen que ser ese id (en un chat privado coinciden). Así, aunque el bot acabe en un grupo,
nadie más puede publicar en tu LinkedIn. El resto se ignora.
Lo rápido se responde aquí; lo que llama a Claude, a LinkedIn o a las fuentes va a la cola
del trabajador para no bloquear el bot.

Un borrador conserva sus botones hasta que sale de tus manos o llega la versión nueva: si algo falla
por el camino, sigue ahí para decidir.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from . import buttons, http, slots
from .buttons import QUICK, STAMP, post_version
from .db import CLOSED, EDITABLE, times_by_hand
from .linkedin import parse_callback
from .sources import KIND_LABEL, metrics_line
from .telegram import esc
from .util import parse_date, shorten
from .writer import too_long

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger("vla.bot")

HELP = """🤖 <b>Agente de LinkedIn</b>

Busco novedades (modelos de IA, repos que despegan, noticias tech y lo que publicas tú), redacto un post con Claude, le preparo una imagen y te lo mando aquí. En tu LinkedIn solo se publica lo que apruebas, ahora o a la hora que elijas.

<b>Pedir un post</b>
/borrador · sobre lo mejor que tenga ahora
/idea · sobre algo que me cuentas tú
/temas · elegir entre lo que he encontrado
/repos · sobre uno de tus repos
O pégame un enlace, con una indicación al lado si quieres.

<b>Cambiar un borrador</b>
Pulsa «Cambios», o responde a su mensaje con lo que quieras cambiar o con el texto ya corregido.
/estilo · reglas para todos los posts

<b>Lo demás</b>
/cola · lo que espera tu decisión y lo programado
/recoger · buscar novedades ahora
/linkedin · conectar o renovar el permiso de LinkedIn
/estado · cómo va todo
/cancelar · olvidar la respuesta que estoy esperando"""

COMMANDS = [
    ("borrador", "Preparar un post ahora"),
    ("idea", "Un post sobre algo que me cuentas"),
    ("temas", "Elegir entre los temas que tengo"),
    ("repos", "Escribir sobre uno de tus repos"),
    ("cola", "Lo pendiente y lo programado"),
    ("estilo", "Reglas para todos los posts"),
    ("recoger", "Buscar novedades ahora"),
    ("linkedin", "Conectar o renovar LinkedIn"),
    ("estado", "Cómo va todo"),
    ("ayuda", "Qué puedo hacer"),
]

ASK_CHANGES = ("✏️ ¿Qué cambio? Escríbemelo y lo rehago, o elige una de estas.\n"
               "Si lo prefieres, pégame el texto entero ya corregido y lo dejo tal cual.")
ASK_WHEN = "🕒 ¿Cuándo lo publico? Por ejemplo: 18:30, mañana 9:00, jueves 10:15 o 24/12 9:00."
ASK_IDEA = "💡 Cuéntame de qué va: qué ha pasado, qué opinas y qué quieres que se entienda. Yo lo ordeno."
BUSY = "Ya estoy en ello"
CHANGED = "Ese botón es de una versión anterior: usa el del último borrador"
UNDECIDED = "Tienes un borrador sin decidir: publícalo, prográmalo, cámbialo o descártalo."

# Una respuesta así de larga es el post reescrito, no una indicación.
REPLACE_MIN_CHARS = 300
REPLACE_MIN_RATIO = 0.6
MIN_IDEA = 20
MAX_RULES, MAX_RULE_CHARS = 20, 300
AWAITING_TTL = timedelta(hours=12)  # una pregunta sin contestar deja de esperar
MAX_QUEUE = 8

URL_RE = re.compile(r"https?://[^\s<>\"]+")

# Lo que espera cada botón: con otro estado, el botón es antiguo y no hace nada.
EXPECTED = {
    "publish": (*EDITABLE, "scheduled", "unconfirmed"),
    "discard": (*EDITABLE, "unconfirmed"),
    "unschedule": ("scheduled",),
    "yes": ("unconfirmed",),
    "revive": CLOSED,
    **{action: EDITABLE for action in ("when", "at", "hour", "back", "show", "changes", "quick", "other",
                                       "image", "carousel", "undo")},
}
# Aprueban lo que tienes delante, o llevan a un botón que lo aprueba: van con la huella de esa versión.
SIGNED = ("publish", "when", "at", "hour", "back")

STATUS_LABEL = {
    "review": "esperando tu revisión",
    "scheduled": "programado",
    "publishing": "publicándose",
    "failed": "con error",
    "unconfirmed": "por confirmar",
    "published": "publicado",
    "discarded": "descartado",
    "expired": "caducado",
}


class Bot:
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db
        self.tg = app.tg
        self.chat_id = str(app.cfg.telegram_chat_id)

    # --- bucle --------------------------------------------------------------

    def poll_forever(self) -> None:
        if not self.app.cfg.telegram_token:
            log.warning("Sin VLA_TELEGRAM_TOKEN: el bot no escucha")
            return
        self.tg.set_commands(COMMANDS)
        offset = self.db.get_meta("tg_offset")
        backoff = 5
        while not self.app.stop.is_set():
            try:
                updates = self.tg.updates(offset)
                backoff = 5
            except Exception as exc:  # TelegramError, JSON roto…: el hilo del bot no puede morir
                log.warning("Telegram: %s", exc)
                self.app.stop.wait(backoff)
                backoff = min(backoff * 2, 120)
                continue
            for upd in updates:
                offset = upd["update_id"] + 1
                try:
                    self.db.set_meta("tg_offset", offset)  # antes de actuar: un fallo a medias no se repite
                    self.handle(upd)
                except Exception as exc:
                    log.exception("Error atendiendo a Telegram")
                    self.app.tell(f"⚠️ No he podido con eso: {esc(http.redact(str(exc))[:300])}")

    # --- despacho -----------------------------------------------------------

    def authorized(self, chat: Dict[str, Any], sender: Dict[str, Any]) -> bool:
        return str(chat.get("id", "")) == self.chat_id and str(sender.get("id", "")) == self.chat_id

    def handle(self, upd: Dict[str, Any]) -> None:
        if "callback_query" in upd:
            cq = upd["callback_query"]
            if not self.authorized(cq.get("message", {}).get("chat", {}), cq.get("from", {})):
                log.warning("Botón no autorizado: chat %s, usuario %s",
                            cq.get("message", {}).get("chat", {}).get("id"), cq.get("from", {}).get("id"))
                return
            toast = "No he podido: mira el último mensaje"
            try:
                toast = self.on_button(cq.get("data") or "", cq.get("message", {}).get("message_id"))
            finally:
                self.tg.answer(cq["id"], toast)
            return
        msg = upd.get("message") or {}
        if not self.authorized(msg.get("chat", {}), msg.get("from", {})):
            log.warning("Mensaje no autorizado: chat %s, usuario %s",
                        msg.get("chat", {}).get("id"), msg.get("from", {}).get("id"))
            return
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            self.tg.send("Solo entiendo texto y enlaces. /ayuda")
        elif text.startswith("/"):
            command, *rest = text.split(None, 1)
            self.on_command(command.split("@")[0].lower(), rest[0].strip() if rest else "")
        else:
            self.on_text(text, msg.get("message_id"), (msg.get("reply_to_message") or {}).get("message_id"))

    def on_command(self, command: str, arg: str = "") -> None:
        app = self.app
        if command in ("/start", "/ayuda", "/help"):
            self.tg.send(HELP)
        elif command == "/estado":
            self.tg.send(app.status_text())
        elif command == "/temas":
            self.show_topics()
        elif command == "/repos":
            self.show_repos()
        elif command == "/cola":
            self.show_queue()
        elif command == "/estilo":
            self.style(arg)
        elif command == "/idea":
            self.idea(arg)
        elif command == "/borrador":
            waiting = self.db.open_post()
            if waiting:
                app.present(waiting, UNDECIDED)
            else:
                self.work("✍️ Preparo un borrador. Tardo un minuto o dos.", "el borrador", app.draft, True)
        elif command == "/recoger":
            self.work("🔎 Busco novedades.", "la búsqueda de novedades", self.collect_and_report)
        elif command == "/linkedin":
            self.connect_linkedin()
        elif command in ("/cancelar", "/saltar"):
            self.db.set_meta("awaiting", None)
            self.tg.send("Hecho.")
        else:
            self.tg.send("No conozco ese comando. /ayuda")

    def work(self, text: str, name: str, fn: Any, *args: Any) -> str:
        """Encarga un trabajo y te lo cuenta. Si ese mismo ya está en marcha, solo lo dice."""
        if self.app.doing(name, *args):
            return BUSY
        self.app.tell(text)
        self.app.enqueue(name, fn, *args)
        return ""

    def wait_for(self, mode: str, **fields: Any) -> None:
        """Tu próximo mensaje de texto contesta a esto."""
        self.db.set_meta("awaiting", {"mode": mode, "at": self.app.now().isoformat(), **fields})

    # --- comandos -----------------------------------------------------------

    def collect_and_report(self) -> None:
        new = self.app.collect()
        if not new:
            self.tg.send("No hay temas nuevos desde la última búsqueda. /temas para ver lo que tengo.")
            return
        detail = " · ".join(f"{n} {KIND_LABEL.get(k, k).lower()}" for k, n in sorted(new.items()))
        self.tg.send(f"📥 {sum(new.values())} temas nuevos: {esc(detail)}. /temas para verlos.")

    def connect_linkedin(self) -> None:
        try:
            url = self.app.start_auth()
        except RuntimeError as exc:
            self.tg.send(f"❌ {esc(exc)}")
            return
        host = urllib.parse.urlsplit(self.app.cfg.linkedin_redirect_uri).netloc
        self.tg.send(
            "🔐 <b>Conectar LinkedIn</b>\n"
            f"1. Abre <a href=\"{esc(url)}\">este enlace</a> y acepta.\n"
            f"2. LinkedIn te llevará a una página de {esc(host)}. Puede salir un error 404: es normal.\n"
            "3. Copia la dirección completa de esa página y pégamela aquí.\n"
            "El enlace vale 30 minutos y solo sirve una vez."
        )

    def show_topics(self) -> None:
        groups = self.app.topics()
        if not groups:
            self.tg.send("No tengo temas ahora mismo. /recoger para buscar.")
            return
        lines = ["📰 <b>Temas para los próximos posts</b> · elige un número y redacto el post"]
        flat: List[Tuple[str, str]] = []
        for kind, group in groups:
            lines += ["", f"<b>{esc(KIND_LABEL[kind])}</b>"]
            for item in group:
                flat.append((str(len(flat) + 1), f"item:{item['id']}"))
                metrics = metrics_line(item)
                lines.append(f"{flat[-1][0]}. <a href=\"{esc(item['url'])}\">{esc(shorten(item['title'], 90))}</a>"
                             + (f" · {esc(metrics)}" if metrics and kind != "ai" else ""))
        self.tg.send("\n".join(lines), [flat[i:i + 6] for i in range(0, len(flat), 6)])

    def show_repos(self) -> None:
        repos = self.db.own_items(self.app.fresh_since())
        if not repos:
            self.tg.send("No tengo repos tuyos. Revisa VLA_GITHUB_OWNERS y busca con /recoger.")
            return
        published = self.db.last_published()
        lines = ["📦 <b>Tus repos</b> · elige uno y redacto el post"]
        keys = []
        for item in repos[:10]:
            when = parse_date(published.get(item["key"].split("@")[0]))
            mark = f" · último post, el {when:%d/%m}" if when else ""
            lines.append(f"• <a href=\"{esc(item['url'])}\">{esc(item['title'])}</a>{mark}")
            keys.append([(f"✍️ {shorten(item['title'].split('/')[-1], 40)}", f"item:{item['id']}")])
        self.tg.send("\n".join(lines), keys)

    def show_queue(self) -> None:
        """Lo que está en tu mano (por decidir, con error o en duda) y lo programado, cada uno con sus botones."""
        posts = self.db.posts_in("unconfirmed", "failed", "review", "scheduled")
        if not posts:
            self.tg.send(f"No hay nada pendiente ni programado. El próximo borrador llega {self.app.next_draft()}.")
            return
        order = ("unconfirmed", "failed", "review", "scheduled")
        for post in sorted(posts, key=lambda p: order.index(p["status"]))[:MAX_QUEUE]:
            self.app.present(post)
        if len(posts) > MAX_QUEUE:
            self.tg.send(f"Y {len(posts) - MAX_QUEUE} más: decide estos y vuelve a pedirme /cola.")

    def style(self, arg: str) -> None:
        """Las reglas que Claude aplica en todos los posts: enseñarlas o añadir una."""
        rules = self.db.rules()
        if arg:
            if len(arg) > MAX_RULE_CHARS or len(rules) >= MAX_RULES:
                self.tg.send(f"No me cabe: son {MAX_RULES} reglas como mucho, de hasta {MAX_RULE_CHARS} caracteres.")
                return
            self.db.add_rule(self.app.now(), " ".join(arg.split()))
            rules = self.db.rules()
        if not rules:
            self.tg.send("🎨 Todavía no hay reglas de estilo. Añade una con /estilo y lo que quieras, por ejemplo:\n"
                         "<code>/estilo No uses emojis</code>\n"
                         "La aplico a partir del próximo borrador. Además, aprendo de lo que cambias en cada uno.")
            return
        lines = [("✅ Apuntado. " if arg else "") + "🎨 <b>Reglas para todos tus posts</b>"]
        lines += [f"{i}. {esc(rule['text'])}" for i, rule in enumerate(rules, 1)]
        flat = [(f"🗑 {i}", f"rule:{rule['id']}") for i, rule in enumerate(rules, 1)]
        self.tg.send("\n".join(lines), [flat[i:i + 5] for i in range(0, len(flat), 5)])

    def idea(self, text: str) -> None:
        if len(text) < MIN_IDEA:
            self.wait_for("idea")
            self.tg.send(ASK_IDEA)
            return
        self.work("💡 Preparo un post con eso.", "tu idea", self.app.draft_idea, text)

    # --- botones ------------------------------------------------------------

    def on_button(self, data: str, message_id: Optional[int]) -> str:
        """Hace lo que pide un botón y devuelve el aviso que sale en pantalla («» si no hace falta)."""
        action, _, rest = data.partition(":")
        raw_id, _, value = rest.partition(":")
        if not raw_id.isdigit():
            return "Botón no válido"
        target = int(raw_id)
        if action in ("item", "own"):  # «own», en los mensajes de la 0.1.0
            item = self.db.item(target)
            if not item:
                return "Ese tema ya no existe"
            return self.work(f"✍️ Preparo un post sobre «{esc(shorten(item['title'], 80))}».",
                             f"post sobre el tema {target}", self.app.draft, True, True, target)
        if action == "rule":
            if not self.db.drop_rule(target):
                return "Esa regla ya no está"
            self.tg.edit_buttons(message_id)
            self.style("")
            return "Regla borrada"
        if action not in EXPECTED:
            return "Acción desconocida"
        post = self.db.post(target)
        if not post:
            return "Ese borrador ya no existe"
        if post["status"] not in EXPECTED[action]:
            if post["status"] in CLOSED:
                self.tg.edit_buttons(message_id, buttons.revive(post))
            elif message_id != post["message_id"] or post["status"] == "published":
                self.tg.edit_buttons(message_id)
            return f"Ese borrador ya está {STATUS_LABEL.get(post['status'], post['status'])}"
        if post["status"] == "unconfirmed" and action != "yes" and message_id != post["message_id"]:
            # Un «Publicar» que se quedó en un mensaje anterior no contesta a si ya había salido.
            self.tg.edit_buttons(message_id)
            self.app.show(post["id"])
            return "Antes dime si ya ha salido"
        if action in SIGNED:
            version, _, value = value.partition(":")
            if version != post_version(post):
                self.tg.edit_buttons(message_id)
                return CHANGED
        self.touch(post)
        return getattr(self, f"do_{action}")(post, message_id, value) or ""

    def touch(self, post: Dict[str, Any]) -> None:
        """Estás con ese borrador: que no caduque en el próximo turno."""
        self.db.update_post(post["id"], self.app.now(), touched=self.app.now().isoformat())

    def clear(self, post: Dict[str, Any], message_id: Optional[int]) -> None:
        """Quita los botones del mensaje que has tocado y los del mensaje del borrador, si es otro."""
        for mid in {message_id, post["message_id"]}:
            self.tg.edit_buttons(mid)

    def do_publish(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> Optional[str]:
        # El estado cambia aquí, antes de encolar: un segundo clic ya no publica dos veces.
        if not self.app.publisher.approve(post["id"], post_version(post)):
            return CHANGED
        busy = self.app.busy
        self.app.tell("🚀 Publicando en LinkedIn…" + (f" En cuanto acabe con: {esc(busy)}." if busy else ""))
        self.app.publisher.enqueue(post["id"])
        self.clear(post, message_id)
        return None

    def taken(self) -> List[datetime]:
        """Las horas a las que ya sale un post."""
        return [at for at in (parse_date(post["publish_at"]) for post in self.db.posts_in("scheduled")) if at]

    def do_when(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> str:
        now = self.app.now()
        options = slots.next_slots(now, slots.parse_times(self.app.cfg.publish_times), self.taken())
        self.tg.edit_buttons(message_id, buttons.times(post, options, now))
        return "Elige cuándo"

    def do_at(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> Optional[str]:
        try:
            at = datetime.strptime(value, STAMP).replace(tzinfo=self.app.now().tzinfo)
        except ValueError:
            return "Botón no válido"
        problem = "Esa hora ya ha pasado" if at <= self.app.now() else "A esa hora ya sale otro" if at in self.taken() else ""
        if problem:
            self.do_when(post, message_id, "")
            return f"{problem}: elige otra"
        return self.schedule(post, at, message_id)

    def do_hour(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> None:
        self.wait_for("when", id=post["id"], version=post_version(post), message=message_id)
        self.tg.send(ASK_WHEN)

    def do_back(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> None:
        self.tg.edit_buttons(message_id, buttons.review(post, self.app.images_on, self.db.has_versions(post["id"])))

    def do_show(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> None:
        self.app.show(post["id"])

    def schedule(self, post: Dict[str, Any], at: datetime, message_id: Optional[int]) -> Optional[str]:
        """Aprueba el post para esa hora. Los botones quedan en `message_id`, el mensaje que enseña esa versión."""
        if not self.app.publisher.approve(post["id"], post_version(post), "scheduled", at):
            return CHANGED
        until = self.app.permission_until()
        warning = ""
        if not self.app.cfg.dry_run and (until is None or until <= at):
            state = "no está conectado" if until is None else f"solo me deja publicar hasta el {until:%d/%m a las %H:%M}"
            warning = f"\n⚠️ LinkedIn {state}: renueva el permiso con /linkedin antes de esa hora."
        if message_id != post["message_id"]:
            self.tg.edit_buttons(post["message_id"])
            self.db.update_post(post["id"], self.app.now(), message_id=message_id, shown=post_version(post))
        self.tg.edit_buttons(message_id, buttons.scheduled(post))
        self.app.tell(f"🕒 Programado: sale {slots.label(at, self.app.now())}. En /cola puedes adelantarlo o quitarlo.{warning}")
        return None

    def do_unschedule(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> Optional[str]:
        if not self.db.move_post(post["id"], self.app.now(), ("scheduled",), "review", publish_at=None, message_id=None):
            return "Ya está saliendo"
        self.clear(post, message_id)
        self.app.show(post["id"], "Fuera de la cola: vuelve a estar en tu mano.")
        return None

    def do_yes(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> None:
        if self.app.publisher.confirm(post["id"]):
            self.clear(post, message_id)
            self.tg.send("✅ Apuntado como publicado.")

    def do_discard(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> None:
        if self.app.close(post, "discarded", EXPECTED["discard"], message_id):
            self.tg.send(f"🗑 Descartado. El próximo llega {self.app.next_draft()} (o pídelo con /borrador). "
                         "Si ha sido sin querer, puedes recuperarlo en su mensaje.")

    def do_revive(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> None:
        if self.app.revive(post):
            self.clear(post, message_id)
            self.app.show(post["id"])

    def do_changes(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> None:
        self.wait_for("changes", id=post["id"])
        self.tg.send(ASK_CHANGES, buttons.quick(post))

    def do_quick(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> str:
        if value not in QUICK:
            return "Botón no válido"
        self.db.set_meta("awaiting", None)
        self.tg.edit_buttons(message_id)
        label, request = QUICK[value]
        return self.redo(post, request, f"{label}: rehago el borrador.")

    def do_other(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> str:
        return self.work("🔀 Busco otro tema. Este borrador se queda hasta que lo tenga.",
                         f"otro tema en vez del #{post['id']}", self.app.other_topic, post["id"])

    def do_image(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> str:
        return self.work("🎨 Preparo otra imagen.", f"otra imagen para el #{post['id']}", self.app.new_image, post["id"])

    def do_carousel(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> str:
        return self.work("📑 Lo cuento en un carrusel.", f"carrusel del #{post['id']}", self.app.carousel, post["id"])

    def do_undo(self, post: Dict[str, Any], message_id: Optional[int], value: str) -> str:
        return self.work("↩️ Vuelvo a la versión anterior.", f"versión anterior del #{post['id']}", self.app.undo, post["id"])

    # --- texto libre --------------------------------------------------------

    def on_text(self, text: str, message_id: Optional[int], reply_to: Optional[int] = None) -> None:
        app = self.app
        code, _, error = parse_callback(text)
        if (code or error) and self.db.get_meta("li_auth"):
            # El código de LinkedIn no se queda en el chat.
            self.tg.delete(message_id)
            self.work("🔐 Conectando con LinkedIn…", "conectar LinkedIn", app.finish_auth, text)
            return
        answered = self.db.post_by_message(reply_to) if reply_to else None
        if answered and answered["status"] in EDITABLE:
            self.db.set_meta("awaiting", None)
            self.touch(answered)
            self.change(answered, text)
            return
        if self.answer(text):
            return
        links = URL_RE.findall(text)
        note = " ".join(URL_RE.sub(" ", text).split())
        if len(links) == 1 and len(note) < REPLACE_MIN_CHARS:  # más largo, parece un borrador corregido
            self.work("🔗 Leo esa página y preparo un post.", "el post sobre tu enlace", app.draft_link,
                      links[0].rstrip(".,;:!?)»"), note)
            return
        self.tg.send("No sé qué hacer con eso.\n"
                     "• Para cambiar un borrador, pulsa «Cambios» o responde a su mensaje.\n"
                     "• Para un post sobre algo tuyo, /idea y lo que quieras contar.\n"
                     "• Para un post sobre una página, pégame solo su enlace.\n/ayuda para ver el resto.")

    def answer(self, text: str) -> bool:
        """Tu respuesta a lo último que te he preguntado. False si no espero nada (o ya no viene a cuento)."""
        awaiting = self.db.get_meta("awaiting")
        if not awaiting:
            return False
        self.db.set_meta("awaiting", None)
        asked = parse_date(awaiting.get("at"))
        if not asked or self.app.now() - asked > AWAITING_TTL:
            return False
        if awaiting["mode"] == "idea":
            self.idea(text)
            return True
        post = self.db.post(int(awaiting["id"]))
        if not post or post["status"] not in EDITABLE:
            return False
        self.touch(post)
        if awaiting["mode"] == "when":
            self.answer_when(post, text, awaiting["version"], awaiting.get("message") or post["message_id"])
        else:
            self.change(post, text)
        return True

    def answer_when(self, post: Dict[str, Any], text: str, version: str, message_id: Optional[int]) -> None:
        at = slots.parse_when(text, self.app.now())
        if version != post_version(post):
            self.tg.send("El borrador ha cambiado desde que me lo pediste: prográmalo desde su último mensaje.")
        elif not at:
            self.wait_for("when", id=post["id"], version=version, message=message_id)
            self.tg.send(f"No entiendo esa hora, ya ha pasado o queda a más de {slots.MAX_AHEAD.days} días.\n{ASK_WHEN}")
        else:
            problem = self.schedule(post, at, message_id)
            if problem:
                self.tg.send(problem)

    def change(self, post: Dict[str, Any], text: str) -> None:
        """Lo que quieres cambiar de un borrador, o el texto entero ya corregido."""
        if len(text) < REPLACE_MIN_CHARS or len(text) < REPLACE_MIN_RATIO * len(post["text"]):
            toast = self.redo(post, text, "✏️ Rehago el borrador con tus cambios.")
            if toast:
                self.tg.send(toast)
            return
        extra = too_long(text)
        if extra:
            self.wait_for("changes", id=post["id"])
            self.tg.send(f"A tu texto le sobran {extra} caracteres para LinkedIn. Mándamelo más corto y lo uso tal cual.")
        elif self.app.replace_text(post["id"], text):
            self.app.show(post["id"], "✍️ Uso tu texto tal cual.")
        else:
            self.tg.send("Ese borrador ya no se puede cambiar.")

    def redo(self, post: Dict[str, Any], request: str, text: str) -> str:
        return self.work(text, f"los cambios del #{post['id']}", self.app.redo, post["id"], request,
                         times_by_hand(post))
