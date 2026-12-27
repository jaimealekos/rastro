"""Composición de los correos de resultados de búsquedas (puro, sin red)."""

import html
import hashlib
from collections.abc import Callable, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from rastro._vendor.notificaciones import EmailContent
from rastro.db import Database, Search, SearchResult
from rastro.searches import get_source
from rastro.searches.todocoleccion import large_image_url
from rastro.stores.base import format_eur

_MARK_RELIST = "resubido"
_MARK_REAPPEARED = "anuncio antiguo que reaparece"
_HTML_RELIST = "Resubido"
_HTML_REAPPEARED = "Anuncio antiguo que reaparece"
_AUCTION_STORES = frozenset({"todocoleccion", "ebay", "catawiki", "delcampe"})
# La maqueta (`_html_row`: tarjeta, calle, tarjeta) solo admite dos columnas.
_GRID_COLUMNS = 2
_PREHEADER_REPEATS = 40
_PREHEADER_SPACER = "&zwnj;&nbsp;" * _PREHEADER_REPEATS
_FONT_FAMILY = (
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
    "Helvetica,Arial,sans-serif"
)
_BADGE_COLORS = {
    "acc": "background-color:#EBEFFD;color:#2F52E0;",
    "neu": "background-color:#E8EBEF;color:#505763;",
    "warn": "background-color:#FBF0DB;color:#8A5300;",
}


def compose_results(
    groups: Sequence[tuple[Search, str, Sequence[SearchResult]]], tz: ZoneInfo
) -> tuple[str, str, str]:
    """Asunto, texto y HTML de un correo con los resultados nuevos agrupados por búsqueda."""
    return _subject(groups), _text_body(groups, tz), _html_body(groups, tz)


def compose_empty_alert(
    search: Search, store_name: str, streak: int
) -> tuple[str, str]:
    """Asunto y texto del aviso de una búsqueda que lleva pasadas sin resultados."""
    subject = f"La búsqueda «{search.query_text}» ({store_name}) no da resultados"
    text = (
        f"La búsqueda «{search.query_text}» de {store_name} lleva {streak} pasadas "
        "sin resultados: puede que la tienda haya cambiado"
    )
    return subject, text


_RESULTS_BODY_LIMIT = 10
_RESULTS_MORE = "y {count} más"


def compose_results_notification(
    search: Search, store_name: str, results: Sequence[SearchResult]
) -> tuple[str, str, str | None, str]:
    """Título, cuerpo, url y clave de deduplicación del aviso de anuncios nuevos."""
    count = len(results)
    noun = "anuncio nuevo" if count == 1 else "anuncios nuevos"
    title = (
        f"{count} {noun} de «{search.query_text}» en {store_name}"
    )
    lines = [
        f"{result.title} · {_price_text(result.price_cents)}"
        for result in results[:_RESULTS_BODY_LIMIT]
    ]
    if count > _RESULTS_BODY_LIMIT:
        lines.append(_RESULTS_MORE.format(count=count - _RESULTS_BODY_LIMIT))
    url = results[0].url if count == 1 else None
    # Los ids de la base se reutilizan al borrar: la clave sale del anuncio y de cuándo se vio.
    seen = "\n".join(
        sorted(f"{result.listing_id} {result.first_seen_at.isoformat()}" for result in results)
    )
    dedupe_key = f"results:{search.id}:{hashlib.sha256(seen.encode()).hexdigest()}"
    return title, "\n".join(lines), url, dedupe_key


def notification_data(search: Search, results: Sequence[SearchResult]) -> dict:
    """Datos del aviso con los que `results_email_renderer` vuelve a encontrar los anuncios."""
    return {
        "search_id": search.id,
        "results": [[result.id, result.listing_id] for result in results],
    }


