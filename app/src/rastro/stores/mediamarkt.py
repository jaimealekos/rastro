"""Tienda MediaMarkt: enlaces, petición HTTP y ficha JSON-LD."""

import re
from urllib.parse import urlparse

from selectolax.parser import HTMLParser

from rastro.stores import register
from rastro.stores.jsonld import JsonLdStore, has_type, iter_ld_objects

_HOSTS = frozenset({"mediamarkt.es", "www.mediamarkt.es"})
_PRODUCT_RE = re.compile(r"^/es/product/_[^/]+-\d+\.html$")


class MediaMarktStore(JsonLdStore):
    """Implementación del protocolo `Store` para MediaMarkt."""

    id = "mediamarkt"
    name = "MediaMarkt"
    hosts = _HOSTS

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise self._unsupported(url)
        path = urlparse(url).path.rstrip("/")
        if not _PRODUCT_RE.match(path):
            raise self._unsupported(url)
        return f"https://www.mediamarkt.es{path}"

    def _product(self, tree: HTMLParser) -> dict | None:
        """Producto que va dentro del `BuyAction.object` de MediaMarkt."""
        for obj in iter_ld_objects(tree):
            if not has_type(obj, "BuyAction"):
                continue
            product = obj.get("object")
            if isinstance(product, dict) and has_type(product, "Product"):
                return product
        return None


STORE = MediaMarktStore()
register(STORE)
