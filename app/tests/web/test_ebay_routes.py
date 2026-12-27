"""Pruebas de las rutas de avisos de cuentas borradas de eBay."""

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from rastro.config import Config
from rastro.ebay_auth import SETTING_EBAY_APP_ID, SETTING_EBAY_CERT_ID
from rastro.ebay_deletion import verification_token
from rastro.fetcher import Response
from rastro.searches.base import Listing
from rastro.web import create_app

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
ENDPOINT = "https://avisos.example.org/rastro/ebay"
PASSWORD = "12345678"
SETUP = {"username": "ana", "password": PASSWORD, "password_repeat": PASSWORD}
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ebay"


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeDeletionTransport:
    """Transporte falso: token OAuth y clave pública, sin red."""

    def __init__(self, key_response: Response | None = None) -> None:
        self.key_response = key_response
        self.gets: list[tuple[str, float, dict]] = []
        self.posts: list[tuple[str, float, dict, dict]] = []

    def get(self, url: str, timeout: float, headers=None) -> Response:
        self.gets.append((url, timeout, dict(headers or {})))
        assert self.key_response is not None
        return self.key_response

    def post(self, url: str, timeout: float, headers, data) -> Response:
        self.posts.append((url, timeout, dict(headers), dict(data)))
        return Response(
            status=200,
            text=json.dumps({"access_token": "tok", "expires_in": 7200}),
            url=url,
        )


def _fixture_case(name: str) -> dict:
    data = json.loads((_FIXTURES / "account_deletion.json").read_text(encoding="utf-8"))
    return data[name]


