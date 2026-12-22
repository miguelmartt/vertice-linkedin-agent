"""Secretos fuera de logs, archivos y subprocesos, y una red que falla de todas las formas posibles."""

import gzip
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import zlib
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from vla import http
from vla.__main__ import SafeFormatter
from vla.buttons import post_version
from vla.config import load_env_file
from vla.db import DB
from vla.llm import claude_env
from vla.telegram import Telegram, TelegramError
from tests.helpers import FakeTG, bot_for, cleanup, click, connect, drain, make_app

pause = time.sleep  # el de verdad: en estos tests, los reintentos del cliente no esperan


class HardeningTest(unittest.TestCase):
    def test_redact_tokens_and_oauth_codes(self):
        text = ("https://api.telegram.org/bot123456:ABC-def/getUpdates Bearer AQXyz "
                "AQ" + "a" * 50 + " ?code=AQabc&state=s1 client_secret=shh ghp_abcdef sk-ant-api03-xyz")
        clean = http.redact(text)
        for secret in ("123456:ABC", "AQXyz", "a" * 50, "AQabc", "s1", "shh", "ghp_abcdef", "sk-ant-api03"):
            self.assertNotIn(secret, clean)

    def test_claude_gets_its_token_and_nothing_else(self):
        env = {"PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "c", "VLA_TELEGRAM_TOKEN": "t",
               "VLA_LINKEDIN_CLIENT_SECRET": "s", "ANTHROPIC_API_KEY": "k", "VLA_GITHUB_TOKEN": "g"}
        with mock.patch.dict(os.environ, env, clear=True):
            child = claude_env()
        self.assertEqual(set(child), {"PATH", "CLAUDE_CODE_OAUTH_TOKEN"})

    def test_env_file_is_data_not_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("# comentario\nVLA_ABOUT=Dev $(rm -r /) `id`\nVLA_OWNER=\"Miguel Martínez\"\nBAD-KEY=1\n")
            target = {}
            load_env_file(path, target)
        self.assertEqual(target, {"VLA_ABOUT": "Dev $(rm -r /) `id`", "VLA_OWNER": "Miguel Martínez"})

    def test_service_starts_before_you_open_the_chat_with_the_bot(self):
        app = make_app()
        try:
            app.tg.send = mock.Mock(side_effect=TelegramError("Bad Request: chat not found"))
            app.stop.set()
            with self.assertLogs("vla", level="WARNING") as logs:
                self.assertTrue(app.run_forever())
            self.assertIn("pulsa Iniciar", "\n".join(logs.output))
        finally:
            cleanup(app)

    def test_the_log_has_no_tokens_not_even_in_a_traceback(self):
        try:
            raise ValueError("falló https://api.telegram.org/bot123456:ABC-def/getMe")
        except ValueError as exc:
            record = logging.LogRecord("vla", logging.ERROR, __file__, 1, "Bearer %s", ("AQXyz" * 10,),
                                       (type(exc), exc, exc.__traceback__))
        out = SafeFormatter("%(message)s").format(record)
        self.assertIn("ValueError", out)
        self.assertNotIn("ABC-def", out)
        self.assertNotIn("AQXyz", out)


