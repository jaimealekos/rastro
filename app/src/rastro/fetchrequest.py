"""Petición HTTP compartida por tiendas de precio y de búsqueda."""

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class FetchRequest:
    """Qué pedir al fetcher: url, cabeceras extra y proveedor de credenciales."""

    url: str
    headers: Mapping[str, str] = field(default_factory=dict)  # cabeceras extra; las de siempre las pone el fetcher
    auth: str | None = None  # id de proveedor de credenciales del fetcher ("ebay"); None = sin credenciales
