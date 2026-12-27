"""Túnel SSH de salida: ajustes, clave, huella, proceso `ssh` y estado."""

import base64
import binascii
import hashlib
import ipaddress
import logging
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rastro.config import PROXY_NAME_RE
from rastro.egress import Route

_log = logging.getLogger(__name__)

SETTING_TUNNEL_ENABLED = "tunnel_enabled"
SETTING_TUNNEL_NAME = "tunnel_name"
SETTING_TUNNEL_HOST = "tunnel_host"
SETTING_TUNNEL_PORT = "tunnel_port"
SETTING_TUNNEL_USER = "tunnel_user"
SETTING_TUNNEL_KNOWN_HOSTS = "tunnel_known_hosts"
SETTING_TUNNEL_PENDING_HOSTS = "tunnel_pending_hosts"

DEFAULT_NAME = "tunel"
DEFAULT_PORT = 22
MIN_PORT = 1
MAX_PORT = 65535
MAX_HOST_LENGTH = 255
MAX_USER_LENGTH = 64
MAX_NAME_LENGTH = 64

TUNNEL_DIRNAME = "tunnel"
KEY_FILENAME = "id_ed25519"
KNOWN_HOSTS_FILENAME = "known_hosts"

INITIAL_RETRY_SECONDS = 5.0
MAX_RETRY_SECONDS = 300.0
CONNECT_TIMEOUT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 0.1
SCAN_TIMEOUT_SECONDS = 20
PROBE_TIMEOUT_SECONDS = 0.5
TERMINATE_TIMEOUT_SECONDS = 2.0

_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]*$")
_USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
_KEY_TYPE_NAMES = {
    "ssh-ed25519": "ED25519",
    "ssh-rsa": "RSA",
    "ssh-dss": "DSA",
}


@dataclass(frozen=True)
class TunnelSettings:
    """Ajustes guardados del túnel."""

    enabled: bool
    name: str
    host: str
    port: int
    user: str
    known_hosts: str      # "" = huella sin aceptar
    pending_hosts: str    # "" = nada pendiente


@dataclass(frozen=True)
class TunnelStatus:
    """Estado actual del túnel."""

    kind: str             # "off" | "untrusted" | "connecting" | "connected" | "error"
    detail: str = ""      # en castellano; solo en "error"


def _valid_host(host: str) -> bool:
    """Host válido: nombre DNS, IPv4 o IPv6; nunca empieza por guion."""
    if not host or len(host) > MAX_HOST_LENGTH or host.startswith("-"):
        return False
    if any(character.isspace() for character in host):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return _HOST_RE.fullmatch(host) is not None
    return True


def parse_form(
    name: object,
    host: object,
    port: object,
    user: object,
    reserved: Collection[str],
) -> tuple[dict, dict[str, str]]:
    """Limpia y valida los campos del formulario del túnel."""
    clean_name = str(name or "").strip()
    clean_host = str(host or "").strip()
    clean_port = str(port or "").strip()
    clean_user = str(user or "").strip()
    errors: dict[str, str] = {}
    port_value: object = clean_port
    if not clean_name:
        errors["tunnel_name"] = "Escribe un nombre para el túnel."
    elif len(clean_name) > MAX_NAME_LENGTH:
        errors["tunnel_name"] = "El nombre no puede pasar de 64 caracteres."
    elif (
        clean_name == "directa"
        or clean_name in reserved
        or PROXY_NAME_RE.fullmatch(clean_name) is None
    ):
        errors["tunnel_name"] = (
            "Nombre no válido: minúsculas, dígitos, «-» o «_», distinto de "
            "«directa» y de los proxies."
        )
    if not clean_host:
        errors["tunnel_host"] = "Escribe el servidor."
    elif not _valid_host(clean_host):
        errors["tunnel_host"] = (
            "Servidor no válido: un nombre DNS o una dirección IP, sin opciones."
        )
    if not clean_user:
        errors["tunnel_user"] = "Escribe el usuario."
    elif len(clean_user) > MAX_USER_LENGTH or _USER_RE.fullmatch(clean_user) is None:
        errors["tunnel_user"] = (
            "Usuario no válido: letras, dígitos, «_», «.» o «-»."
        )
    if not clean_port.isdecimal() or len(clean_port) > 5:
        errors["tunnel_port"] = "Puerto no válido: usa un número del 1 al 65535."
    else:
        number = int(clean_port)
        port_value = number
        if not MIN_PORT <= number <= MAX_PORT:
            errors["tunnel_port"] = "Puerto no válido: usa un número del 1 al 65535."
    values = {
        "tunnel_name": clean_name,
        "tunnel_host": clean_host,
        "tunnel_port": port_value,
        "tunnel_user": clean_user,
    }
    return values, errors


