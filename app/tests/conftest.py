"""Omite las pruebas que leen páginas reales guardadas cuando esas páginas no están.

El repositorio público no las lleva: son de las tiendas y nombran a sus vendedores.
"""

from pathlib import Path

import pytest

_FIXTURES = Path(__file__).parent / "fixtures"


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem):
    try:
        return (yield)
    except FileNotFoundError as error:
        missing = Path(str(error.filename or ""))
        if _FIXTURES in missing.parents:
            pytest.skip(f"página guardada no publicada: {missing.relative_to(_FIXTURES)}")
        raise
