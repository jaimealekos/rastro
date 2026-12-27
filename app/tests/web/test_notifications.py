"""Pruebas del contrato de integración de notificaciones (portal y migración)."""

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from rastro._vendor.notificaciones import __version__ as NOTIF_VERSION
from rastro._vendor.notificaciones import Notifier, handle
from rastro.config import Config
from rastro.db import (
    SETTING_ALERT_TO,
    SETTING_SMTP_APP_PASSWORD,
    SETTING_SMTP_USER,
    Database,
)
from rastro.searchwatch import (
    SETTING_SEARCH_DIGEST_HOUR,
    SETTING_SEARCH_NOTIFY_MODE,
)
from rastro.web import create_app, migrate_old_settings

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
PASSWORD = "12345678"
SETUP = {"username": "ana", "password": PASSWORD, "password_repeat": PASSWORD}
TZ = ZoneInfo("Europe/Madrid")
OLD_KEYS = (
    SETTING_SMTP_USER,
    SETTING_SMTP_APP_PASSWORD,
    SETTING_ALERT_TO,
    SETTING_SEARCH_NOTIFY_MODE,
    SETTING_SEARCH_DIGEST_HOUR,
    "last_digest_date",
)


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _make_config(tmp_path: Path) -> Config:
    return Config(data_dir=tmp_path, mode="mock")


def _make_app(tmp_path: Path):
    return create_app(_make_config(tmp_path), clock=FakeClock(), start_monitor=False)


def _setup_user(client: TestClient) -> None:
    response = client.post("/setup", data=SETUP, follow_redirects=False)
    assert response.status_code == 303


def _state(notifier: Notifier) -> dict:
    status, payload = handle(notifier, "GET", "/state", None)
    assert status == 200
    return payload


def _email_channel(state: dict) -> dict:
    return next(channel for channel in state["channels"] if channel["id"] == "email")


def _migration_fixture(tmp_path: Path, settings: dict[str, str]):
    config = _make_config(tmp_path)
    db = Database(config.db_path)
    db.init()
    for key, value in settings.items():
        db.set_setting(key, value)
    clock = FakeClock()
    path = tmp_path / "notificaciones.db"
    notifier = Notifier(
        path, app_name="Rastro", tz=TZ, clock=clock
    )
    migrate_old_settings(notifier, db, config)
    return db, notifier, clock, path, config


def _old_settings(**overrides: str) -> dict[str, str]:
    values = {
        SETTING_SMTP_USER: "yo@gmail.com",
        SETTING_SMTP_APP_PASSWORD: "abcd efgh ijkl mnop",
        SETTING_ALERT_TO: "destino@example.com",
        SETTING_SEARCH_NOTIFY_MODE: "daily",
        SETTING_SEARCH_DIGEST_HOUR: "07:30",
    }
    values.update(overrides)
    return values


# --- migración --------------------------------------------------------------


def test_migracion_diaria_importa_correo_hora_y_borra_claves(tmp_path: Path) -> None:
    db, notifier, _clock, _path, _config = _migration_fixture(
        tmp_path, _old_settings()
    )

    state = _state(notifier)
    email = _email_channel(state)
    assert email["on"] is True
    assert email["verified"] is True
    assert email["rhythm"] == {"urgent": "now", "normal": "now", "info": "daily"}
    assert state["digest_time"] == "07:30"
    fields = {field["name"]: field for field in email["fields"]}
    assert fields["user"]["value"] == "yo@gmail.com"
    assert fields["password"]["value"] == ""
    assert fields["password"]["saved"] is True
    assert fields["to"]["value"] == "destino@example.com"
    assert fields["host"]["value"] == "smtp.gmail.com:465"
    assert "abcdefghijklmnop" not in str(state)
    for key in OLD_KEYS:
        assert db.get_setting(key) is None, key


