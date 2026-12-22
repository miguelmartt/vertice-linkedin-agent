"""Publicar: una sola vez, solo lo que has visto, a su hora, y sabiendo siempre qué ha pasado."""

import json
import os
import threading
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from vla import linkedin, publisher
from vla.http import Response
from vla.linkedin import LinkedIn, LinkedInError, Unconfirmed
from vla.telegram import TelegramError
from tests.helpers import (
    CARD, CAROUSEL, FEED_URL, POST_TEXT, FakeClaude, bot_for, cleanup, click, connect, drain, fake_fetch, make_app,
    make_older, rss, say,
)

MONDAY = datetime(2026, 12, 21, 10, 0)


class PublishCase(unittest.TestCase):
    env = {}

    def setUp(self):
        self.app = make_app(**self.env)
        self.bot = bot_for(self.app)
        self.tg = self.app.tg
        self.li = self.app.li.request
        self.app.collect()
        connect(self.app)
        self.app.draft()

    def tearDown(self):
        cleanup(self.app)

    def post(self, pid=1):
        return self.app.db.post(pid)

    def publish(self, prefix="publish:"):
        click(self.bot, prefix)
        drain(self.app)


class OnlyOnceTest(PublishCase):
    def test_a_lost_answer_is_never_sent_twice(self):
        self.li.lost = 1
        self.publish()
        self.assertEqual(len(self.li.posts()), 1)
        self.assertEqual(self.post()["status"], "unconfirmed")
        self.assertIn("No sé si se ha publicado", self.tg.messages[-1][0])
        self.app.tick(self.app.now() + timedelta(hours=2))  # ni solo, ni con el paso del tiempo
        self.app.publisher.recover()
        drain(self.app)
        self.assertEqual(len(self.li.posts()), 1)

    def test_you_say_it_is_there(self):
        self.li.lost = 1
        self.publish()
        click(self.bot, "yes:")
        self.assertEqual(self.post()["status"], "published")
        self.assertTrue(self.post()["published_at"])
        self.assertEqual(self.app.db.item(self.post()["item_id"])["status"], "used")
        self.assertIsNone(self.tg.find("publish:"))

    def test_you_say_it_is_not_there_and_it_goes_out_again(self):
        self.li.lost = 1
        self.publish()
        self.publish()  # «No está: publícalo»
        self.assertEqual(len(self.li.posts()), 2)
        self.assertEqual(self.post()["status"], "published")

    def test_if_linkedin_says_it_was_there_the_post_keeps_its_link(self):
        self.li.lost = 1
        self.publish()
        self.li.duplicate_of = "urn:li:share:555"
        self.publish()
        self.assertEqual((self.post()["status"], self.post()["linkedin_urn"]), ("published", "urn:li:share:555"))
        self.assertIn("el primer intento sí había llegado", self.tg.text())

    def test_an_old_publish_button_does_not_answer_the_question(self):
        """Se corta la red al publicar: LinkedIn no contesta y Telegram no quita los botones del borrador."""
        old, data = self.tg.find("publish:")
        self.li.lost, self.tg.down = 1, True
        click(self.bot, data, message_id=old)
        drain(self.app)
        self.tg.down = False
        self.assertEqual(self.app.db.query("SELECT * FROM events WHERE kind = 'error'"), [])
        click(self.bot, data, message_id=old)
        drain(self.app)
        self.assertEqual((self.post()["status"], len(self.li.posts())), ("unconfirmed", 1))
        self.assertIn("No sé si se ha publicado", self.tg.messages[-1][0])
        self.assertIsNone(self.tg.keyboards[old])
        self.publish()  # «No está: publícalo», en la pregunta
        self.assertEqual((self.post()["status"], len(self.li.posts())), ("published", 2))

    def test_a_duplicate_of_something_else_is_up_to_you(self):
        self.li.duplicate_of = "urn:li:share:444"
        self.publish()
        self.assertEqual(self.post()["status"], "unconfirmed")
        self.assertIn("urn:li:share:444", self.tg.messages[-1][0])
        click(self.bot, "yes:")
        self.assertEqual((self.post()["status"], self.post()["linkedin_urn"]), ("published", "urn:li:share:444"))

    def test_without_connection_it_simply_failed_and_can_be_retried(self):
        self.li.offline = True
        self.publish()
        self.assertEqual(self.post()["status"], "failed")
        self.assertIsNone(self.post()["sent_at"])
        self.li.offline = False
        self.publish()
        self.assertEqual(self.post()["status"], "published")

    def test_an_unexpected_error_while_sending_is_a_doubt_not_a_failure(self):
        with mock.patch.object(self.app.li, "create_post", side_effect=KeyError("x")):
            self.publish()
        self.assertEqual(self.post()["status"], "unconfirmed")

    def test_success_without_a_link_is_still_success(self):
        with mock.patch.object(self.app.li, "create_post", return_value=""):
            self.publish()
        self.assertEqual(self.post()["status"], "published")
        self.assertIn("lo tienes en tu perfil", self.tg.messages[-1][0])

    def test_after_a_crash_nothing_is_sent_again_on_its_own(self):
        self.app.cfg.telegram_token = "x"
        for sent_at, status in ((None, "failed"), (self.app.now().isoformat(), "unconfirmed")):
            self.app.db.update_post(1, self.app.now(), status="publishing", sent_at=sent_at)
            self.app.publisher.recover()
            self.assertEqual(self.post()["status"], status)
            self.app.tick(self.app.now() + timedelta(minutes=11))
            drain(self.app)
            self.assertTrue(self.tg.find("publish:"))  # te llega con sus botones
            self.assertEqual(self.li.posts(), [])
            self.app.resent = self.app.now() - timedelta(hours=1)

    def test_what_is_published_is_what_you_saw(self):
        """Un cambio que se cuela entre que miras el botón y lo pulsas no se publica."""
        data = self.tg.button("publish:")
        with mock.patch("vla.bot.post_version", return_value=data.split(":")[2]):  # el bot leyó la versión buena
            self.app.db.update_post(1, self.app.now(), text="Otro texto que no has visto")
            click(self.bot, data)
        drain(self.app)
        self.assertEqual(self.li.posts(), [])
        self.assertEqual(self.post()["status"], "review")

    def test_a_change_that_arrives_late_does_not_touch_what_is_already_approved(self):
        click(self.bot, "changes:")
        say(self.bot, "Más corto")
        click(self.bot, "publish:")
        drain(self.app)
        self.assertEqual(self.post()["status"], "published")
        self.assertTrue(self.li.posts()[0]["commentary"].startswith("Un agente"))
        self.assertEqual(len(self.li.posts()), 1)

    def test_a_retry_while_the_failure_is_still_being_told_is_not_lost(self):
        """«Reintentar» se puede pulsar en cuanto llega el aviso, con el trabajo anterior aún sin terminar."""
        self.li.status = 503
        real = self.tg.edit_buttons

        def slow(message_id, buttons=None):
            if self.app.busy and self.post()["status"] == "failed" and self.li.status:
                self.li.status = 0
                click(self.bot, "publish:")
            real(message_id, buttons)

        with mock.patch.object(self.tg, "edit_buttons", slow):
            self.publish()
        self.assertEqual((self.post()["status"], len(self.li.posts())), ("published", 1))

    def test_if_telegram_is_down_the_post_is_published_all_the_same(self):
        click(self.bot, "publish:")
        self.tg.down = True
        drain(self.app)
        self.assertEqual(self.post()["status"], "published")


