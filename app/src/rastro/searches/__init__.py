"""Registro en memoria de las tiendas de búsqueda."""

from rastro.searches.base import SearchSource

_SOURCES: list[SearchSource] = []


def register(source: SearchSource) -> None:
    """Añade una tienda de búsqueda al registro; un `id` repetido es un error."""
    if any(existing.id == source.id for existing in _SOURCES):
        raise ValueError(f"Tienda de búsqueda repetida: {source.id}")
    _SOURCES.append(source)


def all_sources() -> list[SearchSource]:
    """Devuelve una copia de las tiendas en orden de registro."""
    return list(_SOURCES)


def get_source(source_id: str) -> SearchSource:
    """Devuelve la tienda de búsqueda con ese `id`."""
    for source in _SOURCES:
        if source.id == source_id:
            return source
    raise KeyError(f"Tienda de búsqueda desconocida: {source_id}")


def replace(source: SearchSource) -> None:
    """Sustituye la tienda de búsqueda con ese `id`; id desconocido → `KeyError`."""
    for index, existing in enumerate(_SOURCES):
        if existing.id == source.id:
            _SOURCES[index] = source
            return
    raise KeyError(f"Tienda de búsqueda desconocida: {source.id}")


# Cada módulo de tienda de búsqueda se importará aquí cuando exista (registra al importar el paquete).
from rastro.searches import todocoleccion  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import wallapop  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import ebay  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import iberlibro  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import catawiki  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import delcampe  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import mashops  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import milanuncios  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.searches import vinted  # noqa: E402,F401  (registra la tienda al importar el paquete)
