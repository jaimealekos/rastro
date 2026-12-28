"""El README y el letrero cumplen lo que esperan GitHub y el índice de programas."""

import re
from pathlib import Path
from xml.etree import ElementTree

import pytest

import rastro

REPO = Path(__file__).resolve().parents[2]
README = (REPO / "README.md").read_text(encoding="utf-8")


def _marked(name: str) -> str:
    text = re.search(rf"<!-- {name} -->([\s\S]*?)<!-- /{name} -->", README).group(1)
    return text.replace("<br><br>", "\n\n").replace("<br>", " ").replace("&nbsp;", " ")


@pytest.mark.parametrize("name", ["SINOPSIS_PROGRAMA", "DESARROLLO_PROGRAMA"])
def test_readme_lleva_los_textos_del_programa(name):
    assert _marked(name) == getattr(rastro, name)


def test_largo_de_los_textos():
    # La sinopsis nombra las tiendas; en el README va en dos líneas.
    assert len(rastro.SINOPSIS_PROGRAMA) <= 105
    assert len(rastro.DESARROLLO_PROGRAMA) <= 350


@pytest.mark.parametrize("name", ["wordmark.svg", "wordmark-dark.svg"])
def test_letrero_con_el_lienzo_comun_y_nombres_propios(name):
    source = (REPO / "docs" / "assets" / name).read_text(encoding="utf-8")
    root = ElementTree.fromstring(source)
    left, top, width, height = (float(value) for value in root.get("viewBox").split())
    assert (left, top, height) == (0, -1000, 1300)
    assert width <= 10000
    assert f'width="{round(width * 0.08)}"' in README
    ids = [element.get("id") for element in root.iter() if element.get("id")]
    names = ids + re.findall(r"@keyframes\s+([\w-]+)", source)
    assert names and all(value.startswith("rastro-") for value in names)
    assert "prefers-reduced-motion" in source


def test_ficheros_enlazados_en_el_readme_existen():
    links = re.findall(r'(?:\]\(|src="|href="|srcset=")((?!https?:)[^)"#]+)', README)
    assert links and all((REPO / link).exists() for link in links)
