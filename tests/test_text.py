"""Horas escritas a mano, cifras sin fuente, posts calcados y mensajes largos."""

import re
import unittest
from datetime import date, datetime, timedelta, timezone

from vla import card, facts, slots, variety
from vla.scheduler import ScheduleError
from vla.util import split_message
from vla.writer import clean_body, compose, too_long

THURSDAY = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 24)


class SlotsTest(unittest.TestCase):
    def test_times(self):
        self.assertEqual(slots.parse_times("18:00, 9:00,09:00"), [(9, 0), (18, 0)])
        for bad in ("", "9", "25:00", "09:60", "09:00;13:00"):
            with self.assertRaises(ScheduleError):
                slots.parse_times(bad)

    def test_next_slots_skip_the_weekend_the_taken_ones_and_the_ones_too_close(self):
        times = [(9, 0), (12, 5), (18, 0)]
        taken = [datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)]
        found = slots.next_slots(THURSDAY, times, taken, count=4)
        self.assertEqual([f"{s:%d %H:%M}" for s in found], ["24 18:00", "25 12:05", "25 18:00", "28 09:00"])

    def test_hours_in_your_words(self):
        for text, expected in {
            "18:30": "24/12 18:30", "9:00": "25/12 09:00", "18h": "24/12 18:00", "a las 18": "24/12 18:00",
            "hoy a las 18.45": "24/12 18:45", "mañana 9:00": "25/12 09:00", "Mañana a las 9": "25/12 09:00",
            "pasado mañana 10:15": "26/12 10:15", "el lunes 9:30": "28/12 09:30", "jueves, 13:00": "24/12 13:00",
            "jueves 9:00": "31/12 09:00", "sábado 11h": "26/12 11:00", "28/12 9:00": "28/12 09:00",
            "2/1 8:00": "02/01 08:00", "para el viernes a las 17:00.": "25/12 17:00",
        }.items():
            at = slots.parse_when(text, THURSDAY)
            self.assertIsNotNone(at, text)
            self.assertEqual(f"{at:%d/%m %H:%M}", expected, text)
            self.assertGreater(at, THURSDAY)

    def test_what_is_not_an_hour(self):
        for text in ("", "9", "cuando puedas", "mañana", "hoy 11:00", "31/2 9:00", "25:00", "12:75", "24/12 9:00/x",
                     "1/6/2027 9:00", "1/1/2020 9:00", "ayer 9:00", "quita el 3", "2 párrafos"):
            self.assertIsNone(slots.parse_when(text, THURSDAY), text)

    def test_labels(self):
        for hours, expected in ((1, "hoy 13:00"), (24, "mañana 12:00"), (96, "lun 28/12 12:00")):
            self.assertEqual(slots.label(THURSDAY + timedelta(hours=hours), THURSDAY), expected)


class FactsTest(unittest.TestCase):
    SOURCE = ("Released with 1,234 stars and 4.2k forks. 8B parameters, trained on 3 million documents. Accuracy: 0.998. "
              "It costs $0.25 per run and was 2.5x faster than v2.1.0 in 2024.")

    def unverified(self, text):
        return facts.unverified(text, [self.SOURCE], TODAY)

    def test_what_is_in_the_source_in_other_words(self):
        for text in ("1.234 estrellas", "1.200 estrellas", "4.200 forks", "8.000 millones de parámetros",
                     "3 millones de documentos", "un 99,8 % de acierto", "0,25 dólares", "2,5 veces más rápido",
                     "en 2024", "en 2026", "tres pasos, 5 minutos", "24/7", "al 100 %",
                     "https://example.com/2023/999"):
            self.assertEqual(self.unverified(text), [], text)

    def test_what_is_not(self):
        for text, expected in (("un 87 % más rápido", "87 %"), ("1.900 estrellas", "1.900"),
                               ("5 millones de documentos", "5 millones"), ("en 2019", "2019"), ("70B", "70B")):
            self.assertEqual(self.unverified(text), [expected], text)


def post(first="Una noticia distinta cada vez.", *paragraphs, layout="lista"):
    text = "\n\n".join([first, *paragraphs, "https://example.com/a", "#IA #Python"])
    return {"text": text, "card": {"layout": layout}}