def results_email_renderer(
    db: Database, tz: ZoneInfo
) -> Callable[[Sequence[object]], EmailContent | None]:
    """Renderer de correo para el tipo `results`: lee los anuncios y usa `compose_results`."""

    def render(notices: Sequence[object]) -> EmailContent | None:
        wanted: dict[int, tuple[int, str]] = {}
        for notice in notices:
            for result_id, listing_id in notice.data["results"]:
                wanted[result_id] = (notice.data["search_id"], listing_id)
        # Un id borrado puede ser ya de otro anuncio: solo vale si sigue siendo el avisado.
        results = [
            result
            for result in db.get_search_results(list(wanted))
            if wanted[result.id] == (result.search_id, result.listing_id)
            and not result.filtered
        ]
        if not results:
            return None
        groups: list[tuple[Search, str, list[SearchResult]]] = []
        by_search: dict[int, list[SearchResult]] = {}
        for result in results:
            if result.search_id not in by_search:
                search = db.get_search(result.search_id)
                if search is None:
                    continue
                try:
                    store_name = get_source(search.source_id).name
                except KeyError:
                    store_name = search.source_id
                by_search[result.search_id] = []
                groups.append(
                    (search, store_name, by_search[result.search_id])
                )
            by_search[result.search_id].append(result)
        if not groups:
            return None
        subject, text, html = compose_results(groups, tz)
        return EmailContent(subject=subject, text=text, html=html)

    return render


def _subject(groups: Sequence[tuple[Search, str, Sequence[SearchResult]]]) -> str:
    """Asunto del correo; también es el `<title>` del documento."""
    if len(groups) == 1:
        search, store_name, results = groups[0]
        return f"Rastro: {len(results)} nuevos en «{search.query_text}» ({store_name})"
    total = sum(len(results) for _, _, results in groups)
    return f"Rastro: {total} nuevos en {len(groups)} búsquedas"


def _price_text(price_cents: int | None) -> str:
    return "sin precio" if price_cents is None else format_eur(price_cents)


def _auction_text(ends_at: datetime, tz: ZoneInfo) -> str:
    return f"Subasta · termina {ends_at.astimezone(tz):%d/%m %H:%M}"


def _marks(result: SearchResult) -> list[str]:
    marks: list[str] = []
    if result.relist_of is not None:
        marks.append(_MARK_RELIST)
    if result.reappeared:
        marks.append(_MARK_REAPPEARED)
    return marks


def _text_result(result: SearchResult, tz: ZoneInfo) -> str:
    lines = [result.title, result.url, _price_text(result.price_cents)]
    if result.is_auction and result.auction_ends_at is not None:
        lines.append(_auction_text(result.auction_ends_at, tz))
    lines.extend(_marks(result))
    return "\n".join(lines)


def _text_body(
    groups: Sequence[tuple[Search, str, Sequence[SearchResult]]], tz: ZoneInfo
) -> str:
    multiple = len(groups) > 1
    blocks: list[str] = []
    for search, store_name, results in groups:
        if multiple:
            blocks.append(f"Búsqueda «{search.query_text}» ({store_name})")
        blocks.extend(_text_result(result, tz) for result in results)
    return "\n\n".join(blocks)


def _count_text(count: int) -> str:
    return "1 anuncio nuevo" if count == 1 else f"{count} anuncios nuevos"


def _total(groups: Sequence[tuple[Search, str, Sequence[SearchResult]]]) -> int:
    return sum(len(results) for _, _, results in groups)


def _preheader(groups: Sequence[tuple[Search, str, Sequence[SearchResult]]]) -> str:
    if len(groups) == 1:
        search, store_name, results = groups[0]
        return f"{_count_text(len(results))} en «{search.query_text}» ({store_name})"
    names = ", ".join(f"«{search.query_text}»" for search, _, _ in groups)
    return f"{_total(groups)} anuncios nuevos en {len(groups)} búsquedas: {names}"


def _title_text(groups: Sequence[tuple[Search, str, Sequence[SearchResult]]]) -> str:
    if len(groups) == 1:
        return _count_text(len(groups[0][2]))
    return f"{_total(groups)} anuncios nuevos"


def _subtitle_text(groups: Sequence[tuple[Search, str, Sequence[SearchResult]]]) -> str:
    if len(groups) == 1:
        search, store_name, _ = groups[0]
        return f"en «{search.query_text}» · {store_name}"
    return f"en {len(groups)} búsquedas"


def _html_badge(text: str, kind: str) -> str:
    """Insignia redondeada; `kind` es `acc`, `neu` o `warn`."""
    return (
        f'<span class="x-b-{kind} x-badge" style="display:inline-block;'
        "margin:6px 6px 0 0;padding:4px 10px;border-radius:12px;"
        f"{_BADGE_COLORS[kind]}"
        "font-size:12px;line-height:16px;font-weight:600;letter-spacing:0.1px;"
        f'">{html.escape(text)}</span>'
    )


