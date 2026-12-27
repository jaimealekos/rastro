"""Pruebas del módulo `fetcher`."""

import http.cookiejar
import logging
import random
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from curl_cffi import CurlOpt, requests as curl_requests
from curl_cffi.requests.exceptions import RequestException

from rastro import fetcher
from rastro.config import Config
from rastro.db import RequestLog
from rastro.egress import DIRECT, Route
from rastro.fetcher import (
    AuthMissing,
    CurlTransport,
    LiveReader,
    MockReader,
    NetworkError,
    Response,
    make_reader,
)
from rastro.fetchrequest import FetchRequest
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ProductNotFound, Snapshot

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

_SNAPSHOT = Snapshot(
    title="Producto de prueba", price_cents=1999, available=True, image_url=None
)


class FakeClock:
    """Reloj controlado por las pruebas."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeSleep:
    """Sustituto de `time.sleep`: apunta los segundos y avanza el reloj."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.clock.now += seconds


class FixedRng(random.Random):
    """Azar fijo: `random` devuelve siempre el mismo valor, para fijar el jitter."""

    def __init__(self, value: float) -> None:
        super().__init__(0)
        self._value = value

    def random(self) -> float:
        return self._value


class QueueTransport:
    """Transporte falso que devuelve respuestas preparadas y apunta cada llamada."""

    def __init__(self, *results: Response | Exception) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, float]] = []
        self.header_calls: list[dict[str, str]] = []
        self.post_calls: list[tuple[str, dict, dict]] = []

    @property
    def session_age_seconds(self) -> float:
        return 0.0

    @property
    def cookie_count(self) -> int:
        return 0

    def _next(self) -> Response:
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def get(
        self, url: str, timeout: float, headers: dict[str, str] | None = None
    ) -> Response:
        self.calls.append((url, timeout))
        self.header_calls.append(dict(headers or {}))
        return self._next()

    def post(self, url: str, timeout: float, headers: dict, data: dict) -> Response:
        self.post_calls.append((url, dict(headers), dict(data)))
        return self._next()


class FakeStore:
    """Tienda falsa con identidad, nombre y `parse` configurable."""

    def __init__(
        self,
        store_id: str = "tienda",
        name: str = "Tienda",
        snapshot: Snapshot = _SNAPSHOT,
        error: Exception | None = None,
        request: FetchRequest | None = None,
    ) -> None:
        self.id = store_id
        self.name = name
        self.snapshot = snapshot
        self.error = error
        self.request = request
        self.requested: list[str] = []
        self.parsed: list[tuple[int, str, str]] = []

    def request_for(self, url: str) -> FetchRequest:
        self.requested.append(url)
        return self.request if self.request is not None else FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        self.parsed.append((status, html, url))
        if self.error is not None:
            raise self.error
        return self.snapshot


def _reader(
    config: Config,
    transport: QueueTransport,
    clock: FakeClock,
    sleep: FakeSleep,
) -> LiveReader:
    return LiveReader(
        config,
        transports={DIRECT: transport},
        clock=clock,
        sleep=sleep,
        rng=random.Random(0),
    )


def test_primera_lectura_no_espera_y_devuelve_parse() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "<html>ok</html>", "https://final"))
    reader = _reader(config, transport, clock, sleep)
    store = FakeStore()

    result = reader.read(store, "https://tienda/uno")

    assert result == _SNAPSHOT
    assert sleep.calls == []
    assert store.parsed == [(200, "<html>ok</html>", "https://tienda/uno")]
    assert transport.calls == [("https://tienda/uno", 30.0)]


def test_segunda_lectura_espera_el_hueco() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(
        Response(200, "a", "https://uno"), Response(200, "b", "https://dos")
    )
    reader = _reader(config, transport, clock, sleep)
    store = FakeStore()

    reader.read(store, "https://tienda/uno")
    clock.now = 105.0
    reader.read(store, "https://tienda/uno")

    assert sleep.calls == [15.0]


def test_segunda_lectura_con_jitter_acotado() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=10.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "a", "u"), Response(200, "b", "u"))
    reader = _reader(config, transport, clock, sleep)
    store = FakeStore()

    reader.read(store, "https://tienda/uno")
    clock.now = 105.0
    reader.read(store, "https://tienda/uno")

    assert len(sleep.calls) == 1
    assert 15.0 <= sleep.calls[0] <= 25.0


def test_otra_tienda_no_espera() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "a", "u"), Response(200, "b", "u"))
    reader = _reader(config, transport, clock, sleep)
    primera = FakeStore(store_id="tienda-a")
    segunda = FakeStore(store_id="tienda-b")

    reader.read(primera, "https://a/uno")
    reader.read(segunda, "https://b/uno")

    assert sleep.calls == []


def test_tienda_inactiva_no_espera() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "a", "u"), Response(200, "b", "u"))
    reader = _reader(config, transport, clock, sleep)
    store = FakeStore()

    reader.read(store, "https://tienda/uno")
    clock.now = 130.0
    reader.read(store, "https://tienda/uno")

    assert sleep.calls == []


def test_network_error_sube_y_marca_la_tienda() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(NetworkError("sin DNS"), Response(200, "ok", "u"))
    reader = _reader(config, transport, clock, sleep)
    store = FakeStore()

    with pytest.raises(NetworkError):
        reader.read(store, "https://tienda/uno")
    assert sleep.calls == []

    reader.read(store, "https://tienda/uno")
    assert sleep.calls == [20.0]


def test_error_de_tienda_sube_tal_cual(tmp_path) -> None:
    config = Config(
        data_dir=tmp_path, request_gap_seconds=20.0, request_jitter_seconds=0.0
    )
    transport = QueueTransport(Response(200, "ok", "u"))
    clock = FakeClock(100.0)
    reader = _reader(config, transport, clock, FakeSleep(clock))
    store = FakeStore(error=Blocked("captcha"))

    with pytest.raises(Blocked):
        reader.read(store, "https://tienda/uno")

    assert (tmp_path / "bloqueos" / "tienda.html").exists()


def test_pacer_primera_peticion_no_espera() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=10.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "ok", "u"))
    reader = _reader(config, transport, clock, sleep)

    reader.read(FakeStore(), "https://tienda/uno")

    assert sleep.calls == []


