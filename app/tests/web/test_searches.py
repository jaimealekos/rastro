"""Pruebas del portal de búsquedas."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rastro.config import Config
from rastro.ebay_auth import SETTING_EBAY_APP_ID, SETTING_EBAY_CERT_ID
from rastro.egress import DIRECT
from rastro.fetcher import AuthMissing, NetworkError
from rastro.searches.base import Listing, SearchPage
from rastro.stores.base import ParseError, Snapshot
from rastro.web import create_app

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
PASSWORD = "12345678"
SETUP = {"username": "ana", "password": PASSWORD, "password_repeat": PASSWORD}
LATER = NOW + timedelta(hours=24)


class FakeClock:
    """Reloj fijo para las pruebas."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeSearchReader:
    """Lector falso de búsquedas: páginas programadas y fichas de precio por url."""

    def __init__(self, pages=None, results=None) -> None:
        self.pages = list(pages or [])
        self.results = {url: list(values) for url, values in (results or {}).items()}
        self.search_calls: list[tuple] = []
        self.read_calls: list[tuple] = []

    def search(self, source, query, cursor, route: str = DIRECT, *, paced: bool = True):
        self.search_calls.append((source.id, query.text, cursor, route, paced))
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True) -> Snapshot:
        self.read_calls.append((store.id, url, route, paced))
        result = self.results[url].pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def wait_time(self, store_id: str, route: str) -> float:
        return 0.0


def make_app(tmp_path: Path, *, reader: FakeSearchReader | None = None):
    """App de pruebas sin monitor de fondo."""
    config = Config(data_dir=tmp_path, mode="mock")
    kwargs: dict[str, object] = {"start_monitor": False, "clock": FakeClock()}
    if reader is not None:
        kwargs["reader"] = reader
    return create_app(config, **kwargs)


def _setup_user(client: TestClient) -> None:
    client.post("/setup", data=SETUP, follow_redirects=False)


def _add_search(db, source_id: str = "wallapop", text: str = "tintin"):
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


def _add_result(db, search_id: int, listing: Listing, **extra):
    values = {
        "first_seen_at": NOW,
        "in_baseline": False,
        "relist_of": None,
        "reappeared": False,
        "filtered": False,
    }
    values.update(extra)
    return db.add_search_result(search_id, listing, **values)


def test_alta_guarda_el_texto_exacto_y_valida_duplicado_y_precio(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        alta = {
            "source_id": "todocoleccion",
            "query_text": '"tintin"',
            "min_price": "10",
            "max_price": "50",
            "category": "",
            "excluded_words": "",
            "refresh_hours": "",
        }
        ok = client.post("/searches", data=alta, follow_redirects=False)
        assert ok.status_code == 303
        searches = app.state.db.list_searches()
        assert len(searches) == 1
        assert searches[0].query_text == '"tintin"'
        assert searches[0].min_price_cents == 1000
        assert searches[0].max_price_cents == 5000

        duplicada = client.post("/searches", data=alta, follow_redirects=False)
        assert duplicada.status_code == 422
        assert "Esa búsqueda ya existe" in duplicada.text

        incoherente = client.post(
            "/searches",
            data={**alta, "query_text": "otra", "min_price": "30", "max_price": "20"},
            follow_redirects=False,
        )
        assert incoherente.status_code == 422
        assert "El precio mínimo es mayor que el máximo: baja el mínimo o sube el máximo." in incoherente.text

        vacia = client.post(
            "/searches", data={**alta, "query_text": "   "}, follow_redirects=False
        )
        assert vacia.status_code == 422
        assert "Escribe qué quieres buscar." in vacia.text
        assert len(app.state.db.list_searches()) == 1


def test_probar_pinta_resultados_sin_guardar(tmp_path: Path) -> None:
    page = SearchPage(
        listings=(
            Listing("1", "Barato", "https://es.wallapop.com/item/a", 1000, None, "v", False, None, None, None),
            Listing("2", "Caro", "https://es.wallapop.com/item/b", 9000, None, "v", False, None, None, None),
        ),
        next_cursor=None,
        no_results=False,
    )
    reader = FakeSearchReader(pages=[page])
    app = make_app(tmp_path, reader=reader)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/searches/preview",
            data={
                "source_id": "wallapop",
                "query_text": "tintin",
                "min_price": "10",
                "max_price": "50",
            },
            follow_redirects=False,
        )

        assert response.status_code == 200
        assert "Vista previa" in response.text
        assert "Barato" in response.text
        assert "Caro" in response.text
        assert 'class="row result--dropped"' in response.text
        assert app.state.db.list_searches() == []
        assert reader.search_calls == [("wallapop", "tintin", None, DIRECT, False)]


