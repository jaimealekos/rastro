"""Búsqueda en Milanuncios: url, datos `__INITIAL_PROPS__` y listado."""

import html as html_lib
import json
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_decimal_price

_BASE = "https://www.milanuncios.com/"
_SEARCH_URL = "https://www.milanuncios.com/anuncios/"
_MARKER = "window.__INITIAL_PROPS__"
_PARSE_CALL = "JSON.parse("


def _initial_props(text: str) -> dict:
    """Objeto JSON de `window.__INITIAL_PROPS__ = JSON.parse("...")`."""
    marker = text.find(_MARKER)
    if marker < 0:
        raise ValueError("falta window.__INITIAL_PROPS__")
    equals = text.find("=", marker)
    if equals < 0:
        raise ValueError("falta la asignación de __INITIAL_PROPS__")
    call = text.find(_PARSE_CALL, equals)
    if call < 0:
        raise ValueError("falta JSON.parse de __INITIAL_PROPS__")
    start = call + len(_PARSE_CALL)
    while start < len(text) and text[start].isspace():
        start += 1
    raw, _ = json.JSONDecoder().raw_decode(text, start)
    if not isinstance(raw, str):
        raise ValueError("__INITIAL_PROPS__ no es una cadena JSON")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("__INITIAL_PROPS__ no es un objeto")
    return data


def _clean_title(raw: object) -> str:
    """Título de un JSON con entidades resueltas y espacios colapsados."""
    if not isinstance(raw, str):
        return ""
    return " ".join(html_lib.unescape(raw).split())


def _price_cents(price: object) -> int | None:
    """Céntimos de `price.cashPrice.value` en euros; `None` si no vale."""
    if not isinstance(price, dict):
        return None
    cash = price.get("cashPrice")
    if not isinstance(cash, dict):
        return None
    value = cash.get("value")
    if value is None or isinstance(value, bool):
        return None
    try:
        return parse_decimal_price(str(value))
    except (ValueError, TypeError):
        return None


def _absolute_listing_url(raw: object) -> str | None:
    """Url absoluta a partir de la ruta relativa del anuncio."""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    return urljoin(_BASE, raw)


def _with_image_rule(url: str) -> str:
    """Añade `rule=hw545` a las imágenes de Milanuncios que llegan sin query."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    if parsed.hostname != "images.milanuncios.com" or parsed.query:
        return url
    return urlunparse(parsed._replace(query="rule=hw545"))


def _absolute_image(raw: object) -> str | None:
    """Imagen absoluta; la tienda la da sin esquema."""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    if raw.startswith("//"):
        url = f"https:{raw}"
    elif raw.startswith(("http://", "https://")):
        url = raw
    elif raw.startswith("/"):
        url = urljoin(_BASE, raw)
    else:
        url = f"https://{raw}"
    return _with_image_rule(url)


def _first_image(images: object) -> str | None:
    if not isinstance(images, list) or not images:
        return None
    return _absolute_image(images[0])


def _published_at(raw: object) -> datetime | None:
    """Fecha ISO de publicación en UTC; `None` si falta o no se entiende."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _listing(ad: object) -> Listing | None:
    """Un `Listing` de un anuncio; `None` si le falta id, título o url."""
    if not isinstance(ad, dict):
        return None
    id_raw = ad.get("id")
    if id_raw is None or isinstance(id_raw, bool):
        return None
    id_text = str(id_raw).strip()
    if not id_text:
        return None
    try:
        numeric_id = int(id_text)
    except ValueError:
        return None

    title = _clean_title(ad.get("title"))
    url = _absolute_listing_url(ad.get("url"))
    if not title or url is None:
        return None

    seller_raw = ad.get("userId")
    seller = None
    if seller_raw is not None and not isinstance(seller_raw, bool):
        seller = str(seller_raw).strip() or None

    return Listing(
        listing_id=id_text,
        title=title,
        url=url,
        price_cents=_price_cents(ad.get("price")),
        image_url=_first_image(ad.get("images")),
        seller=seller,
        is_auction=False,
        auction_ends_at=None,
        listed_at=_published_at(ad.get("publishDate")),
        numeric_id=numeric_id,
    )


def _page_int(value: object, field: str) -> int:
    if value is None or isinstance(value, bool):
        raise ValueError(f"falta {field}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} no es un entero") from None


class MilanunciosSearch:
    """Implementación del protocolo `SearchSource` para Milanuncios."""

    id = "milanuncios"
    name = "Milanuncios"

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [("s", query.text), ("orden", "date")]
        if query.min_price_cents is not None:
            params.append(("desde", _euros(query.min_price_cents)))
        if query.max_price_cents is not None:
            params.append(("hasta", _euros(query.max_price_cents)))
        if cursor is not None:
            params.append(("pagina", cursor))
        return FetchRequest(f"{_SEARCH_URL}?{urlencode(params)}")

    def web_url(self, query: SearchQuery) -> str:
        return self.request_for(query, None).url

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked(f"Milanuncios ha pedido verificación: {url}")
        if status != 200:
            raise ParseError(f"Milanuncios respondió HTTP {status}: {url}")

        try:
            data = _initial_props(text)
        except (ValueError, TypeError):
            raise ParseError(
                f"Milanuncios: no reconozco la respuesta de búsqueda: {url}"
            ) from None

        ad_pagination = data.get("adListPagination")
        if not isinstance(ad_pagination, dict):
            raise ParseError(
                f"Milanuncios: no reconozco la respuesta de búsqueda: {url}"
            )
        ad_list = ad_pagination.get("adList")
        pagination = ad_pagination.get("pagination")
        if not isinstance(ad_list, dict) or not isinstance(pagination, dict):
            raise ParseError(
                f"Milanuncios: no reconozco la respuesta de búsqueda: {url}"
            )
        ads = ad_list.get("ads")
        if not isinstance(ads, list):
            raise ParseError(
                f"Milanuncios: no reconozco la respuesta de búsqueda: {url}"
            )
        try:
            page = _page_int(pagination.get("page"), "page")
        except ValueError:
            raise ParseError(
                f"Milanuncios: no reconozco la respuesta de búsqueda: {url}"
            ) from None

        total_hits = pagination.get("totalHits")
        total_value = total_hits.get("value") if isinstance(total_hits, dict) else None
        no_results = total_value == 0

        next_cursor = None
        if ads:
            try:
                total_pages = _page_int(pagination.get("totalPages"), "totalPages")
            except ValueError:
                raise ParseError(
                    f"Milanuncios: no reconozco el número de páginas: {url}"
                ) from None
            if page < total_pages:
                next_cursor = str(page + 1)

        listings: list[Listing] = []
        malformed = 0
        for ad in ads:
            if isinstance(ad, dict) and ad.get("sellType") == "demand":
                continue
            listing = _listing(ad)
            if listing is None:
                malformed += 1
                continue
            listings.append(listing)

        if malformed and not listings:
            raise ParseError(
                f"Milanuncios: no entiendo ningún anuncio de la búsqueda: {url}"
            )

        return SearchPage(
            listings=tuple(listings),
            next_cursor=next_cursor,
            no_results=no_results,
        )


def _euros(cents: int) -> str:
    """Euros como texto: enteros si el importe es exacto, con decimales si no."""
    return format((Decimal(cents) / 100).normalize(), "f")


SOURCE = MilanunciosSearch()
register(SOURCE)
