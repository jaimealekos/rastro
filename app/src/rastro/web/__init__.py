"""Portal FastAPI de Rastro: portal web, rutas y arranque del monitor."""

import asyncio
import hashlib
import logging
import random
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from rastro._vendor.notificaciones import Notifier
from rastro._vendor.notificaciones import __version__ as notificaciones_version
from rastro._vendor.notificaciones.fastapi import (
    create_router as create_notifier_router,
)
from rastro.config import Config, load_or_create_secret
from rastro.db import (
    SETTING_ALERT_TO,
    SETTING_DEFAULT_REFRESH_HOURS,
    SETTING_SMTP_APP_PASSWORD,
    SETTING_SMTP_USER,
    Database,
)
from rastro.discogs_auth import SETTING_DISCOGS_TOKEN, DiscogsAuth
from rastro.ebay_auth import SETTING_EBAY_APP_ID, SETTING_EBAY_CERT_ID, EbayAuth
from rastro.ebay_deletion import DeletionNotices
from rastro.egress import Route, routes_from
from rastro.fetcher import CurlTransport, Reader, Transport, make_reader
from rastro.guard import StoreGuard
from rastro.monitor import Monitor, utc_now
from rastro.searchmail import results_email_renderer
from rastro.searches import replace as replace_source
from rastro.searches.wallapop import WallapopSearch
from rastro.searchwatch import (
    NOTIFY_DAILY,
    SETTING_SEARCH_DIGEST_HOUR,
    SETTING_SEARCH_NOTIFY_MODE,
    SearchWatcher,
    effective_digest_hour,
    normalize_notify_mode,
)
from rastro.tunnel import Tunnel
from rastro.web import ebay_routes, routes, search_routes, views
from rastro.web.auth import SESSION_COOKIE, Flashes, LoginLimiter, Sessions

_log = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

# Caracteres hexadecimales del hash de contenido que versiona los estáticos.
ASSET_HASH_LENGTH = 10


def make_asset_url(static_dir: Path) -> Callable[[str], str]:
    """`asset_url('app.js')` da '/static/app.js?v=<hash>' con el hash del contenido.

    Los hashes se calculan una vez al crear la app: si el fichero cambia, hay
    que reiniciar, igual que con el resto del código.
    """
    versions = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()[:ASSET_HASH_LENGTH]
        for path in static_dir.iterdir()
        if path.is_file()
    }

    def asset_url(name: str) -> str:
        return f"/static/{name}?v={versions[name]}"

    return asset_url


_OLD_SETTING_KEYS = (
    SETTING_SMTP_USER,
    SETTING_SMTP_APP_PASSWORD,
    SETTING_ALERT_TO,
    SETTING_SEARCH_NOTIFY_MODE,
    SETTING_SEARCH_DIGEST_HOUR,
    "last_digest_date",
)


def migrate_old_settings(notifier: Notifier, db: Database, config: Config) -> None:
    """Pasa la cuenta de Gmail y sus preferencias antiguas a la vía de notificaciones.

    Solo borra las claves viejas cuando la importación ha terminado (o la vía ya
    existía); si algo falla, se conservan para reintentar en el siguiente arranque.
    """
    user = db.get_setting(SETTING_SMTP_USER)
    password = db.get_setting(SETTING_SMTP_APP_PASSWORD)
    if not user or not password:
        return
    rhythm = normalize_notify_mode(db.get_setting(SETTING_SEARCH_NOTIFY_MODE))
    values = {
        "user": user,
        "password": password,
        "to": db.get_setting(SETTING_ALERT_TO) or "",
        "host": f"{config.smtp_host}:{config.smtp_port}",
    }
    try:
        # Antes de importar, por si se corta entre medias; si el usuario ya ha
        # configurado una vía a mano, su hora manda.
        if not notifier.is_active():
            notifier.set_digest_time(effective_digest_hour(db, config))
        notifier.import_channel(
            "email",
            values,
            {
                "urgent": "now",
                "normal": "now",
                "info": "daily" if rhythm == NOTIFY_DAILY else "now",
            },
        )
    except Exception:
        _log.exception(
            "No se pudo migrar la configuración antigua de correo; se conserva"
        )
        db.add_event(
            "error",
            "No se pudo pasar tu cuenta de correo a las notificaciones nuevas: "
            "configúrala en Ajustes",
            utc_now(),
        )
        return
    db.delete_settings(_OLD_SETTING_KEYS)


def _require_api_session(request: Request) -> None:
    """Exige sesión en la API de notificaciones y origen propio en sus POST."""
    if request.method == "POST" and not routes._origin_ok(request):
        raise HTTPException(status_code=403, detail="Origen no permitido")
    state = request.app.state
    session = state.sessions.read(request.cookies.get(SESSION_COOKIE))
    if session is None:
        raise HTTPException(status_code=401, detail="Inicia sesión.")
    user_id, epoch = session
    user = state.db.get_user(user_id)
    if user is None or user.session_epoch != epoch:
        raise HTTPException(status_code=401, detail="Inicia sesión.")


