"""Pruebas de las rutas de Discogs: Ajustes y alta sin token."""

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from rastro.config import Config
from rastro.discogs_auth import SETTING_DISCOGS_TOKEN
from rastro.egress import DIRECT
from rastro.fetcher import AuthMissing
from rastro.stores import discogs as _discogs_store  # noqa: F401 - registra la tienda
from rastro.stores.base import Snapshot
from rastro.web import create_app

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
PASSWORD = "12345678"
SETUP = {"username": "ana", "password": PASSWORD, "password_repeat": PASSWORD}
_URL = "https://www.discogs.com/release/12345"


class FakeClock:
    """Reloj fijo para las pruebas."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeReader:
    """Lector falso con cola de resultados por url."""

    def __init__(self, results: dict[str, list[object]] | None = None) -> None:
        self.results = {url: list(values) for url, values in (results or {}).items()}
        self.calls: list[tuple[str, str, str]] = []

    def read(
        self, store, url: str, route: str = DIRECT, *, paced: bool = True
    ) -> Snapshot:
        self.calls.append((store.id, url, route))
        result = self.results[url].pop(0)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]

    def wait_time(self, store_id: str, route: str) -> float:
        return 0.0


def _make_app(tmp_path: Path, *, reader: FakeReader | None = None):
    config = Config(data_dir=tmp_path, mode="mock")
    kwargs: dict[str, object] = {"start_monitor": False, "clock": FakeClock()}
    if reader is not None:
        kwargs["reader"] = reader
    return create_app(config, **kwargs)  # type: ignore[arg-type]


def _setup_user(client: TestClient) -> None:
    client.post("/setup", data=SETUP, follow_redirects=False)


def test_ajustes_guardan_el_token_sin_mostrarlo_y_vacio_conserva(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db

        page = client.get("/settings").text
        assert 'id="h-discogs"' in page
        assert "Sin configurar" in page

        response = client.post(
            "/settings/discogs",
            data={"discogs_token": "TOKEN-SECRETO"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/settings#h-discogs"
        assert db.get_setting(SETTING_DISCOGS_TOKEN) == "TOKEN-SECRETO"

        page = client.get("/settings").text
        assert "TOKEN-SECRETO" not in page
        assert "Configurado" in page
        assert dict(app.state.discogs_auth.headers(lambda *args: None)) == {
            "Authorization": "Discogs token=TOKEN-SECRETO"
        }

        client.post(
            "/settings/discogs",
            data={"discogs_token": ""},
            follow_redirects=False,
        )
        assert db.get_setting(SETTING_DISCOGS_TOKEN) == "TOKEN-SECRETO"


def test_alta_sin_token_avisa_sin_500(tmp_path: Path) -> None:
    message = "Falta el token de Discogs: ponlo en Ajustes"
    reader = FakeReader({_URL: [AuthMissing(message)]})
    app = _make_app(tmp_path, reader=reader)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/items", data={"url": _URL}, follow_redirects=False
        )

        assert response.status_code == 422
        assert message in response.text
        assert app.state.db.list_items() == []
