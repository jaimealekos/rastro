"""Registro en memoria de las tiendas soportadas."""

from rastro.stores.base import Store, UnsupportedUrl

_STORES: list[Store] = []


def register(store: Store) -> None:
    """Añade una tienda al registro; un `id` repetido es un error."""
    if any(existing.id == store.id for existing in _STORES):
        raise ValueError(f"Tienda repetida: {store.id}")
    _STORES.append(store)


def all_stores() -> list[Store]:
    """Devuelve una copia de las tiendas en orden de registro."""
    return list(_STORES)


def find_store(url: str) -> Store:
    """Devuelve la primera tienda cuyo `matches` acepte el enlace."""
    for store in _STORES:
        if store.matches(url):
            return store
    names = ", ".join(store.name for store in _STORES)
    raise UnsupportedUrl(f"Enlace no soportado: {url}. Tiendas soportadas: {names}")


def get_store(store_id: str) -> Store:
    """Devuelve la tienda con ese `id`."""
    for store in _STORES:
        if store.id == store_id:
            return store
    raise KeyError(f"Tienda desconocida: {store_id}")


from rastro.stores import amazon  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import pccomponentes  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import todocoleccion  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import wallapop  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import ebay  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import mediamarkt  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import elcorteingles  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import casadellibro  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import backmarket  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import iberlibro  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import catawiki  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import delcampe  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import mashops  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import milanuncios  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import vinted  # noqa: E402,F401  (registra la tienda al importar el paquete)
from rastro.stores import discogs  # noqa: E402,F401  (registra la tienda al importar el paquete)