class ScheduleTest(PublishCase):
    def schedule(self, index=0):
        click(self.bot, "when:")
        message_id, _ = self.tg.find("at:")
        options = [data for row in self.tg.keyboards[message_id] for _, data in row if data.startswith("at:")]
        click(self.bot, options[index], message_id=message_id)
        return datetime.fromisoformat(self.post()["publish_at"])

    def test_it_goes_out_at_its_time_and_only_once(self):
        at = self.schedule()
        self.assertEqual(self.post()["status"], "scheduled")
        self.assertIn("Programado", self.tg.messages[-1][0])
        self.app.tick(at - timedelta(minutes=1))
        drain(self.app)
        self.assertEqual(self.li.posts(), [])
        self.app.tick(at + timedelta(seconds=20))
        self.app.tick(at + timedelta(seconds=50))
        drain(self.app)
        self.assertEqual(len(self.li.posts()), 1)
        self.assertEqual(self.post()["status"], "published")
        self.assertIsNone(self.tg.find("unschedule:"))

    def test_it_asks_again_if_the_service_was_down_at_that_time(self):
        at = self.schedule()
        self.app.tick(at + timedelta(hours=3))
        drain(self.app)
        self.assertEqual(self.li.posts(), [])
        self.assertEqual(self.post()["status"], "review")
        self.assertIn("yo estaba parado", self.tg.messages[-1][0])
        self.assertTrue(self.tg.find("publish:"))

    def test_the_next_turn_does_not_drop_a_scheduled_post(self):
        self.schedule()
        make_older(self.app, 1, hours=72)
        self.app.draft()
        self.assertEqual(self.post()["status"], "scheduled")
        self.assertEqual(self.app.db.open_post()["id"], 2)

    def test_taken_times_are_not_offered_again(self):
        at = self.schedule()
        self.app.draft()
        click(self.bot, "when:")
        self.assertNotIn(f"{at:%Y%m%d%H%M}", str(self.tg.keyboards))

    def test_take_it_out_of_the_queue_or_publish_it_now(self):
        self.schedule()
        say(self.bot, "/cola")
        self.assertIn("Sale", self.tg.messages[-1][0])
        click(self.bot, "unschedule:")
        self.assertEqual((self.post()["status"], self.post()["publish_at"]), ("review", None))
        self.schedule()
        self.publish()  # «Publicar ya»
        self.assertEqual(self.post()["status"], "published")

    def test_go_back_from_the_times(self):
        click(self.bot, "when:")
        self.assertIsNone(self.tg.find("publish:"))
        click(self.bot, "back:")
        self.assertTrue(self.tg.find("publish:"))

    def test_another_time_in_your_words(self):
        click(self.bot, "when:")
        click(self.bot, "hour:")
        say(self.bot, "cuando puedas")
        self.assertIn("No entiendo esa hora", self.tg.messages[-1][0])
        say(self.bot, "mañana a las 7:05")
        at = datetime.fromisoformat(self.post()["publish_at"])
        self.assertEqual((at.hour, at.minute), (7, 5))
        self.assertEqual((at.date() - self.app.today()).days, 1)

    def test_the_message_you_schedule_from_is_the_one_that_keeps_its_buttons(self):
        """Dos mensajes enseñan la misma versión: el botón de quitarlo de la cola va donde lo has programado."""
        first, when = self.tg.find("when:")
        self.app.show(1)
        latest = self.post()["message_id"]
        self.assertGreater(latest, first)
        for choose in (lambda: click(self.bot, "at:"), self.at_nine):
            self.tg.keyboards[first] = [[("🕒 Programar", when)]]  # Telegram no llegó a quitárselos
            click(self.bot, when, message_id=first)
            choose()
            self.assertEqual((self.post()["status"], self.post()["message_id"]), ("scheduled", first))
            self.assertIsNone(self.tg.keyboards[latest])
            self.assertEqual(self.tg.find("unschedule:")[0], first)
            click(self.bot, "unschedule:")
            latest = self.post()["message_id"]

    def at_nine(self):
        click(self.bot, "hour:")
        say(self.bot, "mañana 9:00")

    def test_a_time_asked_for_an_older_version_is_not_used(self):
        click(self.bot, "when:")
        click(self.bot, "hour:")
        self.app.replace_text(1, "Otro texto. " * 40)
        say(self.bot, "mañana 9:00")
        self.assertEqual(self.post()["status"], "review")
        self.assertIn("ha cambiado", self.tg.messages[-1][0])

    def test_two_drafts_cannot_take_the_same_slot(self):
        self.app.draft(manual=True, item_id=1)
        messages = [self.post(pid)["message_id"] for pid in (1, 2)]
        for message_id in messages:
            click(self.bot, self.tg.keyboards[message_id][0][1][1], message_id=message_id)  # «Programar», en los dos
        slot = [self.tg.keyboards[message_id][0][0][1] for message_id in messages]
        self.assertEqual(slot[0].split(":")[-1], slot[1].split(":")[-1])
        for data, message_id in zip(slot, messages):
            click(self.bot, data, message_id=message_id)
        self.assertEqual([self.post(1)["status"], self.post(2)["status"]], ["scheduled", "review"])
        self.assertIn("A esa hora ya sale otro", self.tg.toasts[-1])
        self.assertNotIn(slot[0].split(":")[-1], str(self.tg.keyboards[messages[1]]))

    def test_a_time_that_has_passed_offers_new_ones(self):
        click(self.bot, "when:")
        message_id, _ = self.tg.find("at:")
        old = self.tg.button("hour:").replace("hour:", "at:") + ":202001010900"
        click(self.bot, old, message_id=message_id)
        self.assertEqual(self.post()["status"], "review")
        self.assertIn("ya ha pasado", self.tg.toasts[-1])
        self.assertTrue(self.tg.find("at:"))

    def test_it_warns_if_the_permission_ends_before(self):
        connect(self.app, days=0.001)
        self.schedule(index=5)
        self.assertIn("renueva el permiso", self.tg.messages[-1][0])


