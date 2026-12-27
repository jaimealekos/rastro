"""Tienda Casa del Libro: enlaces, petición HTTP y ficha JSON-LD."""

import re
from urllib.parse import urlparse

from selectolax.parser import HTMLParser

from rastro.stores import register
from rastro.stores.jsonld import JsonLdStore, find_object, first_offer

_HOSTS = frozenset({"casadellibro.com", "www.casadellibro.com"})
_PRODUCT_RE = re.compile(r"^/libro-[^/]+/\d+/\d+$")


def _isbn_from_url(url: str) -> str | None:
    """Segmento del ISBN en la ruta de la ficha, o `None` si no está."""
    parts = urlparse(url).path.rstrip("/").split("/")
    if len(parts) < 2:
        return None
    isbn = parts[-2]
    return isbn if isbn.isdigit() else None


class CasaDelLibroStore(JsonLdStore):
    """Implementación del protocolo `Store` para Casa del Libro."""

    id = "casadellibro"
    name = "Casa del Libro"
    hosts = _HOSTS
    product_type = "Book"

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise self._unsupported(url)
        path = urlparse(url).path.rstrip("/")
        if not _PRODUCT_RE.match(path):
            raise self._unsupported(url)
        return f"https://www.casadellibro.com{path}"

    def _product(self, tree: HTMLParser) -> dict | None:
        return find_object(tree, self.product_type, key="workExample")

    def _select_offer(self, product: dict, url: str) -> dict | None:
        """Oferta principal dentro de `workExample[]`, la del ISBN del enlace."""
        examples = product.get("workExample")
        if isinstance(examples, dict):
            examples = [examples]
        if not isinstance(examples, list):
            return None
        isbn = _isbn_from_url(url)
        if isbn is not None:
            for example in examples:
                if (
                    isinstance(example, dict)
                    and str(example.get("isbn", "")) == isbn
                ):
                    return first_offer(example.get("offers"))
        for example in examples:
            if isinstance(example, dict):
                offer = first_offer(example.get("offers"))
                if offer is not None:
                    return offer
        return None


STORE = CasaDelLibroStore()
register(STORE)
