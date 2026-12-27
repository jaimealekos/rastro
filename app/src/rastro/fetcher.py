"""Único módulo que habla con la red: descarga cortés y lector simulado."""

import codecs
import http.cookiejar
import json
import logging
import os
import random
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from curl_cffi import CurlOpt, requests as curl_requests
from curl_cffi.curl import CurlError
from curl_cffi.requests.exceptions import RequestException

from rastro._vendor.webstalker import headers
from rastro._vendor.webstalker.pacer import Pacer
from rastro.config import Config
from rastro.db import RequestLog
from rastro.egress import DIRECT, Route, routes_from, state_key
from rastro.fetchrequest import FetchRequest
from rastro.searches.base import (
    Listing,
    SearchPage,
    SearchQuery,
    SearchSource,
    clean_page,
)
from rastro.stores.base import Blocked, Snapshot, Store, clean_snapshot

_log = logging.getLogger(__name__)

_HEADERS = {
    "Accept-Language": headers.ACCEPT_LANGUAGE_ES,
}
_CHARSET_RE = re.compile(r'charset\s*=\s*"?([\w.-]+)"?', re.IGNORECASE)

_MOCK_MIN_CENTS = 2000
_MOCK_MAX_CENTS = 80000
_MOCK_FLOOR_CENTS = 100
_MOCK_WALK = 0.05
_MOCK_STEP_CENTS = 100
_MOCK_INITIAL_RESULTS = 5
_MOCK_SELLER = "vendedor-simulado"
_MOCK_SELLER_SOURCES = frozenset({"wallapop", "ebay"})
MAX_BLOCKED_HTML = 262_144
MAX_RESPONSE_BYTES = 30 * 1024 * 1024
BLOCKED_DIRNAME = "bloqueos"
COOKIES_DIRNAME = "cookies"
_MS_PER_SECOND = 1000


def _merge_headers(extra: Mapping[str, str] | None) -> dict[str, str]:
    """Cabeceras de siempre con las extra por encima: las extra ganan."""
    merged = dict(_HEADERS)
    if extra:
        merged.update(extra)
    return merged


def _utc_now() -> datetime:
    """Hora actual en UTC con zona."""
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Response:
    """Respuesta HTTP ya decodificada a texto."""

    status: int
    text: str
    url: str          # url final tras redirecciones
    retry_after: str | None = None  # cabecera `Retry-After` tal cual, o None


class NetworkError(Exception):
    """DNS, conexión, tiempo agotado o TLS al pedir una url."""


class AuthMissing(Exception):
    """Faltan credenciales para una tienda que las necesita (mensaje: qué falta y dónde ponerlo)."""


class _FetchFailure(Exception):
    """Fallo de red con el tiempo que tardó el intento, para poder registrarlo."""

    def __init__(self, error: NetworkError, elapsed_ms: int) -> None:
        super().__init__(str(error))
        self.error = error
        self.elapsed_ms = elapsed_ms


class AuthProvider(Protocol):
    """Da las cabeceras de autorización de una tienda con credenciales."""

    def headers(
        self, post: Callable[[str, Mapping[str, str], Mapping[str, str]], Response]
    ) -> Mapping[str, str]: ...

    def invalidate(self) -> None: ...


class Transport(Protocol):
    @property
    def session_age_seconds(self) -> float: ...

    @property
    def cookie_count(self) -> int: ...

    def get(
        self,
        url: str,
        timeout: float,
        headers: Mapping[str, str] | None = None,
    ) -> Response: ...

    def post(
        self,
        url: str,
        timeout: float,
        headers: Mapping[str, str],
        data: Mapping[str, str],
    ) -> Response: ...


def _cookie_to_dict(cookie: http.cookiejar.Cookie) -> dict[str, object]:
    """Una cookie de `http.cookiejar` como diccionario serializable."""
    return {
        "name": cookie.name,
        "value": cookie.value,
        "domain": cookie.domain,
        "path": cookie.path,
        "expires": cookie.expires,
        "secure": bool(cookie.secure),
    }


