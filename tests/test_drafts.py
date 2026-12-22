"""Los borradores en Telegram: pedirlos, cambiarlos y no perder ninguno por el camino."""

import json
import unittest
from datetime import timedelta

from unittest import mock

from vla.http import HttpError, Response
from tests.helpers import (
    CAROUSEL, OWN_URL, PAGE, POST_TEXT, FakeClaude, bot_for, cleanup, click, connect, drain, fake_fetch, make_app,
    make_older, say,
)

MINE = "Mi agente" + POST_TEXT[len("Un agente"):]


class DraftCase(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.bot = bot_for(self.app)
        self.tg = self.app.tg
        self.app.collect()

    def tearDown(self):
        cleanup(self.app)

    def claude(self, **kwargs):
        self.app.llm.runner = FakeClaude(**kwargs)
        return self.app.llm.runner

    def post(self, pid=1):
        return self.app.db.post(pid)

    def last_prompt(self):
        """Lo último que ha recibido Claude (sin la coletilla de la segunda oportunidad)."""
        return json.JSONDecoder().raw_decode(self.app.llm.runner.prompts[-1])[0]

    def say(self, text, **kwargs):
        say(self.bot, text, **kwargs)
        drain(self.app)

    def click(self, data):
        click(self.bot, data)
        drain(self.app)


class NothingIsLostTest(DraftCase):
    def test_another_topic_keeps_the_draft_until_there_is_a_new_one(self):
        self.app.draft()
        self.app.db.execute("UPDATE items SET status = 'used' WHERE status = 'new'")
        self.click("other:")
        self.assertIn("No tengo temas nuevos", self.tg.messages[-1][0])
        self.assertEqual(self.post()["status"], "review")
        self.assertTrue(self.tg.find("publish:"))

    def test_if_claude_fails_the_draft_keeps_its_buttons(self):
        self.app.draft()
        self.app.cfg.llm_max_calls_per_day = self.app.llm.max_calls_per_day = 1
        for button in ("other:", "image:", "carousel:"):
            self.click(button)
            self.assertIn("Tope diario", self.tg.messages[-1][0])
            self.assertEqual(self.post()["status"], "review")
            self.assertTrue(self.tg.find("publish:"), button)

    def test_a_failed_turn_does_not_drop_the_draft_you_had(self):
        self.app.draft()
        make_older(self.app, 1, hours=48)
        self.app.llm.max_calls_per_day = 1
        self.app.run_task("el borrador del día", self.app.draft)
        self.assertEqual(self.post()["status"], "review")
        self.assertIn("No he podido con", self.tg.messages[-1][0])

    def test_a_draft_that_telegram_did_not_deliver_is_sent_again(self):
        self.app.cfg.telegram_token = "x"
        self.tg.down = True
        self.app.run_task("el borrador", self.app.draft, True)
        self.assertEqual((self.post()["status"], self.post()["message_id"]), ("review", None))
        self.tg.down = False
        self.app.tick(self.app.now() + timedelta(minutes=5))
        drain(self.app)
        self.assertEqual(self.tg.messages, [])  # aún no toca
        self.app.tick(self.app.now() + timedelta(minutes=11))
        self.app.tick(self.app.now() + timedelta(minutes=22))
        drain(self.app)
        self.assertEqual(sum("<b>Borrador para LinkedIn</b>" in m for m, _ in self.tg.messages), 1)
        self.assertTrue(self.tg.find("publish:"))

    def test_a_discarded_draft_can_be_recovered(self):
        self.app.draft()
        self.click("discard:")
        self.assertEqual(self.post()["status"], "discarded")
        self.assertIsNone(self.tg.find("publish:"))
        self.click("revive:")
        self.assertEqual(self.post()["status"], "review")
        self.assertTrue(self.tg.find("publish:"))

    def test_discarding_from_an_earlier_message_leaves_the_way_back_there(self):
        self.app.draft()
        first, data = self.tg.find("discard:")
        self.app.db.update_post(1, self.app.now(), message_id=None)  # lo que deja un corte a medio publicar
        click(self.bot, data, message_id=first)
        self.assertEqual(self.tg.keyboards[first], [[("♻️ Recuperar este borrador", "revive:1")]])

        self.click("revive:")
        keyboard = self.tg.keyboards[first] = [[("🗑 Descartar", data)]]  # Telegram no llegó a quitárselos
        latest = self.post()["message_id"]
        click(self.bot, keyboard[0][0][1], message_id=first)
        self.assertIsNone(self.tg.keyboards[latest])
        self.assertEqual(self.tg.keyboards[first], [[("♻️ Recuperar este borrador", "revive:1")]])

    def test_a_recovered_draft_reaches_you_even_if_the_service_stops_just_then(self):
        self.app.cfg.telegram_token = "x"
        connect(self.app)
        self.app.draft()
        for closed, prefix in ("discarded", ("discard:", "revive:")), ("scheduled", ("when:", "at:", "unschedule:")):
            for data in prefix[:-1]:
                self.click(data)
            for step in "edit_buttons", "send_photo":
                self.app.db.execute("UPDATE posts SET status = ?", (closed,))
                with mock.patch.object(self.tg, step, side_effect=SystemExit), self.assertRaises(SystemExit):
                    click(self.bot, prefix[-1])
                self.assertEqual(self.post()["status"], "review")
            self.app.resent = self.app.now() - timedelta(hours=1)
            self.app.tick(self.app.now())
            drain(self.app)
            self.assertTrue(self.tg.find("publish:"))

    def test_a_draft_discarded_while_it_was_being_sent_can_be_recovered(self):
        self.app.draft()
        first, data = self.tg.find("discard:")
        real = self.tg.send_photo

        def send_photo(*args):
            click(self.bot, data, message_id=first)
            return real(*args)

        with mock.patch.object(self.tg, "send_photo", send_photo):
            self.click("image:")
        self.assertEqual(self.post()["status"], "discarded")
        self.assertIsNone(self.tg.find("publish:"))
        self.assertEqual(self.tg.find("revive:")[0], self.post()["message_id"])

    def test_a_draft_recovered_just_as_its_replacement_arrives_can_still_come_back(self):
        self.app.draft()
        click(self.bot, "other:")
        click(self.bot, "discard:")
        real = self.tg.edit_buttons

        def edit_buttons(message_id, buttons=None):  # «Otro tema» termina mientras lo recuperas
            real(message_id, buttons)
            drain(self.app)

        with mock.patch.object(self.tg, "edit_buttons", edit_buttons):
            click(self.bot, "revive:")
        self.assertEqual([self.post(pid)["status"] for pid in (1, 2)], ["discarded", "review"])
        self.assertIn("Descartado", self.tg.messages[-1][0])
        self.assertEqual(self.tg.find("revive:1")[0], len(self.tg.messages))

    def test_a_double_tap_asks_claude_only_once(self):
        self.app.draft()
        click(self.bot, "image:")
        click(self.bot, "image:")
        self.assertEqual(self.tg.toasts[-1], "Ya estoy en ello")
        drain(self.app)
        self.assertEqual(len(self.app.llm.runner.prompts), 2)
        self.click("image:")  # terminado el primero, se puede pedir otra
        self.assertEqual(len(self.app.llm.runner.prompts), 3)

    def test_a_cut_while_the_new_version_was_on_its_way(self):
        """El servicio muere con la versión nueva guardada y sin enseñar: al volver, te llega."""
        self.app.cfg.telegram_token = "x"
        self.app.draft()
        self.claude(texts=[MINE])
        click(self.bot, "changes:")
        say(self.bot, "Más corto")
        with mock.patch.object(self.tg, "send_photo", side_effect=SystemExit), self.assertRaises(SystemExit):
            drain(self.app)
        self.assertTrue(self.post()["text"].startswith("Mi agente"))
        self.app.pending.clear()
        self.app.publisher.recover()
        for hours in (1, 2):
            self.app.tick(self.app.now() + timedelta(hours=hours))
            drain(self.app)
        self.assertEqual(sum("<blockquote>Mi agente" in m for m, _ in self.tg.messages), 1)
        self.assertTrue(self.tg.find("publish:"))

    def test_one_reminder_and_only_one(self):
        self.app.draft()
        self.app.daily()
        self.assertNotIn("sigue esperando", self.tg.text())
        make_older(self.app, 1, hours=25)
        self.app.daily()
        self.app.daily()
        self.assertEqual(self.tg.text().count("sigue esperando"), 1)
        self.assertIn("llega otro y este caduca", self.tg.text())

    def test_the_service_says_what_it_left_halfway(self):
        self.app.enqueue("tu idea", self.app.draft_idea, "algo")
        self.app.enqueue("publicar #1", self.app.publisher.publish, 1)  # de esto se encarga recover()
        self.app.save_unfinished()
        self.app.stop.set()
        self.app.run_forever()
        self.assertIn("Me paré a medias con: tu idea.", self.tg.messages[0][0])

    def test_a_turn_cut_by_a_restart_comes_back(self):
        before = self.app.now() - timedelta(days=2)
        self.app.db.set_job("draft", self.app.now())
        self.app.unfinished["draft"] = before

        def cut():
            self.app.stop.set()
            raise RuntimeError("Claude Code ha recibido SIGTERM")

        self.app.run_task("el borrador del día", self.app.tracked("draft", cut))
        self.app.save_unfinished()
        self.assertEqual(self.app.db.job("draft")["last_run"], before.isoformat())
        self.assertEqual(self.tg.messages, [])  # un reinicio no es un error


class ExpiryTest(DraftCase):
    """El turno siguiente caduca el borrador que nadie ha tocado, y solo ese."""

    def statuses(self):
        return [p["status"] for p in self.app.db.query("SELECT status FROM posts ORDER BY id")]

    def turn(self, meanwhile=None):
        """El turno siguiente, con lo que hagas tú mientras Claude escribe."""
        runner, left = FakeClaude(), [meanwhile]

        def write(*args, **kwargs):
            do = left.pop() if left else None
            if do:
                do()
            return runner(*args, **kwargs)

        self.app.llm.runner = write
        self.app.enqueue("el borrador del día", self.app.draft)
        drain(self.app)

    def test_what_you_ask_for_does_not_expire(self):
        news = self.app.db.one("SELECT url FROM items WHERE kind = 'news'")["url"]
        for ask in ("/idea Llevo un mes facturando por hitos en vez de por horas y no vuelvo atrás.",
                    news + " céntrate en el precio", "/temas", "/repos"):  # el enlace ya lo tenía como noticia
            self.say(ask)
            if ask in ("/temas", "/repos"):
                self.click("item:")
        self.assertEqual(self.statuses(), ["review"] * 4)
        for pid in range(1, 5):
            make_older(self.app, pid, hours=80)
        self.app.daily()
        self.assertIn("sigue esperando", self.tg.text())
        self.assertNotIn("este caduca", self.tg.text())
        self.turn()
        self.assertEqual(self.statuses(), ["review"] * 5)

    def test_what_you_do_while_the_next_one_is_written_counts(self):
        mine = "Este lo escribo yo, entero y a mi manera. " * 12
        for do in (lambda: say(self.bot, mine, reply_to=self.post()["message_id"]),
                   lambda: say(self.bot, "Más corto", reply_to=self.post()["message_id"]),
                   lambda: click(self.bot, "changes:")):
            with self.subTest():
                self.tearDown()
                self.setUp()
                self.app.draft()
                make_older(self.app, 1, hours=48)
                self.turn(do)
                self.assertEqual(self.statuses(), ["review", "review"])
                self.assertNotIn("ha caducado", self.tg.text())

    def test_looking_at_it_moves_it_but_does_not_save_it(self):
        self.app.draft()
        make_older(self.app, 1, hours=48)
        self.turn(lambda: say(self.bot, "/cola"))
        self.assertEqual(self.statuses(), ["expired", "review"])
        shown = self.post()["message_id"]  # el de /cola, no el primero
        self.assertGreater(shown, 2)
        self.assertEqual(self.tg.keyboards[shown], [[("♻️ Recuperar este borrador", "revive:1")]])

    def test_what_comes_back_to_your_hands_is_not_dropped_by_the_next_turn(self):
        connect(self.app)
        self.app.draft()
        make_older(self.app, 1, hours=48)
        self.click("discard:")
        self.click("revive:")
        self.turn()
        self.assertEqual(self.statuses(), ["review"])  # recuperado hace un momento: ni siquiera prepara otro

        click(self.bot, "when:")
        click(self.bot, "at:")
        self.app.tick(self.app.now() + timedelta(days=5))  # el VPS estaba parado a su hora…
        drain(self.app)
        self.assertIn("¿Lo publico?", self.tg.messages[-1][0])
        self.turn()  # …y al del borrador del día, que toca en cuanto arranca
        self.assertEqual(self.statuses(), ["review"])

    def test_what_has_not_reached_you_does_not_expire(self):
        self.app.draft()
        make_older(self.app, 1, hours=48)
        self.app.db.update_post(1, self.app.now(), message_id=None)  # Telegram falló al mandártelo
        self.turn()
        self.assertEqual(self.statuses(), ["review", "review"])

    def test_each_draft_is_looked_at_again_just_before_it_expires(self):
        self.app.draft()
        item = self.app.db.one("SELECT id FROM items WHERE status = 'new' AND kind = 'news'")["id"]
        self.app.draft(manual=True, item_id=item)
        self.app.db.execute("UPDATE posts SET asked = 0")
        for pid in (1, 2):
            make_older(self.app, pid, hours=48)
        real = self.tg.edit_buttons

        def edit_buttons(message_id, buttons=None):  # mientras caduca el primero, tocas el segundo
            real(message_id, buttons)
            if self.post()["status"] == "expired" and not self.post(2)["touched"]:
                click(self.bot, f"changes:{2}", message_id=self.post(2)["message_id"])

        with mock.patch.object(self.tg, "edit_buttons", edit_buttons):
            self.turn()
        self.assertEqual(self.statuses(), ["expired", "review", "review"])

    def test_a_change_that_finds_the_draft_closed_says_so(self):
        self.app.draft()
        click(self.bot, "changes:")
        say(self.bot, "Más corto")
        self.app.close(self.post(), "expired")
        drain(self.app)
        self.assertIn("ya no está en tu mano", self.tg.messages[-1][0])

    def test_an_expired_draft_always_offers_to_come_back(self):
        """Telegram falló justo al cambiar sus botones: al tocarlos, en cualquiera de sus mensajes, salen los que tocan."""
        self.app.draft()
        first, data = self.tg.find("changes:")
        self.app.show(1)
        latest = self.post()["message_id"]
        self.tg.keyboards[first] = [[("✏️ Cambios", data)]]
        with mock.patch.object(self.tg, "edit_buttons"):
            self.app.close(self.post(), "expired")
        for message_id in (latest, first):
            click(self.bot, data, message_id=message_id)
            self.assertIn("ya está caducado", self.tg.toasts[-1])
            self.assertEqual(self.tg.keyboards[message_id], [[("♻️ Recuperar este borrador", "revive:1")]])
        self.click("revive:")
        click(self.bot, "revive:1", message_id=first)
        self.assertIn("esperando tu revisión", self.tg.toasts[-1])
        self.assertIsNone(self.tg.keyboards[first])
        self.assertIsNone(self.tg.find("revive:"))


class OwnReposTest(DraftCase):
    """Tus repos vuelven a salir, pero no enseguida."""

    def setUp(self):
        super().setUp()
        self.repo = self.app.db.one("SELECT id FROM items WHERE kind = 'own'")["id"]

    def own_topic(self, days):
        """Si tu repo es el tema que toca esos días después."""
        start = self.app.now()
        with mock.patch.object(self.app, "now", lambda: start + timedelta(days=days)):
            self.app.collect()
            self.app.daily()
            return [c["id"] for c in self.app.writer.shortlist()] == [self.repo]

    def test_two_months_after_its_last_draft(self):
        connect(self.app, days=400)
        for button in ("publish:", "discard:"):
            with self.subTest(button):
                self.app.db.execute("DELETE FROM posts")
                self.app.db.set_item_status(self.repo, "new")
                self.app.draft()
                self.click(button)
                self.assertFalse(self.own_topic(days=59))
                self.assertTrue(self.own_topic(days=61))

    def test_only_while_it_is_still_on_your_github(self):
        """Lo has borrado, archivado o hecho privado: el post llevaría un enlace roto."""
        self.assertTrue(self.own_topic(days=1))
        self.app.cfg.github_owners = ()
        self.app.cfg.own_exclude = ()
        self.assertFalse(self.own_topic(days=7))
        self.say("/repos")
        self.assertIn("demo-agent", self.tg.messages[-1][0])
        start = self.app.now()
        with mock.patch.object(self.app, "now", lambda: start + timedelta(days=7)):
            self.say("/repos")
        self.assertIn("No tengo repos tuyos", self.tg.messages[-1][0])

    def test_first_the_one_that_has_waited_longest(self):
        now = self.app.now()
        ids = []
        for name, days in (("nunca", None), ("hace-tiempo", 200), ("hace-poco", 70)):
            item_id, _ = self.app.db.upsert_item(
                {"key": f"own:miguelmartt/{name}", "kind": "own", "source": "GitHub", "title": name, "score": 0.9,
                 "url": f"https://github.com/miguelmartt/{name}", "published": now.isoformat()}, now)
            if days:
                self.app.db.set_item_status(item_id, "used")
                self.app.db.add_post(now - timedelta(days=days), item_id, "Texto", "")
                self.app.db.execute("UPDATE posts SET status = 'published'")
            ids.append(item_id)
        self.app.daily()
        order = []
        while self.app.writer.own_pick(self.app.db.candidates("2000")):
            pick = self.app.writer.own_pick(self.app.db.candidates("2000"))["id"]
            order.append(pick)
            self.app.db.set_item_status(pick, "drafted")
        self.assertEqual([i for i in order if i != self.repo], ids)


class ChangesTest(DraftCase):
    def test_quick_changes(self):
        self.app.draft()
        self.claude(texts=[MINE])
        click(self.bot, "changes:")
        self.click("quick:")
        prompt = self.last_prompt()
        self.assertIn("más corto", prompt["comentarios"][0])
        self.assertEqual(prompt["imagen_anterior"]["layout"], "lista")
        self.assertTrue(self.post()["text"].startswith("Mi agente"))

    def test_replying_to_the_draft_changes_it(self):
        self.app.draft()
        self.say("Quita la pregunta final", reply_to=self.post()["message_id"])
        self.assertEqual(self.last_prompt()["comentarios"], ["Quita la pregunta final"])

    def test_go_back_to_the_previous_version_with_its_image(self):
        self.app.draft()
        first = self.post()
        self.assertIsNone(self.tg.find("undo:"))
        self.click("image:")
        self.assertEqual(self.post()["card"]["layout"], "frase")
        self.click("undo:")
        self.assertEqual((self.post()["text"], self.post()["card"]), (first["text"], first["card"]))
        self.assertIn("Un agente que publica", self.app.render_png.pages[-1])
        self.assertIsNone(self.tg.find("undo:"))

    def test_your_own_text_is_not_overwritten_by_a_change_in_progress(self):
        self.app.draft()
        self.claude(texts=[MINE])
        click(self.bot, "changes:")
        say(self.bot, "Más corto")  # Claude se pone con ello…
        mine = "Este lo escribo yo. " * 25
        say(self.bot, mine, reply_to=self.post()["message_id"])  # …y mientras, lo escribes tú
        drain(self.app)
        self.assertEqual(self.post()["text"], mine.strip())
        self.assertIn("Has escrito tú el texto después de pedirme «Más corto»", self.tg.messages[-1][0])
        self.assertEqual(len(self.app.llm.runner.prompts), 0)  # ni siquiera se le pregunta
        self.say("Más corto", reply_to=self.post()["message_id"])  # pedido después, sobre tu texto: sí
        self.assertEqual(self.last_prompt()["borrador_anterior"], mine.strip())
        self.assertTrue(self.post()["text"].startswith("Mi agente"))

    def test_a_change_you_make_while_claude_is_writing_wins(self):
        self.app.draft()
        mine = "Este lo escribo yo. " * 25
        runner = self.claude(texts=[MINE])

        def meanwhile(*args, **kwargs):
            self.app.replace_text(1, mine)
            return runner(*args, **kwargs)

        self.app.llm.runner = meanwhile
        click(self.bot, "changes:")
        self.say("Más corto")
        self.assertEqual(self.post()["text"], mine.strip())
        self.assertIn("ha cambiado", self.tg.messages[-1][0])

    def test_a_text_too_long_for_linkedin_is_not_cut(self):
        self.app.draft()
        before = self.post()["text"]
        self.click("changes:")
        self.say("Una frase larga. " * 200)
        self.assertIn("le sobran 399 caracteres", self.tg.messages[-1][0])
        self.assertEqual(self.post()["text"], before)
        self.say("Una frase larga. " * 100)  # sigue esperando el texto
        self.assertTrue(self.post()["text"].startswith("Una frase larga."))

    def test_changes_to_a_carousel_reach_the_carousel(self):
        self.app.draft()
        self.click("carousel:")
        self.assertEqual(self.post()["card"]["layout"], "carrusel")
        self.click("changes:")
        self.say("Quita la segunda página")
        prompt = self.last_prompt()
        self.assertEqual(prompt["comentarios"], ["Quita la segunda página"])
        self.assertEqual(prompt["carrusel_anterior"]["title"], CAROUSEL["title"])
        self.assertEqual(self.post()["card"]["layout"], "carrusel")

    def test_an_answer_that_no_longer_applies_is_treated_as_a_new_message(self):
        self.app.db.set_meta("awaiting", {"mode": "changes", "id": 7})  # así los dejaba la 0.1.0
        self.say("https://lab.example.com/articulo")
        self.assertIsNone(self.app.db.get_meta("awaiting"))
        self.assertIn("Leo esa página", self.tg.text())

    def test_buttons_from_the_previous_version_still_work(self):
        connect(self.app)
        repo = self.app.db.one("SELECT id FROM items WHERE kind = 'own'")["id"]
        self.click(f"own:{repo}")
        from vla.util import fingerprint
        post = self.post()
        old = fingerprint(post["text"] + "\n" + json.dumps(post["card"], ensure_ascii=False, sort_keys=True))
        self.click(f"publish:1:{old}")
        self.assertEqual(self.post()["status"], "published")

    def test_figures_that_are_not_in_the_source_are_pointed_out(self):
        self.claude(texts=[POST_TEXT.replace("Sin puertos abiertos", "Un 87 % más rápido en 3.400 pruebas")])
        self.app.draft()
        review = self.tg.messages[-1][0]
        self.assertIn("🔎", review)
        self.assertIn("<b>87 %, 3.400</b>", review)
        self.click("changes:")
        self.say("El dato es mío y es bueno. " * 15)  # lo que escribes tú no se pone en duda
        self.assertNotIn("🔎", self.tg.messages[-1][0])


class AskForPostsTest(DraftCase):
    def test_idea(self):
        self.say("/idea He pasado un proceso de facturas de dos días a una hora con un agente.")
        cand = self.last_prompt()["candidatos"][0]
        self.assertEqual(cand["tipo"], "Idea tuya")
        self.assertIn("de dos días a una hora", cand["material"])
        self.assertNotIn("http", self.post()["text"])
        self.assertIn("Apunte", self.app.render_png.pages[0])

    def test_idea_in_two_steps(self):
        self.say("/idea")
        self.assertIn("Cuéntame de qué va", self.tg.messages[-1][0])
        self.say("Los clientes no piden IA: piden dejar de copiar y pegar entre dos programas.")
        self.assertIn("copiar y pegar", self.last_prompt()["candidatos"][0]["material"])

    def test_link_with_a_note(self):
        long_page = PAGE.replace(b"Texto del articulo.", b"Texto del articulo. " * 40)
        self.app.fetch = lambda url, **kw: Response(200, {"content-type": "text/html"}, long_page)
        self.say("Mira esto https://lab.example.com/articulo, céntrate en el precio")
        cand = self.last_prompt()["candidatos"][0]
        self.assertEqual((cand["tipo"], cand["url"]), ("Enlace tuyo", "https://lab.example.com/articulo"))
        self.assertEqual(cand["nota"], "Mira esto céntrate en el precio")
        self.assertIn("https://lab.example.com/articulo", self.post()["text"])

    def test_a_link_to_something_already_found_reuses_it(self):
        self.say(OWN_URL)
        self.assertEqual(self.last_prompt()["candidatos"][0]["tipo"], "Repo propio")
        self.assertEqual(self.app.db.one("SELECT COUNT(*) AS n FROM items WHERE url = ?", (OWN_URL,))["n"], 1)

    def test_pages_that_cannot_be_read_are_said_and_do_not_waste_a_call(self):
        def gone(url, **kwargs):
            raise HttpError(403, "Forbidden", url)

        for fetch, expected in ((gone, "No he podido leer esa página"), (fake_fetch, "no deja leer su texto")):
            self.app.fetch = fetch
            self.say(f"https://cerrado.example.com/{expected[:2]}")
            self.assertIn(expected, self.tg.messages[-1][0])
        self.assertEqual(self.app.llm.runner.prompts, [])
        self.assertIsNone(self.post())

    def test_pick_a_topic(self):
        self.say("/temas")
        self.assertIn("1. <a href=", self.tg.messages[-1][0])
        self.click("item:")
        self.assertEqual(len(self.last_prompt()["candidatos"]), 1)
        self.assertIsNotNone(self.post())

    def test_text_it_does_not_understand(self):
        self.app.draft()
        self.say("gracias")
        self.assertIn("responde a su mensaje", self.tg.messages[-1][0])
        self.assertEqual(len(self.app.llm.runner.prompts), 1)

    def test_queue_shows_what_is_pending(self):
        self.say("/cola")
        self.assertIn("No hay nada pendiente", self.tg.messages[-1][0])
        self.app.draft()
        self.say("/idea Algo mío que contar con calma y sin prisa ninguna.")
        self.say("/cola")
        self.assertEqual(sum("Borrador para LinkedIn" in m for m, _ in self.tg.messages[-4:]), 2)


class StyleTest(DraftCase):
    def test_rules_reach_claude_until_you_drop_them(self):
        self.say("/estilo")
        self.assertIn("Todavía no hay reglas", self.tg.messages[-1][0])
        self.say("/estilo Nada de emojis,\n nunca")
        self.assertIn("1. Nada de emojis, nunca", self.tg.messages[-1][0])
        self.app.draft()
        self.assertEqual(self.last_prompt()["reglas_de_estilo"], ["Nada de emojis, nunca"])
        self.click("rule:")
        self.click("image:")
        self.assertEqual(self.app.db.rules(), [])
        self.app.draft(manual=True, item_id=2)
        self.assertNotIn("reglas_de_estilo", self.last_prompt())

    def test_it_learns_from_what_you_changed_once_you_approve_it(self):
        connect(self.app)
        self.app.draft()
        self.claude(texts=[MINE])
        self.click("changes:")
        self.say("Di que es mío")
        self.app.draft(manual=True, item_id=2)
        self.assertNotIn("correcciones_recientes", self.last_prompt())  # sin aprobar no es un ejemplo
        data = next(d for rows in self.tg.keyboards.values() for row in rows or [] for _, d in row
                    if d.startswith("publish:1:"))
        self.click(data)
        self.app.draft(manual=True, item_id=3)
        learned = self.last_prompt()["correcciones_recientes"][0]
        self.assertTrue(learned["borrador"].startswith("Un agente"))
        self.assertEqual(learned["comentarios"], ["Di que es mío"])
        self.assertTrue(learned["publicado"].startswith("Mi agente"))


if __name__ == "__main__":
    unittest.main()