def _html_badges(result: SearchResult, tz: ZoneInfo, source_id: str) -> list[str]:
    badges: list[str] = []
    if result.is_auction:
        text = (
            _auction_text(result.auction_ends_at, tz)
            if result.auction_ends_at is not None
            else "Subasta"
        )
        badges.append(_html_badge(text, "acc"))
    elif source_id in _AUCTION_STORES:
        badges.append(_html_badge("Compra directa", "neu"))
    if result.relist_of is not None:
        badges.append(_html_badge(_HTML_RELIST, "warn"))
    if result.reappeared:
        badges.append(_html_badge(_HTML_REAPPEARED, "warn"))
    return badges


def _html_price(result: SearchResult) -> str:
    if result.price_cents is None:
        return (
            '<p class="x-fg3 x-noprice" style="margin:0;font-size:16px;'
            'line-height:26px;font-weight:600;color:#5F6672;">Sin precio</p>'
        )
    suffix = ""
    if result.is_auction:
        suffix = (
            ' <span class="x-fg2" style="font-size:13px;line-height:18px;'
            "font-weight:400;letter-spacing:0;color:#505763;"
            'white-space:nowrap;">puja actual</span>'
        )
    amount = html.escape(format_eur(result.price_cents))
    return (
        '<p class="x-fg x-price" style="margin:0;font-size:20px;line-height:26px;'
        'font-weight:700;letter-spacing:-0.2px;color:#15171C;">'
        f'<span style="white-space:nowrap;">{amount}</span>{suffix}</p>'
    )


def _html_photo(result: SearchResult, url: str, title: str) -> str:
    """Caja de la foto (o de «Sin foto») de la tarjeta, de 288 px de alto."""
    if not result.image_url:
        return (
            '<tr><td align="center" valign="middle" height="288" '
            'class="x-nophoto x-fg3 x-photo" bgcolor="#F1F3F5" style="height:288px;'
            "background-color:#F1F3F5;border-radius:12px 12px 0 0;"
            f'{_FONT_FAMILY};font-size:13px;line-height:18px;color:#5F6672;">'
            "Sin foto</td></tr>"
        )
    try:
        image_url = large_image_url(result.image_url)
    except ValueError:
        image_url = result.image_url
    image = html.escape(image_url, quote=True)
    return (
        '<tr><td align="center" valign="middle" height="288" '
        'class="x-card x-photo" bgcolor="#FCFCFD" style="height:288px;padding:0;'
        "background-color:#FCFCFD;border-radius:12px 12px 0 0;"
        'font-size:0;line-height:0;">'
        f'<a href="{url}" target="_blank" style="display:block;'
        'text-decoration:none;">'
        f'<img src="{image}" alt="{title}" width="288" class="x-img" '
        'style="display:block;margin:0 auto;width:auto;max-width:100%;'
        "height:auto;max-height:288px;border:0;outline:none;text-decoration:none;"
        f'{_FONT_FAMILY};font-size:13px;line-height:18px;color:#505763;"></a>'
        "</td></tr>"
    )


def _html_result(result: SearchResult, tz: ZoneInfo, source_id: str) -> str:
    """Tabla de la tarjeta de un anuncio: foto, precio, título e insignias."""
    title = html.escape(result.title)
    url = html.escape(result.url, quote=True)
    parts = [
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" class="x-card" bgcolor="#FCFCFD" '
        'style="width:100%;background-color:#FCFCFD;border-collapse:separate;'
        'border-radius:12px;overflow:hidden;">',
        _html_photo(result, url, title),
        f'<tr><td class="x-body" style="padding:14px 16px 16px;{_FONT_FAMILY}">',
        _html_price(result),
        '<h3 class="x-title" style="margin:4px 0 0;font-size:15px;line-height:20px;'
        'font-weight:600;word-break:break-word;">'
        f'<a href="{url}" target="_blank" class="x-link" '
        f'style="color:#2F52E0;text-decoration:none;">{title}</a></h3>',
    ]
    badges = _html_badges(result, tz, source_id)
    if badges:
        parts.append(
            '<p style="margin:2px 0 0;font-size:0;line-height:0;">'
            + "".join(badges)
            + "</p>"
        )
    parts.append("</td></tr></table>")
    return "".join(parts)


def _html_card_cell(card: str) -> str:
    return (
        '<td width="288" valign="top" class="x-card" bgcolor="#FCFCFD" '
        'style="width:48%;background-color:#FCFCFD;border-radius:12px;">'
        f"{card}</td>"
    )


