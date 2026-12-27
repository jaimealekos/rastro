"""Pruebas del túnel en el portal: Ajustes, rutas y clave privada."""

import html
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rastro.config import Config
from rastro.egress import DIRECT, Route
from rastro.fetcher import NetworkError
from rastro.tunnel import (
    SETTING_TUNNEL_ENABLED,
    SETTING_TUNNEL_HOST,
    SETTING_TUNNEL_KNOWN_HOSTS,
    SETTING_TUNNEL_PENDING_HOSTS,
    SETTING_TUNNEL_PORT,
    SETTING_TUNNEL_USER,
    TunnelStatus,
)
from rastro.web import create_app
from rastro.web.routes import _free_route

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
PASSWORD = "12345678"
SETUP = {"username": "ana", "password": PASSWORD, "password_repeat": PASSWORD}
KEY_BLOB = "AAAAC3NzaC1lZDI1NTE5AAAAIKYt+FOS0zi+k6NIBhO1/xJ+Lqfju1KYlA2PyZobbxZO"
KEY_FINGERPRINT = "SHA256:QaRVi+v+lU8NOhSg+iFsBAlLWzK8eFKz9oJgDB1hGEY"
KNOWN_LINE = f"servidor.example ssh-ed25519 {KEY_BLOB}"
SOCKS_PORT = 18091


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeProcess:
    def __init__(self) -> None:
        self.returncode = None
        self.terminated = threading.Event()

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15
        self.terminated.set()

    def kill(self) -> None:
        self.returncode = -9
        self.terminated.set()

    def wait(self, timeout=None):
        return self.returncode


def _make_app(tmp_path: Path, *, scan_line: str | None = KNOWN_LINE):
    config = Config(
        data_dir=tmp_path,
        mode="live",
        tunnel_socks_port=SOCKS_PORT,
    )
    app = create_app(config, start_monitor=False, clock=FakeClock())
    tunnel = app.state.tunnel
    tunnel._scan = lambda host, port: scan_line
    tunnel._spawn = lambda argv, stderr_file: FakeProcess()
    tunnel._probe_fn = lambda port: False
    return app


