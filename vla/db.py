"""Estado persistente en SQLite: temas encontrados, posts y sus versiones, reglas de estilo, uso de Claude y trabajos.

Estados de un post:
  review       espera tu decisión
  scheduled    aprobado, con día y hora (`publish_at`)
  publishing   aprobado y en camino; `sent_at` dice si la petición ya ha salido hacia LinkedIn
  failed       no se ha publicado: se puede reintentar
  unconfirmed  ha salido hacia LinkedIn y no se sabe si se ha publicado: lo dices tú
  published, discarded
  expired      nadie lo miró a tiempo y otro ocupó su sitio: se puede recuperar

La base de datos guarda el token de LinkedIn: solo la lee el usuario del servicio.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    summary TEXT,
    image TEXT,
    metrics TEXT,
    score REAL NOT NULL DEFAULT 0,
    published TEXT,
    found TEXT NOT NULL,
    seen TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    note TEXT
);
CREATE INDEX IF NOT EXISTS items_url ON items (url);
CREATE INDEX IF NOT EXISTS items_status ON items (status, kind);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    status TEXT NOT NULL,
    text TEXT NOT NULL,
    why TEXT,
    feedback TEXT,
    message_id INTEGER,
    linkedin_urn TEXT,
    published_at TEXT,
    last_error TEXT,
    card TEXT,
    checks TEXT,
    first_text TEXT,
    publish_at TEXT,
    sent_at TEXT,
    reminded INTEGER,
    asked INTEGER,
    touched TEXT,
    shown TEXT
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    text TEXT NOT NULL,
    card TEXT,
    checks TEXT
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    task TEXT NOT NULL,
    ok INTEGER NOT NULL,
    duration_ms INTEGER,
    cost_usd REAL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    name TEXT PRIMARY KEY,
    last_run TEXT,
    ok INTEGER,
    error TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT
);
"""

# Lo que aún puedes cambiar: el borrador que espera tu decisión y el que LinkedIn no ha publicado.
EDITABLE = ("review", "failed")
CLOSED = ("expired", "discarded")  # se pueden recuperar
# Lo que cuenta como dicho: no se repite el tema y gasta el cupo semanal de tus repos.
COUNTED = ("review", "scheduled", "publishing", "failed", "unconfirmed", "published")
# Lo que vale como tema desde una fecha: lo de fuera, si se encontró después; tus repos, si después seguían en tu
# GitHub (no los has borrado, archivado ni hecho privados), y tus artículos.
ALIVE = "(found >= ? OR (kind = 'own' AND seen >= ?) OR kind = 'article')"
BY_HAND = "(texto reescrito a mano)"  # entre los comentarios de un post: ese texto lo has escrito tú
JSON_FIELDS = ("metrics", "feedback", "card", "checks")
# Columnas añadidas después de la primera versión: init() las crea en las bases de datos antiguas.
MIGRATIONS = (
    ("posts", "card", "TEXT"),
    ("posts", "checks", "TEXT"),
    ("posts", "first_text", "TEXT"),
    ("posts", "publish_at", "TEXT"),
    ("posts", "sent_at", "TEXT"),
    ("posts", "reminded", "INTEGER"),
    ("posts", "asked", "INTEGER"),   # lo has pedido tú: no caduca
    ("posts", "touched", "TEXT"),    # la última vez que has hecho algo con él
    ("posts", "shown", "TEXT"),      # la huella de la versión que tienes en Telegram
    ("items", "note", "TEXT"),
)


def _encode(fields: Dict[str, Any]) -> Dict[str, Any]:
    return {k: json.dumps(v, ensure_ascii=False) if k in JSON_FIELDS and v is not None else v
            for k, v in fields.items()}


