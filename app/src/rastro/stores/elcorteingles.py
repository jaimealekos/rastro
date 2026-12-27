"""Tienda El Corte Inglés: enlaces, petición HTTP y ficha JSON-LD."""

import re
from urllib.parse import urlparse

from rastro.stores import register
from rastro.stores.jsonld import JsonLdStore

_HOSTS = frozenset({"elcorteingles.es", "www.elcorteingles.es"})
_SEGMENT_RE = re.compile(r"^A\d+(?:-\d+)?-.+$")


class ElCorteInglesStore(JsonLdStore):
    """Implementación del protocolo `Store` para El Corte Inglés."""

    id = "elcorteingles"
    name = "El Corte Inglés"
    hosts = _HOSTS
    product_type = "Product"

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise self._unsupported(url)
        parts = [part for part in urlparse(url).path.split("/") if part]
        if not parts or not _SEGMENT_RE.match(parts[-1]):
            raise self._unsupported(url)
        return "https://www.elcorteingles.es/" + "/".join(parts) + "/"


STORE = ElCorteInglesStore()
register(STORE)