def test_migracion_por_pasada_usa_info_now_y_hora_del_toml(tmp_path: Path) -> None:
    settings = _old_settings()
    settings[SETTING_SEARCH_NOTIFY_MODE] = "per_pass"
    settings.pop(SETTING_SEARCH_DIGEST_HOUR)
    config = _make_config(tmp_path)
    db = Database(config.db_path)
    db.init()
    for key, value in settings.items():
        db.set_setting(key, value)
    notifier = Notifier(
        tmp_path / "notificaciones.db", app_name="Rastro", tz=TZ, clock=FakeClock()
    )
    migrate_old_settings(notifier, db, Config(data_dir=tmp_path, mode="mock", search_digest_hour="08:15"))

    state = _state(notifier)
    email = _email_channel(state)
    assert email["rhythm"] == {"urgent": "now", "normal": "now", "info": "now"}
    assert state["digest_time"] == "08:15"


def test_migracion_sin_correo_no_toca_nada(tmp_path: Path) -> None:
    db, notifier, _clock, _path, _config = _migration_fixture(
        tmp_path,
        {
            SETTING_SEARCH_NOTIFY_MODE: "daily",
            SETTING_SEARCH_DIGEST_HOUR: "07:30",
        },
    )

    state = _state(notifier)
    assert _email_channel(state)["on"] is False
    assert notifier.is_active() is False
    assert db.get_setting(SETTING_SEARCH_NOTIFY_MODE) == "daily"
    assert db.get_setting(SETTING_SEARCH_DIGEST_HOUR) == "07:30"


def test_migracion_segunda_vez_no_repite_ni_pisa_preferencias(tmp_path: Path) -> None:
    db, notifier, _clock, _path, config = _migration_fixture(
        tmp_path, _old_settings()
    )
    status, _payload = handle(
        notifier, "POST", "/preferences", {"digest_time": "10:00"}
    )
    assert status == 200

    migrate_old_settings(notifier, db, config)

    state = _state(notifier)
    assert state["digest_time"] == "10:00"
    assert _email_channel(state)["rhythm"]["info"] == "daily"


