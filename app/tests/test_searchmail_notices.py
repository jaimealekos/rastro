"""Avisos de resultados y renderer de correo de notificaciones."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from rastro.db import Database
from rastro.searchmail import (
    compose_results,
    compose_results_notification,
    notification_data,
    results_email_renderer,
)
from rastro.searches.base import Listing

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
TZ = timezone.utc


def _search(db: Database, source_id: str = "wallapop", text: str = "tintin"):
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


def test_aviso_de_resultados_uno_lleva_url_y_clave(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init()
    search = _search(db)
    result = db.add_search_result(
        search.id,
        Listing(
            listing_id="1",
            title="Tintín",
            url="https://wallapop/1",
            price_cents=1234,
            image_url=None,
            seller=None,
            is_auction=False,
            auction_ends_at=None,
            listed_at=None,
            numeric_id=None,
        ),
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=None,
        reappeared=False,
        filtered=False,
    )

    title, body, url, dedupe = compose_results_notification(
        search, "Wallapop", [result]
    )

    assert title == "1 anuncio nuevo de «tintin» en Wallapop"
    assert body == "Tintín · 12,34\xa0€"
    assert url == "https://wallapop/1"
    assert dedupe.startswith(f"results:{search.id}:")


def test_aviso_de_resultados_plural_recorta_a_diez_y_anade_cuenta(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init()
    search = _search(db)
    results = []
    for index in range(12):
        results.append(
            db.add_search_result(
                search.id,
                Listing(
                    listing_id=str(index + 1),
                    title=f"Anuncio {index + 1}",
                    url=f"https://wallapop/{index + 1}",
                    price_cents=1000 * (index + 1),
                    image_url=None,
                    seller=None,
                    is_auction=False,
                    auction_ends_at=None,
                    listed_at=None,
                    numeric_id=None,
                ),
                first_seen_at=NOW,
                in_baseline=False,
                relist_of=None,
                reappeared=False,
                filtered=False,
            )
        )

    title, body, url, dedupe = compose_results_notification(
        search, "Wallapop", results
    )

    assert title == "12 anuncios nuevos de «tintin» en Wallapop"
    lines = body.splitlines()
    assert len(lines) == 11
    assert lines[0] == "Anuncio 1 · 10,00\xa0€"
    assert lines[-1] == "y 2 más"
    assert url is None
    assert dedupe == compose_results_notification(search, "Wallapop", results[::-1])[3]
    assert dedupe != compose_results_notification(search, "Wallapop", results[:-1])[3]


def test_renderer_de_resultados_equivale_a_compose_results(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init()
    first = _search(db, "wallapop", "tintin")
    second = _search(db, "todocoleccion", "omega")
    a = db.add_search_result(
        first.id,
        Listing("1", "Tintín A", "https://x/a", 1000, None, None, False, None, None, None),
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=None,
        reappeared=False,
        filtered=False,
    )
    b = db.add_search_result(
        second.id,
        Listing("2", "Omega B", "https://x/b", 2000, None, None, False, None, None, None),
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=None,
        reappeared=False,
        filtered=False,
    )
    notices = [
        SimpleNamespace(data=notification_data(first, [a])),
        SimpleNamespace(data=notification_data(second, [b])),
    ]

    content = results_email_renderer(db, TZ)(notices)

    assert content is not None
    expected = compose_results(
        [
            (first, "Wallapop", [db.get_search_result(a.id)]),
            (second, "todocoleccion", [db.get_search_result(b.id)]),
        ],
        TZ,
    )
    assert (content.subject, content.text, content.html) == expected


def test_renderer_ignora_ids_borrados_y_sin_resultados_devuelve_none(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init()
    search = _search(db)
    result = db.add_search_result(
        search.id,
        Listing("1", "Tintín", "https://x/a", 1000, None, None, False, None, None, None),
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=None,
        reappeared=False,
        filtered=False,
    )
    renderer = results_email_renderer(db, TZ)

    assert renderer([SimpleNamespace(data={"search_id": search.id, "results": [[999999, "1"]]})]) is None
    assert renderer([SimpleNamespace(data={"search_id": search.id, "results": []})]) is None

    content = renderer(
        [SimpleNamespace(data={"search_id": search.id, "results": [[999999, "9"], [result.id, "1"]]})]
    )
    assert content is not None
    assert "Tintín" in content.text


def test_un_id_reutilizado_no_calla_el_aviso_ni_cuela_otro_anuncio(tmp_path: Path) -> None:
    """SQLite vuelve a dar el id de una fila borrada: no puede confundirse con el anuncio viejo."""
    db = Database(tmp_path / "db.sqlite")
    db.init()
    search = _search(db)

    def add(listing_id: str):
        return db.add_search_result(
            search.id,
            Listing(listing_id, f"Anuncio {listing_id}", f"https://x/{listing_id}",
                    1000, None, "ana", False, None, None, None),
            first_seen_at=NOW, in_baseline=False, relist_of=None, reappeared=False, filtered=False,
        )

    old = add("1")
    old_key = compose_results_notification(search, "Wallapop", [old])[3]
    old_notice = SimpleNamespace(data=notification_data(search, [old]))
    db.delete_seller_data("wallapop", ["ana"])
    new = add("2")
    assert new.id == old.id

    assert compose_results_notification(search, "Wallapop", [new])[3] != old_key
    assert results_email_renderer(db, TZ)([old_notice]) is None


def test_renderer_omite_los_anuncios_excluidos_despues_del_aviso(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init()
    search = _search(db)
    kept, hidden = (
        db.add_search_result(
            search.id,
            Listing(key, title, f"https://x/{key}", 1000, None, None, False, None, None, None),
            first_seen_at=NOW,
            in_baseline=False,
            relist_of=None,
            reappeared=False,
            filtered=False,
        )
        for key, title in (("1", "Tintín"), ("2", "Tintín facsímil"))
    )
    notice = SimpleNamespace(data=notification_data(search, [kept, hidden]))
    with db._connect() as connection:
        connection.execute("UPDATE search_results SET filtered = 1 WHERE id = ?", (hidden.id,))

    content = results_email_renderer(db, TZ)([notice])

    assert content is not None
    assert "facsímil" not in content.text
    assert "https://x/1" in content.text