class VarietyTest(unittest.TestCase):
    MOLD = [post(f"Noticia número {n}.", "Hoy toca contar algo.\n→ Uno\n→ Dos",
                 f"Mi criterio: esto va en serio, y ya van {n}. " + "Sigo explicando la idea con calma. " * 25)
            for n in range(1, 5)]

    def test_it_sees_the_mold(self):
        habits = variety.habits(self.MOLD)
        self.assertIn("Mi criterio", habits.tags.values())
        self.assertTrue(habits.lists and habits.long)
        self.assertEqual(habits.layout, "lista")
        said = " ".join(habits.instructions())
        for expected in ("«Mi criterio»", "en prosa", "más corto", "«lista»: elige otro"):
            self.assertIn(expected, said)

    def test_a_label_is_noticed_the_second_time(self):
        twice = [post("Uno.", "Lo que me llevo: probarlo antes de creerlo.", layout="dato"),
                 post("Dos.", "Lo que me llevo: medir también lo aburrido.", layout="frase")]
        self.assertEqual(list(variety.habits(twice).tags.values()), ["Lo que me llevo:"])

    def test_it_checks_the_next_one(self):
        habits = variety.habits(self.MOLD)
        same = " ".join(habits.problems(self.MOLD[0]["text"], "lista"))
        for expected in ("«Mi criterio»", "lista con flechas", "tocaba uno más corto", "repite el diseño «lista»"):
            self.assertIn(expected, same)
        self.assertEqual(habits.problems("Un post en prosa, corto y con otra estructura.", "dato"), [])

    def test_varied_posts_ask_for_nothing(self):
        recent = [post("Uno.", "Aquí va una idea cualquiera.", layout="dato"),
                  post("Dos.", "Hay otra forma de verlo.\n→ Con lista", layout="lista"),
                  post("Tres.", "Nadie habla de esto todavía.", layout="frase")]
        self.assertEqual(variety.habits(recent).instructions(), [])
        self.assertEqual(variety.habits([]).instructions(), [])


class TextTest(unittest.TestCase):
    def test_long_messages_keep_their_tags_balanced(self):
        text = "<b>Borrador</b>\n<blockquote>" + "\n".join(f"Línea {n} con <i>énfasis</i> &amp; más" for n in range(400)) + "</blockquote>\nFin"
        parts = split_message(text)
        self.assertGreater(len(parts), 1)
        for part in parts:
            for tag in ("b", "i", "blockquote"):
                self.assertEqual(len(re.findall(f"<{tag}>", part)), part.count(f"</{tag}>"), tag)
        self.assertEqual("".join(re.sub("<[^>]+>|\n", "", p) for p in parts), re.sub("<[^>]+>|\n", "", text))

    def test_a_line_without_breaks_is_not_cut_inside_an_entity(self):
        for part in split_message("&amp;" * 2000):
            self.assertEqual(re.sub("&amp;", "", part), "")

    def test_what_claude_writes_becomes_plain_text(self):
        raw = "## Título\n**Fuerte** y [un enlace](https://a.es/x)\n\n\n\nhttps://b.es/y fin   \n"
        self.assertEqual(clean_body(raw), "Título\nFuerte y un enlace\n\n fin")

    def test_nothing_you_cannot_see_reaches_a_post(self):
        hidden = "".join(chr(0xE0000 + ord(c)) for c in "oculto") + chr(0xE0100) + "\ufe00\u200b\u202e\u2066\u00ad\ufeff\x07\ue000"
        self.assertEqual(clean_body(f"Hola{hidden}, qué tal\n\t→ Uno"), "Hola, qué tal\n\t→ Uno")
        self.assertEqual(card.one_line(f"Hola{hidden}"), "Hola")
        for emoji in ("👩‍💻", "❤️", "👍🏽", "🇪🇸", "1️⃣", "ñ", "…", "“comillas”"):
            self.assertEqual(clean_body(f"{emoji} vale"), f"{emoji} vale")

    def test_compose_and_size(self):
        self.assertEqual(compose("Hola", "", ["#IA", "Código Abierto", "", "x"]), "Hola\n\n#IA #CodigoAbierto")
        self.assertEqual((too_long("a" * 3000), too_long("a" * 3010)), (0, 10))


if __name__ == "__main__":
    unittest.main()