def test_migracion_cortada_entre_importar_y_hora_se_reanuda(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    db = Database(config.db_path)
    db.init()
    for key, value in _old_settings().items():
        db.set_setting(key, value)
    path = tmp_path / "notificaciones.db"

    primero = Notifier(path, app_name="Rastro", tz=TZ, clock=FakeClock())

    def corta(_value: str) -> None:
        raise RuntimeError("corte simulado")

    primero.set_digest_time = corta  # type: ignore[method-assign]
    migrate_old_settings(primero, db, config)
    assert db.get_setting(SETTING_SMTP_APP_PASSWORD) is not None
    assert db.get_setting(SETTING_SEARCH_DIGEST_HOUR) == "07:30"

    segundo = Notifier(path, app_name="Rastro", tz=TZ, clock=FakeClock())
    migrate_old_settings(segundo, db, config)

    state = _state(segundo)
    email = _email_channel(state)
    assert email["on"] is True
    assert email["verified"] is True
    assert email["rhythm"]["info"] == "daily"
    assert state["digest_time"] == "07:30"
    for key in OLD_KEYS:
        assert db.get_setting(key) is None, key


def test_migracion_imposible_lo_dice_en_actividad_y_conserva_los_datos(tmp_path: Path) -> None:
    db, notifier, *_ = _migration_fixture(
        tmp_path, _old_settings(**{SETTING_ALERT_TO: "esto no es un correo"})
    )
    assert notifier.is_active() is False
    assert db.get_setting(SETTING_SMTP_APP_PASSWORD) is not None
    assert any("configúrala en Ajustes" in event.message for event in db.list_events(limit=10))


# --- API de notificaciones --------------------------------------------------


def test_api_notificaciones_exige_sesion_y_origen_propio(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        for path in (
            "/notificaciones/state",
            "/notificaciones/inbox",
            "/notificaciones/static/notificaciones.js",
        ):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 401, path
            assert "location" not in response.headers
            assert response.headers["content-type"].startswith("application/json")

        _setup_user(client)
        assert client.get("/notificaciones/state").status_code == 200
        static = client.get("/notificaciones/static/notificaciones.js")
        assert static.status_code == 200
        assert "Notificaciones" in static.text
        assert client.get("/notificaciones/static/notificaciones.css").status_code == 200

        ajeno = client.post(
            "/notificaciones/inbox/test",
            json={},
            headers={"Origin": "http://evil.example"},
        )
        assert ajeno.status_code == 403

        propio = client.post(
            "/notificaciones/inbox/test",
            json={},
            headers={"Origin": "http://testserver"},
        )
        assert propio.status_code == 200

        sin_json = client.post(
            "/notificaciones/inbox/test",
            data={"x": "1"},
            headers={"Origin": "http://testserver"},
        )
        assert sin_json.status_code == 415


def test_ajustes_y_api_no_devuelven_la_contrasena(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    db = Database(config.db_path)
    db.init()
    for key, value in _old_settings().items():
        db.set_setting(key, value)
    app = create_app(config, clock=FakeClock(), start_monitor=False)

    with TestClient(app) as client:
        _setup_user(client)
        page = client.get("/settings")
        assert page.status_code == 200
        assert "abcdefghijklmnop" not in page.text
        state = client.get("/notificaciones/state")
        assert state.status_code == 200
        assert "abcdefghijklmnop" not in state.text
        email = _email_channel(state.json())
        fields = {field["name"]: field for field in email["fields"]}
        assert fields["password"]["value"] == ""
        assert fields["password"]["saved"] is True
        activity = client.get("/activity")
        assert "abcdefghijklmnop" not in activity.text


def test_rutas_viejas_de_ajustes_son_404(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        for path in ("/settings/mail", "/settings/test-email", "/settings/searches"):
            assert client.get(path, follow_redirects=False).status_code == 404
            assert client.post(path, follow_redirects=False).status_code == 404


# --- plantillas, instalación nueva y modo mock ------------------------------


def test_version_de_notificaciones_en_todas_las_plantillas(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    assert app.state.templates.env.globals["notificaciones_version"] == NOTIF_VERSION
    with TestClient(app) as client:
        _setup_user(client)
        page = client.get("/prices")
        assert page.status_code == 200
        assert f"notificaciones.css?v={NOTIF_VERSION}" in page.text
        assert f"notificaciones.js?v={NOTIF_VERSION}" in page.text
        settings = client.get("/settings")
        assert f"notificaciones.js?v={NOTIF_VERSION}" in settings.text


def test_precios_pide_activar_las_notificaciones_solo_si_hacen_falta(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    notice = "Las alertas no te llegarán."
    hint = "activa las notificaciones en Ajustes"
    with TestClient(app) as client:
        _setup_user(client)
        page = client.get("/prices").text
        assert hint in page and notice not in page
        item = app.state.db.add_item(
            "amazon", "https://www.amazon.es/dp/B000000001", "Artículo", None, NOW, NOW
        )
        assert notice not in client.get("/prices").text
        app.state.db.update_item_settings(item.id, None, 1000, None, False, None)
        assert notice in client.get("/prices").text
        assert 'href="/settings#h-notificaciones"' in client.get("/prices").text
        app.state.notifier.import_channel(
            "email", {"user": "yo@gmail.com", "password": "abcdefghijklmnop", "to": ""}
        )
        page = client.get("/prices").text
        assert notice not in page and hint not in page
        assert 'data-notificaciones="menu"' in client.get("/settings").text


def test_en_modo_mock_no_se_arranca_el_hilo_del_notificador(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path), clock=FakeClock(), start_monitor=True)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code in (200, 503)
        assert app.state.notifier._thread is None


def test_migracion_no_pisa_la_hora_de_quien_ya_configuro_el_correo(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    db = Database(config.db_path)
    db.init()
    notifier = Notifier(tmp_path / "notificaciones.db", app_name="Rastro", tz=TZ, clock=FakeClock())
    notifier.import_channel(
        "email",
        {"user": "yo@gmail.com", "password": "abcdefghijklmnop", "to": "yo@gmail.com", "host": ""},
        {"urgent": "now", "normal": "now", "info": "daily"},
    )
    notifier.set_digest_time("20:00")
    for key, value in _old_settings().items():
        db.set_setting(key, value)
    migrate_old_settings(notifier, db, config)
    assert _state(notifier)["digest_time"] == "20:00"
    assert db.get_setting(SETTING_SMTP_APP_PASSWORD) is None
