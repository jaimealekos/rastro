"""Pruebas de la copia vendorizada de la librería común `webstalker`."""

from rastro._vendor import webstalker


def test_version_de_la_copia() -> None:
    assert webstalker.__version__ == "1.2.0"
