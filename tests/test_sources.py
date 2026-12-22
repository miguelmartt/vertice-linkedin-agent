import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from vla import http, sources
from vla.http import Response
from tests.helpers import fake_fetch, fake_get_json, fake_request, rss

NOW = datetime.now(timezone.utc)


def iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


class SourcesTest(unittest.TestCase):
    def test_huggingface_only_recent_and_liked_models(self):
        items = sources.huggingface(NOW, min_likes=100, get=fake_get_json)
        self.assertEqual([i["title"] for i in items], ["acme/Acme-7B"])
        self.assertEqual(items[0]["metrics"]["license"], "apache-2.0")
        self.assertEqual(items[0]["url"], "https://huggingface.co/acme/Acme-7B")

    def test_github_trending_skips_your_repos_and_repos_without_description(self):
        def get(method, url, **kw):
            return {"items": [
                {"full_name": "a/tool", "owner": {"login": "a"}, "html_url": "https://github.com/a/tool",
                 "description": "CLI for LLM agents", "stargazers_count": 800, "created_at": iso(2)},
                {"full_name": "b/game", "owner": {"login": "b"}, "html_url": "https://github.com/b/game",
                 "description": "A cozy farming game", "stargazers_count": 800, "created_at": iso(2)},
                {"full_name": "c/empty", "owner": {"login": "c"}, "description": "", "stargazers_count": 5000,
                 "created_at": iso(1)},
                {"full_name": "Me/mine", "owner": {"login": "Me"}, "description": "x", "stargazers_count": 900,
                 "created_at": iso(1)},
            ]}
        items = sources.github_trending(NOW, 100, exclude_owners=["me"], get=get)
        self.assertEqual([i["title"] for i in items], ["a/tool", "b/game"])
        tool, game = items
        self.assertEqual(tool["metrics"]["stars_per_day"], 400)
        self.assertAlmostEqual(tool["score"], game["score"] * sources.TECH_BOOST, places=2)

    def test_hackernews_needs_a_link_and_weighs_off_topic_less(self):
        def get(method, url, **kw):
            return {"hits": [
                {"objectID": "1", "title": "Python 4 released", "url": "https://python.example/4", "points": 700},
                {"objectID": "2", "title": "A famous actor has died", "url": "https://news.example/x", "points": 700},
                {"objectID": "3", "title": "Ask HN: what?", "url": None, "points": 900},
            ]}
        items = sources.hackernews(NOW, 250, get=get)
        self.assertEqual([i["score"] for i in items], [1.5, 0.4])
        self.assertEqual(items[0]["metrics"]["hn_url"], "https://news.ycombinator.com/item?id=1")

    def test_rss_feed_recent_entries_with_text_summary_and_image(self):
        items = sources.feed("https://feeds.example.com/ai.xml", NOW, fetch=fake_fetch)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual((item["title"], item["source"], item["kind"]), ("Nuevo modelo Lab-2", "Lab News", "ai"))
        self.assertEqual(item["summary"], "Un modelo más rápido.")
        self.assertEqual(item["image"], "https://img.example.com/lab2.png")

    def test_atom_feed(self):
        atom = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Atom Lab</title>
        <entry><title>Entrada</title><link rel="alternate" href="https://lab.example.com/e?utm_source=rss"/>
        <updated>{iso(1)}</updated><summary>Resumen</summary></entry></feed>""".encode()
        items = sources.feed("https://lab.example.com/atom", NOW,
                             fetch=lambda url, **kw: Response(200, {}, atom))
        self.assertEqual([(i["title"], i["url"]) for i in items], [("Entrada", "https://lab.example.com/e")])

    def test_own_repos(self):
        def get(method, url, params=None, **kw):
            if url.endswith("/users/me/repos"):
                return [
                    {"name": "tool", "full_name": "me/tool", "html_url": "https://github.com/me/tool",
                     "description": "Mi herramienta", "created_at": iso(100), "pushed_at": iso(1)},
                    {"name": "quiet", "full_name": "me/quiet", "html_url": "https://github.com/me/quiet",
                     "description": "Sin cambios", "created_at": iso(300), "pushed_at": iso(200)},
                    {"name": "me", "full_name": "me/me"},
                    {"name": "fork", "full_name": "me/fork", "fork": True},
                    {"name": "old", "full_name": "me/old", "archived": True},
                    {"name": "hidden", "full_name": "me/hidden"},
                ]
            if url.endswith("/repos/me/tool/releases"):
                return [
                    {"tag_name": "v2.0", "name": "v2.0", "html_url": "https://github.com/me/tool/releases/tag/v2.0",
                     "published_at": iso(2), "body": "Novedades"},
                    {"tag_name": "v2.1-rc", "prerelease": True, "published_at": iso(1)},
                    {"tag_name": "v1.0", "published_at": iso(90)},
                ]
            raise AssertionError(url)  # me/quiet no se consulta: no ha cambiado
        items = sources.own_repos(["me"], exclude=["hidden"], now=NOW, get=get)
        self.assertEqual([i["key"] for i in items], ["own:me/tool", "own:me/tool@v2.0", "own:me/quiet"])
        self.assertEqual(items[1]["score"], 1.0)

    def test_only_the_last_release_of_your_repo_is_news(self):
        def get(method, url, params=None, **kw):
            if url.endswith("/users/me/repos"):
                return [{"name": "tool", "full_name": "me/tool", "pushed_at": iso(1), "created_at": iso(90)}]
            return [{"tag_name": f"v1.{n}", "name": f"tool 1.{n}", "published_at": iso(5 - n), "body": f"Notas {n}"}
                    for n in range(4)]
        items = sources.own_repos(["me"], now=NOW, get=get)
        self.assertEqual([i["title"] for i in items], ["me/tool", "tool 1.3"])
        self.assertEqual((items[1]["url"], items[1]["summary"]),
                         ("https://github.com/me/tool/releases/tag/v1.3", "Notas 3"))

    def test_watched_releases_skip_patches_previews_and_moving_tags(self):
        releases = {
            "a/big": [{"tag_name": "v2.0.1", "published_at": iso(1)}, {"tag_name": "v2.0.0", "published_at": iso(2)}],
            "b/patch": [{"tag_name": "1.4.7", "published_at": iso(1)}],
            "c/preview": [{"tag_name": "v3.0.0", "published_at": iso(1), "prerelease": True}],
            "d/moving": [{"tag_name": "stable", "published_at": iso(1)}],
            "e/old": [{"tag_name": "v1.0.0", "published_at": iso(30)}],
        }
        items = sources.watched_releases(list(releases), NOW,
                                         get=lambda m, url, **kw: releases[url.split("/repos/")[1][:-len("/releases")]])
        self.assertEqual([(i["title"], i["kind"]) for i in items], [("a/big v2.0.0", "release")])

    def test_your_blog_and_other_media(self):
        fetch = lambda url, **kw: Response(200, {}, rss())  # noqa: E731
        article = sources.feed("https://me.example.com/feed", NOW, days=30, kind="article", fetch=fetch)
        self.assertEqual([i["title"] for i in article], ["Nuevo modelo Lab-2", "Algo antiguo"])
        news = sources.feed("https://media.example.com/feed", NOW, kind="news", fetch=fetch)
        self.assertEqual((news[0]["kind"], news[0]["score"]), ("news", 0.3))  # nada en el título dice que sea tech

    def test_a_link_you_send(self):
        item = sources.link_item("https://www.lab.example.com/a/?utm_source=x", fetch=fake_fetch)
        self.assertEqual((item["title"], item["url"], item["source"]),
                         ("Demo", "https://www.lab.example.com/a", "lab.example.com"))
        pdf = lambda url, **kw: Response(200, {"content-type": "application/pdf"}, b"%PDF")  # noqa: E731
        with self.assertRaises(http.HttpError) as ctx:
            sources.link_item("https://a.es/informe.pdf", fetch=pdf)
        self.assertIn("no es una página web", str(ctx.exception))

    def test_release_notes_come_before_the_readme(self):
        item = {"kind": "release", "key": "release:a/big@v2.0.0", "summary": "Motor nuevo",
                "url": "https://github.com/a/big/releases/tag/v2.0.0"}
        out = sources.details(item, fetch=fake_fetch, request=fake_request)
        self.assertTrue(out["text"].startswith("Notas de la versión: Motor nuevo\n\nREADME:"))
        self.assertEqual(len(sources.details(item, limit=20, fetch=fake_fetch, request=fake_request)["text"]), 20)

    def test_what_the_image_says_about_the_topic(self):
        for kind, key, expected in (("own", "own:a/b", "Código abierto"), ("own", "own:a/b@v1", "Versión nueva"),
                                    ("article", "feed:x", "En el blog"), ("idea", "idea:x", "Apunte"),
                                    ("news", "hn:1", "Noticia tech")):
            self.assertEqual(sources.public_label({"kind": kind, "key": key}), expected)

    def test_page_meta_prefers_the_article_and_ignores_scripts(self):
        html = ('<html><head><title>T</title><meta property="og:image" content="/img/card.png">'
                '<meta name="description" content="Desc"></head><body><nav>Menú</nav>'
                '<article><h1>Título</h1><p>Cuerpo &amp; más.</p><script>alert(1)</script></article></body></html>')
        meta = sources.page_meta(html, "https://site.example.com/post/1")
        self.assertEqual(meta["image"], "https://site.example.com/img/card.png")
        self.assertEqual(meta["description"], "Desc")
        self.assertEqual(meta["text"], "Título Cuerpo & más.")

    def test_details_of_your_repo_use_the_spanish_readme(self):
        item = {"kind": "own", "key": "own:miguelmartt/demo-agent", "url": "https://github.com/miguelmartt/demo-agent"}
        out = sources.details(item, fetch=fake_fetch, request=fake_request)
        self.assertIn("en castellano", out["text"])
        self.assertEqual(out["image"], "https://img.example.com/card.png")

    def test_clean_url(self):
        self.assertEqual(sources.clean_url("HTTPS://Example.com/a/?utm_source=x&id=2#top"), "https://example.com/a?id=2")


class PublicUrlTest(unittest.TestCase):
    def test_internal_addresses_are_not_fetched(self):
        for url in ("http://127.0.0.1/", "http://localhost:8080/", "http://10.0.0.5/", "http://169.254.169.254/latest",
                    "http://[::1]/", "file:///etc/passwd", "ftp://example.com/"):
            self.assertFalse(http.is_public_url(url), url)
            with self.assertRaises(http.HttpError):
                http.fetch_public(url)

    def test_public_ip_is_allowed(self):
        self.assertTrue(http.is_public_url("https://1.1.1.1/"))


class FeedParsingTest(unittest.TestCase):
    def test_parse_feed_returns_channel_title(self):
        title, entries = sources.parse_feed(rss())
        self.assertEqual(title, "Lab News")
        self.assertEqual(len(entries), 2)

    def test_a_feed_cut_by_size_gives_what_has_arrived(self):
        cut = rss()[:rss().index(b"Algo antiguo") + 4]
        title, entries = sources.parse_feed(cut)
        self.assertEqual((title, entries[0]["title"]), ("Lab News", "Nuevo modelo Lab-2"))

    def test_what_is_not_a_feed_is_an_error(self):
        for raw in (b"", b"<html><body>Hola</body>", b"{}", b"<rss><channel><title>x"):
            with self.assertRaises(ET.ParseError):
                sources.parse_feed(raw)

    def test_a_broken_link_only_loses_its_own_entry(self):
        broken = "https://[roto"
        fresh = rss().replace(b"https://lab.example.com/old", broken.encode()).replace(b"Algo antiguo", b"Roto")
        found = sources.feed("https://f.example/rss", datetime.now(timezone.utc), days=30,
                             fetch=lambda url, **kw: Response(200, {}, fresh))
        self.assertEqual([i["title"] for i in found], ["Nuevo modelo Lab-2"])
        hits = {"hits": [{"objectID": n, "title": "An AI story", "url": url, "points": 900}
                         for n, url in (("1", broken), ("2", "https://ok.example/"))]}
        found = sources.hackernews(datetime.now(timezone.utc), 250, get=lambda *a, **kw: hits)
        self.assertEqual([i["key"] for i in found], ["hn:2"])
        page = sources.page_meta(f'<title>Demo</title><meta property="og:image" content="{broken}"><p>Hola</p>')
        self.assertEqual((page["image"], page["text"]), ("", "Hola"))
        with self.assertRaises(http.HttpError):
            sources.link_item(broken)

    def test_tags_inside_a_sentence_do_not_split_words(self):
        for page, text in (("<p>El <b>archivo</b>, (<code>.env</code>).</p><p>Otro<br/>más</p>", "El archivo, (.env). Otro más"),
                           ("<ul><li>Uno</li><li>D<i>os</i></li></ul>Usa .NET<img src=x>ya", "Uno Dos Usa .NET ya"),
                           ("<time>Junio de 2026</time><span><b>4.200</b></span><span>estrellas</span>", "Junio de 2026 4.200 estrellas"),
                           ("<nav>Menú</nav>Hola<script>x()</script><svg><title>Icono</title></svg> fin", "Hola fin")):
            self.assertEqual(sources.html_to_text(page), text)
        page = sources.page_meta("<title>Mi web</title><p>Fuera</p><article> </article><main><p>Den<b>tro</b>.</p></main>")
        self.assertEqual((page["title"], page["text"]), ("Mi web", "Dentro."))

    def test_related_cards_are_not_the_article(self):
        cards = "<article>Otro artículo</article><article>Y otro más</article>"
        story = "<p>Lo que cuenta la página.</p>" * 30
        self.assertIn("Lo que cuenta", sources.page_meta(f"<main>{story}{cards}</main>")["text"])
        self.assertNotIn("Menú", sources.page_meta(f"<div>Menú</div><main><article>{story}</article></main>")["text"])

    def test_a_feed_with_its_own_entities_is_refused_before_parsing_it(self):
        entities = '[<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;">]'
        rest = "<rss><channel><title>&b;</title></channel></rss>"
        for name, bomb in (("directa", f"<!DOCTYPE lolz {entities}>{rest}"),
                           ("tras un comentario y una instrucción", f"<!-- hola --><?pi?><!DOCTYPE lolz {entities}>{rest}"),
                           ("con un > en el identificador", f'<!DOCTYPE lolz SYSTEM "a>b" {entities}>{rest}'),
                           ("de parámetro", f'<!DOCTYPE lolz [<!ENTITY % p "x">]>{rest}'),
                           ("cortada", f"<!DOCTYPE lolz {entities}><rss><channel><item>")):
            for encoding in ("utf-8", "utf-16"):
                with self.subTest(name, encoding=encoding), self.assertRaises(ValueError) as ctx:
                    sources.parse_feed(bomb.encode(encoding))
                self.assertIn("entidades", str(ctx.exception))
        plain = '<!DOCTYPE rss PUBLIC "-//Netscape//DTD RSS 0.91//EN" "https://x.example/rss.dtd">' + rest.replace("&b;", "Hola")
        self.assertEqual(sources.parse_feed(plain.encode())[0], "Hola")


if __name__ == "__main__":
    unittest.main()