def _decode(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    for key in JSON_FIELDS:
        if row.get(key):
            row[key] = json.loads(row[key])
    return row


def times_by_hand(post: Dict[str, Any]) -> int:
    """Cuántas veces has escrito tú el texto de un post."""
    return list(post.get("feedback") or []).count(BY_HAND)


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()

    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def init(self) -> None:
        conn = self.conn()
        for suffix in ("", "-wal", "-shm"):  # las bases de datos de la 0.1.0 las podía leer cualquiera del sistema
            path = Path(f"{self.path}{suffix}")
            if path.exists():
                os.chmod(path, 0o600)
        conn.executescript(SCHEMA)
        for table, column, kind in MIGRATIONS:
            if column in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            if column == "sent_at":
                # La 0.1.0 daba por fallido también lo que LinkedIn podía haber recibido sin contestar: es una duda.
                conn.execute("UPDATE posts SET status = 'unconfirmed', sent_at = updated, message_id = NULL "
                             "WHERE status = 'failed' AND (last_error LIKE 'LinkedIn respondió 0:%' "
                             "OR last_error LIKE 'LinkedIn respondió 5__:%')")
        conn.commit()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        conn = self.conn()
        cur = conn.execute(sql, params)
        conn.commit()
        return cur

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn().execute(sql, params).fetchall()]

    def one(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        row = self.conn().execute(sql, params).fetchone()
        return dict(row) if row else None

    # --- meta ---------------------------------------------------------------

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM meta WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        if value is None:
            self.execute("DELETE FROM meta WHERE key = ?", (key,))
            return
        self.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def log_event(self, at: datetime, kind: str, detail: Any = None) -> None:
        text = detail if isinstance(detail, str) or detail is None else json.dumps(detail, ensure_ascii=False)
        self.execute("INSERT INTO events (at, kind, detail) VALUES (?, ?, ?)", (at.isoformat(), kind, text))

    # --- temas --------------------------------------------------------------

    def upsert_item(self, item: Dict[str, Any], at: datetime) -> Tuple[Optional[int], bool]:
        """Guarda un tema. Devuelve (id, nuevo). Si ya existe, actualiza sus cifras (no su estado).
        Si la misma URL ya llegó por otra fuente, no se duplica: (None, False)."""
        existing = self.one("SELECT id, image, summary FROM items WHERE key = ?", (item["key"],))
        if existing:
            self.execute(
                "UPDATE items SET metrics = ?, score = ?, seen = ?, image = ?, summary = ? WHERE id = ?",
                (json.dumps(item.get("metrics") or {}, ensure_ascii=False), float(item.get("score") or 0),
                 at.isoformat(), item.get("image") or existing["image"], item.get("summary") or existing["summary"],
                 existing["id"]),
            )
            return int(existing["id"]), False
        if item["url"] and self.one("SELECT id FROM items WHERE url = ?", (item["url"],)):
            return None, False
        data = _encode({
            "key": item["key"], "kind": item["kind"], "source": item["source"], "title": item["title"],
            "url": item["url"], "summary": item.get("summary"), "image": item.get("image"),
            "metrics": item.get("metrics") or {}, "score": float(item.get("score") or 0),
            "published": item.get("published"), "found": at.isoformat(), "seen": at.isoformat(),
            "status": item.get("status") or "new", "note": item.get("note"),
        })
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        cur = self.execute(f"INSERT INTO items ({cols}) VALUES ({marks})", list(data.values()))
        return int(cur.lastrowid), True

    def item(self, item_id: int) -> Optional[Dict[str, Any]]:
        return _decode(self.one("SELECT * FROM items WHERE id = ?", (item_id,)))

    def set_item_status(self, item_id: int, status: str) -> None:
        self.execute("UPDATE items SET status = ? WHERE id = ?", (status, item_id))

    def set_item_note(self, item_id: int, note: str) -> None:
        self.execute("UPDATE items SET note = ? WHERE id = ?", (note, item_id))

    def item_by_url(self, url: str) -> Optional[Dict[str, Any]]:
        return _decode(self.one("SELECT * FROM items WHERE url = ? ORDER BY id DESC LIMIT 1", (url,)))

    def candidates(self, since: str) -> List[Dict[str, Any]]:
        """Los temas sin usar que valen desde `since`, los mejores primero."""
        rows = self.query(f"SELECT * FROM items WHERE status = 'new' AND {ALIVE} ORDER BY score DESC, id DESC", (since, since))
        return [_decode(r) for r in rows]  # type: ignore[misc]

    def retire_releases(self, repo_key: str, keep: str) -> None:
        """Las versiones anteriores de un repo dejan de ser noticia cuando sale otra."""
        prefix = repo_key + "@"
        self.execute("UPDATE items SET status = 'old' WHERE status = 'new' AND substr(key, 1, ?) = ? AND key != ?",
                     (len(prefix), prefix, keep))

    def set_item_image(self, item_id: int, image: str) -> None:
        self.execute("UPDATE items SET image = ? WHERE id = ?", (image, item_id))

    def own_items(self, since: str) -> List[Dict[str, Any]]:
        """Tus repos y sus versiones, también lo ya usado: lo que seguía en tu GitHub desde `since`."""
        return [_decode(r) for r in self.query(  # type: ignore[misc]
            "SELECT * FROM items WHERE kind = 'own' AND status != 'old' AND seen >= ? ORDER BY published DESC, id DESC",
            (since,))]

    def wake_repos(self, before: str) -> int:
        """Un repo tuyo vuelve a ser tema si su último borrador, publicado o no, es anterior a `before`."""
        return self.execute(
            "UPDATE items SET status = 'new' WHERE kind = 'own' AND status IN ('used', 'skipped') AND instr(key, '@') = 0 "
            "AND NOT EXISTS (SELECT 1 FROM posts p JOIN items i ON i.id = p.item_id WHERE p.created >= ? "
            "AND (i.key = items.key OR substr(i.key, 1, length(items.key) + 1) = items.key || '@'))", (before,)
        ).rowcount

    def retire_items(self, before: str) -> int:
        """Los temas de fuera que nadie ha usado en semanas ya no son novedad."""
        return self.execute(
            "UPDATE items SET status = 'old' WHERE status = 'new' AND kind NOT IN ('own', 'article') AND found < ?",
            (before,)
        ).rowcount

    def item_counts(self, since: str) -> Dict[str, int]:
        rows = self.query(f"SELECT kind, COUNT(*) AS n FROM items WHERE status = 'new' AND {ALIVE} GROUP BY kind", (since, since))
        return {r["kind"]: int(r["n"]) for r in rows}

    # --- posts --------------------------------------------------------------

    def add_post(self, at: datetime, item_id: int, text: str, why: str, feedback: Optional[List[str]] = None,
                 card: Optional[Dict[str, Any]] = None, checks: Optional[Dict[str, List[str]]] = None,
                 asked: bool = False) -> int:
        data = _encode({"item_id": item_id, "created": at.isoformat(), "updated": at.isoformat(),
                        "status": "review", "text": text, "first_text": text, "why": why,
                        "feedback": feedback or [], "card": card, "checks": checks, "asked": int(asked)})
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        return int(self.execute(f"INSERT INTO posts ({cols}) VALUES ({marks})", list(data.values())).lastrowid)

    def update_post(self, post_id: int, at: datetime, **fields: Any) -> None:
        data = _encode({**fields, "updated": at.isoformat()})
        sets = ", ".join(f"{k} = ?" for k in data)
        self.execute(f"UPDATE posts SET {sets} WHERE id = ?", [*data.values(), post_id])

    def move_post(self, post_id: int, at: datetime, expected: Sequence[str], status: str, **fields: Any) -> bool:
        """Cambia el estado solo si sigue siendo uno de `expected`. False si algo se ha adelantado: así un
        doble clic, o un cambio que llega tarde, no pisa lo que ya has decidido."""
        data = _encode({**fields, "status": status, "updated": at.isoformat()})
        sets = ", ".join(f"{k} = ?" for k in data)
        marks = ", ".join("?" for _ in expected)
        return self.execute(f"UPDATE posts SET {sets} WHERE id = ? AND status IN ({marks})",
                            [*data.values(), post_id, *expected]).rowcount == 1

    def change_draft(self, post_id: int, at: datetime, base: Optional[str] = None, **fields: Any) -> bool:
        """Cambia un borrador solo si aún está en tu mano, y guarda cómo estaba para poder volver atrás.
        Con `base`, solo si su texto sigue siendo ese: lo que tarda Claude no pisa lo que has escrito tú."""
        conn = self.conn()
        marks = ", ".join("?" for _ in EDITABLE)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(f"SELECT text, card, checks FROM posts WHERE id = ? AND status IN ({marks})",
                               (post_id, *EDITABLE)).fetchone()
            done = row is not None and base in (None, row["text"])
            if done:
                conn.execute("INSERT INTO versions (post_id, at, text, card, checks) VALUES (?, ?, ?, ?, ?)",
                             (post_id, at.isoformat(), row["text"], row["card"], row["checks"]))
                data = _encode({**fields, "status": "review", "last_error": None, "updated": at.isoformat()})
                sets = ", ".join(f"{k} = ?" for k in data)
                conn.execute(f"UPDATE posts SET {sets} WHERE id = ?", [*data.values(), post_id])
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
        return done

    def undo_draft(self, post_id: int, at: datetime) -> bool:
        """Vuelve a la versión anterior del borrador. False si no hay o si ya no está en tu mano."""
        last = _decode(self.one("SELECT * FROM versions WHERE post_id = ? ORDER BY id DESC LIMIT 1", (post_id,)))
        if not last or not self.move_post(post_id, at, EDITABLE, "review", text=last["text"], card=last["card"],
                                          checks=last["checks"], last_error=None):
            return False
        self.execute("DELETE FROM versions WHERE id = ?", (last["id"],))
        return True

    def has_versions(self, post_id: int) -> bool:
        return self.one("SELECT 1 AS n FROM versions WHERE post_id = ? LIMIT 1", (post_id,)) is not None

    def post(self, post_id: int) -> Optional[Dict[str, Any]]:
        return _decode(self.one("SELECT * FROM posts WHERE id = ?", (post_id,)))

    def open_post(self) -> Optional[Dict[str, Any]]:
        """El borrador que espera tu decisión. Lo ya aprobado no cuenta: no impide preparar otro."""
        return _decode(self.one("SELECT * FROM posts WHERE status = 'review' ORDER BY id DESC LIMIT 1"))

    def post_by_message(self, message_id: Optional[int]) -> Optional[Dict[str, Any]]:
        """El post que enseña ese mensaje de Telegram."""
        return _decode(self.one("SELECT * FROM posts WHERE message_id = ? ORDER BY id DESC LIMIT 1", (message_id,)))

    def posts_in(self, *statuses: str) -> List[Dict[str, Any]]:
        """Posts (con su tema) en esos estados: primero los programados, por hora, y luego los demás."""
        marks = ", ".join("?" for _ in statuses)
        return [_decode(r) for r in self.query(  # type: ignore[misc]
            f"SELECT p.*, i.kind, i.title AS item_title FROM posts p JOIN items i ON i.id = p.item_id "
            f"WHERE p.status IN ({marks}) ORDER BY p.publish_at IS NULL, p.publish_at, p.id", statuses)]

    def recent_posts(self, since: str, statuses: Iterable[str] = ("published",)) -> List[Dict[str, Any]]:
        """Posts (con su tema) creados desde `since`, del más nuevo al más antiguo."""
        statuses = tuple(statuses)
        marks = ", ".join("?" for _ in statuses)
        rows = self.query(
            f"SELECT p.*, i.kind, i.key AS item_key, i.title AS item_title, i.url AS item_url FROM posts p "
            f"JOIN items i ON i.id = p.item_id WHERE p.created >= ? AND p.status IN ({marks}) ORDER BY p.id DESC",
            (since, *statuses),
        )
        return [_decode(r) for r in rows]  # type: ignore[misc]

    def last_published(self) -> Dict[str, str]:
        """Cuándo salió por última vez cada repo tuyo: {clave, sin la versión: fecha}."""
        rows = self.query("SELECT i.key, p.published_at FROM posts p JOIN items i ON i.id = p.item_id "
                          "WHERE p.status = 'published' AND i.kind = 'own' ORDER BY p.published_at")
        return {r["key"].split("@")[0]: r["published_at"] or "" for r in rows}

    def last_drafts(self) -> Dict[str, str]:
        """Cuándo se preparó el último borrador de cada repo tuyo, publicado o no: {clave, sin la versión: fecha}."""
        rows = self.query("SELECT i.key, p.created FROM posts p JOIN items i ON i.id = p.item_id "
                          "WHERE i.kind = 'own' ORDER BY p.created")
        return {r["key"].split("@")[0]: r["created"] for r in rows}

    def corrections(self, limit: int = 3) -> List[Dict[str, Any]]:
        """Los últimos posts que aprobaste después de cambiar el borrador: cómo llegó y cómo salió."""
        return [_decode(r) for r in self.query(  # type: ignore[misc]
            "SELECT * FROM posts WHERE status IN ('scheduled', 'publishing', 'published') AND first_text IS NOT NULL "
            "AND first_text != text ORDER BY id DESC LIMIT ?", (limit,))]

    # --- reglas de estilo ---------------------------------------------------

    def rules(self) -> List[Dict[str, Any]]:
        return self.query("SELECT * FROM rules ORDER BY id")

    def add_rule(self, at: datetime, text: str) -> int:
        return int(self.execute("INSERT INTO rules (at, text) VALUES (?, ?)", (at.isoformat(), text)).lastrowid)

    def drop_rule(self, rule_id: int) -> bool:
        return self.execute("DELETE FROM rules WHERE id = ?", (rule_id,)).rowcount == 1

    # --- uso de la IA -------------------------------------------------------

    def log_llm(self, at: datetime, task: str, ok: bool, duration_ms: int,
                cost_usd: Optional[float], error: Optional[str]) -> None:
        self.execute(
            "INSERT INTO llm_calls (at, task, ok, duration_ms, cost_usd, error) VALUES (?, ?, ?, ?, ?, ?)",
            (at.isoformat(), task, int(ok), duration_ms, cost_usd, error),
        )

    def llm_calls_on(self, day_iso: str) -> int:
        row = self.one("SELECT COUNT(*) AS n FROM llm_calls WHERE substr(at, 1, 10) = ?", (day_iso,))
        return int(row["n"]) if row else 0

    # --- trabajos programados ----------------------------------------------

    def job(self, name: str) -> Optional[Dict[str, Any]]:
        return self.one("SELECT * FROM jobs WHERE name = ?", (name,))

    def set_job(self, name: str, last_run: datetime, ok: Optional[bool] = None, error: Optional[str] = None) -> None:
        self.execute(
            "INSERT INTO jobs (name, last_run, ok, error) VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
            "last_run = excluded.last_run, ok = excluded.ok, error = excluded.error",
            (name, last_run.isoformat(), None if ok is None else int(ok), error),
        )
