"""Tienda Amazon.es: enlaces, respuesta HTTP y ficha de producto."""

import re
from urllib.parse import urlparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.stores import register
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    Snapshot,
    UnsupportedUrl,
    parse_decimal_price,
    parse_eur,
)

_HOSTS = {"amazon.es", "www.amazon.es"}
_ASIN_PATH_RES = (
    re.compile(r"/dp/(?P<asin>[A-Za-z0-9]{10})(?![A-Za-z0-9])"),
    re.compile(r"/gp/product/(?P<asin>[A-Za-z0-9]{10})(?![A-Za-z0-9])"),
    re.compile(r"/gp/aw/d/(?P<asin>[A-Za-z0-9]{10})(?![A-Za-z0-9])"),
    re.compile(r"/exec/obidos/ASIN/(?P<asin>[A-Za-z0-9]{10})(?![A-Za-z0-9])"),
)
_WHITESPACE_RE = re.compile(r"\s+")
_CAPTCHA_SELECTOR = 'form[action*="validateCaptcha"]'
_CAPTCHA_TEXTS = ("Introduce los caracteres", "Enter the characters you see")
_PRICE_SELECTORS = (
    "#corePrice_feature_div .a-offscreen",
    "#corePriceDisplay_desktop_feature_div .priceToPay",
    "#corePrice_desktop",
)


def _asin_missing(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no tiene un ASIN reconocible."""
    return UnsupportedUrl(
        "No encuentro el código de producto (ASIN) en el enlace de Amazon: "
        f"{url}. Pega el enlace de la ficha del producto"
    )


def _extract_price(tree: HTMLParser) -> int | None:
    """Primer precio válido de la ficha; `None` si ningún selector lo da."""
    for node in tree.css("#twister-plus-price-data-price"):
        value = (node.attributes.get("value") or "").strip()
        if not value:
            continue
        try:
            return parse_decimal_price(value)
        except ValueError:
            continue
    for selector in _PRICE_SELECTORS:
        for node in tree.css(selector):
            text = node.text(strip=True)
            if not text:
                continue
            try:
                return parse_eur(text)
            except ValueError:
                continue
    return None


class AmazonStore:
    """Implementación del protocolo `Store` para Amazon.es."""

    id = "amazon"
    name = "Amazon.es"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        return (parsed.hostname or "").lower() in _HOSTS

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise _asin_missing(url)
        path = urlparse(url).path
        for pattern in _ASIN_PATH_RES:
            match = pattern.search(path)
            if match:
                return f"https://www.amazon.es/dp/{match.group('asin').upper()}"
        raise _asin_missing(url)

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (404, 410):
            raise ProductNotFound(
                f"Amazon dice que el producto no existe (HTTP {status}): {url}"
            )
        if status != 200:
            raise Blocked(f"Amazon respondió HTTP {status}")

        tree = HTMLParser(html)
        if (
            detect_bot_wall(html) == "amazon"
            or tree.css_first(_CAPTCHA_SELECTOR) is not None
            or any(text in html for text in _CAPTCHA_TEXTS)
        ):
            raise Blocked("Amazon pide captcha")

        title_node = tree.css_first("#productTitle")
        title = ""
        if title_node is not None:
            title = _WHITESPACE_RE.sub(" ", title_node.text(strip=True))
        if not title:
            raise ParseError(
                "No encuentro el título en la ficha de Amazon; "
                f"puede que Amazon haya cambiado la página: {url}"
            )

        price_cents = _extract_price(tree)
        if tree.css_first("#outOfStock") is not None:
            price_cents = None

        image_url: str | None = None
        image_node = tree.css_first("#landingImage")
        if image_node is not None:
            hires = (image_node.attributes.get("data-old-hires") or "").strip()
            src = (image_node.attributes.get("src") or "").strip()
            image_url = hires or src or None

        return Snapshot(
            title=title,
            price_cents=price_cents,
            available=price_cents is not None,
            image_url=image_url,
        )


STORE = AmazonStore()
register(STORE)