def _body(case: dict) -> bytes:
    return json.dumps(case["message"], separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _key_response(case: dict) -> Response:
    return Response(
        status=200,
        text=json.dumps(case["response"]),
        url=f"https://api.ebay.com/commerce/notification/v1/public_key/{case['public_key']}",
    )


def _make_app(
    tmp_path: Path,
    *,
    endpoint: str = ENDPOINT,
    deletion_transport: FakeDeletionTransport | None = None,
):
    config = Config(
        data_dir=tmp_path,
        mode="mock",
        ebay_deletion_endpoint=endpoint,
    )
    return create_app(
        config,
        start_monitor=False,
        clock=FakeClock(),
        deletion_transport=deletion_transport or FakeDeletionTransport(),
    )


def _set_credentials(app) -> None:
    app.state.db.set_setting(SETTING_EBAY_APP_ID, "app-id")
    app.state.db.set_setting(SETTING_EBAY_CERT_ID, "cert-id")


def _seed_ebay_result(app) -> int:
    db = app.state.db
    search = db.add_search(
        "ebay",
        "tintin",
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
        next_check_at=NOW,
        now=NOW,
    )
    db.add_search_result(
        search.id,
        Listing(
            "1",
            "Anuncio",
            "https://es.ebay.com/1",
            1000,
            None,
            "TEST_USER",
            False,
            None,
            None,
            None,
        ),
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=None,
        reappeared=False,
        filtered=False,
    )
    return search.id


def test_sin_endpoint_las_rutas_dan_404_y_ajustes_no_ensena_campos(tmp_path: Path) -> None:
    app = _make_app(tmp_path, endpoint="")
    with TestClient(app) as client:
        assert client.get("/ebay/account-deletion?challenge_code=x").status_code == 404
        assert (
            client.post(
                "/ebay/account-deletion",
                content=b"{}",
                headers={"X-Ebay-Signature": "x"},
            ).status_code
            == 404
        )
        client.post("/setup", data=SETUP, follow_redirects=False)
        page = client.get("/settings").text
        assert "Dirección de avisos" not in page
        assert "Token de verificación" not in page
        assert "Cópialos en developer.ebay.com, Application Keys, Notifications" not in page


def test_ajustes_muestra_endpoint_y_token_si_hay_endpoint(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    token = verification_token(app.state.db)
    with TestClient(app) as client:
        client.post("/setup", data=SETUP, follow_redirects=False)
        page = client.get("/settings").text
    assert "Dirección de avisos" in page
    assert "Token de verificación" in page
    assert ENDPOINT in page
    assert token in page
    assert "Cópialos en developer.ebay.com, Application Keys, Notifications" in page
    assert 'class="field__status"' in page
    assert 'readonly' in page


def test_get_reto_sin_sesion_y_con_endpoint_exacto(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        response = client.get(
            "/ebay/account-deletion", params={"challenge_code": "codigo-reto"}
        )
        token = verification_token(app.state.db)
        expected = hashlib.sha256(
            b"codigo-reto" + token.encode() + ENDPOINT.encode()
        ).hexdigest()
        assert response.status_code == 200
        assert response.json() == {"challengeResponse": expected}

        assert client.get("/ebay/account-deletion").status_code == 400
        assert (
            client.get("/ebay/account-deletion", params={"challenge_code": ""}).status_code
            == 400
        )
        assert client.get("/", follow_redirects=False).headers["location"] == "/setup"


def test_post_valido_sin_sesion_borra_y_da_204(tmp_path: Path) -> None:
    case = _fixture_case("VALID")
    transport = FakeDeletionTransport(_key_response(case))
    app = _make_app(tmp_path, deletion_transport=transport)
    _set_credentials(app)
    search_id = _seed_ebay_result(app)

    with TestClient(app) as client:
        response = client.post(
            "/ebay/account-deletion",
            content=_body(case),
            headers={"X-Ebay-Signature": case["signature"]},
        )
        assert response.status_code == 204
        assert app.state.db.list_search_results(search_id) == []
        events = app.state.db.list_events()
        assert events[0].message == "eBay avisa de una cuenta cerrada: 1 datos suyos borrados"
        assert client.get("/", follow_redirects=False).headers["location"] == "/setup"

        client.post("/setup", data=SETUP, follow_redirects=False)
        client.post("/logout", follow_redirects=False)
        client.cookies.clear()
        assert (
            client.get("/settings", follow_redirects=False).headers["location"]
            == "/login"
        )
        assert (
            client.get(
                "/ebay/account-deletion", params={"challenge_code": "otra"}
            ).status_code
            == 200
        )


def test_post_valido_con_cero_filas_da_204(tmp_path: Path) -> None:
    case = _fixture_case("VALID")
    transport = FakeDeletionTransport(_key_response(case))
    app = _make_app(tmp_path, deletion_transport=transport)
    _set_credentials(app)
    with TestClient(app) as client:
        response = client.post(
            "/ebay/account-deletion",
            content=_body(case),
            headers={"X-Ebay-Signature": case["signature"]},
        )
    assert response.status_code == 204
    assert app.state.db.list_events() == []


def test_post_invalido_da_412(tmp_path: Path) -> None:
    case = _fixture_case("SIGNATURE_MISMATCH")
    transport = FakeDeletionTransport(_key_response(case))
    app = _make_app(tmp_path, deletion_transport=transport)
    _set_credentials(app)
    with TestClient(app) as client:
        sin_cabecera = client.post("/ebay/account-deletion", content=_body(case))
        assert sin_cabecera.status_code == 412
        assert transport.gets == []

        mismatch = client.post(
            "/ebay/account-deletion",
            content=_body(case),
            headers={"X-Ebay-Signature": case["signature"]},
        )
        assert mismatch.status_code == 412


def test_post_sin_clave_da_503_y_avisa_sin_nombres(tmp_path: Path, caplog) -> None:
    case = _fixture_case("VALID")
    transport = FakeDeletionTransport(Response(500, "{}", url="https://x"))
    app = _make_app(tmp_path, deletion_transport=transport)
    _set_credentials(app)
    with TestClient(app) as client:
        with caplog.at_level(logging.WARNING):
            response = client.post(
                "/ebay/account-deletion",
                content=_body(case),
                headers={"X-Ebay-Signature": case["signature"]},
            )
    assert response.status_code == 503
    assert caplog.records
    assert "test_user" not in caplog.text
    assert "ma8vp1jySJC" not in caplog.text


def test_post_cuerpo_mayor_de_16_kib_da_413(tmp_path: Path) -> None:
    transport = FakeDeletionTransport(_key_response(_fixture_case("VALID")))
    app = _make_app(tmp_path, deletion_transport=transport)
    _set_credentials(app)
    with TestClient(app) as client:
        demasiado = client.post(
            "/ebay/account-deletion",
            content=b"x" * (16 * 1024 + 1),
            headers={"X-Ebay-Signature": "x"},
        )
        assert demasiado.status_code == 413
        assert transport.gets == []

        justo = client.post(
            "/ebay/account-deletion",
            content=b"x" * (16 * 1024),
            headers={"X-Ebay-Signature": "x"},
        )
        assert justo.status_code != 413