class _Server(BaseHTTPRequestHandler):
    """Un servidor con malas costumbres: una por ruta."""

    hits = []

    def do_GET(self):
        self.hits.append(self.path)
        body = json.dumps({"ok": True}).encode()
        if self.path == "/gzip":
            self.reply(gzip.compress(body), encoding="gzip")
        elif self.path == "/deflate":
            raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
            self.reply(raw.compress(body) + raw.flush(), encoding="deflate")
        elif self.path == "/bomba":
            self.reply(gzip.compress(b"0" * 20_000_000), encoding="gzip")
        elif self.path == "/corto":
            self.reply(body, length=len(body) + 50)
        elif self.path == "/ocupado":
            self.reply(b"", status=503)
        elif self.path == "/cabecera-gota":
            try:
                for i in range(40):
                    self.wfile.write(b"x" if i else b"HTTP/1.1 200 OK\r\nX-Lenta: ")
                    self.wfile.flush()
                    pause(0.05)
            except OSError:
                pass
        elif self.path in ("/gota", "/gota-404"):
            self.send_response(404 if self.path.endswith("404") else 200)
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    pause(0.05)
            except OSError:
                pass  # el cliente se ha cansado de esperar: es lo que se prueba

    def reply(self, body, status=200, encoding=None, length=None):
        self.send_response(status)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(length or len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class NetworkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Server)
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Server.hits = []
        patcher = mock.patch("vla.http.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, path, **kwargs):
        return http.request("GET", f"http://127.0.0.1:{self.server.server_port}{path}", **kwargs)

    def test_compressed_answers(self):
        for path in ("/gzip", "/deflate"):
            self.assertEqual(json.loads(self.get(path).body), {"ok": True})

    def test_a_small_answer_cannot_fill_the_memory(self):
        with self.assertRaises(http.HttpError):
            self.get("/bomba", max_bytes=100_000)
        self.assertEqual(len(self.get("/bomba", max_bytes=100_000, truncate=True).body), 100_000)

    def test_half_an_answer_is_a_failure_unless_it_cannot_be_repeated(self):
        with self.assertRaises(http.HttpError):
            self.get("/corto", retries=2)
        self.assertEqual(len(_Server.hits), 3)
        self.assertEqual(self.get("/corto", once=True).status, 200)  # el estado ya dice lo importante

    def test_once_does_not_repeat_what_the_server_has_received(self):
        with self.assertRaises(http.HttpError) as ctx:
            self.get("/ocupado", retries=2)
        self.assertEqual((ctx.exception.status, len(_Server.hits)), (503, 3))
        with self.assertRaises(http.HttpError):
            self.get("/ocupado", retries=2, once=True)
        self.assertEqual(len(_Server.hits), 4)

    def test_a_drip_feed_does_not_hold_the_agent(self):
        for path, said in (("/gota", "tarda demasiado"), ("/gota-404", "HTTP 404")):
            started = time.monotonic()
            with self.assertRaises(http.HttpError) as ctx:
                self.get(path, retries=0, deadline=0.2)
            self.assertLess(time.monotonic() - started, 1.5, path)
            self.assertIn(said, str(ctx.exception))

    def test_nor_do_headers_sent_byte_by_byte(self):
        started = time.monotonic()
        with mock.patch("vla.http.is_public_url", return_value=True), \
                mock.patch("vla.http.is_public_ip", return_value=True), mock.patch("vla.http.HEADERS_WAIT", 0.2):
            with self.assertRaises(http.HttpError) as ctx:
                self.get("/cabecera-gota", retries=0, public_only=True)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIn("tarda demasiado", str(ctx.exception))

    def test_a_host_that_changes_its_ip_after_the_check_is_not_asked(self):
        """El DNS da una IP pública al comprobar la URL y la interna al conectar."""
        url = f"http://127.0.0.1:{self.server.server_port}/gzip"
        with mock.patch("vla.http.is_public_url", return_value=True), \
                mock.patch("vla.http.urllib.request.getproxies", return_value={}):
            with self.assertRaises(http.HttpError) as ctx:
                http.fetch_public(url)
        self.assertIn("no es pública", str(ctx.exception))
        self.assertEqual(_Server.hits, [])

    def test_urls_with_accents(self):
        self.assertEqual(http.ascii_url("https://españa.es/año nuevo?q=café&x=%20"),
                         "https://xn--espaa-rta.es/a%C3%B1o%20nuevo?q=caf%C3%A9&x=%20")


class TelegramTest(unittest.TestCase):
    def test_a_draft_with_broken_markup_arrives_without_it(self):
        calls = []

        def call(method, payload=None, **kwargs):
            calls.append(payload)
            if "parse_mode" in payload:
                raise TelegramError("Bad Request: can't parse entities: Unsupported start tag")
            return {"message_id": 7}

        tg = Telegram("t", "42")
        with mock.patch.object(tg, "call", call):
            self.assertEqual(tg.send("<b>Hola</b> R&amp;D <raro>", [[("Sí", "x:1")]]), 7)
        self.assertEqual(calls[1]["text"], "Hola R&D ")
        self.assertIn("reply_markup", calls[1])

    def test_a_failure_answering_a_message_does_not_stop_the_bot(self):
        app = make_app()
        try:
            app.cfg.telegram_token = "x"
            bot = bot_for(app)
            batches = [[{"update_id": 5, "message": {"text": "/estado"}}], [{"update_id": 6}]]

            def updates(offset):
                if not batches:
                    app.stop.set()
                    return []
                return batches.pop(0)

            app.tg.updates = updates
            with mock.patch.object(bot, "handle", side_effect=KeyError("x")), self.assertLogs("vla", "ERROR"):
                bot.poll_forever()
            self.assertEqual(app.db.get_meta("tg_offset"), 7)
        finally:
            cleanup(app)


OLD_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    source TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, summary TEXT, image TEXT, metrics TEXT,
    score REAL NOT NULL DEFAULT 0, published TEXT, found TEXT NOT NULL, seen TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new');
CREATE TABLE posts (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, created TEXT NOT NULL,
    updated TEXT NOT NULL, status TEXT NOT NULL, text TEXT NOT NULL, why TEXT, feedback TEXT, message_id INTEGER,
    linkedin_urn TEXT, published_at TEXT, last_error TEXT, card TEXT);
CREATE TABLE llm_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, task TEXT NOT NULL, ok INTEGER NOT NULL,
    duration_ms INTEGER, cost_usd REAL, error TEXT);
