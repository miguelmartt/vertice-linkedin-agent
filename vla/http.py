"""Cliente HTTP mínimo con la librería estándar: reintentos, límites de tamaño y de tiempo, y errores sin secretos.

`fetch_public` es para las URL que llegan de fuera (Hacker News, feeds, la og:image de una página):
solo http(s) y solo hosts con IP pública, también tras cada redirección y al conectar. Así un enlace
no puede hacer que el agente pida algo a la red interna del VPS.

`once` es para lo que no se puede repetir (crear un post): solo se reintenta si la petición no llegó
a salir. `HttpError.sent` dice si pudo llegar.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Dict, Mapping, NamedTuple, Optional

USER_AGENT = "vertice-linkedin-agent (+https://github.com/miguelmartt/vertice-linkedin-agent)"
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_BYTES = 10_000_000
HEADERS_WAIT = 30  # segundos para recibir las cabeceras de una web cualquiera

SECRET_PATTERNS = [
    (re.compile(r"bot\d+:[A-Za-z0-9_-]+"), "bot***"),
    (re.compile(r"(?i)(bearer|token|basic)\s+[A-Za-z0-9._~+/=-]+"), r"\1 ***"),
    (re.compile(r"(?i)\b(code|client_secret|access_token|refresh_token|state)=[^&\s\"']+"), r"\1=***"),
    (re.compile(r"\bAQ[A-Za-z0-9_-]{40,}"), "***"),  # tokens de LinkedIn
    (re.compile(r"github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9]+"), "***"),
    (re.compile(r"sk-ant-[A-Za-z0-9_-]+"), "***"),
]


def redact(text: str) -> str:
    """Quita tokens (Telegram, LinkedIn, GitHub, Claude), códigos OAuth y cabeceras de autorización."""
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class Response(NamedTuple):
    status: int
    headers: Dict[str, str]
    body: bytes


class HttpError(Exception):
    """Un fallo HTTP o de red (`status` 0). Con `sent` a False, la petición no llegó a salir."""

    def __init__(self, status: int, body: str, url: str, sent: bool = True):
        self.status = status
        self.body = body
        self.url = redact(url.split("?", 1)[0])
        self.sent = sent
        super().__init__(f"HTTP {status} en {self.url}: {redact(body[:300])}")


# --- solo hosts públicos --------------------------------------------------------

def is_public_ip(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).is_global
    except ValueError:
        return False


def is_public_url(url: str) -> bool:
    """http(s) a un host cuyas IP son todas públicas (ni loopback, ni red privada, ni enlace local)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except (socket.gaierror, ValueError):  # no resuelve, o la URL está mal escrita
        return False
    return bool(infos) and all(is_public_ip(str(info[4][0])) for info in infos)


class _PublicPeer(http.client.HTTPConnection):
    """Mira la IP a la que se ha conectado de verdad, antes de enviar nada: el DNS de un atacante puede
    dar una IP pública al comprobar la URL y una interna un instante después. Con un proxy no aplica:
    la conexión es con él."""

    _late = False  # se ha cortado por tardar demasiado

    def connect(self) -> None:
        super().connect()
        peer = str(self.sock.getpeername()[0])
        if not is_public_ip(peer) and not {"http", "https", "all"} & set(urllib.request.getproxies()):
            self.close()
            raise HttpError(0, "el host ha resuelto a una IP que no es pública", f"http://{self.host}", sent=False)

    def getresponse(self):  # type: ignore[no-untyped-def]
        """Con un tope total: el timeout del socket no para a quien manda las cabeceras byte a byte."""
        cut = threading.Timer(HEADERS_WAIT, self._hang_up)
        cut.daemon = True
        cut.start()
        try:
            return super().getresponse()
        finally:
            cut.cancel()
            if self._late:  # en Linux, el corte parece el final normal de la respuesta
                raise TimeoutError("la respuesta tarda demasiado")

    def _hang_up(self) -> None:
        self._late = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError):  # ya se había cerrado
            pass


