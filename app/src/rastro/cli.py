"""Orden de consola `rastro`: servidor y contraseña del portal."""

import argparse
import getpass
import logging
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import uvicorn

from rastro import __version__
from rastro.config import Config, ConfigError, load_config
from rastro.db import Database
from rastro.web import create_app
from rastro.web.auth import hash_password

# Inyectable en pruebas: `getpass` real en producción.
_getpass = getpass.getpass

MIN_PASSWORD_LENGTH = 8


def main(argv: list[str] | None = None) -> int:
    """Punto de entrada de la orden; devuelve el código de salida."""
    parser = _parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 2

    if args.command == "version":
        print(__version__)
        return 0

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        return 2

    if args.command == "run":
        return _run(config, args)
    else:
        return _set_password(config, args.username)


def _parser() -> argparse.ArgumentParser:
    """Construye el analizador con la opción global y los subórdenes."""
    parser = argparse.ArgumentParser(
        prog="rastro",
        description="Monitor de precios con portal web propio.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="RUTA",
        help="fichero TOML de configuración (si falta, RASTRO_CONFIG o defecto)",
    )
    subparsers = parser.add_subparsers(dest="command")

    run = subparsers.add_parser("run", help="arranca el servidor web")
    run.add_argument("--host", default=None, help="dirección de escucha")
    run.add_argument("--port", type=int, default=None, help="puerto de escucha")
    run.add_argument("--mock", action="store_true", help="sin salir a las tiendas")

    password = subparsers.add_parser(
        "set-password", help="restablece la contraseña de un usuario"
    )
    password.add_argument("username", metavar="USUARIO")

    subparsers.add_parser("version", help="muestra la versión y sale")
    return parser


def _run(config: Config, args: argparse.Namespace) -> int:
    """Arranca uvicorn con la configuración ya cargada."""
    config = _with_overrides(config, args)
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        app = create_app(config)
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        return 2
    print(
        f"Rastro en http://{config.host}:{config.port} "
        f"(modo {config.mode}, datos en {config.data_dir})"
    )
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        workers=1,
        proxy_headers=True,
    )
    return 0


def _with_overrides(config: Config, args: argparse.Namespace) -> Config:
    """Aplica host, puerto y mock solo cuando vienen en la línea de órdenes."""
    changes: dict[str, object] = {}
    if args.host is not None:
        changes["host"] = args.host
    if args.port is not None:
        changes["port"] = args.port
    if args.mock:
        changes["mode"] = "mock"
    return replace(config, **changes) if changes else config


def _set_password(config: Config, username: str) -> int:
    """Pide y guarda la contraseña del usuario, creándolo si no existe."""
    password = _getpass("Contraseña: ")
    repeat = _getpass("Repite la contraseña: ")
    if password != repeat:
        print("Las contraseñas no coinciden", file=sys.stderr)
        return 1
    if len(password) < MIN_PASSWORD_LENGTH:
        print(
            f"La contraseña necesita {MIN_PASSWORD_LENGTH} caracteres o más",
            file=sys.stderr,
        )
        return 1

    db = Database(config.db_path)
    db.init()
    password_hash = hash_password(password)
    user = db.get_user_by_name(username)
    if user is None:
        db.create_user(username, password_hash, datetime.now(timezone.utc))
    else:
        db.set_password_hash(user.id, password_hash)
    print(f"Contraseña guardada para {username}")
    return 0