CREATE TABLE jobs (name TEXT PRIMARY KEY, last_run TEXT, ok INTEGER, error TEXT);
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT);
"""


class UpgradeTest(unittest.TestCase):
    """Arrancar la versión nueva sobre la base de datos de la 0.1.0, con un post en cada estado."""

    OLD_POSTS = (("published", None), ("publishing", None), ("failed", "LinkedIn respondió 403: Not enough permissions"),
                 ("review", None), ("failed", "LinkedIn respondió 0: The read operation timed out"),
                 ("failed", "LinkedIn respondió 503: Service Unavailable"))

    def setUp(self):
        self.app = make_app()
        at = self.app.now().isoformat()
        self.app.db.conn().close()
        path = self.app.cfg.db_path
        for suffix in ("", "-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        old = sqlite3.connect(str(path))
        old.executescript(OLD_SCHEMA)
        for n, (status, error) in enumerate(self.OLD_POSTS, 1):
            old.execute("INSERT INTO items (key, kind, source, title, url, found, seen, status) "
                        "VALUES (?, 'news', 'HN', ?, ?, ?, ?, 'used')", (f"hn:{n}", f"Tema {n}", f"https://a.es/{n}", at, at))
            old.execute("INSERT INTO posts (item_id, created, updated, status, text, message_id, feedback, last_error) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (n, at, at, status, f"Texto {n}", 100 + n, '["Más corto"]', error))
        old.commit()
        old.close()
        if os.name == "posix":
            os.chmod(path, 0o644)
        self.app.db = self.app.writer.db = self.app.publisher.db = DB(path)
        self.app.db.init()
        self.app.tg = FakeTG()
        self.app.cfg.telegram_token = "x"
        self.bot = bot_for(self.app)
        connect(self.app)

    def tearDown(self):
        cleanup(self.app)

    def start(self):
        self.app.publisher.recover()
        self.app.tick(self.app.now() + timedelta(minutes=11))
        drain(self.app)
        return [p["status"] for p in self.app.db.query("SELECT status FROM posts ORDER BY id")]

    def test_nothing_is_lost_and_nothing_is_sent_on_its_own(self):
        """Lo que LinkedIn podía haber recibido sin contestar, que la 0.1.0 daba por fallido, es una pregunta."""
        self.assertEqual(self.start(), ["published", "unconfirmed", "failed", "review", "unconfirmed", "unconfirmed"])
        self.assertEqual(self.app.li.request.posts(), [])
        self.assertEqual(self.app.tg.text().count("No sé si se ha publicado"), 3)
        self.assertEqual(self.app.db.post(4)["feedback"], ["Más corto"])
        click(self.bot, "yes:5")
        self.assertEqual((self.app.db.post(5)["status"], self.app.li.request.posts()), ("published", []))

    def test_a_post_sent_while_updating_is_a_question_too(self):
        """El instalador comprueba la configuración, y con ello migra los datos, con el servicio antiguo aún en marcha."""
        self.app.db.execute("UPDATE posts SET status = 'publishing' WHERE id = 4")  # la 0.1.0 no apuntaba el envío
        self.assertEqual(self.start()[3], "unconfirmed")
        click(self.bot, "publish:4:")
        self.app.li.request.duplicate_of = "urn:li:share:1"
        drain(self.app)
        self.assertEqual(self.app.db.post(4)["status"], "published")  # estaba: LinkedIn dice que se repite

    def test_a_draft_without_image_went_with_its_link_card(self):
        """En la 0.1.0 la tarjeta se hacía al publicar y no se guardaba: antes de salir, te la enseña."""
        click(self.bot, f"publish:4:{post_version(self.app.db.post(4))}", message_id=104)
        drain(self.app)
        self.assertEqual((self.app.db.post(4)["status"], self.app.li.request.posts()), ("review", []))
        self.assertIn("la tarjeta del enlace que aprobaste", self.app.tg.messages[-1][0])
        self.assertIn("🔗 <b>Tema 4</b>", self.app.tg.messages[-1][0])
        click(self.bot, "publish:4:")
        drain(self.app)
        self.assertEqual(self.app.li.request.posts()[0]["content"]["article"]["title"], "Tema 4")

    @unittest.skipUnless(os.name == "posix", "los permisos de Unix")
    def test_only_the_service_can_read_the_database(self):
        for path in self.app.cfg.state_dir.glob("vla.sqlite3*"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)


if __name__ == "__main__":
    unittest.main()