def _cookie_from_dict(data: Mapping[str, Any]) -> http.cookiejar.Cookie:
    """Reconstruye una cookie de `http.cookiejar` desde el diccionario guardado."""
    domain = str(data.get("domain") or "")
    path = str(data.get("path") or "/")
    expires = data.get("expires")
    return http.cookiejar.Cookie(
        version=0,
        name=str(data["name"]),
        value=str(data["value"]),
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=bool(domain),
        domain_initial_dot=domain.startswith("."),
        path=path,
        path_specified=True,
        secure=bool(data.get("secure")),
        expires=None if expires is None else int(expires),
        discard=expires is None,
        comment=None,
        comment_url=None,
        rest={},
    )


def _charset_of(headers: Mapping[str, str]) -> str:
    """Charset de la cabecera `Content-Type`, o UTF-8 si no viene."""
    for key, value in headers.items():
        if key.lower() == "content-type":
            match = _CHARSET_RE.search(value)
            if match:
                return match.group(1)
            break
    return "utf-8"


def _utf8_cp1252(error: UnicodeDecodeError) -> tuple[str, int]:
    """Traduce el tramo que no es UTF-8 con cp1252; lo que cp1252 no tiene, U+FFFD."""
    chunk = error.object[error.start : error.end]
    return chunk.decode("cp1252", errors="replace"), error.end


codecs.register_error("utf8_cp1252", _utf8_cp1252)


def _decode(content: bytes, headers: Mapping[str, str]) -> str:
    """Decodifica el cuerpo con el charset de la cabecera, sin fallar por bytes sueltos."""
    charset = _charset_of(headers)
    try:
        codec = codecs.lookup(charset)
    except LookupError as exc:
        raise NetworkError(
            f"Charset no reconocido en la respuesta: {charset!r}"
        ) from exc
    if codec.name == "utf-8":
        # todocoleccion mezcla utf-8 y cp1252 en la misma página.
        return content.decode(charset, errors="utf8_cp1252")
    return content.decode(charset, errors="replace")