def _key_type_name(key_type: str) -> str:
    if key_type in _KEY_TYPE_NAMES:
        return _KEY_TYPE_NAMES[key_type]
    if key_type.startswith("ecdsa-sha2-"):
        return "ECDSA"
    return key_type.upper()


def fingerprints(known_hosts: str) -> list[tuple[str, str]]:
    """Pares `(tipo, SHA256:…)` de las claves en líneas de `known_hosts`."""
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_line in (known_hosts or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        key_type, encoded = parts[1], parts[2]
        try:
            blob = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            continue
        digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii")
        item = (_key_type_name(key_type), f"SHA256:{digest.rstrip('=')}")
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def explain(stderr: str) -> str:
    """Traduce el error de `ssh` a un mensaje claro en castellano."""
    text = stderr or ""
    lower = text.lower()
    if "permission denied" in lower:
        return (
            "El servidor no admite la clave: añade la clave pública a "
            "authorized_keys del usuario en el servidor."
        )
    if (
        "host key verification failed" in lower
        or "identification has changed" in lower
    ):
        return (
            "La huella del servidor no coincide con la aceptada: vuelve a "
            "leerla y compruébala."
        )
    if (
        "could not resolve hostname" in lower
        or "name or service not known" in lower
    ):
        return "No se encuentra el servidor: revisa el nombre."
    if "connection refused" in lower:
        return "El servidor rechazó la conexión: revisa el puerto."
    if "timed out" in lower:
        return "La conexión con el servidor agotó el tiempo de espera."
    if "no route to host" in lower or "network is unreachable" in lower:
        return "No hay camino hasta el servidor: revisa la red."
    if "administratively prohibited" in lower:
        return "El servidor no permite reenviar puertos."
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else "ssh terminó sin decir por qué"


def _host_key_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _default_scan(host: str, port: int) -> str:
    """Lee la huella con `ssh-keyscan`, sin shell y con tiempo máximo.

    Lanza `RuntimeError` con la causa en castellano si no se puede leer.
    """
    try:
        result = subprocess.run(
            ["ssh-keyscan", "-T", "10", "-p", str(port), host],
            capture_output=True,
            text=True,
            timeout=SCAN_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Falta el programa ssh-keyscan en esta máquina (paquete openssh-client)"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("El servidor no contestó a tiempo.") from exc
    if not _host_key_lines(result.stdout):
        errors = "\n".join(_host_key_lines(result.stderr))
        raise RuntimeError(
            explain(errors) if errors else "El servidor no contestó con ninguna clave."
        )
    return result.stdout


def _default_spawn(argv: list[str], stderr_file):
    """Lanza `ssh` sin stdin ni stdout y con stderr a un fichero."""
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=stderr_file,
    )


def _default_probe(port: int) -> bool:
    """True si el puerto local acepta conexiones."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=PROBE_TIMEOUT_SECONDS):
            return True
    except OSError:
        return False


def _quote_option(value: str) -> str:
    """Entre comillas dobles el valor de `-o` que tiene espacios."""
    return f'"{value}"' if any(character.isspace() for character in value) else value


class Tunnel:
    """Un solo túnel SSH con su supervisor, estado y clave."""

    def __init__(
        self,
        db,
        data_dir: Path,
        socks_port: int,
        event: Callable[..., None],
        clock,
        *,
        spawn=None,
        scan=None,
        probe=None,
        enabled_in_mode: bool = True,
    ) -> None:
        self._db = db
        self._data_dir = Path(data_dir)
        self._socks_port = socks_port
        self._event = event
        self._clock = clock
        self._spawn = spawn if spawn is not None else _default_spawn
        self._scan = scan if scan is not None else _default_scan
        self._probe_fn = probe if probe is not None else _default_probe
        self._enabled_in_mode = enabled_in_mode
        self._cond = threading.Condition()
        self._generation = 0
        self._stop_requested = False
        self._status = TunnelStatus("off")
        self._thread: threading.Thread | None = None
        self._process = None
        self._stderr_file = None
        self._key_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        # Solo los toca el hilo supervisor.
        self._retry_delay = INITIAL_RETRY_SECONDS
        self._warned = False

    # --- ajustes y clave ---------------------------------------------------

    def settings(self) -> TunnelSettings:
        """Lee los ajustes guardados del túnel."""
        db = self._db
        enabled = db.get_setting(SETTING_TUNNEL_ENABLED) == "1"
        name = db.get_setting(SETTING_TUNNEL_NAME) or DEFAULT_NAME
        host = db.get_setting(SETTING_TUNNEL_HOST) or ""
        raw_port = db.get_setting(SETTING_TUNNEL_PORT)
        try:
            port = int(raw_port) if raw_port is not None else DEFAULT_PORT
        except ValueError:
            port = DEFAULT_PORT
        if not MIN_PORT <= port <= MAX_PORT:
            port = DEFAULT_PORT
        user = db.get_setting(SETTING_TUNNEL_USER) or ""
        known_hosts = db.get_setting(SETTING_TUNNEL_KNOWN_HOSTS) or ""
        pending_hosts = db.get_setting(SETTING_TUNNEL_PENDING_HOSTS) or ""
        return TunnelSettings(
            enabled, name, host, port, user, known_hosts, pending_hosts
        )

    def save(
        self, *, enabled: bool, name: str, host: str, port: int, user: str
    ) -> None:
        """Guarda los ajustes; si cambia host o puerto, borra la huella."""
        db = self._db
        with self._settings_lock:
            before = self.settings()
            db.set_setting(SETTING_TUNNEL_ENABLED, "1" if enabled else None)
            db.set_setting(SETTING_TUNNEL_NAME, name or None)
            db.set_setting(SETTING_TUNNEL_HOST, host or None)
            db.set_setting(SETTING_TUNNEL_PORT, str(port))
            db.set_setting(SETTING_TUNNEL_USER, user or None)
            if before.host != host or before.port != port:
                db.set_setting(SETTING_TUNNEL_KNOWN_HOSTS, None)
                db.set_setting(SETTING_TUNNEL_PENDING_HOSTS, None)
        self._notify()

    def scan_host(self) -> bool:
        """Lee la huella y la deja pendiente; si no puede, False y la causa en Actividad."""
        if not self._enabled_in_mode:
            return False
        asked = self.settings()
        if not asked.host:
            return False
        try:
            lines = _host_key_lines(self._scan(asked.host, asked.port) or "")
        except Exception as exc:  # noqa: BLE001 - la lectura falla sin tumbar el portal
            _log.warning("No se pudo leer la huella de %s", asked.host, exc_info=True)
            self._emit("warning", f"Túnel: no se pudo leer la huella de {asked.host}. {exc}")
            return False
        if not lines:
            return False
        with self._settings_lock:
            now = self.settings()
            if (now.host, now.port) != (asked.host, asked.port):
                return False  # la huella es de un servidor que ya no es el guardado
            self._db.set_setting(SETTING_TUNNEL_PENDING_HOSTS, "\n".join(lines))
        return True

    def trust(self, pending: str) -> bool:
        """Acepta la huella solo si coincide exactamente con la pendiente."""
        # El navegador envía los saltos de línea del formulario como CRLF.
        shown = "\n".join(pending.splitlines())
        with self._settings_lock:
            stored = self.settings().pending_hosts
            if not shown or shown != stored:
                return False
            self._db.set_setting(SETTING_TUNNEL_KNOWN_HOSTS, stored)
            self._db.set_setting(SETTING_TUNNEL_PENDING_HOSTS, None)
        self._notify()
        return True

    def _tunnel_dir(self) -> Path:
        return self._data_dir / TUNNEL_DIRNAME

    def _key_path(self) -> Path:
        return self._tunnel_dir() / KEY_FILENAME

    def _known_hosts_path(self) -> Path:
        return self._tunnel_dir() / KNOWN_HOSTS_FILENAME

    def _ensure_dir(self) -> Path:
        directory = self._tunnel_dir()
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        return directory

    def _write_key(self) -> None:
        directory = self._ensure_dir()
        private = Ed25519PrivateKey.generate()
        raw = private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )
        # Se escribe aparte y se cambia de golpe: nunca queda una clave a medias.
        descriptor, temporary = tempfile.mkstemp(dir=directory)  # mkstemp crea con 0600
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(raw)
            os.replace(temporary, directory / KEY_FILENAME)
        except OSError:
            os.unlink(temporary)
            raise

    def _read_public_key(self) -> str:
        path = self._key_path()
        raw = path.read_bytes()
        private = serialization.load_ssh_private_key(raw, password=None)
        public = private.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        return f"{public.decode('ascii')} rastro"

    def public_key(self) -> str:
        """Clave pública `ssh-ed25519 AAAA… rastro`; crea la clave si no existe."""
        with self._key_lock:
            self._ensure_dir()
            path = self._key_path()
            if not path.exists():
                self._write_key()
            else:
                os.chmod(path, 0o600)
            return self._read_public_key()

    def renew_key(self) -> None:
        """Genera una clave nueva y avisa al supervisor para reabrir el túnel."""
        with self._key_lock:
            self._write_key()
        self._notify()

    # --- estado e hilo -----------------------------------------------------

    def status(self) -> TunnelStatus:
        if not self._enabled_in_mode:
            return TunnelStatus("off")
        with self._cond:
            return self._status

    def route(self) -> Route | None:
        """Ruta SOCKS5 del túnel solo mientras está conectado."""
        if not self._enabled_in_mode or self.status().kind != "connected":
            return None
        name = self.settings().name
        return Route(name, f"socks5h://127.0.0.1:{self._socks_port}")

    def _set_status(self, kind: str, detail: str = "") -> None:
        with self._cond:
            self._status = TunnelStatus(kind, detail)

    def _notify(self) -> None:
        with self._cond:
            self._generation += 1
            self._cond.notify_all()

    def _generation_now(self) -> int:
        with self._cond:
            return self._generation

    def _stopping(self) -> bool:
        with self._cond:
            return self._stop_requested

    def _wait(self, seconds: float | None, generation: int) -> None:
        """Duerme hasta que pase el tiempo, cambien los ajustes o se pida parar."""
        with self._cond:
            self._cond.wait_for(
                lambda: self._stop_requested or self._generation != generation,
                timeout=seconds,
            )

    def _interrupted(self, generation: int) -> bool:
        with self._cond:
            return self._stop_requested or self._generation != generation

    def start(self) -> None:
        """Arranca el hilo supervisor (daemon)."""
        if not self._enabled_in_mode:
            return
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested = False
            self._status = TunnelStatus("off")
            self._thread = threading.Thread(
                target=self._supervise, name="rastro-tunnel", daemon=True
            )
            thread = self._thread
        thread.start()

    def stop(self) -> None:
        """Corta `ssh` y espera al hilo supervisor."""
        with self._cond:
            self._stop_requested = True
            self._generation += 1
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=TERMINATE_TIMEOUT_SECONDS * 2)
            if thread.is_alive():
                self._terminate_process(self._process)
                thread.join(timeout=TERMINATE_TIMEOUT_SECONDS)
        with self._cond:
            self._thread = None
            self._status = TunnelStatus("off")

    def _emit(self, level: str, message: str) -> None:
        try:
            self._event(level, message, self._clock())
        except Exception:  # noqa: BLE001 - un aviso roto no tumba el túnel
            _log.exception("No se pudo registrar el evento del túnel")

    # --- proceso ssh -------------------------------------------------------

    def _ssh_command(self, settings: TunnelSettings) -> list[str]:
        known_hosts = str(self._known_hosts_path())
        options = [
            "BatchMode=yes",
            "IdentitiesOnly=yes",
            "IdentityAgent=none",
            "StrictHostKeyChecking=yes",
            f"UserKnownHostsFile={_quote_option(known_hosts)}",
            f"GlobalKnownHostsFile={_quote_option(os.devnull)}",
            "ExitOnForwardFailure=yes",
            "ConnectTimeout=15",
            "ServerAliveInterval=30",
            "ServerAliveCountMax=3",
        ]
        command = [
            "ssh",
            "-F",
            "none",
            "-N",
            "-D",
            f"127.0.0.1:{self._socks_port}",
            "-p",
            str(settings.port),
            "-i",
            str(self._key_path()),
            "-l",
            settings.user,
        ]
        for option in options:
            command.extend(["-o", option])
        command.extend(["--", settings.host])
        return command

    def _prepare_files(self, settings: TunnelSettings) -> None:
        directory = self._ensure_dir()
        self.public_key()
        content = settings.known_hosts
        if content and not content.endswith("\n"):
            content += "\n"
        path = directory / KNOWN_HOSTS_FILENAME
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)

    def _terminate_process(self, process) -> None:
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=TERMINATE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=TERMINATE_TIMEOUT_SECONDS)

    def _close_process(self) -> None:
        process, self._process = self._process, None
        stderr_file, self._stderr_file = self._stderr_file, None
        try:
            self._terminate_process(process)
        except (OSError, subprocess.SubprocessError):
            _log.exception("No se pudo cerrar el proceso ssh del túnel")
        if stderr_file is not None:
            stderr_file.close()

    def _failure_text(self) -> str:
        self._stderr_file.seek(0)
        return explain(self._stderr_file.read().decode("utf-8", errors="replace"))

    # --- supervisor --------------------------------------------------------

    def _supervise(self) -> None:
        last_generation = None
        try:
            while not self._stopping():
                # Antes que los ajustes: un cambio posterior se ve como generación nueva.
                generation = self._generation_now()
                if generation != last_generation:
                    last_generation = generation
                    self._retry_delay = INITIAL_RETRY_SECONDS
                    self._warned = False
                name = DEFAULT_NAME
                try:
                    settings = self.settings()
                    name = settings.name
                    failure = self._attempt(settings, generation)
                except Exception as exc:  # noqa: BLE001 - el hilo no debe morir
                    _log.exception("Fallo inesperado del hilo del túnel")
                    failure = str(exc) or "Fallo inesperado del túnel."
                if failure is not None:
                    self._set_status("error", failure)
                self._close_process()
                if failure is not None:
                    self._pause_after_failure(name, failure, generation)
        finally:
            self._close_process()

    def _attempt(self, settings: TunnelSettings, generation: int) -> str | None:
        """Un intento completo; devuelve la causa si falla y None si lo interrumpen."""
        if not settings.enabled or not settings.known_hosts.strip():
            self._set_status("untrusted" if settings.enabled else "off")
            self._wait(None, generation)
            return None
        if self._probe_fn(self._socks_port):
            return (
                f"El puerto local {self._socks_port} está ocupado. "
                "Ciérralo o cambia tunnel_socks_port."
            )
        self._set_status("connecting")
        self._prepare_files(settings)
        self._stderr_file = tempfile.TemporaryFile()
        try:
            self._process = self._spawn(self._ssh_command(settings), self._stderr_file)
        except FileNotFoundError:
            return "Falta el programa ssh en esta máquina (paquete openssh-client)"
        failure = self._wait_until_open(generation)
        if failure is not None or self._interrupted(generation):
            return failure
        self._set_status("connected")
        self._emit("info", f"Túnel {settings.name} conectado")
        self._retry_delay = INITIAL_RETRY_SECONDS
        self._warned = False
        while not self._interrupted(generation):
            if self._process.poll() is not None:
                return self._failure_text()
            self._wait(POLL_INTERVAL_SECONDS, generation)
        self._set_status("connecting")  # la ruta deja de ofrecerse antes de cortar ssh
        return None

    def _wait_until_open(self, generation: int) -> str | None:
        """Espera a que el puerto local abra; devuelve la causa si no lo consigue."""
        deadline = time.monotonic() + CONNECT_TIMEOUT_SECONDS
        while not self._interrupted(generation):
            is_open = self._probe_fn(self._socks_port)
            if self._process.poll() is not None:
                return self._failure_text()
            if is_open:
                return None
            if time.monotonic() >= deadline:
                return "La conexión con el servidor agotó el tiempo de espera."
            self._wait(POLL_INTERVAL_SECONDS, generation)
        return None

    def _pause_after_failure(self, name: str, detail: str, generation: int) -> None:
        if not self._warned:
            self._emit("warning", f"Túnel {name} caído: {detail}")
            self._warned = True
        self._wait(self._retry_delay, generation)
        self._retry_delay = min(self._retry_delay * 2, MAX_RETRY_SECONDS)
