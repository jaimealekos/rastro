"""Pruebas del módulo `web.routes` (portal FastAPI, base en `tmp_path`)."""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from rastro import DESARROLLO_PROGRAMA, __version__
from rastro.config import Config
from rastro.db import DuplicateUser
from rastro.egress import DIRECT
from rastro.searches.base import Listing
from rastro.stores.base import Blocked, Snapshot
from rastro.web import create_app
from rastro.web.auth import SESSION_COOKIE

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
PASSWORD = "12345678"
SETUP = {"username": "ana", "password": PASSWORD, "password_repeat": PASSWORD}


class FakeClock:
    """Reloj fijo para las pruebas."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeReader:
    """Lector falso con cola de resultados por url que apunta cada llamada."""

    def __init__(self, results: dict[str, list[object]] | None = None) -> None:
        self.results = {url: list(values) for url, values in (results or {}).items()}
        self.calls: list[tuple[str, str, str]] = []
        self.paced: list[bool] = []

    def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True) -> Snapshot:
        self.calls.append((store.id, url, route))
        self.paced.append(paced)
        result = self.results[url].pop(0)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]

    def wait_time(self, store_id: str, route: str) -> float:
        return 0.0


def make_app(
    tmp_path: Path,
    *,
    reader: FakeReader | None = None,
    clock: FakeClock | None = None,
    mode: str = "mock",
    proxies: dict[str, str] | None = None,
):
    """App de pruebas sin monitor de fondo; lector real en modo mock si no se inyecta."""
    config = Config(data_dir=tmp_path, mode=mode, proxies=proxies or {})
    kwargs: dict[str, object] = {"start_monitor": False, "clock": clock or FakeClock()}
    if reader is not None:
        kwargs["reader"] = reader
    return create_app(config, **kwargs)  # type: ignore[arg-type]


def _setup_user(client: TestClient) -> None:
    client.post("/setup", data=SETUP, follow_redirects=False)


def test_sin_usuarios_redirige_a_setup_y_con_usuarios_a_login(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/", follow_redirects=False).headers["location"] == "/setup"
        assert client.get("/login", follow_redirects=False).headers["location"] == "/setup"

        _setup_user(client)

        assert client.get("/setup", follow_redirects=False).headers["location"] == "/login"
        client.cookies.clear()
        assert client.get("/login", follow_redirects=False).status_code == 200


def test_setup_crea_usuario_cookie_y_no_repite(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/setup", data=SETUP, follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert SESSION_COOKIE in response.cookies
        assert app.state.db.count_users() == 1

        repetido = client.post("/setup", data=SETUP, follow_redirects=False)

        assert repetido.status_code == 303
        assert repetido.headers["location"] == "/login"
        assert app.state.db.count_users() == 1


def test_setup_valida_password_corta_y_repeticion(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        corta = client.post(
            "/setup",
            data={"username": "ana", "password": "1234567", "password_repeat": "1234567"},
        )
        assert corta.status_code == 422
        assert "La contraseña necesita 8 caracteres o más." in corta.text

        distinta = client.post(
            "/setup",
            data={
                "username": "ana",
                "password": PASSWORD,
                "password_repeat": "87654321",
            },
        )
        assert distinta.status_code == 422
        assert "Las contraseñas no coinciden." in distinta.text
        assert app.state.db.count_users() == 0


def test_login_correcto_e_incorrecto(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        client.post("/logout", follow_redirects=False)

        malo = client.post(
            "/login", data={"username": "ana", "password": "mal"}, follow_redirects=False
        )
        assert malo.status_code == 401
        assert "Usuario o contraseña incorrectos." in malo.text

        bueno = client.post(
            "/login",
            data={"username": "ana", "password": PASSWORD},
            follow_redirects=False,
        )
        assert bueno.status_code == 303
        assert bueno.headers["location"] == "/"
        assert SESSION_COOKIE in bueno.cookies


def test_login_con_campos_vacios(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        client.post("/logout", follow_redirects=False)

        response = client.post(
            "/login", data={"username": "", "password": ""}, follow_redirects=False
        )

        assert response.status_code == 422
        assert "Escribe el usuario." in response.text
        assert "Escribe la contraseña." in response.text


def test_cookie_ausente_o_manipulada_redirige_a_login(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        client.cookies.clear()

        assert client.get("/", follow_redirects=False).headers["location"] == "/login"

        client.cookies.set(SESSION_COOKIE, "manoseada")
        raro = client.get("/", follow_redirects=False)
        assert raro.status_code == 303
        assert raro.headers["location"] == "/login"


def test_post_con_origin_ajeno_es_403(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/setup",
            data=SETUP,
            headers={"Origin": "http://evil.example"},
            follow_redirects=False,
        )

        assert response.status_code == 403
        assert response.text == "Origen no permitido"


def test_alta_en_modo_mock(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/items",
            data={"url": "https://www.amazon.es/dp/B0TEST1234?tag=x"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/prices"

        items = app.state.db.list_items()
        assert len(items) == 1
        assert items[0].url == "https://www.amazon.es/dp/B0TEST1234"
        assert len(app.state.db.readings(items[0].id)) == 1

        panel = client.get("/prices")
        assert "Añadido:" in panel.text
        assert items[0].url in panel.text or "B0TEST1234" in panel.text
        assert "1 artículo" in panel.text

        repetido = client.post(
            "/items",
            data={"url": "https://www.amazon.es/dp/B0TEST1234?tag=x"},
            follow_redirects=False,
        )
        assert repetido.status_code == 422
        assert "Ya sigues este artículo" in repetido.text
        assert f'href="/items/{items[0].id}"' in repetido.text


def test_alta_con_enlace_corto_no_soportado_o_vacio(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        corto = client.post("/items", data={"url": "https://amzn.eu/d/abc"})
        assert corto.status_code == 422
        assert "Los enlaces cortos (amzn.eu, amzn.to) no sirven" in corto.text

        ajeno = client.post("/items", data={"url": "https://example.com/x"})
        assert ajeno.status_code == 422
        assert "Ese enlace no es de Amazon.es ni de PcComponentes." in ajeno.text

        vacio = client.post("/items", data={"url": "   "})
        assert vacio.status_code == 422
        assert "Escribe un enlace." in vacio.text
        assert app.state.db.list_items() == []


def test_alta_con_enlace_mal_formado_es_tienda_no_soportada(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/items", data={"url": "https://[amazon.es/dp/x"}, follow_redirects=False
        )

        assert response.status_code == 422
        assert "Ese enlace no es de Amazon.es ni de PcComponentes." in response.text
        assert app.state.db.list_items() == []


def test_lector_blocked_pausa_la_tienda_y_el_siguiente_alta_no_lee(tmp_path: Path) -> None:
    url = "https://www.amazon.es/dp/B0TEST1234"
    reader = FakeReader({url: [Blocked("captcha")]})
    app = make_app(tmp_path, reader=reader)
    with TestClient(app) as client:
        _setup_user(client)

        fallo = client.post("/items", data={"url": url}, follow_redirects=False)
        assert fallo.status_code == 422
        assert "No se pudo leer el producto" in fallo.text
        assert app.state.db.list_items() == []
        bloqueada = app.state.db.get_store_state("amazon")
        assert bloqueada.blocked_until is not None
        assert bloqueada.backoff_step == 1

        segunda_url = "https://www.amazon.es/dp/B0TEST9999"
        segunda = client.post("/items", data={"url": segunda_url}, follow_redirects=False)
        assert segunda.status_code == 303

        items = app.state.db.list_items()
        assert len(items) == 1
        assert items[0].title == segunda_url
        assert reader.calls == [("amazon", url, DIRECT)]

        local = bloqueada.blocked_until.astimezone(app.state.tz)
        expected = (
            f"Añadido. Amazon.es está en pausa hasta las {local:%H:%M}; "
            "la primera lectura se hará después."
        )
        panel = client.get("/prices")
        assert expected in panel.text


def _add_item(client: TestClient, app) -> object:
    client.post(
        "/items",
        data={"url": "https://www.amazon.es/dp/B0TEST1234"},
        follow_redirects=False,
    )
    return app.state.db.list_items()[0]


def test_ajustes_del_articulo_con_precios(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        item = _add_item(client, app)

        response = client.post(
            f"/items/{item.id}/settings",
            data={"refresh_hours": "6", "alert_below": "1.299,90", "alert_above": ""},
            follow_redirects=False,
        )
        assert response.status_code == 303
        updated = app.state.db.get_item(item.id)
        assert updated.refresh_hours == 6
        assert updated.alert_below_cents == 129990
        assert updated.alert_above_cents is None

        response = client.post(
            f"/items/{item.id}/settings",
            data={"refresh_hours": "", "alert_below": "", "alert_above": "199.9"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert app.state.db.get_item(item.id).alert_above_cents == 19990

        mal_precio = client.post(
            f"/items/{item.id}/settings",
            data={"refresh_hours": "", "alert_below": "abc", "alert_above": ""},
        )
        assert mal_precio.status_code == 422
        assert "Escribe un precio como 199,90." in mal_precio.text

        incoherente = client.post(
            f"/items/{item.id}/settings",
            data={"refresh_hours": "", "alert_below": "300", "alert_above": "200"},
        )
        assert incoherente.status_code == 422
        assert "Tiene que ser menor que el umbral de «Avisar si sube de»." in incoherente.text

        vacio = client.post(
            f"/items/{item.id}/settings",
            data={"refresh_hours": "", "alert_below": "", "alert_above": ""},
            follow_redirects=False,
        )
        assert vacio.status_code == 303
        updated = app.state.db.get_item(item.id)
        assert updated.alert_below_cents is None and updated.alert_above_cents is None


def test_ajustes_aviso_de_cualquier_cambio(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        item = _add_item(client, app)

        activado = client.post(
            f"/items/{item.id}/settings",
            data={
                "refresh_hours": "",
                "alert_below": "",
                "alert_above": "",
                "alert_any_change": "1",
            },
            follow_redirects=False,
        )
        assert activado.status_code == 303
        assert app.state.db.get_item(item.id).alert_any_change is True

        html = client.get(f"/items/{item.id}").text
        assert 'name="alert_any_change"' in html
        assert re.search(r'name="alert_any_change" value="1" checked', html) is not None

        desactivado = client.post(
            f"/items/{item.id}/settings",
            data={"refresh_hours": "", "alert_below": "", "alert_above": ""},
            follow_redirects=False,
        )
        assert desactivado.status_code == 303
        assert app.state.db.get_item(item.id).alert_any_change is False


def test_comprobar_ahora_programa_y_despierta(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        item = _add_item(client, app)
        despiertos: list[int] = []
        app.state.monitor.wake = lambda: despiertos.append(1)

        response = client.post(f"/items/{item.id}/check", follow_redirects=False)

        assert response.status_code == 303
        assert app.state.db.get_item(item.id).next_check_at == NOW
        assert despiertos == [1]
        assert "Comprobación en cola" in client.get(f"/items/{item.id}").text


def test_borrar_articulo_y_lecturas(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        item = _add_item(client, app)

        response = client.post(f"/items/{item.id}/delete", follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/prices"
        assert app.state.db.get_item(item.id) is None
        assert "Artículo borrado junto con sus 1 lecturas." in client.get("/prices").text


def test_item_con_id_no_numerico_da_la_pagina_404(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.get("/items/abc", follow_redirects=False)

        assert response.status_code == 404
        assert "Ese artículo no existe" in response.text
        assert "Volver a Novedades" in response.text


def test_activity_filtra_cuenta_y_agrupa_por_dia(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        app.state.db.add_event("info", "evento de hoy", NOW)
        app.state.db.add_event("error", "evento de ayer", NOW - timedelta(days=1))

        filtrado = client.get("/activity?level=error")
        assert "evento de ayer" in filtrado.text
        assert "evento de hoy" not in filtrado.text

        todos = client.get("/activity")
        assert "Hoy · 30 sep" in todos.text
        assert "Ayer · 29 sep" in todos.text
        assert 'Todos <span class="seg__count">3</span>' in todos.text
        assert 'Info <span class="seg__count">2</span>' in todos.text
        assert 'Avisos <span class="seg__count">0</span>' in todos.text
        assert 'Errores <span class="seg__count">1</span>' in todos.text


def test_acerca_de_exige_sesion_y_se_abre_con_la_moneda(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        pagina = client.get("/about")
        assert pagina.status_code == 200
        assert "<h1>Acerca de</h1>" in pagina.text
        assert f"Rastro {__version__}" in pagina.text
        assert "Milanuncios y Vinted</p>" in pagina.text
        assert DESARROLLO_PROGRAMA in re.sub(r"</p>\s*<p>", "\n\n", pagina.text)
        assert "Jaime Alekos Miralles" in pagina.text
        assert pagina.text.count('sizes="194px"') == 2
        assert pagina.text.count('sizes="48px"') == 2
        for image in ("anverso-144", "anverso-480", "reverso-144", "reverso-480"):
            assert client.get(f"/static/moneda-{image}.webp").status_code == 200
        # Se abre con la moneda del menú; sin menú (móvil), con el botón de Ajustes.
        moneda = re.search(r'<a class="brand__coin" href="/about"[^>]*>', pagina.text).group(0)
        assert 'aria-label="Acerca de Rastro"' in moneda and 'aria-current="page"' in moneda
        assert '<a class="brand__name" href="/">' in pagina.text
        assert client.get("/prices").text.count('href="/about"') == 1
        assert client.get("/settings").text.count('href="/about"') == 2

        client.cookies.clear()
        assert client.get("/about", follow_redirects=False).status_code == 303


def test_paginas_incluyen_estaticos_y_lang(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        page = client.get("/setup")

        assert 'lang="es"' in page.text
        assert "/static/app.css" in page.text
        assert "/static/app.js" in page.text

        assert client.get("/static/app.css").status_code == 200


def test_healthz_sin_sesion(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        response = client.get("/healthz")

        assert response.status_code == 200
        assert response.json() == {"ok": True}


def test_login_quita_espacios_del_usuario(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        client.post("/setup", data={**SETUP, "username": "prueba"}, follow_redirects=False)
        client.post("/logout", follow_redirects=False)

        response = client.post(
            "/login",
            data={"username": " prueba ", "password": PASSWORD},
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert SESSION_COOKIE in response.cookies


def test_detalle_muestra_un_solo_simbolo_de_euro_en_el_precio(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        item = _add_item(client, app)

        html = client.get(f"/items/{item.id}").text

        match = re.search(r'<p class="hero">([^<]*)</p>', html)
        assert match is not None
        assert match.group(1).count("€") == 1


def test_tienda_con_una_ruta_en_pausa_no_sale_en_pausa(tmp_path: Path) -> None:
    app = make_app(tmp_path, proxies={"secundaria": "socks5://x"})
    with TestClient(app) as client:
        _setup_user(client)
        _add_item(client, app)
        db = app.state.db
        db.set_store_blocked(
            "amazon@secundaria", 1, NOW + timedelta(hours=1), "captcha", NOW
        )

        assert "en pausa" not in client.get("/").text

        db.set_store_blocked("amazon", 1, NOW + timedelta(hours=1), "captcha", NOW)
        assert "en pausa" in client.get("/").text


def test_tienda_con_una_ruta_con_error_muestra_el_error(tmp_path: Path) -> None:
    app = make_app(tmp_path, proxies={"secundaria": "socks5://x"})
    with TestClient(app) as client:
        _setup_user(client)
        _add_item(client, app)
        app.state.db.set_store_error("amazon@secundaria", "ficha irreconocible")

        assert "Amazon.es con error" in client.get("/").text


def test_alta_usa_la_ruta_libre_si_la_directa_esta_en_pausa(tmp_path: Path) -> None:
    url = "https://www.amazon.es/dp/B0LIBRE001"
    reader = FakeReader({url: [Snapshot("Producto", 1999, True, None)]})
    app = make_app(tmp_path, reader=reader, proxies={"secundaria": "socks5://x"})

    with TestClient(app) as client:
        _setup_user(client)
        app.state.db.set_store_blocked(
            "amazon", 1, NOW + timedelta(hours=1), "captcha", NOW
        )
        response = client.post("/items", data={"url": url}, follow_redirects=False)

        assert response.status_code == 303
        assert reader.calls == [("amazon", url, "secundaria")]
        assert reader.paced == [False]


def test_alta_lee_sin_esperar_el_hueco(tmp_path: Path) -> None:
    url = "https://www.amazon.es/dp/B0PACE0001"
    reader = FakeReader({url: [Snapshot("Producto", 1999, True, None)]})
    app = make_app(tmp_path, reader=reader)

    with TestClient(app) as client:
        _setup_user(client)
        response = client.post("/items", data={"url": url}, follow_redirects=False)

        assert response.status_code == 303
        assert reader.paced == [False]


def test_error_no_previsto_es_500_sin_traza(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)

    def broken() -> int:
        raise RuntimeError("fallo secreto")

    monkeypatch.setattr(app.state.db, "count_users", broken)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/login")

        assert response.status_code == 500
        assert response.text == "Error interno. Mira el registro del servidor."
        assert "fallo secreto" not in response.text
        assert "Traceback" not in response.text


# --- alias  ---------------------------------------------------------


def test_alta_guarda_alias_y_el_panel_lo_muestra_como_titulo(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/items",
            data={"url": "https://www.amazon.es/dp/B0ALIAS001", "alias": "  Mi corto  "},
            follow_redirects=False,
        )

        assert response.status_code == 303
        item = app.state.db.list_items()[0]
        assert item.alias == "Mi corto"

        panel = client.get("/prices").text
        assert '<span class="row__title">Mi corto</span>' in panel
        assert 'class="itemtop__name"' in panel
        assert item.title in panel


def test_panel_sin_alias_no_tiene_subtitulo(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        _add_item(client, app)

        panel = client.get("/prices").text

        assert 'class="itemtop__name"' not in panel


def test_ficha_guarda_y_borra_alias(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        item = _add_item(client, app)

        response = client.post(
            f"/items/{item.id}/settings",
            data={"alias": "Corto", "refresh_hours": "", "alert_below": "", "alert_above": ""},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert app.state.db.get_item(item.id).alias == "Corto"
        assert ">Corto</h1>" in client.get(f"/items/{item.id}").text

        vacio = client.post(
            f"/items/{item.id}/settings",
            data={"alias": "", "refresh_hours": "", "alert_below": "", "alert_above": ""},
            follow_redirects=False,
        )
        assert vacio.status_code == 303
        assert app.state.db.get_item(item.id).alias is None


def test_alias_de_mas_de_80_caracteres_da_error(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/items",
            data={"url": "https://www.amazon.es/dp/B0ALIAS002", "alias": "x" * 81},
        )

        assert response.status_code == 422
        assert "El alias admite 80 caracteres como máximo." in response.text
        assert app.state.db.list_items() == []


def test_alta_repetida_muestra_el_alias(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        client.post(
            "/items",
            data={"url": "https://www.amazon.es/dp/B0DUPALIAS", "alias": "Mi corto"},
            follow_redirects=False,
        )

        repetido = client.post(
            "/items",
            data={"url": "https://www.amazon.es/dp/B0DUPALIAS?tag=x"},
            follow_redirects=False,
        )

        assert repetido.status_code == 422
        assert "«Mi corto»" in repetido.text


def test_alta_en_pausa_guarda_alias(tmp_path: Path) -> None:
    url = "https://www.amazon.es/dp/B0PAUSEAL1"
    reader = FakeReader({url: [Blocked("captcha")]})
    app = make_app(tmp_path, reader=reader)
    with TestClient(app) as client:
        _setup_user(client)
        fallo = client.post("/items", data={"url": url}, follow_redirects=False)
        assert fallo.status_code == 422

        segunda = client.post(
            "/items",
            data={
                "url": "https://www.amazon.es/dp/B0PAUSEAL2",
                "alias": "En pausa",
            },
            follow_redirects=False,
        )

        assert segunda.status_code == 303
        assert [item.alias for item in app.state.db.list_items()] == ["En pausa"]


def _seed_items_for_reorder(app):
    """Dos artículos de Amazon (el segundo arriba) y uno de PcComponentes."""
    db = app.state.db
    first = db.add_item("amazon", "https://amazon/1", "Alfa", None, NOW, NOW)
    second = db.add_item("amazon", "https://amazon/2", "Beta", None, NOW, NOW)
    other = db.add_item("pccomponentes", "https://pcc/1", "Gamma", None, NOW, NOW)
    return first, second, other


def test_reorder_items_guarda_y_la_pagina_siguiente_lo_ensena(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        first, second, _ = _seed_items_for_reorder(app)

        response = client.post(
            "/items/reorder",
            data={"store_id": "amazon", "ids": f"{first.id},{second.id}"},
        )

        assert response.status_code == 200
        assert response.json() == {"ok": True, "message": "Orden guardado"}
        page = client.get("/prices").text
        assert page.index("Alfa") < page.index("Beta")


def test_reorder_items_valida_ids_tienda_sesion_y_origen(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        first, second, other = _seed_items_for_reorder(app)
        url = "/items/reorder"

        malformado = client.post(url, data={"store_id": "amazon", "ids": "x"})
        assert malformado.status_code == 422
        assert malformado.json()["ok"] is False
        incompleto = client.post(url, data={"store_id": "amazon", "ids": str(first.id)})
        assert incompleto.status_code == 422
        ajeno = client.post(
            url, data={"store_id": "amazon", "ids": f"{first.id},{other.id}"}
        )
        assert ajeno.status_code == 422
        sin_tienda = client.post(url, data={"store_id": "nada", "ids": f"{first.id}"})
        assert sin_tienda.status_code == 404
        assert [i.id for i in app.state.db.list_items() if i.store_id == "amazon"] == [
            second.id,
            first.id,
        ]

        evil = client.post(
            url,
            data={"store_id": "amazon", "ids": f"{first.id},{second.id}"},
            headers={"Origin": "http://evil.example"},
        )
        assert evil.status_code == 403

        client.cookies.clear()
        anonimo = client.post(
            url,
            data={"store_id": "amazon", "ids": f"{first.id},{second.id}"},
            follow_redirects=False,
        )
        assert anonimo.status_code == 401
        assert anonimo.json()["ok"] is False


def test_panel_pinta_asa_y_datos_de_reorden(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        first, _, _ = _seed_items_for_reorder(app)

        page = client.get("/prices").text

        assert f'data-id="{first.id}"' in page
        assert 'class="grip js-only"' in page
        assert 'aria-label="Mover «Alfa»"' in page
        assert 'aria-describedby="grip-help"' in page
        assert 'id="grip-help"' in page
        assert 'data-reorder-url="/items/reorder"' in page
        assert 'data-reorder-store="amazon"' in page


def test_panel_respeta_position_aunque_haya_alerta_disparada(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        first, second, _ = _seed_items_for_reorder(app)
        app.state.db.reorder_items("amazon", [first.id, second.id])
        app.state.db.set_alert_fired(second.id, below=True)

        page = client.get("/prices").text

        assert page.index("Alfa") < page.index("Beta")


# cambio de contraseña del portal


NEW_PASSWORD = "nueva-clave-9"
CHANGE = {
    "current_password": PASSWORD,
    "new_password": NEW_PASSWORD,
    "new_password_repeat": NEW_PASSWORD,
}


def test_cambiar_password_cierra_todas_las_sesiones(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client, TestClient(app) as otro:
        _setup_user(client)
        otro.post("/login", data={"username": "ana", "password": PASSWORD})
        assert otro.get("/", follow_redirects=False).status_code == 200
        cookie_vieja = client.cookies.get(SESSION_COOKIE)

        response = client.post("/settings/password", data=CHANGE, follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert "Se han cerrado todas las sesiones" in client.get("/login").text
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"
        assert otro.get("/", follow_redirects=False).headers["location"] == "/login"
        client.cookies.set(SESSION_COOKIE, cookie_vieja)
        assert client.get("/settings", follow_redirects=False).headers["location"] == "/login"
        client.cookies.clear()

        vieja = client.post(
            "/login", data={"username": "ana", "password": PASSWORD}, follow_redirects=False
        )
        assert vieja.status_code == 401
        nueva = client.post(
            "/login", data={"username": "ana", "password": NEW_PASSWORD}, follow_redirects=False
        )
        assert nueva.status_code == 303
        assert client.get("/", follow_redirects=False).status_code == 200


def test_cambiar_password_con_errores_no_cierra_la_sesion(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/settings/password",
            data={**CHANGE, "current_password": "mal", "new_password_repeat": "otra"},
            follow_redirects=False,
        )

        assert response.status_code == 422
        assert "La contraseña actual no es correcta." in response.text
        assert "Las contraseñas no coinciden." in response.text
        assert client.get("/", follow_redirects=False).status_code == 200
        assert app.state.db.get_user_by_name("ana").session_epoch == 0


# --- portal Tinta: novedades, ficha, vistos y precios ----------------------


def _new_search(db, source_id: str = "wallapop", text: str = "tintin"):
    return db.add_search(
        source_id,
        text,
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
        next_check_at=NOW,
        now=NOW,
    )


def _new_result(db, search_id: int, listing_id: str, *, title: str = "Anuncio", first_seen_at: datetime = NOW, image_url: str | None = None, **extra):
    listing = Listing(
        listing_id,
        title,
        f"https://es.wallapop.com/item/{listing_id}",
        1000,
        image_url,
        "vendedor",
        False,
        None,
        None,
        None,
    )
    values = {
        "first_seen_at": first_seen_at,
        "in_baseline": False,
        "relist_of": None,
        "reappeared": False,
        "filtered": False,
    }
    values.update(extra)
    return db.add_search_result(search_id, listing, **values)


def test_novedades_pinta_recientes_contables_por_dia_y_filtra_tienda(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        wallapop = _new_search(db, "wallapop", "tintin")
        todo = _new_search(db, "todocoleccion", "asterix")
        reciente = _new_result(db, wallapop.id, "1", title="Reloj reciente", first_seen_at=NOW)
        _new_result(db, wallapop.id, "2", title="De ayer", first_seen_at=NOW - timedelta(days=1))
        _new_result(db, wallapop.id, "3", title="De la base", in_baseline=True)
        _new_result(db, wallapop.id, "4", title="Descartado", filtered=True)
        otra = _new_result(db, todo.id, "5", title="Cómic de otra tienda", first_seen_at=NOW)

        page = client.get("/")
        assert page.status_code == 200
        assert "Hoy · 30 sep" in page.text
        assert "Ayer · 29 sep" in page.text
        assert "Reloj reciente" in page.text
        assert "Cómic de otra tienda" in page.text
        assert "De la base" not in page.text
        assert "Descartado" not in page.text
        assert f'/?ad={reciente.id}' in page.text
        assert f'/?store=wallapop&ad={reciente.id}' not in page.text

        filtrada = client.get("/?store=wallapop")
        assert "Reloj reciente" in filtrada.text
        assert "Cómic de otra tienda" not in filtrada.text
        assert f'/?store=wallapop&amp;ad={reciente.id}' in filtrada.text

        ignorado = client.get("/?store=nada")
        assert "Reloj reciente" in ignorado.text
        assert "Cómic de otra tienda" in ignorado.text
        assert otra.id


def test_abrir_novedades_o_busqueda_sin_ad_no_marca_vistos(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        result = _new_result(db, search.id, "1")

        home = client.get("/")
        search_page = client.get(f"/searches/{search.id}")
        assert home.status_code == 200
        assert search_page.status_code == 200
        assert home.headers["cache-control"] == "no-store"
        assert search_page.headers["cache-control"] == "no-store"
        assert db.get_search_result(result.id).seen_at is None


def test_ad_en_url_y_fragmento_marcan_solo_ese_anuncio(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        first = _new_result(db, search.id, "1", title="Primero")
        second = _new_result(db, search.id, "2", title="Segundo")

        assert client.get(f"/?ad={first.id}").status_code == 200
        assert db.get_search_result(first.id).seen_at == NOW
        assert db.get_search_result(second.id).seen_at is None

        fragment = client.get(f"/ads/{second.id}?from=home")
        assert fragment.status_code == 200
        assert fragment.headers["cache-control"] == "no-store"
        assert "Segundo" in fragment.text
        assert "<html" not in fragment.text
        assert db.get_search_result(second.id).seen_at == NOW

        missing = client.get("/ads/99999")
        assert missing.status_code == 404
        assert "text/plain" in missing.headers["content-type"]
        bad = client.get("/ads/abc")
        assert bad.status_code == 404
        assert "text/plain" in bad.headers["content-type"]

        client.cookies.clear()
        anonymous = client.get(f"/ads/{first.id}")
        assert anonymous.status_code == 401
        assert "text/plain" in anonymous.headers["content-type"]


def test_abrir_un_anuncio_ya_lo_descuenta_del_menu(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        ads = [_new_result(db, search.id, str(n)) for n in range(1, 4)]

        def menu_count(page: str) -> int:
            found = re.search(rf'data-unseen-search="{search.id}"[^>]*>(\d+)<', page)
            assert found is not None
            return int(found.group(1))

        assert menu_count(client.get("/").text) == 3
        assert menu_count(client.get(f"/?ad={ads[0].id}").text) == 2
        assert menu_count(client.get(f"/searches/{search.id}?ad={ads[1].id}").text) == 1


def test_ids_fuera_de_rango_no_rompen_el_portal(tmp_path: Path) -> None:
    huge = "9" * 30
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _new_search(app.state.db)

        assert client.get(f"/?ad={huge}").status_code == 200
        assert client.get(f"/searches/{search.id}?ad={huge}").status_code == 200
        for path in (f"/ads/{huge}", f"/searches/{huge}", f"/items/{huge}"):
            assert client.get(path).status_code == 404
        for data in ({"max_id": huge}, {"max_id": "1", "search_id": huge}):
            assert client.post("/seen", data=data).status_code == 422


def test_marcar_visto_rechaza_una_tienda_desconocida(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        result = _new_result(app.state.db, _new_search(app.state.db).id, "1")

        response = client.post(
            "/seen", data={"max_id": str(result.id), "source_id": "wallapop&ad=2"}
        )

        assert response.status_code == 422
        assert app.state.db.get_search_result(result.id).seen_at is None


def test_ad_de_otra_busqueda_se_ignora_y_no_se_marca(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        first = _new_search(db, text="tintin")
        second = _new_search(db, text="asterix")
        own = _new_result(db, first.id, "1", title="Propio")
        foreign = _new_result(db, second.id, "2", title="Ajeno")

        page = client.get(f"/searches/{first.id}?ad={foreign.id}")
        assert page.status_code == 200
        assert "Ajeno" not in page.text
        assert db.get_search_result(foreign.id).seen_at is None
        assert db.get_search_result(own.id).seen_at is None

        marked = client.get(f"/searches/{first.id}?ad={own.id}")
        assert marked.status_code == 200
        assert db.get_search_result(own.id).seen_at == NOW
        assert db.get_search_result(foreign.id).seen_at is None
        assert 'class="app  open"' in marked.text or 'class="app open"' in marked.text


def test_post_seen_respeta_tope_busqueda_tienda_y_origen(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        first = _new_search(db, "wallapop", "uno")
        second = _new_search(db, "todocoleccion", "dos")
        older = _new_result(db, first.id, "1")
        newer = _new_result(db, first.id, "2")
        after = _new_result(db, first.id, "3")
        other = _new_result(db, second.id, "4")

        response = client.post(
            "/seen",
            data={"max_id": str(newer.id)},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert db.get_search_result(older.id).seen_at == NOW
        assert db.get_search_result(newer.id).seen_at == NOW
        assert db.get_search_result(after.id).seen_at is None
        assert db.get_search_result(other.id).seen_at is None
        assert "Marcado como visto." in client.get("/").text

        first_new = _new_result(db, first.id, "5")
        second_new = _new_result(db, second.id, "6")
        by_search = client.post(
            "/seen",
            data={"max_id": str(second_new.id), "search_id": str(first.id)},
            follow_redirects=False,
        )
        assert by_search.headers["location"] == f"/searches/{first.id}"
        assert db.get_search_result(first_new.id).seen_at == NOW
        assert db.get_search_result(second_new.id).seen_at is None

        first_src = _new_result(db, first.id, "7")
        second_src = _new_result(db, second.id, "8")
        by_source = client.post(
            "/seen",
            data={"max_id": str(second_src.id), "source_id": "todocoleccion"},
            follow_redirects=False,
        )
        assert by_source.headers["location"] == "/?store=todocoleccion"
        assert db.get_search_result(first_src.id).seen_at is None
        assert db.get_search_result(second_src.id).seen_at == NOW

        invalid = client.post("/seen", data={"max_id": "abc"})
        assert invalid.status_code == 422
        assert "text/plain" in invalid.headers["content-type"]

        evil_target = _new_result(db, first.id, "9")
        evil = client.post(
            "/seen",
            data={"max_id": str(evil_target.id)},
            headers={"Origin": "http://evil.example"},
        )
        assert evil.status_code == 403
        assert db.get_search_result(evil_target.id).seen_at is None


def test_post_seen_ads_marca_solo_los_ids_y_respeta_anteriores(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        first = _new_result(db, search.id, "1")
        second = _new_result(db, search.id, "2")
        third = _new_result(db, search.id, "3")
        earlier = NOW - timedelta(days=2)
        db.mark_result_seen(first.id, earlier)

        response = client.post("/seen/ads", data={"ids": f"{first.id}, {second.id}"})

        assert response.status_code == 204
        assert response.content == b""
        assert db.get_search_result(first.id).seen_at == earlier
        assert db.get_search_result(second.id).seen_at == NOW
        assert db.get_search_result(third.id).seen_at is None


def test_post_seen_ads_valida_sesion_origen_formato_y_limite(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        result = _new_result(db, search.id, "1")

        for raw in ("", "abc", "9" * 30, "-1", "1,,2"):
            bad = client.post("/seen/ads", data={"ids": raw})
            assert bad.status_code == 422
            assert "text/plain" in bad.headers["content-type"]
            assert db.get_search_result(result.id).seen_at is None

        too_many = ",".join(str(n) for n in range(1, 502))
        bad_many = client.post("/seen/ads", data={"ids": too_many})
        assert bad_many.status_code == 422
        assert "text/plain" in bad_many.headers["content-type"]
        assert db.get_search_result(result.id).seen_at is None

        ok_many = client.post(
            "/seen/ads", data={"ids": ",".join(str(n) for n in range(1000, 1500))}
        )
        assert ok_many.status_code == 204

        evil = client.post(
            "/seen/ads",
            data={"ids": str(result.id)},
            headers={"Origin": "http://evil.example"},
        )
        assert evil.status_code == 403
        assert db.get_search_result(result.id).seen_at is None

        client.cookies.clear()
        anonymous = client.post("/seen/ads", data={"ids": str(result.id)})
        assert anonymous.status_code == 401
        assert "text/plain" in anonymous.headers["content-type"]
        assert db.get_search_result(result.id).seen_at is None


def test_post_seen_redirige_a_busqueda_y_tienda(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        first = _new_search(db, "wallapop", "uno")
        result = _new_result(db, first.id, "1")

        by_search = client.post(
            "/seen",
            data={"max_id": str(result.id), "search_id": str(first.id)},
            follow_redirects=False,
        )
        assert by_search.headers["location"] == f"/searches/{first.id}"

        second = _new_result(db, first.id, "2")
        by_store = client.post(
            "/seen",
            data={"max_id": str(second.id), "source_id": "wallapop"},
            follow_redirects=False,
        )
        assert by_store.headers["location"] == "/?store=wallapop"


def test_menu_cuenta_todos_los_sin_ver_y_oculta_los_numeros_a_cero(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        first = _new_result(db, search.id, "1", first_seen_at=NOW - timedelta(days=30))
        second = _new_result(db, search.id, "2", first_seen_at=NOW - timedelta(hours=1))

        page = client.get("/").text
        assert re.search(r'data-unseen-total[^>]*>2</span>', page) is not None
        assert re.search(
            rf'data-unseen-search="{search.id}"[^>]*>2</span>', page
        ) is not None
        assert 'title="Anuncios sin ver"' in page
        assert "data-fresh" not in page
        assert "data-unseen>2</span>" in page

        db.mark_results_seen([first.id, second.id], NOW)
        seen_page = client.get("/").text
        assert re.search(r'data-unseen-total[^>]*\bhidden\b[^>]*>0</span>', seen_page) is not None
        assert re.search(
            rf'data-unseen-search="{search.id}"[^>]*\bhidden\b[^>]*>0</span>', seen_page
        ) is not None


def test_precios_elige_disparado_o_primero_y_sin_articulos_responde_200(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        vacia = client.get("/prices")
        assert vacia.status_code == 200
        assert 'id="pane"' not in vacia.text

        db = app.state.db
        first = db.add_item("amazon", "https://amazon/1", "Alfa", None, NOW, NOW)
        second = db.add_item("amazon", "https://amazon/2", "Beta", None, NOW, NOW)

        por_orden = client.get("/prices").text
        assert ">Beta</h1>" in por_orden
        assert 'class="app' in por_orden and " open" not in por_orden.split('id="pane"')[0].split("<main")[0]

        item_page = client.get(f"/items/{first.id}").text
        assert ">Alfa</h1>" in item_page
        assert re.search(r'class="app[^"]*\bopen\b', item_page) is not None

        db.update_item_settings(first.id, None, 1000, None, False, None)
        db.set_alert_fired(first.id, below=True)
        disparado = client.get("/prices").text
        assert ">Alfa</h1>" in disparado
        assert "Por debajo de tu aviso de" in disparado
        assert second.id


def test_searches_new_no_se_confunde_y_alta_mala_da_422_alli(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        page = client.get("/searches/new")
        assert page.status_code == 200
        assert "Nueva búsqueda" in page.text
        assert 'id="f-source"' in page.text

        ok = client.post(
            "/searches",
            data={"source_id": "wallapop", "query_text": "tintin"},
            follow_redirects=False,
        )
        assert ok.status_code == 303
        search = app.state.db.list_searches()[0]
        assert ok.headers["location"] == f"/searches/{search.id}"

        bad = client.post(
            "/searches",
            data={"source_id": "todocoleccion", "query_text": "   ", "min_price": "10"},
        )
        assert bad.status_code == 422
        assert "Escribe qué quieres buscar." in bad.text
        assert 'value="todocoleccion" selected' in bad.text
        assert 'value="10"' in bad.text


def test_back_de_vigilar_y_bloquear_no_sale_del_portal(tmp_path: Path) -> None:
    url_one = "https://es.wallapop.com/item/cosa-abc123"
    url_two = "https://es.wallapop.com/item/cosa-def456"
    reader = FakeReader(
        {
            url_one: [Snapshot("Cosa", 1999, True, None)],
            url_two: [Snapshot("Otra", 1999, True, None)],
        }
    )
    app = make_app(tmp_path, reader=reader)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        first = db.add_search_result(
            search.id,
            Listing("1", "Cosa", url_one, 1999, None, "pepe", False, None, None, None),
            first_seen_at=NOW,
            in_baseline=False,
            relist_of=None,
            reappeared=False,
            filtered=False,
        )
        second = db.add_search_result(
            search.id,
            Listing("2", "Otra", url_two, 1999, None, "luis", False, None, None, None),
            first_seen_at=NOW,
            in_baseline=False,
            relist_of=None,
            reappeared=False,
            filtered=False,
        )
        assert first.id != second.id

        home = client.post(
            f"/searches/{search.id}/results/{first.id}/watch",
            data={"back": "home"},
            follow_redirects=False,
        )
        assert home.headers["location"] == f"/?ad={first.id}"

        weird = client.post(
            f"/searches/{search.id}/results/{second.id}/watch",
            data={"back": "https://evil.example"},
            follow_redirects=False,
        )
        assert weird.headers["location"] == f"/searches/{search.id}?ad={second.id}"

        blocked_home = client.post(
            f"/searches/{search.id}/results/{first.id}/block-seller",
            data={"scope": "search", "back": "home"},
            follow_redirects=False,
        )
        assert blocked_home.headers["location"] == "/"

        blocked_other = client.post(
            f"/searches/{search.id}/results/{second.id}/block-seller",
            data={"scope": "search", "back": "https://evil.example"},
            follow_redirects=False,
        )
        assert blocked_other.headers["location"] == f"/searches/{search.id}"


def _img_tags(html: str, css_class: str) -> list[str]:
    return [
        tag
        for tag in re.findall(r"<img\b[^>]*>", html)
        if css_class in tag
    ]


def test_ficha_anuncio_lleva_foto_ampliable_y_fila_no(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        photo = (
            "https://cdn.wallapop.com/images/10420/lp/6m/__/i69.jpg"
            "?pictureSize=W640"
        )
        result = _new_result(
            db, search.id, "1", title="Con foto", image_url=photo
        )

        fragment = client.get(f"/ads/{result.id}?from=home").text
        pane = _img_tags(fragment, "pane__photo")
        assert len(pane) == 1
        assert "data-zoom" in pane[0]
        assert (
            'data-large="https://cdn.wallapop.com/images/10420/lp/6m/__/'
            'i69.jpg?pictureSize=W1024"'
        ) in pane[0]

        home = client.get("/").text
        rows = _img_tags(home, "row__photo")
        assert rows
        assert all("data-zoom" not in tag for tag in rows)


def test_ficha_articulo_lleva_foto_ampliable_y_fila_no(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        photo = (
            "https://m.media-amazon.com/images/I/41B._AC_SY300_QL70_ML2_.jpg"
        )
        item = db.add_item(
            "amazon", "https://amazon/1", "Alfa", photo, NOW, NOW
        )

        detail = client.get(f"/items/{item.id}").text
        pane = _img_tags(detail, "itemtop__photo")
        assert len(pane) == 1
        assert "data-zoom" in pane[0]
        assert (
            'data-large="https://m.media-amazon.com/images/I/41B.jpg"'
        ) in pane[0]

        panel = client.get("/prices").text
        rows = _img_tags(panel, "row__photo")
        assert rows
        assert all("data-zoom" not in tag for tag in rows)


def test_foto_sin_version_grande_lleva_zoom_sin_data_large(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _new_search(db)
        result = _new_result(
            db,
            search.id,
            "1",
            title="Sin grande",
            image_url="https://example.com/foto.jpg",
        )
        fragment = client.get(f"/ads/{result.id}?from=home").text
        pane = _img_tags(fragment, "pane__photo")
        assert len(pane) == 1
        assert "data-zoom" in pane[0]
        assert "data-large" not in pane[0]

        item = db.add_item(
            "amazon",
            "https://amazon/2",
            "Beta",
            "https://example.com/foto.jpg",
            NOW,
            NOW,
        )
        detail = client.get(f"/items/{item.id}").text
        item_pane = _img_tags(detail, "itemtop__photo")
        assert len(item_pane) == 1
        assert "data-zoom" in item_pane[0]
        assert "data-large" not in item_pane[0]


# --- revisión previa, paquete D -------------------------------------------


def test_setup_usa_create_first_user(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)
    db = app.state.db
    calls: list[tuple] = []
    original = db.create_first_user

    def spy(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    def prohibido(*args, **kwargs):
        raise AssertionError("setup no debe usar create_user")

    monkeypatch.setattr(db, "create_first_user", spy)
    monkeypatch.setattr(db, "create_user", prohibido)
    with TestClient(app) as client:
        response = client.post("/setup", data=SETUP, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert len(calls) == 1
        assert db.count_users() == 1


def test_setup_si_pierde_la_carrera_va_a_login(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)
    db = app.state.db

    def carrera(*args, **kwargs):
        raise DuplicateUser("ya existe")

    monkeypatch.setattr(db, "create_first_user", carrera)
    with TestClient(app) as client:
        response = client.post("/setup", data=SETUP, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert db.count_users() == 0


def test_login_frena_tras_cinco_fallos_con_429_y_retry_after(
    tmp_path: Path, monkeypatch
) -> None:
    reloj = FakeClock()
    app = make_app(tmp_path, clock=reloj)
    llamadas: list[str] = []

    def falso(password_hash: str, password: str) -> bool:
        llamadas.append(password)
        return password == PASSWORD

    monkeypatch.setattr("rastro.web.routes.verify_password", falso)
    with TestClient(app) as client:
        _setup_user(client)
        client.post("/logout", follow_redirects=False)

        for _ in range(6):
            malo = client.post(
                "/login",
                data={"username": "ana", "password": "mal"},
                follow_redirects=False,
            )
            assert malo.status_code == 401
        assert len(llamadas) == 6

        frenado = client.post(
            "/login",
            data={"username": " ana ", "password": PASSWORD},
            follow_redirects=False,
        )
        assert frenado.status_code == 429
        assert frenado.headers["retry-after"] == "30"
        assert "30" in frenado.text
        assert "Espera" in frenado.text
        assert "value=\"ana\"" in frenado.text
        assert len(llamadas) == 6

        reloj.now = NOW + timedelta(seconds=30)
        otro_fallo = client.post(
            "/login",
            data={"username": "ana", "password": "mal"},
            follow_redirects=False,
        )
        assert otro_fallo.status_code == 401
        assert len(llamadas) == 7
        segundo = client.post(
            "/login",
            data={"username": "ana", "password": PASSWORD},
            follow_redirects=False,
        )
        assert segundo.status_code == 429
        assert segundo.headers["retry-after"] == "60"

        reloj.now += timedelta(seconds=60)
        bueno = client.post(
            "/login",
            data={"username": "ana", "password": PASSWORD},
            follow_redirects=False,
        )
        assert bueno.status_code == 303
        client.post("/logout", follow_redirects=False)
        for _ in range(5):
            assert (
                client.post(
                    "/login",
                    data={"username": "ana", "password": "mal"},
                    follow_redirects=False,
                ).status_code
                == 401
            )
        assert app.state.login_limiter.wait_seconds("testclient") == 0


def test_docs_redoc_y_openapi_desactivados(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        for ruta in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(ruta, follow_redirects=False).status_code == 404


def test_logout_con_sesion_cierra_todas_las_sesiones(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client, TestClient(app) as otro:
        _setup_user(client)
        otro.post("/login", data={"username": "ana", "password": PASSWORD})
        epoch = app.state.db.get_user_by_name("ana").session_epoch

        response = client.post("/logout", follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert app.state.db.get_user_by_name("ana").session_epoch == epoch + 1
        assert otro.get("/", follow_redirects=False).headers["location"] == "/login"


def test_logout_sin_sesion_no_cierra_sesiones(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client, TestClient(app) as anonimo:
        _setup_user(client)
        response = anonimo.post("/logout", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert app.state.db.get_user_by_name("ana").session_epoch == 0


def test_cookies_secure_solo_si_la_peticion_es_https(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="https://testserver") as client:
        alta = client.post("/setup", data=SETUP, follow_redirects=False)
        sesion = [
            c for c in alta.headers.get_list("set-cookie")
            if c.startswith(f"{SESSION_COOKIE}=")
        ]
        assert sesion and "secure" in sesion[0].lower()
        aviso = client.post(
            "/settings/checks",
            data={"default_refresh_hours": "24"},
            follow_redirects=False,
        )
        flash = [
            c for c in aviso.headers.get_list("set-cookie")
            if c.startswith("rastro_flash=")
        ]
        assert flash and "secure" in flash[0].lower()

    http_dir = tmp_path / "http"
    http_dir.mkdir()
    app_http = make_app(http_dir)
    with TestClient(app_http) as client:
        alta = client.post("/setup", data=SETUP, follow_redirects=False)
        sesion = [
            c for c in alta.headers.get_list("set-cookie")
            if c.startswith(f"{SESSION_COOKIE}=")
        ]
        assert sesion and "secure" not in sesion[0].lower()


def test_enlaces_de_tienda_no_http_salen_como_almohadilla(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        db.add_item("amazon", "javascript:alert(1)", "Malo", None, NOW, NOW)
        search = _new_search(db, "wallapop", "tintin")
        listing = Listing(
            "1", "Malo", "javascript:alert(2)", 1000, None, "vendedor",
            False, None, None, None,
        )
        db.add_search_result(
            search.id,
            listing,
            first_seen_at=NOW,
            in_baseline=False,
            relist_of=None,
            reappeared=False,
            filtered=False,
        )

        for ruta in ("/prices", "/"):
            page = client.get(ruta).text
            assert 'href="javascript:' not in page
            assert 'href="#"' in page