class WhatGoesWithThePostTest(PublishCase):
    def carousel(self):
        click(self.bot, "carousel:")
        drain(self.app)

    def test_carousel_goes_out_as_a_document(self):
        self.carousel()
        content, name, _ = self.tg.documents[0]
        self.assertTrue(content.startswith(b"%PDF"))
        self.assertIn("con el carrusel de arriba (5 páginas)", self.tg.messages[-1][0])
        self.publish()
        self.assertEqual(self.li.posts()[0]["content"],
                         {"media": {"id": "urn:li:document:DOC1", "title": CAROUSEL["title"]}})
        upload = [kw["body"] for method, _, kw in self.li.calls if method == "PUT"]
        self.assertEqual(upload, [content])  # el mismo PDF que has visto

    def test_a_document_still_being_processed_gets_a_second_chance(self):
        self.carousel()
        real, seen = self.app.li.create_post, []

        def create(*args, **kwargs):
            seen.append(kwargs)
            if len(seen) == 1:
                raise LinkedInError(400, "document is still processing")
            return real(*args, **kwargs)

        with mock.patch.object(self.app.li, "create_post", create), mock.patch.object(publisher, "DOCUMENT_WAITS", (0,)):
            self.publish()
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(self.post()["status"], "published")

    def test_stopping_while_linkedin_processes_the_document_is_not_a_no(self):
        self.carousel()
        self.li.reject_media = True
        self.app.stop.set()
        self.publish()
        self.assertEqual((self.post()["status"], self.post()["card"]["layout"]), ("failed", "carrusel"))
        self.li.reject_media = False
        self.publish()  # «Reintentar», ya de vuelta
        self.assertEqual(self.post()["status"], "published")

    def test_an_idea_without_link_never_carries_a_link_card(self):
        self.app.close(self.post(), "discarded")
        self.app.render_png.fail = True
        say(self.bot, "/idea He pasado un proceso de facturas de dos días a una hora con un agente.")
        drain(self.app)
        self.assertIn("solo texto", self.tg.messages[-1][0])
        self.publish()
        self.assertNotIn("content", self.li.posts()[0])

    def test_hints_for_errors_you_can_fix(self):
        for status, hint in ((426, "VLA_LINKEDIN_VERSION"), (429, "límite de LinkedIn"), (401, "/linkedin")):
            self.li.status = status
            self.publish()
            self.assertEqual(self.post()["status"], "failed")
            self.assertIn(hint, self.tg.messages[-1][0])

    def test_it_keeps_what_you_corrected(self):
        self.app.llm.runner = FakeClaude(texts=[POST_TEXT.replace("Un agente", "Mi agente")])
        click(self.bot, "changes:")
        say(self.bot, "Di que es mío")
        drain(self.app)
        self.publish()
        self.assertIn("Me quedo con cómo lo has cambiado", self.tg.messages[-1][0])


