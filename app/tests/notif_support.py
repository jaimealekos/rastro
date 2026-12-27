"""Vías falsas y utilidades para probar con un `Notifier` real, sin red."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from rastro._vendor.notificaciones import Notifier
from rastro._vendor.notificaciones.channels import ChannelError
from rastro.searchmail import results_email_renderer

BATCH_SECONDS = 61


class FakeChannel:
    """Vía falsa con la interfaz de `Channel`: apunta los mensajes y puede fallar."""

    id = "email"
    name = "Correo"
    short_name = "Correo"
    description = "Correo falso"
    max_text = 100000
    fields = ()

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.attempts = 0
        self.sent: list[tuple[str, str, str | None]] = []
        self.messages: list[object] = []

    def check(self, values: dict[str, str]) -> dict[str, str]:
        return dict(values)

    def initial(self) -> dict[str, str]:
        return {}

    def send(self, values: dict[str, str], message) -> None:
        self.attempts += 1
        if self.error is not None:
            raise self.error
        self.sent.append((message.title, message.body, message.html))
        self.messages.append(message)


def make_notifier(
    path: str | Path,
    *,
    clock,
    tz: ZoneInfo,
    channel: FakeChannel | None = None,
    db=None,
    enabled: bool = True,
) -> tuple[Notifier, FakeChannel]:
    """`Notifier` real con la vía falsa; `db` activa el renderer de resultados."""
    channel = channel or FakeChannel()
    renderers = {}
    if db is not None:
        renderers["results"] = results_email_renderer(db, tz)
    notifier = Notifier(
        path,
        app_name="Rastro",
        tz=tz,
        email_renderers=renderers,
        clock=clock,
        channels={"email": channel},
    )
    if enabled:
        notifier.import_channel("email", {}, {"urgent": "now", "normal": "now", "info": "now"})
    return notifier, channel


def flush(notifier: Notifier, clock, *, seconds: float = BATCH_SECONDS) -> int:
    """Da un ciclo de envío del notificador avanzando solo su reloj y lo restaura."""
    saved = clock.now
    clock.now = saved + timedelta(seconds=seconds)
    try:
        return notifier.tick()
    finally:
        clock.now = saved


def sent_count(channel: FakeChannel) -> int:
    return len(channel.sent)


__all__ = ["ChannelError", "FakeChannel", "flush", "make_notifier", "sent_count"]