def _setup_user(client: TestClient) -> None:
    client.post("/setup", data=SETUP, follow_redirects=False)


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_tunel_sin_sesion_303_y_sin_efecto(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/settings/tunnel",
            data={
                "tunnel_enabled": "1",
                "tunnel_name": "tunel",
                "tunnel_host": "servidor.example",
                "tunnel_port": "22",
                "tunnel_user": "rastro",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/setup"
        assert app.state.db.get_setting(SETTING_TUNNEL_HOST) is None
        assert not (tmp_path / "tunnel" / "id_ed25519").exists()


def test_tunel_con_otro_origen_es_403(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/settings/tunnel",
            data={"tunnel_name": "tunel", "tunnel_host": "servidor.example"},
            headers={"Origin": "http://otro.example"},
            follow_redirects=False,
        )

        assert response.status_code == 403
        assert app.state.db.get_setting(SETTING_TUNNEL_HOST) is None


def test_tunel_validacion_422_conserva_lo_escrito(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/settings/tunnel",
            data={
                "tunnel_enabled": "1",
                "tunnel_name": "directa",
                "tunnel_host": "-oProxyCommand=id",
                "tunnel_port": "abc",
                "tunnel_user": "mal usuario",
            },
            follow_redirects=False,
        )

        assert response.status_code == 422
        assert "Servidor no válido" in response.text
        assert "Puerto no válido" in response.text
        assert "Nombre no válido" in response.text
        assert "Usuario no válido" in response.text
        assert 'value="-oProxyCommand=id"' in response.text
        assert 'value="abc"' in response.text
        assert 'value="directa"' in response.text
        assert 'value="mal usuario"' in response.text
        assert app.state.db.get_setting(SETTING_TUNNEL_HOST) is None


def test_tunel_desactivado_con_campos_vacios_se_guarda_sin_errores(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post("/settings/tunnel", data={}, follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/settings#h-tunnel"
        assert app.state.db.get_setting(SETTING_TUNNEL_ENABLED) is None
        assert app.state.db.get_setting(SETTING_TUNNEL_HOST) is None
        assert app.state.db.get_setting(SETTING_TUNNEL_PORT) == "22"
        assert app.state.db.get_setting(SETTING_TUNNEL_USER) is None


def test_tunel_flujo_guardar_huella_y_aceptar(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db

        saved = client.post(
            "/settings/tunnel",
            data={
                "tunnel_enabled": "1",
                "tunnel_name": "tunel",
                "tunnel_host": "servidor.example",
                "tunnel_port": "2222",
                "tunnel_user": "rastro",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert saved.headers["location"] == "/settings#h-tunnel"
        assert db.get_setting(SETTING_TUNNEL_HOST) == "servidor.example"
        assert db.get_setting(SETTING_TUNNEL_PORT) == "2222"
        assert db.get_setting(SETTING_TUNNEL_USER) == "rastro"
        assert db.get_setting(SETTING_TUNNEL_PENDING_HOSTS) == KNOWN_LINE

        page = client.get("/settings")
        assert "Falta aceptar la huella" in page.text
        assert "ED25519" in page.text
        assert KEY_FINGERPRINT in page.text
        assert "Aceptar la huella y conectar" in page.text
        assert f'value="{KNOWN_LINE}"' in page.text

        wrong = client.post(
            "/settings/tunnel/trust",
            data={"pending": "otra cosa"},
            follow_redirects=False,
        )
        assert wrong.status_code == 303
        assert db.get_setting(SETTING_TUNNEL_KNOWN_HOSTS) is None

        trusted = client.post(
            "/settings/tunnel/trust",
            data={"pending": KNOWN_LINE},
            follow_redirects=False,
        )
        assert trusted.status_code == 303
        assert trusted.headers["location"] == "/settings#h-tunnel"
        assert db.get_setting(SETTING_TUNNEL_KNOWN_HOSTS) == KNOWN_LINE
        assert db.get_setting(SETTING_TUNNEL_PENDING_HOSTS) is None
        assert _wait_for(lambda: app.state.tunnel.status().kind == "connecting")

        accepted = client.get("/settings")
        assert "Huella aceptada" in accepted.text
        assert "Volver a leer la huella" in accepted.text
        assert "Conectando…" in accepted.text


def test_tunel_clave_privada_ausente_del_html_y_renovable(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        tunnel = app.state.tunnel

        page = client.get("/settings").text
        visible = html.unescape(page)
        assert "Túnel SSH" in page
        assert (
            "Reparte las peticiones entre tu conexión y la de otro servidor tuyo"
            in page
        )
        assert 'command="/usr/sbin/nologin"' in visible
        assert "Desactivado" in page
        assert "BEGIN OPENSSH PRIVATE KEY" not in page
        assert page.index('id="h-discogs"') < page.index('id="h-tunnel"')
        assert page.index('id="h-tunnel"') < page.index('id="h-blocked"')

        key_path = tmp_path / "tunnel" / "id_ed25519"
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(key_path.parent.stat().st_mode) == 0o700
        before = tunnel.public_key()
        assert before in page

        renewed = client.post("/settings/tunnel/key", follow_redirects=False)

        assert renewed.status_code == 303
        assert renewed.headers["location"] == "/settings#h-tunnel"
        after = tunnel.public_key()
        assert after != before
        assert after in client.get("/settings").text
        assert "BEGIN OPENSSH PRIVATE KEY" not in client.get("/settings").text


def test_tunel_scan_actualiza_la_huella_pendiente(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        app.state.db.set_setting(SETTING_TUNNEL_HOST, "servidor.example")
        app.state.db.set_setting(SETTING_TUNNEL_PORT, "2222")

        response = client.post("/settings/tunnel/scan", follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/settings#h-tunnel"
        assert app.state.db.get_setting(SETTING_TUNNEL_PENDING_HOSTS) == KNOWN_LINE


def test_rutas_del_portal_ofrecen_el_tunel_solo_conectado(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    tunnel_route = Route("tunel", f"socks5h://127.0.0.1:{SOCKS_PORT}")

    assert [route.name for route in app.state.routes()] == [DIRECT]
    app.state.tunnel._status = TunnelStatus("connected")
    assert app.state.routes() == (Route(DIRECT, None), tunnel_route)

    app.state.db.set_store_blocked(
        "amazon", 1, NOW + timedelta(hours=1), "captcha", NOW
    )
    assert _free_route(app.state, "amazon", NOW) == tunnel_route

    app.state.tunnel._status = TunnelStatus("error", "caído")
    assert app.state.routes() == (Route(DIRECT, None),)
    assert _free_route(app.state, "amazon", NOW) is None


def test_ruta_renombrada_entre_elegirla_y_usarla_es_fallo_de_red(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.state.tunnel._status = TunnelStatus("connected")
    assert "tunel" in [route.name for route in app.state.routes()]
    app.state.tunnel.save(enabled=True, name="otro", host="b.example", port=22, user="u")

    with pytest.raises(NetworkError):
        app.state.reader._transport_for("tunel")
    with pytest.raises(KeyError):
        app.state.reader._transport_for("nunca")
