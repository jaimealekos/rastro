"""Versiones grandes de las fotos que sirven las tiendas."""

import re
from collections.abc import Callable
from urllib.parse import ParseResult, parse_qsl, urlencode, urlparse

_MODIFIER_RE = re.compile(r"\._[^/]*_(\.[^./]+)$")
_EXTENSION_RE = re.compile(r"(?<=[^/])\.[^./]+$")

_Rule = Callable[[ParseResult], ParseResult]


def _path_rule(pattern: str, replacement: str) -> _Rule:
    """Regla que cambia un trozo de la ruta; si no aparece, la deja igual."""
    regex = re.compile(pattern)
    return lambda url: url._replace(path=regex.sub(replacement, url.path, count=1))


def _query_rule(key: str, value: str) -> _Rule:
    """Regla que fija un parámetro de la query y conserva los demás."""

    def apply(url: ParseResult) -> ParseResult:
        pairs = parse_qsl(url.query, keep_blank_values=True)
        others = [pair for pair in pairs if pair[0] != key]
        return url._replace(query=urlencode([*others, (key, value)]))

    return apply


def _todocoleccion(url: ParseResult) -> ParseResult:
    """JPEG original: misma ruta con extensión `.jpg` y sin `size`."""
    if _EXTENSION_RE.search(url.path) is None:
        return url
    return url._replace(path=_EXTENSION_RE.sub(".jpg", url.path), query="")


def _without_modifier(url: ParseResult) -> ParseResult:
    """Quita el `._…_` con el que Amazon e IberLibro piden un tamaño."""
    return url._replace(path=_MODIFIER_RE.sub(r"\1", url.path))


_RULES: dict[str, _Rule] = {
    "cloud10.todocoleccion.online": _todocoleccion,
    "cdn.wallapop.com": _query_rule("pictureSize", "W1024"),
    "m.media-amazon.com": _without_modifier,
    "pictures.abebooks.com": _without_modifier,
    "assets.catawiki.com": _path_rule(r"/image/[^/]+", "/image/cw_large"),
    "www.delcampe.net": _path_rule(r"/static/img_thumb/", "/static/img_large/"),
    "img.ma-shops.com": _path_rule(r"/pic/\d+x\d+/", "/pic/"),
    "images.milanuncios.com": _query_rule("rule", "hw1200"),
    "i.ebayimg.com": _path_rule(r"s-l\d+\.([^./]+)$", r"s-l1600.\1"),
}


def large_photo_url(url: str | None) -> str | None:
    """Dirección de la versión grande de la foto, o `None` si no se conoce otra mayor.

    Una URL que no se puede analizar se devuelve tal cual, sin lanzar.
    """
    if not url:
        return None
    try:
        parsed = urlparse(url)
        rule = _RULES.get(parsed.hostname or "")
        if rule is None:
            return None
        large = rule(parsed).geturl()
    except ValueError:
        return url
    return None if large == url else large