def create_app(
    config: Config,
    *,
    reader: Reader | None = None,
    clock: Callable[[], datetime] = utc_now,
    start_monitor: bool = True,
    deletion_transport: Transport | None = None,
) -> FastAPI:
    """Construye la aplicación con su base, secreto, plantillas y monitor."""
    db = Database(config.db_path)
    db.init()
    secret = load_or_create_secret(config.data_dir)
    tz = ZoneInfo(config.timezone)
    if db.get_setting(SETTING_DEFAULT_REFRESH_HOURS) is None:
        db.set_setting(
            SETTING_DEFAULT_REFRESH_HOURS, str(config.default_refresh_hours)
        )
    replace_source(
        WallapopSearch(config.wallapop_latitude, config.wallapop_longitude)
    )
    ebay_auth = EbayAuth(lambda: _ebay_credentials(db), clock)
    discogs_auth = DiscogsAuth(lambda: _discogs_token(db))
    deletion_notices = DeletionNotices(
        db,
        ebay_auth,
        deletion_transport if deletion_transport is not None else CurlTransport(),
        clock,
        config.request_timeout_seconds,
    )
    tunnel = Tunnel(
        db,
        config.data_dir,
        config.tunnel_socks_port,
        db.add_event,
        clock,
        enabled_in_mode=config.mode != "mock",
    )

    tunnel_routes_seen: dict[str, Route] = {}  # rutas del túnel ya ofrecidas, por nombre

    def current_routes() -> tuple[Route, ...]:
        extra = tunnel.route()
        if extra is None:
            return routes_from(config)
        tunnel_routes_seen[extra.name] = extra
        return routes_from(config) + (extra,)

    def known_routes() -> tuple[Route, ...]:
        return routes_from(config) + tuple(tunnel_routes_seen.values())

    reader = (
        reader
        if reader is not None
        else make_reader(
            config,
            recorder=db.record_request,
            auth_providers={"ebay": ebay_auth, "discogs": discogs_auth},
            routes=current_routes,
            known_routes=known_routes,
        )
    )
    rng = random.Random()
    guard = StoreGuard(
        db, config, reader, clock, rng, tz, db.add_event, routes=current_routes
    )
    notifier = Notifier(
        config.data_dir / "notificaciones.db",
        app_name="Rastro",
        tz=tz,
        email_renderers={"results": results_email_renderer(db, tz)},
        clock=clock,
        on_event=lambda level, text: db.add_event(level, text, clock()),
    )
    migrate_old_settings(notifier, db, config)
    watcher = SearchWatcher(db, config, reader, guard, notifier, clock, rng, tz)
    monitor = Monitor(
        db,
        config,
        reader,
        notifier,
        clock,
        rng=rng,
        guard=guard,
        watcher=watcher,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task: asyncio.Task | None = None
        tunnel.start()
        if start_monitor and config.mode != "mock":
            notifier.start()
        if start_monitor:
            task = asyncio.create_task(monitor.run_forever())
        try:
            yield
        finally:
            try:
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            finally:
                notifier.stop()
                tunnel.stop()

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.config = config
    app.state.db = db
    app.state.notifier = notifier
    app.state.monitor = monitor
    app.state.reader = reader
    app.state.guard = guard
    app.state.watcher = watcher
    app.state.ebay_auth = ebay_auth
    app.state.discogs_auth = discogs_auth
    app.state.deletion_notices = deletion_notices
    app.state.tunnel = tunnel
    app.state.routes = current_routes
    app.state.sessions = Sessions(secret, config.session_days)
    app.state.flashes = Flashes(secret)
    app.state.login_limiter = LoginLimiter(clock)
    app.state.tz = tz
    app.state.clock = clock
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.state.templates.env.globals["asset_url"] = make_asset_url(STATIC_DIR)
    app.state.templates.env.globals["notificaciones_version"] = notificaciones_version
    app.state.templates.env.filters["safe_url"] = views.safe_url
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")
    app.include_router(routes.router)
    app.include_router(search_routes.router)
    app.include_router(ebay_routes.router)
    app.include_router(
        create_notifier_router(
            notifier, dependencies=(Depends(_require_api_session),)
        ),
        prefix="/notificaciones",
    )
    app.add_exception_handler(Exception, _internal_error)
    return app


def _ebay_credentials(db: Database) -> tuple[str, str] | None:
    """App ID y Cert ID guardados en Ajustes; `None` si falta alguno."""
    app_id = db.get_setting(SETTING_EBAY_APP_ID)
    cert_id = db.get_setting(SETTING_EBAY_CERT_ID)
    if app_id and cert_id:
        return app_id, cert_id
    return None


def _discogs_token(db: Database) -> str | None:
    """Token personal de Discogs guardado en Ajustes; `None` si falta."""
    return db.get_setting(SETTING_DISCOGS_TOKEN) or None


async def _internal_error(request: Request, exc: Exception) -> PlainTextResponse:
    """Registra la traza y responde sin enseñarla al navegador."""
    _log.exception("Error no previsto en %s", request.url.path)
    return PlainTextResponse(
        "Error interno. Mira el registro del servidor.", status_code=500
    )