def test_lista_muestra_badge_y_estados(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db, "todocoleccion", "tintin")
        _add_result(
            db,
            search.id,
            Listing("1", "Un lote", "https://www.todocoleccion.net/x~x1", 1000, None, None, False, None, None, 1),
        )
        _add_search(db, "ebay", "coche")

        response = client.get("/searches")

        assert response.status_code == 200
        assert "1 sin ver" in response.text
        assert "Sin configurar" in response.text
        assert "Punto de partida pendiente" in response.text


def test_lista_agrupa_por_tienda_en_orden_del_registro(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        _add_search(db, "wallapop", "reloj")
        _add_search(db, "todocoleccion", "tintin")
        _add_search(db, "todocoleccion", "asterix")

        text = client.get("/searches").text

        assert text.count('<section class="store"') == 2
        assert 'aria-labelledby="search-store-todocoleccion"' in text
        assert '<h2 id="search-store-todocoleccion">todocoleccion</h2>' in text
        assert '<h2 id="search-store-wallapop">Wallapop</h2>' in text
        assert '<span class="store__count num">2</span>' in text
        assert '<span class="store__count num">1</span>' in text
        assert text.index("search-store-todocoleccion") < text.index("search-store-wallapop")
        assert "search-store-ebay" not in text
        assert "Todavía no vigilas ninguna búsqueda" not in text


def test_lista_muestra_insignia_de_pausa_de_la_tienda(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        _add_search(db, "wallapop", "reloj")
        _add_search(db, "todocoleccion", "tintin")
        db.set_store_blocked("wallapop", 1, NOW + timedelta(hours=1), "captcha", NOW)

        text = client.get("/searches").text

        wallapop = text[text.index('id="search-store-wallapop"') :]
        todocoleccion = text[
            text.index('id="search-store-todocoleccion"') : text.index('id="search-store-wallapop"')
        ]
        assert "badge--warn" in wallapop.split("</header>")[0]
        assert "badge--warn" not in todocoleccion.split("</header>")[0]


def test_lista_muestra_insignia_de_error_de_la_tienda(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        _add_search(db, "wallapop", "reloj")
        _add_search(db, "todocoleccion", "tintin")
        db.set_store_error("wallapop", "fallo de red")

        text = client.get("/searches").text

        wallapop = text[text.index('id="search-store-wallapop"') :]
        todocoleccion = text[
            text.index('id="search-store-todocoleccion"') : text.index('id="search-store-wallapop"')
        ]
        assert "badge--danger" in wallapop.split("</header>")[0]
        assert "badge--danger" not in todocoleccion.split("</header>")[0]


def test_sin_busquedas_muestra_la_pagina_vacia(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        text = client.get("/searches").text

        assert 'class="store"' not in text
        assert "Todavía no vigilas ninguna búsqueda" in text


def test_detalle_marca_nuevo_resubido_reaparece_sin_darlos_por_vistos(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db, "wallapop", "tintin")
        db.record_search_pass(
            search.id,
            checked_at=NOW,
            next_check_at=LATER,
            had_results=True,
            empty_streak=0,
            empty_alert_sent=False,
            baseline_at=NOW,
            baseline_max_numeric_id=None,
        )
        _add_result(
            db,
            search.id,
            Listing("1", "Base", "https://es.wallapop.com/item/base", 1000, None, "v", False, None, None, None),
            in_baseline=True,
        )
        nuevo = _add_result(
            db,
            search.id,
            Listing("2", "Reloj recién llegado", "https://es.wallapop.com/item/nuevo", 1000, None, "v", False, None, None, None),
        )
        _add_result(
            db,
            search.id,
            Listing("3", "Reloj reanunciado", "https://es.wallapop.com/item/resubido", 1000, None, "v", False, None, None, None),
            relist_of=nuevo.id,
        )
        _add_result(
            db,
            search.id,
            Listing("4", "Reloj vuelto a publicar", "https://es.wallapop.com/item/viejo", 1000, None, "v", False, None, None, None),
            reappeared=True,
        )
        assert db.count_unseen_by_search().get(search.id, 0) == 3

        response = client.get(f"/searches/{search.id}")

        assert response.status_code == 200
        assert 'class="row new"' in response.text
        assert "Resubido" in response.text
        assert "Reaparece" in response.text
        assert "Ya estaba" in response.text
        assert db.count_unseen_by_search().get(search.id, 0) == 3


def test_vigilar_precio_crea_el_articulo_y_no_duplica(tmp_path: Path) -> None:
    url = "https://es.wallapop.com/item/cosa-abc123"
    reader = FakeSearchReader(results={url: [Snapshot("Cosa", 1999, True, None)]})
    app = make_app(tmp_path, reader=reader)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        result = _add_result(
            db,
            search.id,
            Listing("7", "Cosa", url, 1999, None, "v", False, None, None, None),
        )

        first = client.post(
            f"/searches/{search.id}/results/{result.id}/watch", follow_redirects=False
        )
        assert first.status_code == 303
        items = db.list_items()
        assert len(items) == 1
        assert items[0].url == url
        assert len(db.readings(items[0].id)) == 1

        again = client.post(
            f"/searches/{search.id}/results/{result.id}/watch", follow_redirects=False
        )
        assert again.status_code == 303
        assert len(db.list_items()) == 1
        assert len(reader.read_calls) == 1


def test_bloquear_vendedor_en_dos_ambitos_y_quitar(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        result = _add_result(
            db,
            search.id,
            Listing("7", "Cosa", "https://es.wallapop.com/item/x", 1000, None, "pepe", False, None, None, None),
        )

        en_busqueda = client.post(
            f"/searches/{search.id}/results/{result.id}/block-seller",
            data={"scope": "search"},
            follow_redirects=False,
        )
        assert en_busqueda.status_code == 303
        assert db.is_seller_blocked("wallapop", "pepe", search.id)

        en_tienda = client.post(
            f"/searches/{search.id}/results/{result.id}/block-seller",
            data={"scope": "store"},
            follow_redirects=False,
        )
        assert en_tienda.status_code == 303
        assert db.is_seller_blocked("wallapop", "pepe", None)

        page = client.get("/settings")
        assert "pepe" in page.text

        blocked = db.list_blocked_sellers()
        assert len(blocked) == 2
        removed = client.post(
            f"/settings/blocked-sellers/{blocked[0].id}/delete", follow_redirects=False
        )
        assert removed.status_code == 303
        assert len(db.list_blocked_sellers()) == 1


def test_ajustes_de_busquedas_viejos_son_404_y_ebay_no_muestra_el_cert(
    tmp_path: Path,
) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db

        viejo = client.post(
            "/settings/searches",
            data={"search_notify_mode": "daily"},
            follow_redirects=False,
        )
        assert viejo.status_code == 404

        client.post(
            "/settings/ebay",
            data={"ebay_app_id": "APP-ID", "ebay_cert_id": "CERT-SECRETO"},
            follow_redirects=False,
        )
        assert db.get_setting(SETTING_EBAY_APP_ID) == "APP-ID"
        assert db.get_setting(SETTING_EBAY_CERT_ID) == "CERT-SECRETO"

        page = client.get("/settings")
        assert "CERT-SECRETO" not in page.text
        assert "APP-ID" in page.text
        assert "Configurado" in page.text


def test_ajustes_muestran_notificaciones_y_no_las_secciones_viejas(
    tmp_path: Path,
) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        page = client.get("/settings")

        assert page.status_code == 200
        assert "h-notificaciones" in page.text
        assert 'data-notificaciones="menu"' in page.text
        assert 'action="/settings/mail"' not in page.text
        assert 'action="/settings/searches"' not in page.text
        assert "h-mail" not in page.text
        assert "h-searches" not in page.text

        for path in ("/settings/mail", "/settings/test-email", "/settings/searches"):
            assert client.post(path, follow_redirects=False).status_code == 404


def test_navegacion_precios_y_busquedas_con_aria_current(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        panel = client.get("/")
        assert ">Precios</a>" in panel.text
        assert 'href="/searches"' in panel.text
        assert 'href="/" aria-current="page"' in panel.text

        searches = client.get("/searches")
        assert 'href="/searches" aria-current="page"' in searches.text


def test_cert_id_vacio_conserva_el_guardado(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db

        client.post(
            "/settings/ebay",
            data={"ebay_app_id": "APP", "ebay_cert_id": "SECRETO"},
            follow_redirects=False,
        )
        client.post(
            "/settings/ebay",
            data={"ebay_app_id": "APP2", "ebay_cert_id": ""},
            follow_redirects=False,
        )

        assert db.get_setting(SETTING_EBAY_APP_ID) == "APP2"
        assert db.get_setting(SETTING_EBAY_CERT_ID) == "SECRETO"


def test_settings_check_toggle_y_delete_de_una_busqueda(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db, "wallapop", "tintin")

        updated = client.post(
            f"/searches/{search.id}/settings",
            data={
                "query_text": "tintin",
                "min_price": "10",
                "max_price": "50",
                "category": "",
                "excluded_words": "copia",
                "refresh_hours": "",
            },
            follow_redirects=False,
        )
        assert updated.status_code == 303
        guardada = db.get_search(search.id)
        assert guardada.min_price_cents == 1000
        assert guardada.max_price_cents == 5000
        assert guardada.excluded_words == "copia"

        checked = client.post(f"/searches/{search.id}/check", follow_redirects=True)
        assert checked.status_code == 200
        assert "Comprobación en cola" in checked.text

        client.post(f"/searches/{search.id}/toggle", follow_redirects=True)
        assert db.get_search(search.id).active is False

        deleted = client.post(f"/searches/{search.id}/delete", follow_redirects=False)
        assert deleted.status_code == 303
        assert db.get_search(search.id) is None


def test_editar_texto_reinicia_el_punto_de_partida_y_lo_avisa(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        db.record_search_pass(
            search.id,
            checked_at=NOW,
            next_check_at=LATER,
            had_results=True,
            empty_streak=0,
            empty_alert_sent=False,
            baseline_at=NOW,
            baseline_max_numeric_id=100,
        )

        response = client.post(
            f"/searches/{search.id}/settings",
            data={"query_text": "asterix"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        assert (
            "Búsqueda actualizada. La próxima pasada fija un nuevo punto de partida."
            in response.text
        )
        updated = db.get_search(search.id)
        assert updated.query_text == "asterix"
        assert updated.baseline_at is None
        assert updated.baseline_max_numeric_id is None
        assert updated.next_check_at == NOW


def test_editar_texto_vacio_da_422(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db)

        response = client.post(
            f"/searches/{search.id}/settings",
            data={"query_text": "   "},
            follow_redirects=False,
        )

        assert response.status_code == 422
        assert "Escribe qué quieres buscar." in response.text
        assert app.state.db.get_search(search.id).query_text == "tintin"


def test_editar_texto_duplicado_da_422(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        _add_search(db, text="tintin")
        other = _add_search(db, text="asterix")

        response = client.post(
            f"/searches/{other.id}/settings",
            data={"query_text": "tintin"},
            follow_redirects=False,
        )

        assert response.status_code == 422
        assert "Esa búsqueda ya existe" in response.text
        assert db.get_search(other.id).query_text == "asterix"


def test_la_ficha_muestra_el_campo_de_texto(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db)

        page = client.get(f"/searches/{search.id}?edit=1")

        assert page.status_code == 200
        assert 'id="f-query"' in page.text
        assert 'name="query_text"' in page.text
        assert 'value="tintin"' in page.text
        assert "Las comillas cuentan:" in page.text


def test_la_lista_enlaza_a_editar_el_texto(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db)

        page = client.get("/searches")

        assert page.status_code == 200
        assert f'href="/searches/{search.id}?edit=1"' in page.text
        assert "Editar" in page.text


def test_check_de_busqueda_pausada_avisa(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        db.set_search_active(search.id, False)

        response = client.post(f"/searches/{search.id}/check", follow_redirects=True)

        assert response.status_code == 200
        assert "La búsqueda está pausada: actívala para comprobarla." in response.text


def test_ids_inexistentes_son_404(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)

        assert client.get("/searches/9999").status_code == 404
        assert client.get("/searches/abc").status_code == 404
        assert client.post("/searches/9999/settings", data={}, follow_redirects=False).status_code == 404
        assert client.post("/searches/9999/check", follow_redirects=False).status_code == 404
        assert client.post("/searches/9999/toggle", follow_redirects=False).status_code == 404
        assert client.post("/searches/9999/delete", follow_redirects=False).status_code == 404
        assert client.post(
            f"/searches/{search.id}/results/9999/watch", follow_redirects=False
        ).status_code == 404
        assert client.post(
            f"/searches/{search.id}/results/9999/block-seller",
            data={"scope": "search"},
            follow_redirects=False,
        ).status_code == 404


def test_scope_invalido_es_400(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        result = _add_result(
            db,
            search.id,
            Listing("7", "Reloj", "https://es.wallapop.com/item/x", 1000, None, "pepe", False, None, None, None),
        )

        response = client.post(
            f"/searches/{search.id}/results/{result.id}/block-seller",
            data={"scope": "todo"},
            follow_redirects=False,
        )

        assert response.status_code == 400
        assert db.list_blocked_sellers() == []


@pytest.mark.parametrize(
    "error",
    [
        NetworkError("sin conexión"),
        AuthMissing("faltan credenciales"),
        ParseError("la maqueta no se reconoce"),
    ],
)
def test_preview_con_error_avisa_sin_500(tmp_path: Path, error: Exception) -> None:
    reader = FakeSearchReader(pages=[error])
    app = make_app(tmp_path, reader=reader)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/searches/preview",
            data={"source_id": "wallapop", "query_text": "tintin"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        assert str(error) in response.text


def test_origen_cruzado_rechazado_en_las_rutas_post_nuevas(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        result = _add_result(
            db,
            search.id,
            Listing("7", "Reloj", "https://es.wallapop.com/item/x", 1000, None, "pepe", False, None, None, None),
        )
        evil = {"Origin": "http://evil.example"}

        posts = [
            ("/searches", {}),
            ("/searches/preview", {}),
            (f"/searches/{search.id}/settings", {}),
            (f"/searches/{search.id}/check", {}),
            (f"/searches/{search.id}/toggle", {}),
            (f"/searches/{search.id}/delete", {}),
            (f"/searches/{search.id}/results/{result.id}/watch", {}),
            (f"/searches/{search.id}/results/{result.id}/block-seller", {"scope": "search"}),
        ]
        for path, data in posts:
            response = client.post(path, data=data, headers=evil, follow_redirects=False)
            assert response.status_code == 403, path
            assert response.text == "Origen no permitido", path


def test_app_state_comparte_un_storeguard(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    assert app.state.monitor.guard is app.state.watcher.guard
    assert app.state.guard is app.state.monitor.guard


def test_alta_y_edicion_marcan_y_desmarcan_omitir_repetidos(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        form_data = {"source_id": "wallapop", "query_text": "tintin"}

        client.post("/searches", data={**form_data, "suppress_relists": "1"}, follow_redirects=False)
        search = db.list_searches()[0]
        assert search.suppress_relists is True

        page = client.get(f"/searches/{search.id}?edit=1")
        assert "Omitir artículos repetidos" in page.text
        assert "No avisa de anuncios resubidos" in page.text
        assert "ni de los antiguos que reaparecen" in page.text
        assert 'name="suppress_relists" value="1" checked' in page.text

        client.post(
            f"/searches/{search.id}/settings",
            data={"query_text": "tintin"},
            follow_redirects=False,
        )
        assert db.get_search(search.id).suppress_relists is False
        assert 'name="suppress_relists" value="1" checked' not in client.get(
            f"/searches/{search.id}?edit=1"
        ).text

        client.post(
            f"/searches/{search.id}/settings",
            data={"query_text": "tintin", "suppress_relists": "1"},
            follow_redirects=False,
        )
        assert db.get_search(search.id).suppress_relists is True


def test_alta_con_error_conserva_la_casilla_omitir_repetidos(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)

        response = client.post(
            "/searches",
            data={"source_id": "wallapop", "query_text": "", "suppress_relists": "1"},
            follow_redirects=False,
        )

        assert response.status_code == 422
        assert 'name="suppress_relists" value="1" checked' in response.text
        assert app.state.db.list_searches() == []


def test_quick_guarda_cada_campo(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        url = f"/searches/{search.id}/quick"

        response = client.post(url, data={"field": "suppress_relists", "value": "1"})
        assert response.status_code == 200
        assert response.json() == {"ok": True, "message": "Guardado"}
        assert db.get_search(search.id).suppress_relists is True
        client.post(url, data={"field": "suppress_relists", "value": "0"})
        assert db.get_search(search.id).suppress_relists is False

        client.post(url, data={"field": "active", "value": "0"})
        assert db.get_search(search.id).active is False
        client.post(url, data={"field": "active", "value": "1"})
        assert db.get_search(search.id).active is True

        client.post(url, data={"field": "refresh_hours", "value": "12"})
        assert db.get_search(search.id).refresh_hours == 12
        client.post(url, data={"field": "refresh_hours", "value": " "})
        assert db.get_search(search.id).refresh_hours is None


@pytest.mark.parametrize(
    "data",
    [
        {"field": "suppress_relists", "value": "quizá"},
        {"field": "active", "value": ""},
        {"field": "refresh_hours", "value": "0"},
        {"field": "refresh_hours", "value": "721"},
        {"field": "refresh_hours", "value": "abc"},
        {"field": "query_text", "value": "x"},
        {"field": "", "value": "1"},
    ],
)
def test_quick_valor_invalido_da_422_sin_cambiar_nada(tmp_path: Path, data: dict) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)

        response = client.post(f"/searches/{search.id}/quick", data=data)

        assert response.status_code == 422
        body = response.json()
        assert body["ok"] is False and body["error"]
        stored = db.get_search(search.id)
        assert (stored.suppress_relists, stored.active, stored.refresh_hours) == (False, True, None)


def test_quick_busqueda_inexistente_404_origen_ajeno_403_y_sin_sesion_401(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db)
        data = {"field": "active", "value": "0"}

        missing = client.post("/searches/9999/quick", data=data)
        assert missing.status_code == 404
        assert missing.json()["ok"] is False
        assert client.post("/searches/abc/quick", data=data).status_code == 404

        evil = {"Origin": "http://evil.example"}
        for path in (f"/searches/{search.id}/quick", "/searches/quick-source"):
            response = client.post(path, data=data, headers=evil)
            assert response.status_code == 403, path
        assert app.state.db.get_search(search.id).active is True

        client.cookies.clear()
        for path in (f"/searches/{search.id}/quick", "/searches/quick-source"):
            response = client.post(path, data=data, follow_redirects=False)
            assert response.status_code == 401, path
            assert response.json()["ok"] is False
        assert app.state.db.get_search(search.id).active is True


def test_quick_source_cambia_solo_esa_tienda(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        first = _add_search(db, "wallapop", "tintin")
        second = _add_search(db, "wallapop", "asterix")
        other = _add_search(db, "todocoleccion", "tintin")

        response = client.post("/searches/quick-source", data={"source_id": "wallapop", "value": "1"})

        assert response.json() == {"ok": True, "message": "Guardado"}
        assert db.get_search(first.id).suppress_relists is True
        assert db.get_search(second.id).suppress_relists is True
        assert db.get_search(other.id).suppress_relists is False
        client.post("/searches/quick-source", data={"source_id": "wallapop", "value": "0"})
        assert db.get_search(first.id).suppress_relists is False


def test_quick_source_rechaza_tienda_y_valor_invalidos(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db)

        assert client.post("/searches/quick-source", data={"source_id": "nada", "value": "1"}).status_code == 404
        assert client.post("/searches/quick-source", data={"source_id": "wallapop", "value": "x"}).status_code == 422
        assert app.state.db.get_search(search.id).suppress_relists is False


def test_la_lista_pinta_los_controles_rapidos_con_su_estado(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        flagged = _add_search(db, "wallapop", "tintin")
        plain = _add_search(db, "wallapop", "asterix")
        db.set_search_suppress_relists(flagged.id, True)
        db.set_search_refresh_hours(flagged.id, 6)
        db.set_search_active(plain.id, False)

        page = client.get("/searches").text

        assert f'data-quick-url="/searches/{flagged.id}/quick"' in page
        assert f'data-quick-url="/searches/{plain.id}/quick"' in page
        assert page.count('data-quick="suppress_relists"') == 2
        assert page.count('data-quick="suppress_relists" checked') == 1
        assert page.count('data-quick="active" checked') == 1
        assert 'data-quick="refresh_hours"' in page
        assert 'value="6"' in page
        assert 'aria-live="polite"' in page
        assert 'data-quick-source="wallapop"' in page
        assert "Omitir repetidos en todas" in page
        assert 'data-quick="source_suppress_relists" checked' not in page

        db.set_search_suppress_relists(plain.id, True)
        page = client.get("/searches").text
        assert 'data-quick="source_suppress_relists" checked' in page


def test_quick_refresco_acepta_los_limites(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db)
        url = f"/searches/{search.id}/quick"
        config = app.state.config

        for hours in (config.min_search_refresh_hours, config.max_refresh_hours):
            response = client.post(url, data={"field": "refresh_hours", "value": str(hours)})
            assert response.status_code == 200
            assert db.get_search(search.id).refresh_hours == hours


def test_quick_source_sin_busquedas_es_404(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        _add_search(app.state.db, "wallapop")

        response = client.post("/searches/quick-source", data={"source_id": "ebay", "value": "1"})

        assert response.status_code == 404
        assert response.json()["ok"] is False


def test_quick_busqueda_borrada_entre_medias_es_404(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db)

        def gone(*args, **kwargs):
            raise KeyError("borrada")

        monkeypatch.setattr(app.state.db, "set_search_refresh_hours", gone)
        monkeypatch.setattr(app.state.db, "set_search_suppress_relists", gone)
        monkeypatch.setattr(app.state.db, "set_search_active", gone)

        for field, value in (("refresh_hours", "5"), ("suppress_relists", "1"), ("active", "0")):
            response = client.post(f"/searches/{search.id}/quick", data={"field": field, "value": value})
            assert response.status_code == 404, field
            assert response.json()["ok"] is False


def test_quick_active_devuelve_la_fila_repintada(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db)
        url = f"/searches/{search.id}/quick"

        off = client.post(url, data={"field": "active", "value": "0"}).json()
        on = client.post(url, data={"field": "active", "value": "1"}).json()
        other = client.post(url, data={"field": "suppress_relists", "value": "1"}).json()

        assert 'data-state="off"' in off["row_html"]
        assert "Inactiva" in off["row_html"]
        assert 'data-quick="active" checked' not in off["row_html"]
        assert 'data-state="off"' not in on["row_html"]
        assert 'data-quick="active" checked' in on["row_html"]
        assert "row_html" not in other


def test_la_pagina_versiona_los_estaticos_por_contenido(tmp_path: Path) -> None:
    from rastro.web import make_asset_url

    static = tmp_path / "static"
    static.mkdir()
    (static / "app.js").write_text("uno", encoding="utf-8")
    first = make_asset_url(static)("app.js")
    (static / "app.js").write_text("dos", encoding="utf-8")
    second = make_asset_url(static)("app.js")

    assert first.startswith("/static/app.js?v=") and len(first.split("=")[1]) == 10
    assert first != second

    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        page = client.get("/searches").text
        for name in ("app.css", "app.js", "favicon.svg"):
            assert f"/static/{name}?v=" in page


def test_reorder_searches_guarda_y_la_pagina_siguiente_lo_ensena(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        first = _add_search(db, "wallapop", "alfa")
        second = _add_search(db, "wallapop", "beta")

        response = client.post(
            "/searches/reorder",
            data={"source_id": "wallapop", "ids": f"{first.id},{second.id}"},
        )

        assert response.status_code == 200
        assert response.json() == {"ok": True, "message": "Orden guardado"}
        page = client.get("/searches").text
        assert page.index("alfa") < page.index("beta")


def test_reorder_searches_valida_ids_tienda_sesion_y_origen(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        first = _add_search(db, "wallapop", "alfa")
        second = _add_search(db, "wallapop", "beta")
        other = _add_search(db, "todocoleccion", "gamma")
        url = "/searches/reorder"

        malformado = client.post(url, data={"source_id": "wallapop", "ids": "x"})
        assert malformado.status_code == 422
        assert malformado.json()["ok"] is False
        incompleto = client.post(url, data={"source_id": "wallapop", "ids": str(first.id)})
        assert incompleto.status_code == 422
        ajeno = client.post(
            url,
            data={"source_id": "wallapop", "ids": f"{first.id},{other.id}"},
        )
        assert ajeno.status_code == 422
        sin_tienda = client.post(
            url, data={"source_id": "nada", "ids": f"{first.id},{second.id}"}
        )
        assert sin_tienda.status_code == 404
        assert [
            s.id for s in db.list_searches() if s.source_id == "wallapop"
        ] == [second.id, first.id]

        evil = client.post(
            url,
            data={"source_id": "wallapop", "ids": f"{first.id},{second.id}"},
            headers={"Origin": "http://evil.example"},
        )
        assert evil.status_code == 403

        client.cookies.clear()
        anonimo = client.post(
            url,
            data={"source_id": "wallapop", "ids": f"{first.id},{second.id}"},
            follow_redirects=False,
        )
        assert anonimo.status_code == 401
        assert anonimo.json()["ok"] is False


def test_lista_de_busquedas_pinta_asa_y_datos_de_reorden(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        search = _add_search(app.state.db, "wallapop", "alfa")

        page = client.get("/searches").text

        assert f'data-id="{search.id}"' in page
        assert 'class="grip js-only"' in page
        assert 'aria-label="Mover «alfa»"' in page
        assert 'aria-describedby="grip-help"' in page
        assert 'data-reorder-url="/searches/reorder"' in page
        assert 'data-reorder-store="wallapop"' in page
        assert 'data-reorder-status' in page


def test_guardar_palabra_excluida_quita_el_anuncio_y_avisa_en_singular(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db, "wallapop", "tintin")
        _add_result(
            db,
            search.id,
            Listing(
                "1",
                "Tintín copia",
                "https://es.wallapop.com/item/copia",
                1000,
                None,
                "v",
                False,
                None,
                None,
                None,
            ),
        )
        assert "Tintín copia" in client.get(f"/searches/{search.id}").text

        response = client.post(
            f"/searches/{search.id}/settings",
            data={"query_text": "tintin", "excluded_words": "copia"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        assert "Tintín copia" not in response.text
        assert "Búsqueda actualizada. 1 resultado oculto por las palabras excluidas." in response.text


def test_guardar_palabra_excluida_avisa_en_plural(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = _add_search(db, "wallapop", "tintin")
        for listing_id, title in (("1", "Tintín copia"), ("2", "Tintín otra copia")):
            _add_result(
                db,
                search.id,
                Listing(
                    listing_id,
                    title,
                    f"https://es.wallapop.com/item/{listing_id}",
                    1000,
                    None,
                    "v",
                    False,
                    None,
                    None,
                    None,
                ),
            )

        response = client.post(
            f"/searches/{search.id}/settings",
            data={"query_text": "tintin", "excluded_words": "copia"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        assert "Tintín copia" not in response.text
        assert "Tintín otra copia" not in response.text
        assert "Búsqueda actualizada. 2 resultados ocultos por las palabras excluidas." in response.text


# --- revisión previa, paquete D -------------------------------------------


def test_vista_previa_filtra_enlace_no_http(tmp_path: Path) -> None:
    page = SearchPage(
        listings=(
            Listing(
                "1", "Malo", "javascript:alert(1)", 1000, None, "v", False,
                None, None, None,
            ),
        ),
        next_cursor=None,
        no_results=False,
    )
    app = make_app(tmp_path, reader=FakeSearchReader(pages=[page]))
    with TestClient(app) as client:
        _setup_user(client)
        response = client.post(
            "/searches/preview",
            data={"source_id": "wallapop", "query_text": "tintin"},
            follow_redirects=False,
        )
        assert response.status_code == 200
        assert 'href="javascript:' not in response.text
        assert 'href="#"' in response.text


def test_edicion_de_busqueda_avisa_de_categoria_y_precio_y_reinicia(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _setup_user(client)
        db = app.state.db
        search = db.add_search(
            "wallapop",
            "tintin",
            min_price_cents=1000,
            max_price_cents=5000,
            category=None,
            excluded_words="",
            refresh_hours=None,
            next_check_at=NOW,
            now=NOW,
        )

        def con_base() -> None:
            db.record_search_pass(
                search.id,
                checked_at=NOW,
                next_check_at=LATER,
                had_results=True,
                empty_streak=0,
                empty_alert_sent=False,
                baseline_at=NOW,
                baseline_max_numeric_id=100,
            )

        con_base()
        edicion = client.get(f"/searches/{search.id}?edit=1").text
        assert "categoría" in edicion
        assert "precio" in edicion
        assert "punto de partida" in edicion

        datos = {
            "query_text": "tintin",
            "min_price": "10",
            "max_price": "50",
            "category": "relojes",
            "excluded_words": "",
            "refresh_hours": "",
        }
        por_categoria = client.post(
            f"/searches/{search.id}/settings", data=datos, follow_redirects=True
        )
        assert "nuevo punto de partida" in por_categoria.text
        assert db.get_search(search.id).baseline_at is None

        con_base()
        ampliado = client.post(
            f"/searches/{search.id}/settings",
            data={**datos, "max_price": ""},
            follow_redirects=True,
        )
        assert "nuevo punto de partida" in ampliado.text
        assert db.get_search(search.id).baseline_at is None

        con_base()
        estrechado = client.post(
            f"/searches/{search.id}/settings",
            data={**datos, "min_price": "20"},
            follow_redirects=True,
        )
        assert "nuevo punto de partida" not in estrechado.text
        assert db.get_search(search.id).baseline_at == NOW
