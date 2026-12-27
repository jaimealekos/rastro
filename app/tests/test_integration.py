"""Pruebas de integración: recorridos completos entre el portal, el monitor y la base.

Todo corre con `create_app`, base SQLite temporal, `MockReader` o lector falso y SMTP
falso: sin red y sin esperas reales.
"""

import asyncio
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rastro import fetcher
from rastro.config import Config
from rastro.egress import DIRECT
from rastro.fetcher import MockReader, Response
from rastro.stores.base import Blocked, Snapshot
from rastro.web import create_app
from notif_support import FakeChannel, flush

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
PASSWORD = "12345678"
SETUP = {"username": "ana", "password": PASSWORD, "password_repeat": PASSWORD}
AMAZON_URL = "https://www.amazon.es/dp/B0INTEGRA1"
PCCOMPONENTES_URL = "https://www.pccomponentes.com/roborock-q10vf"


class FakeClock:
    """Reloj controlado por las pruebas."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeReader:
    """Lector falso con cola de resultados por url que apunta cada llamada."""

    def __init__(self, results: dict[str, list[object]] | None = None) -> None:
        self.results = {url: list(values) for url, values in (results or {}).items()}
        self.calls: list[tuple[str, str, str]] = []

    def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True) -> Snapshot:
        self.calls.append((store.id, url, route))
        result = self.results[url].pop(0)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]

    def wait_time(self, store_id: str, route: str) -> float:
        return 0.0


def _config(tmp_path: Path) -> Config:
    """Configuración de pruebas: modo mock, sin azar y sin monitor de fondo."""
    return Config(
        data_dir=tmp_path,
        mode="mock",
        backoff_minutes=(60, 120, 240, 480),
        block_cooldown_minutes=30,
        block_cooldown_jitter_minutes=0,
        refresh_jitter_ratio=0.0,
        backoff_jitter_ratio=0.0,
        loop_interval_seconds=3600,
    )


def _register(client: TestClient) -> None:
    """Crea el usuario y deja la cookie de sesión puesta."""
    response = client.post("/setup", data=SETUP, follow_redirects=False)
    assert response.status_code == 303


def test_recorrido_completo_alta_ciclo_panel_y_detalle(tmp_path: Path) -> None:
    clock = FakeClock()
    reader = MockReader(random.Random(7))
    app = create_app(
        _config(tmp_path), reader=reader, clock=clock, start_monitor=False
    )

    with TestClient(app) as client:
        # Sin usuarios, el portal manda al alta inicial.
        assert client.get("/", follow_redirects=False).headers["location"] == "/setup"
        _register(client)

        # Alta de artículo por el portal: lee, guarda una lectura y vuelve al panel.
        added = client.post(
            "/items", data={"url": AMAZON_URL}, follow_redirects=False
        )
        assert added.status_code == 303
        items = app.state.db.list_items()
        assert len(items) == 1
        item = items[0]
        assert item.store_id == "amazon"
        assert len(app.state.db.readings(item.id)) == 1

        # Una pasada del monitor vencido el artículo: produce otra lectura.
        clock.now += timedelta(hours=25)
        assert asyncio.run(app.state.monitor.tick()) == 1
        assert len(app.state.db.readings(item.id)) == 2
        assert app.state.db.get_item(item.id).last_checked_at == clock.now

        # El panel de precios enseña el artículo vigente.
        panel = client.get("/prices")
        assert panel.status_code == 200
        assert item.display_name in panel.text

        # El detalle dibuja la gráfica de histórico.
        detail = client.get(f"/items/{item.id}")
        assert detail.status_code == 200
        assert '<figure class="chart">' in detail.text


def test_alerta_por_flanco_avisa_y_se_rearma(tmp_path: Path) -> None:
    clock = FakeClock()
    reader = FakeReader(
        {
            AMAZON_URL: [
                Snapshot("Producto con alerta", 25000, True, None),
                Snapshot("Producto con alerta", 19000, True, None),
                Snapshot("Producto con alerta", 18000, True, None),
                Snapshot("Producto con alerta", 21000, True, None),
                Snapshot("Producto con alerta", 19500, True, None),
            ]
        }
    )
    app = create_app(
        _config(tmp_path), reader=reader, clock=clock, start_monitor=False
    )
    channel = FakeChannel()
    app.state.notifier._channels["email"] = channel
    app.state.notifier.import_channel("email", {})

    with TestClient(app) as client:
        _register(client)
        client.post("/items", data={"url": AMAZON_URL}, follow_redirects=False)
        item = app.state.db.list_items()[0]

        db = app.state.db
        db.update_item_settings(
            item.id,
            refresh_hours=None,
            alert_below_cents=20000,
            alert_above_cents=None,
            alert_any_change=False,
            alias=None,
        )

        for _ in range(4):
            clock.now += timedelta(hours=25)
            asyncio.run(app.state.monitor.tick())
            flush(app.state.notifier, clock)

        assert db.get_item(item.id).alert_below_fired is True

    # 19000 dispara (1.º), 18000 no repite, 21000 rearma y 19500 vuelve a disparar.
    assert len(channel.sent) == 2
    assert "ha bajado" in channel.sent[0][0]
    assert "ha bajado" in channel.sent[1][0]


def test_blocked_pausa_la_tienda_y_se_recupera_tras_la_pausa(tmp_path: Path) -> None:
    clock = FakeClock()
    reader = FakeReader(
        {
            PCCOMPONENTES_URL: [
                Snapshot("Roborock Q10VF", 50000, True, None),
                Blocked("reto de Cloudflare"),
                Snapshot("Roborock Q10VF", 49000, True, None),
            ]
        }
    )
    app = create_app(
        _config(tmp_path), reader=reader, clock=clock, start_monitor=False
    )

    with TestClient(app) as client:
        _register(client)
        client.post(
            "/items", data={"url": PCCOMPONENTES_URL}, follow_redirects=False
        )
        db = app.state.db

        # La siguiente pasada se encuentra el bloqueo: pausa la tienda entera.
        clock.now += timedelta(hours=25)
        assert asyncio.run(app.state.monitor.tick()) == 1
        state = db.get_store_state("pccomponentes")
        assert state.backoff_step == 1
        assert state.blocked_until == clock.now + timedelta(minutes=60)

        # En pausa no se hace ninguna petición, aunque el artículo siga vencido.
        calls = len(reader.calls)
        assert asyncio.run(app.state.monitor.tick()) == 0
        assert len(reader.calls) == calls

        # Pasada la pausa, una lectura buena levanta el bloqueo (la escalera se recuerda).
        clock.now = state.blocked_until + timedelta(minutes=1)
        assert asyncio.run(app.state.monitor.tick()) == 1
        recovered = db.get_store_state("pccomponentes")
        assert recovered.backoff_step == 1
        assert recovered.blocked_until is None
        assert any("vuelve a responder" in e.message for e in db.list_events())


def test_check_manual_programa_la_lectura_y_despierta_al_monitor(tmp_path: Path) -> None:
    clock = FakeClock()
    app = create_app(
        _config(tmp_path),
        reader=MockReader(random.Random(3)),
        clock=clock,
        start_monitor=False,
    )

    with TestClient(app) as client:
        _register(client)
        client.post("/items", data={"url": AMAZON_URL}, follow_redirects=False)
        item = app.state.db.list_items()[0]

        woke: list[int] = []
        app.state.monitor.wake = lambda: woke.append(1)

        response = client.post(f"/items/{item.id}/check", follow_redirects=False)

        assert response.status_code == 303
        assert app.state.db.get_item(item.id).next_check_at == clock.now
        assert woke == [1]


def test_create_app_registra_las_peticiones_en_la_tabla(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeTransport:
        """Transporte falso que responde con un bloqueo 403."""

        def __init__(self, *args, **kwargs) -> None:
            pass

        @property
        def session_age_seconds(self) -> float:
            return 0.0

        @property
        def cookie_count(self) -> int:
            return 0

        def get(self, url: str, timeout: float, headers=None) -> Response:
            return Response(403, "", url)

    monkeypatch.setattr(fetcher, "CurlTransport", FakeTransport)
    clock = FakeClock()
    config = Config(
        data_dir=tmp_path,
        mode="live",
        backoff_minutes=(60, 120, 240, 480),
        refresh_jitter_ratio=0.0,
        backoff_jitter_ratio=0.0,
        loop_interval_seconds=3600,
    )
    app = create_app(config, clock=clock, start_monitor=False)
    db = app.state.db
    db.add_item("amazon", AMAZON_URL, "Artículo", None, clock.now, clock.now)

    assert asyncio.run(app.state.monitor.tick()) == 1

    logs = db.list_requests(clock.now)
    assert len(logs) == 1
    assert logs[0].store_id == "amazon"
    assert logs[0].url == AMAZON_URL
    assert logs[0].outcome == "blocked"
