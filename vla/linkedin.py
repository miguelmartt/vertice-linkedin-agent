"""LinkedIn: permiso del miembro (OAuth), publicación con la Posts API, imágenes y documentos.

La app de developers necesita dos productos de autoservicio: «Share on LinkedIn» (w_member_social)
y «Sign In with LinkedIn using OpenID Connect» (openid, profile). LinkedIn no da refresh token a
estas apps: el permiso dura 60 días y hay que renovarlo en el navegador.

El texto del post (`commentary`) va en «little text format»: los caracteres reservados se escapan
con una barra invertida y los hashtags van como plantilla, {hashtag|\\#|Tag}. Si no se escapan,
LinkedIn corta el post o lo rechaza.

La Posts API no genera la vista previa de un enlace: título, descripción e imagen los pone el
agente. La imagen se sube antes con la Images API, y un carrusel (PDF) con la Documents API.

Con w_member_social se publica, pero no se leen posts. Si LinkedIn no contesta después de enviarle
uno, no hay forma de saber desde aquí si ha salido: `create_post` lanza Unconfirmed y nunca lo repite.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Callable, Dict, Optional, Tuple

from . import http

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
INTROSPECT_URL = "https://www.linkedin.com/oauth/v2/introspectToken"
USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
POSTS_URL = "https://api.linkedin.com/rest/posts"
IMAGES_URL = "https://api.linkedin.com/rest/images?action=initializeUpload"
DOCUMENTS_URL = "https://api.linkedin.com/rest/documents?action=initializeUpload"
SCOPES = "openid profile w_member_social"
MAX_COMMENTARY = 3000
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif"}

RESERVED = set("|{}@[]()<>#\\*_~")
# Un hashtag: # pegado a una palabra que tenga al menos una letra, y que no siga a una letra,
# una barra o un & (así no se confunde con el #fragmento de una URL ni con &#123;).
HASHTAG_RE = re.compile(r"(?<![\w/&#])#(\w*[^\W\d_]\w*)")
DUPLICATE_RE = re.compile(r"duplicate of (urn:li:(?:share|ugcPost):\d+)", re.I)


def escape_little(text: str) -> str:
    """Texto plano en little text format: cada carácter reservado, con su barra invertida."""
    return "".join("\\" + ch if ch in RESERVED else ch for ch in text)


def to_little(text: str) -> str:
    """El post listo para `commentary`: todo escapado salvo los hashtags, que van como plantilla."""
    out = []
    last = 0
    for m in HASHTAG_RE.finditer(text):
        out.append(escape_little(text[last:m.start()]))
        out.append("{hashtag|\\#|" + escape_little(m.group(1)) + "}")
        last = m.end()
    out.append(escape_little(text[last:]))
    return "".join(out)


def post_url(urn: str) -> str:
    return f"https://www.linkedin.com/feed/update/{urn}/"


def parse_callback(text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """(code, state, error) de la URL a la que LinkedIn te devuelve, pegada tal cual."""
    match = re.search(r"\S*(?:code|error)=\S+", text or "")
    if not match:
        return None, None, None
    raw = match.group(0)
    query = urllib.parse.urlsplit(raw).query if "?" in raw else raw
    params = urllib.parse.parse_qs(query)
    first = lambda key: (params.get(key) or [None])[0]  # noqa: E731
    error = first("error_description") or first("error")
    return first("code"), first("state"), error


class LinkedInError(Exception):
    """LinkedIn ha dicho que no, o la petición no ha llegado a salir: no se ha publicado nada."""

    def __init__(self, status: int, message: str, sent: bool = True):
        self.status = status
        self.sent = sent
        super().__init__(message)


class Unconfirmed(LinkedInError):
    """El post ha salido hacia LinkedIn y no se sabe si se ha publicado. No se puede repetir a ciegas."""


class Duplicate(LinkedInError):
    """LinkedIn no lo publica porque ya hay un post igual: el de `urn`."""

    def __init__(self, status: int, message: str, urn: str):
        self.urn = urn
        super().__init__(status, message)


class LinkedIn:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, version: str,
                 request: Callable[..., http.Response] = http.request):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.version = version
        self.request = request

    # --- permiso --------------------------------------------------------------

    def auth_url(self, state: str) -> str:
        return AUTH_URL + "?" + urllib.parse.urlencode({
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "state": state,
            "scope": SCOPES,
        }, quote_via=urllib.parse.quote)

    def exchange(self, code: str) -> Dict[str, Any]:
        """Código de un solo uso → access token (60 días). El secreto va en el cuerpo, nunca en la URL."""
        return self._json("POST", TOKEN_URL, data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
        })

    def introspect(self, token: str) -> Dict[str, Any]:
        """Si el permiso sigue vivo: `active`, `status` (active, expired o revoked) y `expires_at` (epoch)."""
        return self._json("POST", INTROSPECT_URL, data={
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "token": token,
        })

    def userinfo(self, token: str) -> Dict[str, Any]:
        """Quién ha dado el permiso: `sub` (el id del miembro para esta app) y su nombre."""
        return self._json("GET", USERINFO_URL, headers={"Authorization": f"Bearer {token}"})

    # --- publicar -------------------------------------------------------------

    def _api_headers(self, token: str) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Linkedin-Version": self.version,
            "X-Restli-Protocol-Version": "2.0.0",
        }

    def _upload(self, url: str, kind: str, token: str, owner: str, data: bytes) -> str:
        init = self._json("POST", url, headers=self._api_headers(token),
                          json_body={"initializeUploadRequest": {"owner": owner}})
        value = (init or {}).get("value") or {}
        upload_url, urn = value.get("uploadUrl"), value.get(kind)
        if not upload_url or not urn:
            raise LinkedInError(0, "LinkedIn no ha devuelto dónde subir el archivo")
        self._call("PUT", upload_url, body=data, headers={"Authorization": f"Bearer {token}",
                                                          "Content-Type": "application/octet-stream"})
        return str(urn)

    def upload_image(self, token: str, owner: str, data: bytes) -> str:
        """Sube una imagen (JPG, PNG o GIF) y devuelve su URN: para la miniatura de la tarjeta o para un post con imagen."""
        return self._upload(IMAGES_URL, "image", token, owner, data)

    def upload_document(self, token: str, owner: str, data: bytes) -> str:
        """Sube un PDF y devuelve su URN: en el feed se ve como un carrusel."""
        return self._upload(DOCUMENTS_URL, "document", token, owner, data)

    def create_post(self, token: str, author: str, commentary: str, article: Optional[Dict[str, Any]] = None,
                    media: Optional[Dict[str, str]] = None) -> str:
        """Publica en el perfil de `author` (urn:li:person:…) y devuelve la URN del post («» si LinkedIn no la da).

        Con `article`, el post lleva la tarjeta del enlace; con `media`, una imagen grande ({id, altText})
        o un documento ({id, title}). Un LinkedInError quiere decir que no se ha publicado, y Unconfirmed,
        que no se sabe.
        """
        body: Dict[str, Any] = {
            "author": author,
            "commentary": commentary,
            "visibility": "PUBLIC",
            "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if media:
            body["content"] = {"media": {k: v for k, v in media.items() if v}}
        elif article:
            body["content"] = {"article": {k: v for k, v in article.items() if v}}
        try:
            resp = self._call("POST", POSTS_URL, headers=self._api_headers(token), json_body=body, retries=2, once=True)
        except Duplicate:
            raise
        except LinkedInError as exc:
            if exc.status >= 500 or (exc.status == 0 and exc.sent):
                raise Unconfirmed(exc.status, str(exc)) from None
            raise
        urn = resp.headers.get("x-restli-id") or resp.headers.get("x-linkedin-id")
        if not urn and resp.body:
            try:
                urn = json.loads(resp.body.decode("utf-8")).get("id")
            except (ValueError, AttributeError):
                urn = None
        return str(urn or "")  # un 2xx es un post publicado, aunque no diga cuál

    # --- HTTP -----------------------------------------------------------------

    def _call(self, method: str, url: str, **kwargs: Any) -> http.Response:
        try:
            return self.request(method, url, **{"timeout": 60, "retries": 1, **kwargs})
        except http.HttpError as exc:
            duplicate = DUPLICATE_RE.search(exc.body)
            if duplicate:
                raise Duplicate(exc.status, _error_message(exc), duplicate.group(1)) from None
            raise LinkedInError(exc.status, _error_message(exc), exc.sent) from None

    def _json(self, method: str, url: str, **kwargs: Any) -> Dict[str, Any]:
        resp = self._call(method, url, **kwargs)
        try:
            return json.loads(resp.body.decode("utf-8")) if resp.body else {}
        except ValueError:
            raise LinkedInError(resp.status, "LinkedIn ha respondido algo que no es JSON") from None


def _error_message(exc: http.HttpError) -> str:
    """El mensaje de error de LinkedIn, sin tokens ni códigos."""
    if not exc.status:
        what = "LinkedIn no ha contestado" if exc.sent else "No he podido conectar con LinkedIn"
        return http.redact(f"{what} ({exc.body[:200]})")
    detail = exc.body
    try:
        data = json.loads(exc.body)
        detail = data.get("message") or data.get("error_description") or data.get("error") or exc.body
    except (ValueError, AttributeError):
        pass
    return http.redact(f"LinkedIn respondió {exc.status}: {str(detail)[:300]}")
