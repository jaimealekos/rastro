"""Tienda IberLibro: enlaces, petición HTTP y ficha JSON-LD."""

import re
from urllib.parse import urlparse

from rastro.stores import register
from rastro.stores.jsonld import JsonLdStore

_HOSTS = frozenset({"iberlibro.com", "www.iberlibro.com"})
_PRODUCT_RE = re.compile(r"^/[^/]+/\d+/bd$")


class IberLibroStore(JsonLdStore):
    """Implementación del protocolo `Store` para IberLibro."""

    id = "iberlibro"
    name = "IberLibro"
    hosts = _HOSTS

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise self._unsupported(url)
        path = urlparse(url).path.rstrip("/")
        if not _PRODUCT_RE.match(path):
            raise self._unsupported(url)
        return f"https://www.iberlibro.com{path}"


STORE = IberLibroStore()
register(STORE)
