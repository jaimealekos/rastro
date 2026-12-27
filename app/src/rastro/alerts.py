"""Decide alertas de precio por flanco y compone sus avisos."""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from rastro.db import Item
from rastro.stores.base import format_eur
from rastro.timefmt import day_month_time, hour_minute

_SUBJECT_TITLE_LIMIT = 60


@dataclass(frozen=True)
class AlertDecision:
    """Qué avisos mandar ahora y el nuevo estado a guardar."""

    fire_below: bool
    fire_above: bool
    below_fired: bool
    above_fired: bool


def evaluate(
    price_cents: int | None,
    below_cents: int | None,
    above_cents: int | None,
    below_fired: bool,
    above_fired: bool,
) -> AlertDecision:
    """Decide por flanco si una lectura dispara alertas, con rearme al dejar de cumplirse."""
    if price_cents is None:
        return AlertDecision(
            fire_below=False,
            fire_above=False,
            below_fired=below_fired,
            above_fired=above_fired,
        )

    fire_below = False
    if below_cents is None:
        below_fired = False
    elif price_cents <= below_cents:
        if not below_fired:
            fire_below = True
            below_fired = True
    else:
        below_fired = False

    fire_above = False
    if above_cents is None:
        above_fired = False
    elif price_cents >= above_cents:
        if not above_fired:
            fire_above = True
            above_fired = True
    else:
        above_fired = False

    return AlertDecision(
        fire_below=fire_below,
        fire_above=fire_above,
        below_fired=below_fired,
        above_fired=above_fired,
    )


def price_changed(previous_cents: int | None, price_cents: int | None) -> bool:
    """True si hay dos precios conocidos y distintos.

    Un paso a/desde sin stock (alguno de los dos None) no cuenta como cambio.
    """
    if previous_cents is None or price_cents is None:
        return False
    return previous_cents != price_cents


def compose_alert(
    kind: str,
    display_name: str,
    store_name: str,
    url: str,
    price_cents: int,
    threshold_cents: int | None,
    previous_cents: int | None,
    product_title: str | None = None,
) -> tuple[str, str]:
    """Compone el asunto y el cuerpo en texto plano de un aviso de precio.

    Con alias, `display_name` es el alias y `product_title` el nombre de la tienda,
    que se añade como línea «Producto: …» bajo la primera (decisión C).
    """
    if kind == "below":
        verb = "ha bajado"
        threshold_label: str | None = "baja"
    elif kind == "above":
        verb = "ha subido"
        threshold_label = "sube"
    elif kind == "change":
        went_down = previous_cents is not None and price_cents < previous_cents
        verb = "ha bajado" if went_down else "ha subido"
        threshold_label = None
    else:
        raise ValueError(f"Tipo de alerta desconocido: {kind!r}")

    subject_title = display_name
    if len(subject_title) > _SUBJECT_TITLE_LIMIT:
        subject_title = subject_title[:_SUBJECT_TITLE_LIMIT] + "…"
    subject = f"{subject_title} {verb} a {format_eur(price_cents)}"

    lines = [display_name]
    if product_title is not None:
        lines.append(f"Producto: {product_title}")
    lines.extend(
        [
            f"Tienda: {store_name}",
            f"Precio actual: {format_eur(price_cents)}",
        ]
    )
    if previous_cents is not None:
        lines.append(f"Precio anterior: {format_eur(previous_cents)}")
    if threshold_label is None:
        lines.append("Tu alerta: cualquier cambio de precio")
    else:
        lines.append(f"Tu umbral: {threshold_label} de {format_eur(threshold_cents)}")
    lines.append("")
    lines.append(url)
    return subject, "\n".join(lines)


def compose_auction_alert(
    item: Item, ends_at: datetime, price_cents: int | None, tz: ZoneInfo
) -> tuple[str, str]:
    """Compone el asunto y el cuerpo en texto plano del aviso de fin de subasta."""
    subject_title = item.display_name
    if len(subject_title) > _SUBJECT_TITLE_LIMIT:
        subject_title = subject_title[:_SUBJECT_TITLE_LIMIT] + "…"
    subject = (
        f"La subasta de {subject_title} termina a las "
        f"{hour_minute(ends_at, tz)}"
    )

    price_text = "sin precio" if price_cents is None else format_eur(price_cents)
    lines = [item.display_name]
    if item.has_alias:
        lines.append(f"Producto: {item.title}")
    lines.extend(
        [
            f"Precio actual: {price_text}",
            f"Termina: {day_month_time(ends_at, tz)}",
            "",
            item.url,
        ]
    )
    return subject, "\n".join(lines)