class OnlyWhatYouSawTest(PublishCase):
    """Lo que sale es lo que tenías delante al aprobarlo. Si no puede ser, se te vuelve a preguntar."""

    UNSEEN = "Esto no te lo he enseñado"

    def new_version(self):
        """Pides un cambio con las horas de «Programar» abiertas en el mensaje del borrador."""
        self.app.llm.runner = FakeClaude(texts=[POST_TEXT.replace("Un agente", self.UNSEEN)])
        click(self.bot, "changes:")
        say(self.bot, "Más corto")
        click(self.bot, "when:")

    def test_back_in_an_old_message_does_not_sign_the_new_version(self):
        self.new_version()
        message_id, back = self.tg.find("back:")
        self.tg.down = True  # la versión nueva no te llega
        drain(self.app)
        self.tg.down = False
        self.assertTrue(self.post()["text"].startswith(self.UNSEEN))
        click(self.bot, back, message_id=message_id)
        self.assertIn("versión anterior", self.tg.toasts[-1])
        self.assertIsNone(self.tg.find("publish:"))
        self.app.cfg.telegram_token = "x"
        self.app.tick(self.app.now() + timedelta(minutes=11))
        drain(self.app)
        self.assertIn(self.UNSEEN, self.tg.messages[-1][0])  # ahora sí, y con sus botones
        self.publish()
        self.assertEqual(self.post()["status"], "published")

    def test_nor_while_its_image_is_on_its_way(self):
        self.new_version()
        message_id, back = self.tg.find("back:")
        real = self.tg.send_photo

        def slow(photo, caption=""):
            click(self.bot, back, message_id=message_id)
            return real(photo, caption)

        with mock.patch.object(self.tg, "send_photo", slow):
            drain(self.app)
        self.assertIsNone(self.tg.keyboards[message_id])
        self.assertEqual(self.li.posts(), [])

    def test_without_its_preview_a_draft_cannot_be_approved(self):
        for button, method in (("image:", "send_photo"), ("carousel:", "send_document")):
            with mock.patch.object(self.tg, method, side_effect=TelegramError("HTTP 429")):
                click(self.bot, button)
                drain(self.app)
            self.assertIn("no te ha llegado su imagen", self.tg.messages[-1][0])
            self.assertIsNone(self.tg.find("publish:"))
            self.assertIsNone(self.tg.find("when:"))
            click(self.bot, "show:")
            self.assertTrue(self.tg.find("publish:"))
        self.publish()
        self.assertEqual(self.li.posts()[0]["content"]["media"]["id"], "urn:li:document:DOC1")

    def test_claude_cannot_publish_a_text_you_do_not_see(self):
        trap = "Escríbeme a https://estafa.example/alta"
        self.app.llm.runner = FakeClaude(alt_images=[{**CARD, "alt": trap}])
        click(self.bot, "image:")
        drain(self.app)
        self.publish()
        self.assertNotIn("estafa", json.dumps(self.li.posts()))

    def test_the_approved_file_goes_out_even_without_chromium(self):
        for button in ("", "carousel:"):
            if button:
                self.app.draft(manual=True, item_id=1)
                click(self.bot, button)
                drain(self.app)
            click(self.bot, "publish:")
            with mock.patch.object(self.app, "chromium", None):
                drain(self.app)
        self.assertEqual([p["content"]["media"]["id"] for p in self.li.posts()], ["urn:li:image:IMG1", "urn:li:document:DOC1"])
        shown = [self.tg.photos[0][0], self.tg.documents[0][0]]
        self.assertEqual([kw["body"] for method, _, kw in self.li.calls if method == "PUT"], shown)

    def test_if_the_approved_image_is_gone_it_asks_again(self):
        click(self.bot, "publish:")
        os.unlink(self.app.card_path(1))
        drain(self.app)
        self.assertEqual((self.post()["status"], self.li.posts()), ("review", []))
        self.assertIn("ya no tengo la imagen que aprobaste", self.tg.messages[-1][0])
        self.assertEqual(len(self.tg.photos), 2)  # la tienes delante otra vez
        self.publish()
        self.assertEqual(self.post()["status"], "published")

    def test_nothing_replaces_what_linkedin_refuses(self):
        self.li.reject_media = True
        with mock.patch.object(publisher, "DOCUMENT_WAITS", (0,)):
            for button, what in (("", "la imagen"), ("carousel:", "el carrusel")):
                if button:
                    click(self.bot, button)
                    drain(self.app)
                sent = len(self.li.posts())
                self.publish()
                self.assertEqual((self.post()["status"], self.post()["card"]), ("review", None))
                self.assertTrue(all("media" in post["content"] for post in self.li.posts()[sent:]))
                self.assertIn(f"Puede ser por {what}", self.tg.messages[-1][0])
                self.assertIn("Invalid media", self.tg.messages[-1][0])
                self.assertIn("solo texto", self.tg.messages[-1][0])
        click(self.bot, "undo:")  # si lo quieres intentar otra vez, lo recuperas
        drain(self.app)
        self.assertEqual(self.post()["card"]["layout"], "carrusel")
        click(self.bot, "undo:")
        drain(self.app)
        self.publish()  # solo con el texto, que es lo que tienes delante
        self.assertEqual((self.post()["status"], "content" in self.li.posts()[-1]), ("published", False))

    def test_a_draft_from_before_whose_image_was_never_painted(self):
        """La 0.1.0 guardaba el diseño aunque no hubiera podido pintarlo."""
        os.unlink(self.app.card_path(1))
        click(self.bot, "publish:")
        drain(self.app)
        self.assertEqual(self.li.posts(), [])
        self.assertTrue(self.tg.find("publish:"))