class _PublicTLSPeer(http.client.HTTPSConnection, _PublicPeer):
    """HTTPSConnection.connect() llama a _PublicPeer.connect() antes del saludo TLS."""


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):  # type: ignore[no-untyped-def]
        return self.do_open(_PublicPeer, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):  # type: ignore[no-untyped-def]
        return self.do_open(_PublicTLSPeer, req, context=self._context)


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Si una redirección cambia de host o de esquema, no le pasa la cabecera Authorization.
    Con `public_only`, además, solo sigue redirecciones a hosts públicos."""

    def __init__(self, public_only: bool = False):
        super().__init__()
        self.public_only = public_only

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if self.public_only and not is_public_url(newurl):
            raise HttpError(0, "redirección a un host no público", newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        old, target = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if new is not None and (old.scheme, old.netloc) != (target.scheme, target.netloc):
            new.remove_header("Authorization")
        return new


_opener = urllib.request.build_opener(_Redirects())
_public_opener = urllib.request.build_opener(_Redirects(public_only=True), _PublicHTTPHandler(), _PublicHTTPSHandler())


# --- petición -------------------------------------------------------------------

def ascii_url(url: str) -> str:
    """Una URL con tildes, eñes o espacios, en ASCII: urllib no la acepta tal cual."""
    if url.isascii() and " " not in url:
        return url
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc if parts.netloc.isascii() else parts.netloc.encode("idna").decode("ascii")
    path, query = (urllib.parse.quote(part, safe="%/:=&?~+!$,;'@()*[]") for part in (parts.path, parts.query))
    return urllib.parse.urlunsplit((parts.scheme, host, path, query, ""))


def _read(resp: Any, limit: int, until: Optional[float]) -> bytes:
    """El cuerpo, hasta `limit` bytes. `until` corta a un servidor que contesta con cuentagotas: el
    timeout del socket solo mide cada lectura. Un cuerpo a medias es un error, no una respuesta corta."""
    chunks, size = [], 0
    while size < limit:
        if until is not None and time.monotonic() > until:
            raise TimeoutError("la respuesta tarda demasiado")
        chunk = resp.read1(min(65_536, limit - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    expected = resp.headers.get("Content-Length") or ""
    if expected.isdigit() and size < min(int(expected), limit):
        raise http.client.IncompleteRead(b"", int(expected) - size)
    return b"".join(chunks)


def _decompress(data: bytes, encoding: str, limit: int) -> bytes:
    """Hay CDN que mandan gzip aunque no se pida (a ratos, el del blog de DeepMind). Con tope de salida,
    para que una bomba de compresión no llene la memoria."""
    if encoding not in ("gzip", "x-gzip", "deflate"):
        return data
    for wbits in ((zlib.MAX_WBITS | 32), -zlib.MAX_WBITS):  # cabecera gzip o zlib; si no, deflate sin cabecera
        try:
            return zlib.decompressobj(wbits).decompress(data, limit)
        except zlib.error:
            continue
    raise OSError(f"no puedo descomprimir la respuesta ({encoding})")


def request(
    method: str,
    url: str,
    *,
    params: Optional[Mapping[str, Any]] = None,
    data: Optional[Mapping[str, Any]] = None,
    json_body: Any = None,
    body: Optional[bytes] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 30,
    retries: int = 2,
    backoff: float = 2.0,
    max_bytes: int = MAX_BYTES,
    truncate: bool = False,
    public_only: bool = False,
    once: bool = False,
    deadline: Optional[float] = None,
) -> Response:
    """Una petición, con reintentos si el fallo es pasajero. `deadline` limita los segundos que puede
    tardar el cuerpo en llegar. Con `once`, solo se repite lo que no ha llegado a salir."""
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    if public_only and not is_public_url(url):
        raise HttpError(0, "solo se piden URL públicas", url, sent=False)
    hdrs: Dict[str, str] = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    elif data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    opener = _public_opener if public_only else _opener

    attempt = 0
    while True:
        try:
            req = urllib.request.Request(ascii_url(url), data=body, headers=hdrs, method=method)
            with opener.open(req, timeout=timeout) as resp:
                until = None if deadline is None else time.monotonic() + deadline
                encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
                try:
                    payload = _decompress(_read(resp, max_bytes + 1, until), encoding, max_bytes + 1)
                except (OSError, http.client.HTTPException):
                    if not once:
                        raise
                    payload = b""  # el estado y las cabeceras ya dicen qué ha pasado
                if len(payload) > max_bytes:
                    if not truncate:
                        raise HttpError(resp.status, f"respuesta de más de {max_bytes} bytes", url)
                    payload = payload[:max_bytes]
                return Response(resp.status, {k.lower(): v for k, v in resp.headers.items()}, payload)
        except urllib.error.HTTPError as exc:
            try:
                text = _read(exc, 64_000, time.monotonic() + (deadline or timeout)).decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException):
                text = str(exc.reason)
            if exc.code in RETRY_STATUS and attempt < retries and not once:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = float(retry_after) if retry_after and retry_after.isdigit() else backoff * (2 ** attempt)
                time.sleep(min(delay, 60))
                attempt += 1
                continue
            raise HttpError(exc.code, text, url) from None
        except HttpError:
            raise
        except (OSError, http.client.HTTPException, UnicodeError) as exc:
            # urllib envuelve en URLError lo que falla al conectar o al enviar: LinkedIn (o quien sea) no
            # tiene la petición entera. Lo demás falla esperando la respuesta: no se sabe qué ha hecho.
            sent = not isinstance(exc, urllib.error.URLError)
            if attempt < retries and not (once and sent):
                time.sleep(backoff * (2 ** attempt))
                attempt += 1
                continue
            raise HttpError(0, str(getattr(exc, "reason", None) or exc) or type(exc).__name__, url, sent=sent) from None


def request_json(method: str, url: str, **kwargs: Any) -> Any:
    payload = request(method, url, **kwargs).body
    if not payload:
        return None
    return json.loads(payload.decode("utf-8"))


def fetch_public(url: str, max_bytes: int = 2_000_000, accept: str = "*/*") -> Response:
    """GET de una URL que viene de fuera: solo hosts públicos, recortada a `max_bytes` y sin esperas eternas."""
    return request("GET", url, headers={"Accept": accept}, timeout=20, retries=1, deadline=45,
                   max_bytes=max_bytes, truncate=True, public_only=True)