def test_pacer_segunda_peticion_espera_gap_mas_spread() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=10.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "a", "u"), Response(200, "b", "u"))
    reader = LiveReader(
        config,
        transports={DIRECT: transport},
        clock=clock,
        sleep=sleep,
        rng=FixedRng(1.0),
    )
    store = FakeStore()

    reader.read(store, "https://tienda/uno")
    clock.now = 105.0
    reader.read(store, "https://tienda/uno")

    # hueco = 20 + 10 · 1 = 30 s; han pasado 5 s: 25 s de espera.
    assert sleep.calls == [25.0]


def test_pacer_marca_la_tienda_tras_un_fallo() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(NetworkError("sin DNS"), Response(200, "ok", "u"))
    reader = _reader(config, transport, clock, sleep)
    store = FakeStore()

    with pytest.raises(NetworkError):
        reader.read(store, "https://tienda/uno")

    reader.read(store, "https://tienda/uno")

    assert sleep.calls == [20.0]


def test_relanza_blocked_con_el_retry_after_de_la_respuesta(tmp_path) -> None:
    config = Config(
        data_dir=tmp_path, request_gap_seconds=0.0, request_jitter_seconds=0.0
    )
    transport = QueueTransport(Response(200, "ok", "u", retry_after="7200"))
    clock = FakeClock(100.0)
    reader = _reader(config, transport, clock, FakeSleep(clock))
    error = Blocked("captcha")
    store = FakeStore(error=error)

    with pytest.raises(Blocked) as info:
        reader.read(store, "https://tienda/uno")

    assert info.value is error
    assert info.value.retry_after == "7200"


def test_relanza_blocked_sin_retry_after(tmp_path) -> None:
    config = Config(
        data_dir=tmp_path, request_gap_seconds=0.0, request_jitter_seconds=0.0
    )
    transport = QueueTransport(Response(200, "ok", "u"))
    clock = FakeClock(100.0)
    reader = _reader(config, transport, clock, FakeSleep(clock))
    store = FakeStore(error=Blocked("captcha"))

    with pytest.raises(Blocked) as info:
        reader.read(store, "https://tienda/uno")

    assert info.value.retry_after is None