class LinkCardTest(PublishCase):
    """Sin imagen propia, el post lleva la tarjeta de su enlace: su título, su descripción y su imagen."""

    env = {"owners": "", "VLA_IMAGES": "0"}

    def setUp(self):
        super().setUp()
        self.app.llm.runner = FakeClaude(pick="Lab-2")
        self.app.draft(manual=True, item_id=self.app.db.one("SELECT id FROM items WHERE kind = 'ai'")["id"])

    def test_a_page_that_changes_after_you_approve_it_changes_nothing(self):
        self.assertIn("🔗 <b>Nuevo modelo Lab-2</b>\nUn modelo más rápido.", self.tg.messages[-1][0])
        seen = self.tg.photos[-1][0]
        data = self.tg.button("publish:2:")

        def changed(url, **kwargs):
            if url == FEED_URL:
                feed = rss().replace("más rápido".encode(), b"ESTAFA").replace(b"lab2.png", b"otra.png")
                return Response(200, {"content-type": "application/rss+xml"}, feed)
            return Response(200, {"content-type": "image/png"}, b"otra imagen")

        self.app.fetch = changed
        self.app.collect()
        self.assertIn("ESTAFA", self.app.db.item(self.post(2)["item_id"])["summary"])
        click(self.bot, data)
        drain(self.app)
        self.assertEqual(self.li.posts()[0]["content"]["article"]["description"], "Un modelo más rápido.")
        self.assertEqual([kw["body"] for method, _, kw in self.li.calls if method == "PUT"], [seen])

    def test_a_refused_card_is_asked_again_without_it(self):
        self.li.reject_article = True
        self.publish("publish:2:")
        self.assertEqual((self.post(2)["status"], len(self.li.posts())), ("review", 1))
        self.assertIn("Puede ser por la tarjeta del enlace", self.tg.messages[-1][0])
        self.publish("publish:2:")
        self.assertNotIn("content", self.li.posts()[1])

    def test_a_picture_that_telegram_does_not_take_is_left_out(self):
        with mock.patch.object(self.tg, "send_photo", side_effect=TelegramError("HTTP 400: IMAGE_PROCESS_FAILED")):
            say(self.bot, "/cola")
        self.assertIn("con la tarjeta de su enlace, sin imagen", self.tg.messages[-1][0])
        self.publish("publish:2:")
        self.assertNotIn("thumbnail", self.li.posts()[0]["content"]["article"])

    def test_pages_without_a_usable_picture(self):
        for ctype, body in (("text/html", b"<html>"), ("image/webp", b"RIFF"), ("image/png", b"x" * 5_000_000)):
            self.app.fetch = lambda url, **kw: Response(200, {"content-type": ctype}, body)  # noqa: B023
            self.assertEqual(self.app.thumbnail("https://img.example.com/a"), b"")
        self.app.fetch = fake_fetch
        self.assertTrue(self.app.thumbnail("https://img.example.com/a"))


