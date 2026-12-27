"""Tienda Back Market: enlaces, petición HTTP y ficha JSON-LD."""

import re
from urllib.parse import parse_qsl, urlencode, urlparse

from rastro.stores import register
from rastro.stores.jsonld import JsonLdStore

_HOSTS = frozenset({"backmarket.es", "www.backmarket.es"})
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_PRODUCT_RE = re.compile(rf"^/es-es/p/[^/]+/{_UUID}$")


class BackMarketStore(JsonLdStore):
    """Implementación del protocolo `Store` para Back Market."""

    id = "backmarket"
    name = "Back Market"
    hosts = _HOSTS
    product_type = "Product"

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise self._unsupported(url)
        parsed = urlparse(url)
        path = parsed.path.rstrip("/")
        if not _PRODUCT_RE.match(path):
            raise self._unsupported(url)
        kept = [("l", value) for key, value in parse_qsl(parsed.query) if key == "l"]
        query = f"?{urlencode(kept)}" if kept else ""
        return f"https://www.backmarket.es{path}{query}"


STORE = BackMarketStore()
register(STORE)