def _html_row(cards: Sequence[str]) -> str:
    """Fila de la rejilla: una o dos tarjetas; con una, la tercera celda va vacía."""
    right = (
        _html_card_cell(cards[1])
        if len(cards) > 1
        else '<td width="288" style="width:48%;font-size:0;line-height:0;">'
        "&nbsp;</td>"
    )
    return (
        '<tr><td class="x-row" style="padding:0 0 24px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" style="width:100%;table-layout:fixed;"><tr>'
        f"{_html_card_cell(cards[0])}"
        '<td width="24" style="width:4%;font-size:0;line-height:0;">&nbsp;</td>'
        f"{right}</tr></table></td></tr>"
    )


def _html_grid(
    results: Sequence[SearchResult], tz: ZoneInfo, source_id: str
) -> list[str]:
    """Filas de la rejilla de un grupo, dos anuncios por fila en orden de lectura."""
    cards = [_html_result(result, tz, source_id) for result in results]
    return [
        _html_row(cards[start : start + _GRID_COLUMNS])
        for start in range(0, len(cards), _GRID_COLUMNS)
    ]


def _html_head(subject: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="es">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        '<meta name="x-apple-disable-message-reformatting">\n'
        '<meta name="color-scheme" content="light dark">\n'
        '<meta name="supported-color-schemes" content="light dark">\n'
        f"<title>{html.escape(subject)}</title>\n"
        "<!--[if mso]><style>body,table,td,h1,h2,h3,p,a,span{"
        "font-family:'Segoe UI',Arial,sans-serif !important;}</style><![endif]-->\n"
        "<style>\n"
        "@media (max-width:620px){\n"
        ".x-outer{padding:12px 8px 24px !important}\n"
        ".x-h1{font-size:20px !important;line-height:26px !important}\n"
        ".x-row{padding-bottom:12px !important}\n"
        ".x-photo{height:168px !important}\n"
        ".x-img{max-height:168px !important}\n"
        ".x-body{padding:10px 10px 12px !important}\n"
        ".x-price{font-size:18px !important;line-height:24px !important}\n"
        ".x-noprice{font-size:15px !important;line-height:24px !important}\n"
        ".x-title{font-size:14px !important;line-height:19px !important}\n"
        ".x-badge{margin:4px 4px 0 0 !important;padding:3px 8px !important}\n"
        "}\n"
        "a.x-link:hover{text-decoration:underline !important}\n"
        "</style>\n"
        "<style>\n"
        ":root{color-scheme:light dark;supported-color-schemes:light dark}\n"
        "@media (prefers-color-scheme:dark){\n"
        ".x-page{background-color:#0D0F12 !important}\n"
        ".x-card{background-color:#15181C !important}\n"
        ".x-nophoto{background-color:#1C2025 !important}\n"
        ".x-fg{color:#E6E8EB !important}\n"
        ".x-fg2{color:#A2A9B4 !important}\n"
        ".x-fg3{color:#8E95A0 !important}\n"
        ".x-link{color:#7B9BFF !important}\n"
        ".x-sep{border-top-color:#3A4049 !important}\n"
        ".x-b-acc{color:#7B9BFF !important;background-color:#1A2340 !important}\n"
        ".x-b-neu{color:#A2A9B4 !important;background-color:#242930 !important}\n"
        ".x-b-warn{color:#E7B04E !important;background-color:#2E2310 !important}\n"
        "}\n"
        "[data-ogsb] .x-page{background-color:#0D0F12 !important}\n"
        "[data-ogsb] .x-card{background-color:#15181C !important}\n"
        "[data-ogsb] .x-nophoto{background-color:#1C2025 !important}\n"
        "[data-ogsc] .x-fg{color:#E6E8EB !important}\n"
        "[data-ogsc] .x-fg2{color:#A2A9B4 !important}\n"
        "[data-ogsc] .x-fg3{color:#8E95A0 !important}\n"
        "[data-ogsc] .x-link{color:#7B9BFF !important}\n"
        "[data-ogsb] .x-b-acc{background-color:#1A2340 !important}\n"
        "[data-ogsc] .x-b-acc{color:#7B9BFF !important}\n"
        "[data-ogsb] .x-b-neu{background-color:#242930 !important}\n"
        "[data-ogsc] .x-b-neu{color:#A2A9B4 !important}\n"
        "[data-ogsb] .x-b-warn{background-color:#2E2310 !important}\n"
        "[data-ogsc] .x-b-warn{color:#E7B04E !important}\n"
        "</style>\n"
        "</head>\n"
    )