class SlowTransport:
    """Transporte que bloquea hasta que la prueba lo libera y cuenta llamadas en vuelo."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()
        self.entered = threading.Event()
        self.release = threading.Event()

    @property
    def session_age_seconds(self) -> float:
        return 0.0

    @property
    def cookie_count(self) -> int:
        return 0

    def get(
        self, url: str, timeout: float, headers: dict[str, str] | None = None
    ) -> Response:
        with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.entered.set()
        self.release.wait(timeout=5)
        with self._lock:
            self.in_flight -= 1
        return Response(200, "ok", url)


def test_lock_serializa_las_peticiones() -> None:
    config = Config(request_gap_seconds=0.0, request_jitter_seconds=0.0)
    transport = SlowTransport()
    reader = LiveReader(config, transports={DIRECT: transport})
    store = FakeStore()
    errors: list[Exception] = []

    def worker() -> None:
        try:
            reader.read(store, "https://tienda/uno")
        except Exception as exc:  # pragma: no cover - solo si algo falla
            errors.append(exc)

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert transport.entered.wait(timeout=5)
    second.start()
    time.sleep(0.1)
    transport.release.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert errors == []
    assert transport.max_in_flight == 1


def test_mock_reader_paseo_acotado() -> None:
    store = FakeStore(store_id="mock", name="Tienda Mock")
    url = "https://tienda/url-abcdefghijkl"
    reader = MockReader(rng=random.Random(0))

    primera = reader.read(store, url)
    segunda = reader.read(store, url)

    assert primera.available is True
    assert primera.image_url is None
    assert primera.title == f"Artículo simulado de Tienda Mock ({url[-12:]})"
    assert abs(segunda.price_cents - primera.price_cents) <= primera.price_cents * 0.05 + 1


def test_mock_reader_determinista_por_semilla() -> None:
    store = FakeStore(store_id="mock", name="Tienda Mock")
    url = "https://tienda/url-abcdefghijkl"

    uno = MockReader(rng=random.Random(0)).read(store, url)
    otro = MockReader(rng=random.Random(0)).read(store, url)

    assert uno == otro


def test_make_reader_segun_el_modo() -> None:
    assert isinstance(make_reader(Config(mode="mock")), MockReader)
    assert isinstance(make_reader(Config(mode="live")), LiveReader)


class FakeResponse:
    """Respuesta falsa de `curl_cffi` con los atributos que usa el transporte."""

    def __init__(self, status_code: int, content: bytes, headers: dict, url: str) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = headers
        self.url = url


class FakeCookies:
    """Tarro de cookies falso sobre un `http.cookiejar` de verdad."""

    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()


class FakeSession:
    """Sesión falsa de `curl_cffi` que apunta las llamadas a `get`."""

    def __init__(
        self, response: FakeResponse | None = None, error: Exception | None = None
    ) -> None:
        self.response = response
        self.error = error
        self.calls: list[tuple[str, dict]] = []
        self.post_calls: list[tuple[str, dict]] = []
        self.cookies = FakeCookies()

    def get(self, url: str, **kwargs) -> FakeResponse:
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response

    def post(self, url: str, **kwargs) -> FakeResponse:
        self.post_calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


def test_curl_transport_decodifica_utf8() -> None:
    transport = CurlTransport()
    transport._session = FakeSession(
        FakeResponse(200, b"<p>\xc3\xb3</p>", {"content-type": "text/html"}, "https://x")
    )

    assert transport.get("https://x", 5.0) == Response(200, "<p>ó</p>", "https://x")


def test_curl_transport_decodifica_charset_de_la_cabecera() -> None:
    transport = CurlTransport()
    transport._session = FakeSession(
        FakeResponse(
            200,
            b"\xf3",
            {"content-type": "text/html; charset=iso-8859-1"},
            "https://x",
        )
    )

    assert transport.get("https://x", 5.0).text == "ó"


def test_curl_transport_envia_cabeceras_fijas() -> None:
    transport = CurlTransport()
    session = FakeSession(
        FakeResponse(200, b"", {"content-type": "text/html"}, "https://x")
    )
    transport._session = session

    transport.get("https://x", 5.0)

    _, kwargs = session.calls[0]
    assert "Accept" not in kwargs["headers"]
    assert kwargs["headers"]["Accept-Language"] == "es-ES,es;q=0.9"
    assert kwargs["allow_redirects"] is True


def test_headers_base_no_pisan_el_accept_de_curl_cffi() -> None:
    assert "Accept" not in fetcher._HEADERS
    assert fetcher._HEADERS["Accept-Language"] == "es-ES,es;q=0.9"


def test_curl_transport_lee_retry_after() -> None:
    transport = CurlTransport()
    transport._session = FakeSession(
        FakeResponse(
            429,
            b"",
            {"content-type": "text/html", "Retry-After": "7200"},
            "https://x",
        )
    )

    assert transport.get("https://x", 5.0).retry_after == "7200"


def test_curl_transport_sin_retry_after() -> None:
    transport = CurlTransport()
    transport._session = FakeSession(
        FakeResponse(200, b"", {"content-type": "text/html"}, "https://x")
    )

    assert transport.get("https://x", 5.0).retry_after is None


def test_curl_transport_crea_sesion_impersonada(monkeypatch) -> None:
    creadas: list[dict] = []

    def fake_session(**kwargs):
        creadas.append(kwargs)
        return FakeSession()

    monkeypatch.setattr(curl_requests, "Session", fake_session)

    CurlTransport()

    assert creadas == [
        {
            "impersonate": "chrome",
            "curl_options": {
                CurlOpt.MAXFILESIZE_LARGE: fetcher.MAX_RESPONSE_BYTES
            },
        }
    ]


def test_curl_transport_charset_desconocido() -> None:
    transport = CurlTransport()
    transport._session = FakeSession(
        FakeResponse(
            200,
            b"\xf3",
            {"content-type": "text/html; charset=xyz"},
            "https://x",
        )
    )

    with pytest.raises(NetworkError) as info:
        transport.get("https://x", 5.0)

    assert "xyz" in str(info.value)
    assert isinstance(info.value.__cause__, LookupError)


def test_curl_transport_convierte_error_en_network_error() -> None:
    transport = CurlTransport()
    transport._session = FakeSession(error=RequestException("boom"))

    with pytest.raises(NetworkError) as info:
        transport.get("https://x", 5.0)

    assert "boom" in str(info.value)
    assert isinstance(info.value.__cause__, RequestException)


def test_curl_transport_con_proxy_lo_pasa_a_la_sesion(monkeypatch) -> None:
    creadas: list[dict] = []

    def fake_session(**kwargs):
        creadas.append(kwargs)
        return FakeSession()

    monkeypatch.setattr(curl_requests, "Session", fake_session)

    CurlTransport("socks5h://127.0.0.1:1080")

    assert creadas == [
        {
            "impersonate": "chrome",
            "proxies": {
                "http": "socks5h://127.0.0.1:1080",
                "https": "socks5h://127.0.0.1:1080",
            },
            "curl_options": {
                CurlOpt.MAXFILESIZE_LARGE: fetcher.MAX_RESPONSE_BYTES
            },
        }
    ]


def test_read_usa_el_transporte_de_la_ruta_pedida() -> None:
    directo = QueueTransport(Response(200, "ok", "u"))
    secundario = QueueTransport(Response(200, "ok", "u"))
    reader = LiveReader(
        Config(proxies={"secundaria": "socks5://x"}),
        transports={DIRECT: directo, "secundaria": secundario},
        clock=FakeClock(100.0),
        sleep=FakeSleep(FakeClock(100.0)),
        rng=random.Random(0),
    )

    reader.read(FakeStore(), "https://tienda/uno", "secundaria")

    assert secundario.calls == [("https://tienda/uno", 30.0)]
    assert directo.calls == []


def test_ruta_desconocida_lanza_keyerror_con_las_validas() -> None:
    reader = LiveReader(
        Config(),
        transports={DIRECT: QueueTransport()},
        clock=FakeClock(100.0),
        sleep=FakeSleep(FakeClock(100.0)),
    )

    with pytest.raises(KeyError) as info:
        reader.read(FakeStore(), "https://tienda/uno", "fantasma")

    assert "fantasma" in str(info.value)
    assert "directa" in str(info.value)


def test_blocked_guarda_html_recortado_y_no_reinicia_el_transporte(tmp_path) -> None:
    config = Config(
        data_dir=tmp_path,
        proxies={"secundaria": "socks5://x"},
        request_gap_seconds=0.0,
        request_jitter_seconds=0.0,
    )
    clock = FakeClock(100.0)
    directo = QueueTransport(Response(200, "ok", "u"))
    secundario = QueueTransport(Response(200, "X" * 300_000, "u"))
    reader = LiveReader(
        config,
        transports={DIRECT: directo, "secundaria": secundario},
        clock=clock,
        sleep=FakeSleep(clock),
        rng=random.Random(0),
    )

    with pytest.raises(Blocked):
        reader.read(FakeStore(error=Blocked("captcha")), "https://tienda/uno", "secundaria")

    saved = tmp_path / "bloqueos" / "tienda@secundaria.html"
    assert saved.read_text(encoding="utf-8") == "X" * 262_144
    assert not hasattr(secundario, "reset")


def test_paced_false_no_duerme_pero_marca() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "a", "u"), Response(200, "b", "u"))
    reader = _reader(config, transport, clock, sleep)
    store = FakeStore()

    reader.read(store, "https://tienda/uno", paced=False)
    clock.now = 105.0

    assert reader.wait_time(store.id, DIRECT) == 15.0
    reader.read(store, "https://tienda/uno", paced=False)
    assert sleep.calls == []


def test_wait_time_es_por_clave_tienda_y_ruta() -> None:
    config = Config(request_gap_seconds=20.0, request_jitter_seconds=0.0)
    clock = FakeClock(100.0)
    reader = LiveReader(
        config,
        transports={
            DIRECT: QueueTransport(Response(200, "a", "u")),
            "secundaria": QueueTransport(),
        },
        clock=clock,
        sleep=FakeSleep(clock),
        rng=random.Random(0),
    )
    store = FakeStore()

    reader.read(store, "https://tienda/uno")
    clock.now = 105.0

    assert reader.wait_time(store.id, DIRECT) == 15.0
    assert reader.wait_time(store.id, "secundaria") == 0.0
    assert reader.wait_time("otra", DIRECT) == 0.0


def test_mock_reader_wait_time_cero() -> None:
    assert MockReader().wait_time("amazon", "cualquiera") == 0.0


# --- cookies persistentes ---


def _cookie(
    name: str, value: str, domain: str = "example.com"
) -> http.cookiejar.Cookie:
    return fetcher._cookie_from_dict(
        {
            "name": name,
            "value": value,
            "domain": domain,
            "path": "/",
            "expires": None,
            "secure": False,
        }
    )


def test_cookie_roundtrip_puro() -> None:
    data = fetcher._cookie_to_dict(_cookie("sid", "abc"))
    assert data == {
        "name": "sid",
        "value": "abc",
        "domain": "example.com",
        "path": "/",
        "expires": None,
        "secure": False,
    }
    rebuilt = fetcher._cookie_from_dict(data)
    assert (rebuilt.name, rebuilt.value, rebuilt.domain, rebuilt.path) == (
        "sid",
        "abc",
        "example.com",
        "/",
    )


def test_cookie_from_dict_con_expires_y_secure() -> None:
    cookie = fetcher._cookie_from_dict(
        {
            "name": "n",
            "value": "v",
            "domain": ".x.com",
            "path": "/p",
            "expires": 1_700_000_000,
            "secure": True,
        }
    )
    assert cookie.expires == 1_700_000_000
    assert cookie.secure is True
    assert cookie.domain_initial_dot is True


def test_cookies_se_guardan_y_se_cargan(tmp_path) -> None:
    path = tmp_path / "cookies" / "directa.json"
    reloj = [1000.0]
    transport = CurlTransport(cookie_file=path, clock=lambda: reloj[0])
    transport._session = FakeSession(
        FakeResponse(200, b"", {"content-type": "text/html"}, "https://x")
    )
    transport._session.cookies.jar.set_cookie(_cookie("sid", "abc"))

    reloj[0] = 1500.0  # el reloj avanza entre construir el transporte y pedir
    transport.get("https://x", 5.0)

    assert path.exists()
    assert not (tmp_path / "cookies" / "directa.json.tmp").exists()

    # La edad cuenta desde la creación (1000), no desde el get (1500).
    otro = CurlTransport(cookie_file=path, clock=lambda: 1600.0)
    assert otro.cookie_count == 1
    assert otro.session_age_seconds == 600.0
    guardada = next(iter(otro._session.cookies.jar))
    assert (guardada.name, guardada.value) == ("sid", "abc")


def test_guarda_el_tarro_tras_una_respuesta_bloqueada(tmp_path) -> None:
    path = tmp_path / "cookies" / "directa.json"
    transport = CurlTransport(cookie_file=path, clock=lambda: 1.0)
    transport._session = FakeSession(
        FakeResponse(403, b"captcha", {"content-type": "text/html"}, "https://x")
    )
    transport._session.cookies.jar.set_cookie(_cookie("sid", "abc"))

    response = transport.get("https://x", 5.0)

    assert response.status == 403
    assert path.exists()
    assert CurlTransport(cookie_file=path, clock=lambda: 1.0).cookie_count == 1


def test_fallo_de_escritura_de_cookies_solo_avisa(
    tmp_path, monkeypatch, caplog
) -> None:
    path = tmp_path / "cookies" / "directa.json"
    transport = CurlTransport(cookie_file=path, clock=lambda: 1.0)
    transport._session = FakeSession(
        FakeResponse(200, b"", {"content-type": "text/html"}, "https://x")
    )
    transport._session.cookies.jar.set_cookie(_cookie("sid", "abc"))

    def boom(*args, **kwargs):
        raise OSError("disco lleno")

    monkeypatch.setattr(fetcher.os, "replace", boom)

    with caplog.at_level(logging.WARNING, logger="rastro.fetcher"):
        response = transport.get("https://x", 5.0)

    assert response.status == 200
    assert str(path) in caplog.text
    assert any("cookies" in registro.message.lower() for registro in caplog.records)


def test_cookies_fichero_corrupto_deja_tarro_vacio_y_avisa(tmp_path, caplog) -> None:
    path = tmp_path / "cookies" / "directa.json"
    path.parent.mkdir(parents=True)
    path.write_text("esto no es json", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="rastro.fetcher"):
        transport = CurlTransport(cookie_file=path, clock=lambda: 1000.0)

    assert transport.cookie_count == 0
    assert transport.session_age_seconds == 0.0
    assert str(path) in caplog.text
    assert any("cookies" in registro.message.lower() for registro in caplog.records)


def test_session_age_sin_fichero_empieza_en_cero(tmp_path) -> None:
    transport = CurlTransport(cookie_file=tmp_path / "c.json", clock=lambda: 50.0)
    assert transport.session_age_seconds == 0.0
    assert transport.cookie_count == 0


# --- registro de peticiones ---


def _reader_con_recorder(transport, recorder) -> LiveReader:
    return LiveReader(
        Config(request_gap_seconds=0.0, request_jitter_seconds=0.0),
        transports={DIRECT: transport},
        clock=FakeClock(100.0),
        sleep=FakeSleep(FakeClock(100.0)),
        rng=random.Random(0),
        recorder=recorder,
        now=lambda: NOW,
    )


def test_recorder_registra_acierto() -> None:
    logs: list[RequestLog] = []
    transport = QueueTransport(Response(200, "<html>ok</html>", "u"))
    reader = _reader_con_recorder(transport, logs.append)

    reader.read(FakeStore(store_id="amazon"), "https://tienda/uno")

    assert len(logs) == 1
    log = logs[0]
    assert log.at == NOW
    assert log.store_id == "amazon"
    assert log.route == DIRECT
    assert log.url == "https://tienda/uno"
    assert log.outcome == "ok"
    assert log.status == 200
    assert log.elapsed_ms == 0
    assert log.session_age_seconds == 0
    assert log.cookie_count == 0


def test_recorder_registra_blocked() -> None:
    logs: list[RequestLog] = []
    transport = QueueTransport(Response(429, "captcha", "u"))
    reader = _reader_con_recorder(transport, logs.append)

    with pytest.raises(Blocked):
        reader.read(FakeStore(error=Blocked("captcha")), "https://tienda/uno")

    assert [log.outcome for log in logs] == ["blocked"]
    assert logs[0].status == 429


def test_recorder_registra_network_sin_status() -> None:
    logs: list[RequestLog] = []
    transport = QueueTransport(NetworkError("sin DNS"))
    reader = _reader_con_recorder(transport, logs.append)

    with pytest.raises(NetworkError):
        reader.read(FakeStore(), "https://tienda/uno")

    assert [log.outcome for log in logs] == ["network"]
    assert logs[0].status is None


def test_recorder_registra_product_not_found() -> None:
    logs: list[RequestLog] = []
    transport = QueueTransport(Response(404, "", "u"))
    reader = _reader_con_recorder(transport, logs.append)

    with pytest.raises(ProductNotFound):
        reader.read(FakeStore(error=ProductNotFound("no existe")), "https://tienda/uno")

    assert [log.outcome for log in logs] == ["productnotfound"]
    assert logs[0].status == 404


def test_recorder_que_falla_no_cambia_la_excepcion(caplog) -> None:
    def boom(log: RequestLog) -> None:
        raise RuntimeError("recorder roto")

    transport = QueueTransport(Response(429, "captcha", "u"))
    reader = _reader_con_recorder(transport, boom)

    with caplog.at_level(logging.ERROR, logger="rastro.fetcher"):
        with pytest.raises(Blocked):
            reader.read(FakeStore(error=Blocked("captcha")), "https://tienda/uno")

    assert any(
        "registro de peticiones" in registro.getMessage().lower()
        for registro in caplog.records
    )


def test_recorder_que_falla_no_cambia_el_snapshot() -> None:
    def boom(log: RequestLog) -> None:
        raise RuntimeError("recorder roto")

    transport = QueueTransport(Response(200, "ok", "u"))
    reader = _reader_con_recorder(transport, boom)

    assert reader.read(FakeStore(), "https://tienda/uno") == _SNAPSHOT


def test_live_reader_da_cookie_file_por_ruta(tmp_path, monkeypatch) -> None:
    creados: list[tuple] = []

    class FakeTransport:
        def __init__(self, proxy=None, cookie_file=None, clock=None) -> None:
            creados.append((proxy, cookie_file))

        @property
        def session_age_seconds(self) -> float:
            return 0.0

        @property
        def cookie_count(self) -> int:
            return 0

        def get(self, url: str, timeout: float, headers=None) -> Response:
            return Response(200, "ok", url)

    monkeypatch.setattr(fetcher, "CurlTransport", FakeTransport)
    config = Config(data_dir=tmp_path, proxies={"secundaria": "socks5://x"})
    reader = make_reader(config)
    store = FakeStore()

    assert creados == []
    reader.read(store, "https://tienda/uno")
    reader.read(store, "https://tienda/uno", "secundaria")

    assert creados == [
        (None, tmp_path / "cookies" / "directa.json"),
        ("socks5://x", tmp_path / "cookies" / "secundaria.json"),
    ]


# --- request_for, credenciales y búsquedas ---


class FakeAuthProvider:
    """Proveedor de credenciales falso que cuenta llamadas."""

    def __init__(
        self,
        extra: dict[str, str] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.extra = dict(extra or {"Authorization": "Bearer token"})
        self.error = error
        self.header_calls = 0
        self.invalidations = 0

    def headers(self, post) -> dict[str, str]:
        self.header_calls += 1
        if self.error is not None:
            raise self.error
        return dict(self.extra)

    def invalidate(self) -> None:
        self.invalidations += 1


class FakeSource:
    """Tienda de búsqueda falsa con `request_for` y `parse` configurables."""

    def __init__(
        self,
        source_id: str = "todocoleccion",
        page: SearchPage | None = None,
        error: Exception | None = None,
        request: FetchRequest | None = None,
    ) -> None:
        self.id = source_id
        self.name = source_id
        self.page = page if page is not None else SearchPage((), None, True)
        self.error = error
        self.request = request
        self.requested: list[tuple[SearchQuery, str | None]] = []
        self.parsed: list[tuple[int, str, str, datetime]] = []

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        self.requested.append((query, cursor))
        return self.request if self.request is not None else FetchRequest("https://buscar")

    def parse(self, status, text, url, fetched_at) -> SearchPage:
        self.parsed.append((status, text, url, fetched_at))
        if self.error is not None:
            raise self.error
        return self.page


def _live_reader(**kwargs) -> LiveReader:
    defaults = {
        "transports": {DIRECT: QueueTransport()},
        "clock": FakeClock(100.0),
        "sleep": FakeSleep(FakeClock(100.0)),
        "rng": random.Random(0),
    }
    defaults.update(kwargs)
    return LiveReader(Config(request_gap_seconds=0.0, request_jitter_seconds=0.0), **defaults)


def test_read_pide_request_for_y_pasa_las_cabeceras_extra() -> None:
    transport = QueueTransport(Response(200, "ok", "u"))
    reader = _live_reader(transports={DIRECT: transport})
    store = FakeStore(request=FetchRequest("https://recurso", headers={"X-Test": "1"}))

    reader.read(store, "https://original")

    assert store.requested == ["https://original"]
    assert transport.calls == [("https://recurso", 30.0)]
    assert transport.header_calls == [{"X-Test": "1"}]


def test_read_anade_las_cabeceras_del_proveedor() -> None:
    provider = FakeAuthProvider()
    transport = QueueTransport(Response(200, "ok", "u"))
    reader = _live_reader(transports={DIRECT: transport}, auth_providers={"ebay": provider})
    store = FakeStore(request=FetchRequest("https://api", auth="ebay"))

    reader.read(store, "https://api")

    assert provider.header_calls == 1
    assert transport.header_calls == [{"Authorization": "Bearer token"}]


def test_proveedor_desconocido_lanza_keyerror() -> None:
    reader = _live_reader(auth_providers={"ebay": FakeAuthProvider()})
    store = FakeStore(request=FetchRequest("u", auth="fantasma"))

    with pytest.raises(KeyError, match="Proveedor de credenciales desconocido"):
        reader.read(store, "u")


def test_401_invalida_y_reintenta_una_sola_vez() -> None:
    provider = FakeAuthProvider()
    transport = QueueTransport(Response(401, "no", "u"), Response(200, "ok", "u"))
    reader = _live_reader(transports={DIRECT: transport}, auth_providers={"ebay": provider})
    store = FakeStore(request=FetchRequest("u", auth="ebay"))

    result = reader.read(store, "u")

    assert result == _SNAPSHOT
    assert provider.invalidations == 1
    assert provider.header_calls == 2
    assert len(transport.calls) == 2


def test_segundo_401_se_analiza_con_la_fuente(tmp_path) -> None:
    provider = FakeAuthProvider()
    transport = QueueTransport(Response(401, "no", "u"), Response(401, "no", "u"))
    reader = LiveReader(
        Config(data_dir=tmp_path, request_gap_seconds=0.0, request_jitter_seconds=0.0),
        transports={DIRECT: transport},
        clock=FakeClock(100.0),
        sleep=FakeSleep(FakeClock(100.0)),
        rng=random.Random(0),
        auth_providers={"ebay": provider},
    )
    store = FakeStore(error=Blocked("401"), request=FetchRequest("u", auth="ebay"))

    with pytest.raises(Blocked):
        reader.read(store, "u")

    assert len(transport.calls) == 2
    assert provider.invalidations == 1
    assert (tmp_path / "bloqueos" / "tienda.html").exists()


def test_authmissing_se_propaga_y_queda_registrada() -> None:
    logs: list[RequestLog] = []
    provider = FakeAuthProvider(error=AuthMissing("faltan credenciales"))
    transport = QueueTransport()
    reader = _live_reader(
        transports={DIRECT: transport},
        auth_providers={"ebay": provider},
        recorder=logs.append,
        now=lambda: NOW,
    )
    store = FakeStore(request=FetchRequest("u", auth="ebay"))

    with pytest.raises(AuthMissing):
        reader.read(store, "u")

    assert transport.calls == []
    assert [log.outcome for log in logs] == ["authmissing"]


def test_proveedor_puede_pedir_el_token_por_post() -> None:
    class TokenProvider:
        def headers(self, post) -> dict[str, str]:
            response = post(
                "https://api/token",
                {"Content-Type": "application/x-www-form-urlencoded"},
                {"grant_type": "client_credentials"},
            )
            return {"Authorization": f"Bearer {response.text}"}

        def invalidate(self) -> None:
            pass

    transport = QueueTransport(Response(200, "TOKEN", "u"), Response(200, "ok", "u"))
    reader = _live_reader(
        transports={DIRECT: transport}, auth_providers={"ebay": TokenProvider()}
    )
    store = FakeStore(request=FetchRequest("https://api/items", auth="ebay"))

    reader.read(store, "https://api/items")

    assert transport.post_calls == [
        (
            "https://api/token",
            {"Content-Type": "application/x-www-form-urlencoded"},
            {"grant_type": "client_credentials"},
        )
    ]
    assert transport.header_calls == [{"Authorization": "Bearer TOKEN"}]


def test_search_devuelve_la_pagina_y_registra() -> None:
    logs: list[RequestLog] = []
    page = SearchPage(
        listings=(Listing("1", "Reloj", "https://x/1", 100, None, None, False, None, None, None),),
        next_cursor=None,
        no_results=False,
    )
    source = FakeSource(page=page)
    transport = QueueTransport(Response(200, "<html>", "https://final"))
    reader = _live_reader(
        transports={DIRECT: transport}, recorder=logs.append, now=lambda: NOW
    )

    result = reader.search(source, SearchQuery(text="tintin"), None)

    assert result == page
    assert source.requested == [(SearchQuery(text="tintin"), None)]
    assert source.parsed == [(200, "<html>", "https://buscar", NOW)]
    assert [log.store_id for log in logs] == ["todocoleccion"]
    assert [log.outcome for log in logs] == ["ok"]


def test_search_respeta_el_pacer() -> None:
    clock = FakeClock(100.0)
    sleep = FakeSleep(clock)
    transport = QueueTransport(Response(200, "a", "u"), Response(200, "b", "u"))
    reader = LiveReader(
        Config(request_gap_seconds=20.0, request_jitter_seconds=0.0),
        transports={DIRECT: transport},
        clock=clock,
        sleep=sleep,
        rng=random.Random(0),
    )
    source = FakeSource()

    reader.search(source, SearchQuery(text="x"), None)
    clock.now = 105.0
    reader.search(source, SearchQuery(text="x"), None)

    assert sleep.calls == [15.0]


def test_search_blocked_guarda_la_pagina_y_relanza(tmp_path) -> None:
    config = Config(
        data_dir=tmp_path, request_gap_seconds=0.0, request_jitter_seconds=0.0
    )
    transport = QueueTransport(Response(200, "captcha", "u", retry_after="7200"))
    reader = LiveReader(
        config,
        transports={DIRECT: transport},
        clock=FakeClock(100.0),
        sleep=FakeSleep(FakeClock(100.0)),
        rng=random.Random(0),
    )
    source = FakeSource(error=Blocked("captcha"))

    with pytest.raises(Blocked) as info:
        reader.search(source, SearchQuery(text="x"), None)

    assert info.value.retry_after == "7200"
    assert (tmp_path / "bloqueos" / "todocoleccion.html").read_text() == "captcha"


def test_search_authmissing_se_propaga_y_registra() -> None:
    logs: list[RequestLog] = []
    provider = FakeAuthProvider(error=AuthMissing("faltan credenciales"))
    transport = QueueTransport()
    reader = _live_reader(
        transports={DIRECT: transport},
        auth_providers={"ebay": provider},
        recorder=logs.append,
        now=lambda: NOW,
    )
    source = FakeSource(request=FetchRequest("https://api/buscar", auth="ebay"))

    with pytest.raises(AuthMissing):
        reader.search(source, SearchQuery(text="x"), None)

    assert transport.calls == []
    assert [log.outcome for log in logs] == ["authmissing"]


def test_search_401_invalida_y_reintenta_una_vez() -> None:
    logs: list[RequestLog] = []
    provider = FakeAuthProvider()
    transport = QueueTransport(Response(401, "no", "u"), Response(200, "ok", "u"))
    reader = _live_reader(
        transports={DIRECT: transport},
        auth_providers={"ebay": provider},
        recorder=logs.append,
        now=lambda: NOW,
    )
    source = FakeSource(request=FetchRequest("https://api/buscar", auth="ebay"))

    page = reader.search(source, SearchQuery(text="x"), None)

    assert page == source.page
    assert provider.invalidations == 1
    assert provider.header_calls == 2
    assert len(transport.calls) == 2
    assert [log.outcome for log in logs] == ["unauthorized", "ok"]


def test_mock_search_primera_pasada_cinco_listings() -> None:
    reader = MockReader(rng=random.Random(0))
    source = FakeSource()

    page = reader.search(source, SearchQuery(text="tintin"), None)

    assert [listing.listing_id for listing in page.listings] == ["5", "4", "3", "2", "1"]
    assert page.listings[0].title == "Resultado simulado 5 de tintin"
    assert page.listings[0].numeric_id == 5
    assert page.listings[0].seller is None
    assert page.listings[0].listed_at is not None
    assert page.next_cursor is None
    assert page.no_results is False


def test_mock_search_anade_uno_nuevo_delante() -> None:
    reader = MockReader(rng=random.Random(0))
    source = FakeSource()

    reader.search(source, SearchQuery(text="tintin"), None)
    page = reader.search(source, SearchQuery(text="tintin"), None)

    assert [listing.listing_id for listing in page.listings] == [
        "6", "5", "4", "3", "2", "1",
    ]


def test_mock_search_vendedor_solo_en_wallapop_y_ebay() -> None:
    for source_id in ("wallapop", "ebay"):
        page = MockReader().search(FakeSource(source_id), SearchQuery(text="x"), None)
        assert page.listings[0].seller == "vendedor-simulado"


def test_mock_search_determinista_por_fuente_y_texto() -> None:
    source = FakeSource()
    uno = MockReader(rng=random.Random(0))
    otro = MockReader(rng=random.Random(0))

    a = uno.search(source, SearchQuery(text="tintin"), None)
    b = otro.search(source, SearchQuery(text="tintin"), None)
    c = uno.search(source, SearchQuery(text="otro"), None)

    assert [x.listing_id for x in a.listings] == [x.listing_id for x in b.listings]
    assert [x.listing_id for x in c.listings] == ["5", "4", "3", "2", "1"]


def test_decode_utf8_valido_intacto() -> None:
    content = "Tintín Nº cómic".encode("utf-8")
    assert fetcher._decode(content, {"content-type": "text/html; charset=utf-8"}) == (
        "Tintín Nº cómic"
    )


def test_decode_mezcla_utf8_y_cp1252() -> None:
    content = b"Tintin N\xc2\xba 3 c\xf3mic"
    assert fetcher._decode(content, {"content-type": "text/html"}) == "Tintin Nº 3 cómic"


def test_decode_charset_latin1_declarado_intacto() -> None:
    content = b"c\xf3mic"
    headers = {"content-type": "text/html; charset=iso-8859-1"}
    assert fetcher._decode(content, headers) == "cómic"


def test_decode_byte_que_cp1252_tampoco_tiene() -> None:
    assert fetcher._decode(b"\x81", {"content-type": "text/html"}) == "\ufffd"


def test_curl_transport_mezcla_cabeceras_extra() -> None:
    transport = CurlTransport()
    session = FakeSession(
        FakeResponse(200, b"", {"content-type": "text/html"}, "https://x")
    )
    transport._session = session

    transport.get("https://x", 5.0, {"Accept-Language": "en", "X-Extra": "1"})

    _, kwargs = session.calls[0]
    assert kwargs["headers"]["Accept-Language"] == "en"
    assert kwargs["headers"]["X-Extra"] == "1"


def test_curl_transport_post_envia_formulario() -> None:
    transport = CurlTransport()
    session = FakeSession(
        FakeResponse(200, b"ok", {"content-type": "text/html"}, "https://x")
    )
    transport._session = session

    response = transport.post(
        "https://token", 5.0, {"X-Extra": "1"}, {"grant_type": "client_credentials"}
    )

    assert response.text == "ok"
    url, kwargs = session.post_calls[0]
    assert url == "https://token"
    assert kwargs["data"] == {"grant_type": "client_credentials"}
    assert kwargs["headers"]["X-Extra"] == "1"
    assert kwargs["headers"]["Accept-Language"] == "es-ES,es;q=0.9"


def test_make_reader_pasa_los_proveedores_de_credenciales(monkeypatch) -> None:
    provider = FakeAuthProvider()
    transport = QueueTransport(Response(200, "ok", "u"))
    monkeypatch.setattr(fetcher, "CurlTransport", lambda *args, **kwargs: transport)

    reader = make_reader(Config(mode="live"), auth_providers={"ebay": provider})
    store = FakeStore(request=FetchRequest("https://api", auth="ebay"))

    reader.read(store, "https://api")

    assert provider.header_calls == 1
    assert transport.header_calls == [{"Authorization": "Bearer token"}]


# --- rutas en vivo y transporte creado al primer uso ---


def _route_reader(tmp_path, routes, **kwargs):
    clock = FakeClock(100.0)
    return LiveReader(
        Config(
            data_dir=tmp_path,
            request_gap_seconds=0.0,
            request_jitter_seconds=0.0,
        ),
        clock=clock,
        sleep=FakeSleep(clock),
        rng=random.Random(0),
        routes=lambda: tuple(routes),
        **kwargs,
    )


def test_live_reader_crea_el_transporte_al_primer_uso(tmp_path, monkeypatch) -> None:
    creados = []

    def fake_curl(proxy=None, cookie_file=None, clock=time.time):
        creados.append((proxy, cookie_file))
        return QueueTransport(Response(200, "ok", "u"), Response(200, "ok", "u"))

    monkeypatch.setattr(fetcher, "CurlTransport", fake_curl)
    tunnel_route = Route("tunel", "socks5h://127.0.0.1:18080")
    routes = [Route(DIRECT, None), tunnel_route]
    reader = _route_reader(tmp_path, routes)
    store = FakeStore()

    assert creados == []
    reader.read(store, "https://tienda/uno", "tunel")
    reader.read(store, "https://tienda/uno", "tunel")

    assert creados == [
        ("socks5h://127.0.0.1:18080", tmp_path / "cookies" / "tunel.json")
    ]


def test_live_reader_recrea_transporte_si_cambia_el_proxy(tmp_path, monkeypatch) -> None:
    creados = []

    def fake_curl(proxy=None, cookie_file=None, clock=time.time):
        creados.append(proxy)
        return QueueTransport(Response(200, "ok", "u"), Response(200, "ok", "u"))

    monkeypatch.setattr(fetcher, "CurlTransport", fake_curl)
    routes = [Route(DIRECT, None), Route("tunel", "socks5h://127.0.0.1:18080")]
    reader = _route_reader(tmp_path, routes)
    store = FakeStore()

    reader.read(store, "https://tienda/uno", "tunel")
    routes[1] = Route("tunel", "socks5h://127.0.0.1:18081")
    reader.read(store, "https://tienda/uno", "tunel")

    assert creados == ["socks5h://127.0.0.1:18080", "socks5h://127.0.0.1:18081"]


def test_transporte_pasado_nunca_se_sustituye(tmp_path, monkeypatch) -> None:
    creados = []

    def fake_curl(*args, **kwargs):
        creados.append(args)
        return QueueTransport(Response(200, "ok", "u"))

    monkeypatch.setattr(fetcher, "CurlTransport", fake_curl)
    directo = QueueTransport(Response(200, "ok", "u"), Response(200, "ok", "u"))
    reader = _route_reader(
        tmp_path,
        [Route(DIRECT, "socks5h://otro")],
        transports={DIRECT: directo},
    )
    store = FakeStore()

    reader.read(store, "https://tienda/uno")
    reader.read(store, "https://tienda/uno")

    assert creados == []
    assert len(directo.calls) == 2


def test_ruta_caida_sin_transporte_da_network_error_no_keyerror(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(fetcher, "CurlTransport", lambda *args, **kwargs: None)
    route = Route("tunel", "socks5h://127.0.0.1:18080")
    reader = _route_reader(
        tmp_path,
        [Route(DIRECT, None)],
        known_routes=lambda: (Route(DIRECT, None), route),
    )

    with pytest.raises(NetworkError, match="tunel"):
        reader.read(FakeStore(), "https://tienda/uno", "tunel")


def test_ruta_caida_con_transporte_creado_da_el_network_error_del_transporte(
    tmp_path, monkeypatch
) -> None:
    transport = QueueTransport(
        NetworkError("proxy caído"), NetworkError("proxy caído")
    )
    monkeypatch.setattr(fetcher, "CurlTransport", lambda *args, **kwargs: transport)
    routes = [Route(DIRECT, None), Route("tunel", "socks5h://127.0.0.1:18080")]
    reader = _route_reader(tmp_path, routes)
    store = FakeStore()

    with pytest.raises(NetworkError, match="proxy caído"):
        reader.read(store, "https://tienda/uno", "tunel")
    routes.pop()
    with pytest.raises(NetworkError, match="proxy caído"):
        reader.read(store, "https://tienda/uno", "tunel")

    assert len(transport.calls) == 2


def test_make_reader_admite_rutas(tmp_path, monkeypatch) -> None:
    creados = []

    def fake_curl(proxy=None, cookie_file=None, clock=time.time):
        creados.append(proxy)
        return QueueTransport(Response(200, "ok", "u"))

    monkeypatch.setattr(fetcher, "CurlTransport", fake_curl)
    route = Route("tunel", "socks5h://127.0.0.1:18080")
    reader = make_reader(
        Config(
            data_dir=tmp_path,
            mode="live",
            request_gap_seconds=0.0,
            request_jitter_seconds=0.0,
        ),
        routes=lambda: (Route(DIRECT, None), route),
    )

    reader.read(FakeStore(), "https://tienda/uno", "tunel")

    assert creados == ["socks5h://127.0.0.1:18080"]


# --- saneado de resultados (paquete C) ---


def test_read_pasa_el_resultado_por_clean_snapshot() -> None:
    snapshot = Snapshot(
        title="T\ud800tulo",
        price_cents=100,
        available=True,
        image_url="javascript:alert(1)",
    )
    transport = QueueTransport(Response(200, "ok", "u"))
    reader = _live_reader(transports={DIRECT: transport})

    result = reader.read(FakeStore(snapshot=snapshot), "https://tienda/uno")

    assert result.title == "T\ufffdtulo"
    assert result.image_url is None
    assert result.price_cents == 100


def test_search_pasa_el_resultado_por_clean_page() -> None:
    good = Listing(
        "1", "Bueno", "https://tienda/1", 100, "ftp://img/1.jpg", None,
        False, None, None, None,
    )
    bad = Listing(
        "2", "Malo", "javascript:alert(1)", 100, None, None,
        False, None, None, None,
    )
    page = SearchPage(listings=(good, bad), next_cursor=None, no_results=False)
    transport = QueueTransport(Response(200, "ok", "u"))
    reader = _live_reader(transports={DIRECT: transport})

    result = reader.search(FakeSource(page=page), SearchQuery(text="x"), None)

    assert [listing.listing_id for listing in result.listings] == ["1"]
    assert result.listings[0].image_url is None


# --- tope de tamaño de respuesta ---


class _SizeHandler(BaseHTTPRequestHandler):
    """Servidor local que manda más de 30 MB, con y sin `Content-Length`."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        size = fetcher.MAX_RESPONSE_BYTES + 1
        chunked = self.path != "/con-longitud"
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(size))
            self.end_headers()
            chunk = b"x" * 65536
            remaining = size
            while remaining > 0:
                part = chunk[: min(len(chunk), remaining)]
                if chunked:
                    self.wfile.write(
                        f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n"
                    )
                else:
                    self.wfile.write(part)
                remaining -= len(part)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass


@pytest.mark.parametrize("path", ["/con-longitud", "/sin-longitud"])
def test_curl_transport_rechaza_respuesta_de_mas_de_30_mb(path: str) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SizeHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = CurlTransport()
        url = f"http://127.0.0.1:{server.server_port}{path}"
        with pytest.raises(NetworkError):
            transport.get(url, 10.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