class CurlTransport:
    """Transporte real sobre una sesión de `curl_cffi` con cookies persistentes."""

    def __init__(
        self,
        proxy: str | None = None,
        cookie_file: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._proxy = proxy
        self._cookie_file = Path(cookie_file) if cookie_file is not None else None
        self._clock = clock
        self._session = self._new_session()
        self._created_at = self._load_cookies()

    def _new_session(self):
        options = {CurlOpt.MAXFILESIZE_LARGE: MAX_RESPONSE_BYTES}
        if self._proxy is None:
            return curl_requests.Session(impersonate="chrome", curl_options=options)
        return curl_requests.Session(
            impersonate="chrome",
            proxies={"http": self._proxy, "https": self._proxy},
            curl_options=options,
        )

    @property
    def session_age_seconds(self) -> float:
        """Segundos desde que se creó (o cargó) el tarro de cookies de esta ruta."""
        return self._clock() - self._created_at

    @property
    def cookie_count(self) -> int:
        """Cuántas cookies guarda ahora mismo la sesión."""
        return sum(1 for _ in self._session.cookies.jar)

    def _load_cookies(self) -> float:
        """Carga el tarro guardado; un fichero roto deja tarro vacío y aviso."""
        if self._cookie_file is None or not self._cookie_file.exists():
            return self._clock()
        try:
            payload = json.loads(self._cookie_file.read_text(encoding="utf-8"))
            created_at = float(payload["created_at"])
            cookies = [_cookie_from_dict(item) for item in payload["cookies"]]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _log.warning(
                "No se pudieron cargar las cookies de %s: %s", self._cookie_file, exc
            )
            return self._clock()
        for cookie in cookies:
            self._session.cookies.jar.set_cookie(cookie)
        return created_at

    def _save_cookies(self) -> None:
        """Guarda el tarro completo de forma atómica; un fallo solo se avisa."""
        if self._cookie_file is None:
            return
        payload = {
            "created_at": self._created_at,
            "cookies": [_cookie_to_dict(cookie) for cookie in self._session.cookies.jar],
        }
        target = Path(str(self._cookie_file) + ".tmp")
        try:
            self._cookie_file.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(target, self._cookie_file)
        except OSError as exc:
            _log.warning(
                "No se pudieron guardar las cookies en %s: %s", self._cookie_file, exc
            )

    def get(
        self,
        url: str,
        timeout: float,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        try:
            response = self._session.get(
                url,
                timeout=timeout,
                headers=_merge_headers(headers),
                allow_redirects=True,
            )
        except (RequestException, CurlError) as exc:
            raise NetworkError(f"Fallo de red al pedir {url}: {exc}") from exc
        self._save_cookies()
        return self._response(response)

    def post(
        self,
        url: str,
        timeout: float,
        headers: Mapping[str, str],
        data: Mapping[str, str],
    ) -> Response:
        try:
            response = self._session.post(
                url,
                data=data,
                timeout=timeout,
                headers=_merge_headers(headers),
                allow_redirects=True,
            )
        except (RequestException, CurlError) as exc:
            raise NetworkError(f"Fallo de red al pedir {url}: {exc}") from exc
        self._save_cookies()
        return self._response(response)

    @staticmethod
    def _response(response) -> Response:
        """Convierte la respuesta de `curl_cffi` en `Response` ya decodificada."""
        return Response(
            status=response.status_code,
            text=_decode(response.content, response.headers),
            url=response.url,
            retry_after=response.headers.get("Retry-After"),
        )


class Reader(Protocol):
    def read(
        self, store: Store, url: str, route: str = DIRECT, *, paced: bool = True
    ) -> Snapshot: ...

    def search(
        self,
        source: SearchSource,
        query: SearchQuery,
        cursor: str | None,
        route: str = DIRECT,
        *,
        paced: bool = True,
    ) -> SearchPage: ...

    def wait_time(self, store_id: str, route: str) -> float: ...


class LiveReader:
    """Descarga real: una petición a la vez y cortesía por tienda y ruta."""

    def __init__(
        self,
        config: Config,
        transports: Mapping[str, Transport] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        recorder: Callable[[RequestLog], None] | None = None,
        now: Callable[[], datetime] = _utc_now,
        auth_providers: Mapping[str, AuthProvider] | None = None,
        routes: Callable[[], tuple[Route, ...]] | None = None,
        known_routes: Callable[[], tuple[Route, ...]] | None = None,
    ) -> None:
        self._config = config
        self._transports = dict(transports) if transports is not None else {}
        self._explicit_transports = set(self._transports)
        self._route_proxies: dict[str, str | None] = {}
        self._routes = routes if routes is not None else (lambda: routes_from(config))
        self._known_routes = known_routes if known_routes is not None else self._routes
        self._transport_lock = threading.Lock()
        self._clock = clock
        self._sleep = sleep
        self._rng = rng if rng is not None else random.Random()
        self._recorder = recorder
        self._now = now
        self._auth_providers = (
            dict(auth_providers) if auth_providers is not None else {}
        )
        self._lock = threading.Lock()
        # Primera petición sin espera y marca aunque la petición falle: lo lleva el Pacer.
        self._pacer = Pacer(
            config.request_gap_seconds,
            config.request_jitter_seconds,
            clock=clock,
            rand=self._rng.random,
        )

    def _transport_for(self, route: str) -> Transport:
        with self._transport_lock:
            if route in self._explicit_transports:
                return self._transports[route]
            routes = self._routes()
            by_name = {item.name: item for item in routes}
            current = by_name.get(route)
            existing = self._transports.get(route)
            if current is not None:
                if existing is not None and self._route_proxies.get(route) == current.proxy:
                    return existing
                transport = CurlTransport(
                    current.proxy,
                    self._config.data_dir / COOKIES_DIRNAME / f"{route}.json",
                )
                self._transports[route] = transport
                self._route_proxies[route] = current.proxy
                return transport
            if existing is not None:
                return existing
            known = {item.name for item in self._known_routes()}
            if route in known:
                raise NetworkError(
                    f"La ruta {route!r} ya no está disponible: el túnel no está conectado."
                )
            valid = ", ".join(sorted(by_name))
            raise KeyError(
                f"Ruta desconocida: {route!r}. Válidas: {valid}"
            ) from None

    def wait_time(self, store_id: str, route: str) -> float:
        """Segundos que faltan para poder pedir a esa tienda por esa ruta."""
        return self._pacer.wait_time(state_key(store_id, route))

    def _save_blocked(self, store_id: str, route: str, html: str) -> None:
        directory = self._config.data_dir / BLOCKED_DIRNAME
        target = directory / f"{state_key(store_id, route)}.html"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target.write_text(html[:MAX_BLOCKED_HTML], encoding="utf-8")
        except OSError as exc:
            _log.warning("No se pudo guardar el bloqueo en %s: %s", target, exc)

    def _provider(self, auth_id: str) -> AuthProvider:
        """Proveedor de credenciales por id; `KeyError` claro si no está registrado."""
        try:
            return self._auth_providers[auth_id]
        except KeyError:
            valid = ", ".join(sorted(self._auth_providers)) or "ninguno"
            raise KeyError(
                f"Proveedor de credenciales desconocido: {auth_id!r}. Válidos: {valid}"
            ) from None

    def _auth_headers(
        self, store_id: str, route: str, transport: Transport, request: FetchRequest
    ) -> dict[str, str]:
        """Cabeceras del `FetchRequest` más las del proveedor de credenciales, si lo usa."""
        auth_headers = dict(request.headers)
        if request.auth is None:
            return auth_headers
        provider = self._provider(request.auth)
        try:
            extra = provider.headers(self._auth_post(store_id, route, transport))
        except AuthMissing:
            self._record(store_id, route, request.url, "authmissing", None, 0, transport)
            raise
        auth_headers.update(extra)
        return auth_headers

    def _auth_post(self, store_id: str, route: str, transport: Transport):
        """POST para el proveedor: misma ruta, sin hueco del Pacer pero con registro."""

        def post(url: str, headers: Mapping[str, str], data: Mapping[str, str]) -> Response:
            return self._post(store_id, route, transport, url, headers, data)

        return post

    def _get_once(
        self, transport: Transport, url: str, headers: Mapping[str, str]
    ) -> tuple[Response, int]:
        """Pide la url midiendo lo que tarda; un fallo de red sube con su tiempo."""
        start = self._clock()
        try:
            response = transport.get(
                url, self._config.request_timeout_seconds, headers
            )
        except NetworkError as exc:
            elapsed_ms = round((self._clock() - start) * _MS_PER_SECOND)
            raise _FetchFailure(exc, elapsed_ms) from exc
        return response, round((self._clock() - start) * _MS_PER_SECOND)

    def _post_once(
        self,
        transport: Transport,
        url: str,
        headers: Mapping[str, str],
        data: Mapping[str, str],
    ) -> tuple[Response, int]:
        """Envía el formulario midiendo lo que tarda; un fallo sube con su tiempo."""
        start = self._clock()
        try:
            response = transport.post(
                url, self._config.request_timeout_seconds, headers, data
            )
        except NetworkError as exc:
            elapsed_ms = round((self._clock() - start) * _MS_PER_SECOND)
            raise _FetchFailure(exc, elapsed_ms) from exc
        return response, round((self._clock() - start) * _MS_PER_SECOND)

    def _record(
        self,
        store_id: str,
        route: str,
        url: str,
        outcome: str,
        status: int | None,
        elapsed_ms: int,
        transport: Transport,
    ) -> None:
        """Pasa la petición al `recorder`; que falle no tumba la lectura."""
        if self._recorder is None:
            return
        log = RequestLog(
            at=self._now(),
            store_id=store_id,
            route=route,
            url=url,
            outcome=outcome,
            status=status,
            elapsed_ms=elapsed_ms,
            session_age_seconds=round(transport.session_age_seconds),
            cookie_count=transport.cookie_count,
        )
        try:
            self._recorder(log)
        except Exception:  # noqa: BLE001 - registrar nunca debe cambiar el resultado
            _log.exception("El registro de peticiones falló para %s", url)

    def _get(
        self,
        store_id: str,
        route: str,
        transport: Transport,
        url: str,
        headers: Mapping[str, str],
        key: str,
        paced: bool,
    ) -> tuple[Response, int]:
        """Petición GET cortés por tienda y ruta; un fallo de red queda registrado."""
        try:
            with self._lock:
                if paced:
                    with self._pacer.pace(key, sleep=self._sleep):
                        response, elapsed_ms = self._get_once(transport, url, headers)
                else:
                    try:
                        response, elapsed_ms = self._get_once(transport, url, headers)
                    finally:
                        self._pacer.mark(key)
        except _FetchFailure as failure:
            self._record(
                store_id, route, url, "network", None, failure.elapsed_ms, transport
            )
            raise failure.error
        return response, elapsed_ms

    def _post(
        self,
        store_id: str,
        route: str,
        transport: Transport,
        url: str,
        headers: Mapping[str, str],
        data: Mapping[str, str],
    ) -> Response:
        """Petición POST sin hueco del Pacer, pero registrada como cualquier otra."""
        try:
            with self._lock:
                response, elapsed_ms = self._post_once(transport, url, headers, data)
        except _FetchFailure as failure:
            self._record(
                store_id, route, url, "network", None, failure.elapsed_ms, transport
            )
            raise failure.error
        self._record(store_id, route, url, "ok", response.status, elapsed_ms, transport)
        return response

    def _request(
        self,
        store_id: str,
        route: str,
        transport: Transport,
        request: FetchRequest,
        key: str,
        paced: bool,
    ) -> tuple[Response, int]:
        """Pide el `FetchRequest`, con cabeceras de credenciales y un único reintento tras 401."""
        auth_headers = self._auth_headers(store_id, route, transport, request)
        response, elapsed_ms = self._get(
            store_id, route, transport, request.url, auth_headers, key, paced
        )
        if request.auth is not None and response.status == 401:
            self._record(
                store_id, route, request.url, "unauthorized", response.status,
                elapsed_ms, transport,
            )
            self._provider(request.auth).invalidate()
            auth_headers = self._auth_headers(store_id, route, transport, request)
            response, elapsed_ms = self._get(
                store_id, route, transport, request.url, auth_headers, key, paced
            )
        return response, elapsed_ms

    def _load(
        self,
        store_id: str,
        route: str,
        request: FetchRequest,
        parse: Callable[[Response], Any],
        paced: bool,
    ) -> Any:
        """Petición, análisis y registro del resultado: común a `read` y `search`."""
        transport = self._transport_for(route)
        key = state_key(store_id, route)
        response, elapsed_ms = self._request(
            store_id, route, transport, request, key, paced
        )
        try:
            result = parse(response)
        except Blocked as exc:
            self._save_blocked(store_id, route, response.text)
            exc.retry_after = response.retry_after
            self._record(
                store_id, route, request.url, "blocked", response.status,
                elapsed_ms, transport,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - todo error de parse se registra
            self._record(
                store_id,
                route,
                request.url,
                type(exc).__name__.lower(),
                response.status,
                elapsed_ms,
                transport,
            )
            raise
        self._record(
            store_id, route, request.url, "ok", response.status, elapsed_ms, transport
        )
        return result

    def read(
        self, store: Store, url: str, route: str = DIRECT, *, paced: bool = True
    ) -> Snapshot:
        request = store.request_for(url)
        return self._load(
            store.id,
            route,
            request,
            lambda response: clean_snapshot(
                store.parse(response.status, response.text, request.url)
            ),
            paced,
        )

    def search(
        self,
        source: SearchSource,
        query: SearchQuery,
        cursor: str | None,
        route: str = DIRECT,
        *,
        paced: bool = True,
    ) -> SearchPage:
        request = source.request_for(query, cursor)
        return self._load(
            source.id,
            route,
            request,
            lambda response: clean_page(
                source.parse(
                    response.status, response.text, request.url, self._now()
                )
            ),
            paced,
        )


class MockReader:
    """Lector simulado sin red: precio por url con un paseo pequeño y determinista."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng if rng is not None else random.Random()
        self._prices: dict[str, int] = {}
        self._searches: dict[tuple[str, str], list[Listing]] = {}

    def read(
        self, store: Store, url: str, route: str = DIRECT, *, paced: bool = True
    ) -> Snapshot:
        """Ignora la ruta y el modo `paced`: no hay red ni esperas que respetar."""
        if url not in self._prices:
            self._prices[url] = random.Random(url).randint(
                _MOCK_MIN_CENTS, _MOCK_MAX_CENTS
            )
        walk = 1 + self._rng.uniform(-_MOCK_WALK, _MOCK_WALK)
        price = max(_MOCK_FLOOR_CENTS, round(self._prices[url] * walk))
        self._prices[url] = price
        return Snapshot(
            title=f"Artículo simulado de {store.name} ({url[-12:]})",
            price_cents=price,
            available=True,
            image_url=None,
        )

    def search(
        self,
        source: SearchSource,
        query: SearchQuery,
        cursor: str | None,
        route: str = DIRECT,
        *,
        paced: bool = True,
    ) -> SearchPage:
        """Resultados simulados deterministas: 5 en la primera pasada y uno nuevo delante cada una."""
        key = (source.id, query.text)
        listings = self._searches.get(key)
        if listings is None:
            listings = [
                self._mock_listing(source, query, number)
                for number in range(_MOCK_INITIAL_RESULTS, 0, -1)
            ]
            self._searches[key] = listings
        else:
            listings.insert(0, self._mock_listing(source, query, len(listings) + 1))
        return SearchPage(listings=tuple(listings), next_cursor=None, no_results=False)

    @staticmethod
    def _mock_listing(
        source: SearchSource, query: SearchQuery, number: int
    ) -> Listing:
        """Un resultado simulado numerado; el vendedor solo donde la tienda lo da."""
        return Listing(
            listing_id=str(number),
            title=f"Resultado simulado {number} de {query.text}",
            url=f"https://mock.rastro/{source.id}/{number}",
            price_cents=_MOCK_MIN_CENTS + number * _MOCK_STEP_CENTS,
            image_url=None,
            seller=_MOCK_SELLER if source.id in _MOCK_SELLER_SOURCES else None,
            is_auction=False,
            auction_ends_at=None,
            listed_at=_utc_now(),
            numeric_id=number,
        )

    def wait_time(self, store_id: str, route: str) -> float:
        """Sin huecos reales que respetar."""
        return 0.0


def make_reader(
    config: Config,
    recorder: Callable[[RequestLog], None] | None = None,
    auth_providers: Mapping[str, AuthProvider] | None = None,
    routes: Callable[[], tuple[Route, ...]] | None = None,
    known_routes: Callable[[], tuple[Route, ...]] | None = None,
) -> Reader:
    """Lector simulado en modo mock; lector real en cualquier otro modo."""
    if config.mode == "mock":
        return MockReader()
    return LiveReader(
        config,
        recorder=recorder,
        auth_providers=auth_providers,
        routes=routes,
        known_routes=known_routes,
    )