def _html_header(groups: Sequence[tuple[Search, str, Sequence[SearchResult]]]) -> str:
    return (
        f'<tr><td style="padding:0 4px 20px;{_FONT_FAMILY}">'
        '<p class="x-fg3" style="margin:0 0 6px;font-size:12px;line-height:16px;'
        "font-weight:600;letter-spacing:0.6px;text-transform:uppercase;"
        'color:#5F6672;">Rastro · Búsquedas</p>'
        '<h1 class="x-fg x-h1" style="margin:0;font-size:22px;line-height:28px;'
        'font-weight:700;letter-spacing:-0.2px;color:#15171C;">'
        f"{html.escape(_title_text(groups))}</h1>"
        '<p class="x-fg2" style="margin:4px 0 0;font-size:15px;line-height:22px;'
        f'color:#505763;">{html.escape(_subtitle_text(groups))}</p>'
        "</td></tr>"
    )


def _html_group(
    search: Search, store_name: str, results: Sequence[SearchResult], first: bool
) -> str:
    """Título y línea de un grupo; el primero no lleva separador."""
    line = "1 nuevo" if len(results) == 1 else f"{len(results)} nuevos"
    if first:
        opening = ""
        padding = "0 4px 12px"
        sep_class = ""
        border = ""
    else:
        opening = (
            '<tr><td height="8" style="height:8px;font-size:0;line-height:0;">'
            "&nbsp;</td></tr>"
        )
        padding = "24px 4px 12px"
        sep_class = ' class="x-sep"'
        border = "border-top:1px solid #C9CED5;"
    return (
        opening
        + f'<tr><td{sep_class} style="padding:{padding};{border}{_FONT_FAMILY}">'
        '<h2 class="x-fg" style="margin:0;font-size:18px;line-height:24px;'
        'font-weight:700;color:#15171C;word-break:break-word;">'
        f"«{html.escape(search.query_text)}»</h2>"
        '<p class="x-fg2" style="margin:2px 0 0;font-size:13px;line-height:18px;'
        f'color:#505763;">{html.escape(store_name)} · {line}</p>'
        "</td></tr>"
    )


def _html_footer() -> str:
    return (
        '<tr><td align="center" class="x-fg3" style="padding:8px 16px 0;'
        f'{_FONT_FAMILY};font-size:12px;line-height:18px;color:#5F6672;">'
        "Rastro te avisa de los anuncios nuevos de tus búsquedas guardadas.<br>"
        "Frecuencia del aviso y resubidos: Ajustes › Búsquedas, en el portal."
        "</td></tr>"
    )


def _html_body(
    groups: Sequence[tuple[Search, str, Sequence[SearchResult]]], tz: ZoneInfo
) -> str:
    multiple = len(groups) > 1
    parts = [_html_head(_subject(groups))]
    parts.append(
        '<body class="x-page" style="margin:0;padding:0;background-color:#EEF0F3;'
        '-webkit-text-size-adjust:100%;">'
        '<div style="display:none;max-height:0;max-width:0;overflow:hidden;'
        'opacity:0;mso-hide:all;font-size:1px;line-height:1px;color:#EEF0F3;">'
        f"{html.escape(_preheader(groups))}{_PREHEADER_SPACER}</div>"
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" class="x-page" bgcolor="#EEF0F3" '
        'style="width:100%;background-color:#EEF0F3;">'
        '<tr><td align="center" class="x-outer" style="padding:24px 16px 32px;">'
        '<!--[if mso]><table role="presentation" width="600" cellpadding="0" '
        'cellspacing="0" border="0" align="center"><tr><td><![endif]-->'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" style="width:100%;max-width:600px;margin:0 auto;">'
    )
    parts.append(_html_header(groups))
    for index, (search, store_name, results) in enumerate(groups):
        if multiple:
            parts.append(_html_group(search, store_name, results, first=index == 0))
        parts.extend(_html_grid(results, tz, search.source_id))
    parts.append(_html_footer())
    parts.append(
        "</table>"
        "<!--[if mso]></td></tr></table><![endif]-->"
        "</td></tr></table></body></html>"
    )
    return "".join(parts)