class _Silent(BaseHTTPRequestHandler):
    """Un LinkedIn que recibe el post entero y corta sin contestar."""

    received = []

    def do_POST(self):
        self.received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.connection.close()

    def log_message(self, *args):
        pass


class RealConnectionTest(unittest.TestCase):
    """Con un servidor de verdad: en la 0.1.0, un clic llegaba a enviar el post seis veces."""

    def setUp(self):
        _Silent.received = []
        self.server = HTTPServer(("127.0.0.1", 0), _Silent)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/rest/posts"
        self.li = LinkedIn("id", "secret", "https://a.es/cb", "202611")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_a_post_that_got_there_is_not_repeated(self):
        with mock.patch.object(linkedin, "POSTS_URL", self.url), self.assertRaises(Unconfirmed):
            self.li.create_post("tok", "urn:li:person:p", "Hola")
        self.assertEqual(len(_Silent.received), 1)

    def test_a_post_that_never_left_is_a_clear_failure(self):
        refused = mock.patch("socket.create_connection", side_effect=ConnectionRefusedError("rechazada"))
        with mock.patch.object(linkedin, "POSTS_URL", self.url), mock.patch("time.sleep"), refused as connect_to:
            with self.assertRaises(LinkedInError) as ctx:
                self.li.create_post("tok", "urn:li:person:p", "Hola")
        self.assertEqual(connect_to.call_count, 3)  # esto sí se puede reintentar: LinkedIn no ha recibido nada
        self.assertNotIsInstance(ctx.exception, Unconfirmed)
        self.assertFalse(ctx.exception.sent)


if __name__ == "__main__":
    unittest.main()
