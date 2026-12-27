"""Pruebas del módulo `tunnel` (sin red, sin ssh real)."""

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
import stat

import pytest
from cryptography.hazmat.primitives import serialization

from rastro.db import Database
from rastro.egress import Route
from rastro.tunnel import (
    SETTING_TUNNEL_KNOWN_HOSTS,
    SETTING_TUNNEL_PENDING_HOSTS,
    Tunnel,
    TunnelStatus,
    explain,
    fingerprints,
    parse_form,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
KEY_BLOB = "AAAAC3NzaC1lZDI1NTE5AAAAIKYt+FOS0zi+k6NIBhO1/xJ+Lqfju1KYlA2PyZobbxZO"
KEY_FINGERPRINT = "SHA256:QaRVi+v+lU8NOhSg+iFsBAlLWzK8eFKz9oJgDB1hGEY"
KNOWN_LINE = f"servidor.example ssh-ed25519 {KEY_BLOB}"


class FakeProcess:
    """Proceso ssh falso: vivo hasta que se termina o se apaga a mano."""

    def __init__(self) -> None:
        self.returncode = None
        self.terminated = threading.Event()
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15
        self.terminated.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.terminated.set()

    def wait(self, timeout=None):
        return self.returncode

    def crash(self, code: int = 1) -> None:
        self.returncode = code


class ScriptedSpawn:
    """Simula el lanzamiento de `ssh` según un guion de intentos."""

    def __init__(self, script=None) -> None:
        self.calls: list[list[str]] = []
        self.processes: list[FakeProcess] = []
        self.script = script or []

    def __call__(self, argv, stderr_file):
        index = len(self.processes)
        spec = self.script[index] if index < len(self.script) else "alive"
        self.calls.append(list(argv))
        process = FakeProcess()
        if spec == "alive":
            pass
        elif isinstance(spec, tuple):
            _, text = spec
            process.returncode = 1
            stderr_file.write(text.encode("utf-8"))
            stderr_file.flush()
        else:
            process.returncode = 1
        self.processes.append(process)
        return process


class FakeProbe:
    """Puerto local listo si el último proceso falso está vivo."""

    def __init__(self, spawn: ScriptedSpawn | None = None) -> None:
        self.spawn = spawn
        self.ready = True
        self.calls: list[int] = []

    def __call__(self, port: int) -> bool:
        self.calls.append(port)
        if self.spawn is None or not self.spawn.processes:
            return False
        if not self.ready:
            return False
        process = self.spawn.processes[-1]
        return process.poll() is None


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, str, datetime]] = []

    def __call__(self, level, message, at, *args, **kwargs) -> None:
        self.items.append((level, message, at))


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    return db


def _tunnel(
    tmp_path: Path,
    *,
    spawn=None,
    scan=None,
    probe=None,
    enabled_in_mode: bool = True,
    events: Events | None = None,
):
    events = events if events is not None else Events()
    tunnel = Tunnel(
        _db(tmp_path),
        tmp_path / "data",
        18080,
        events,
        lambda: NOW,
        spawn=spawn or ScriptedSpawn(),
        scan=scan or (lambda host, port: None),
        probe=probe or FakeProbe(),
        enabled_in_mode=enabled_in_mode,
    )
    return tunnel, events


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _fast_wait(tunnel: Tunnel, recorded: list[float] | None = None) -> None:
    original = tunnel._wait

    def wait(seconds: float | None, generation: int) -> None:
        if recorded is not None and seconds is not None and seconds >= 1.0:
            recorded.append(seconds)
        original(0.005 if seconds is None else min(seconds, 0.005), generation)

    tunnel._wait = wait  # type: ignore[method-assign]


def _enable_tunnel(tunnel: Tunnel, *, host: str = "servidor.example") -> None:
    tunnel.save(enabled=True, name="tunel", host=host, port=2222, user="rastro")
    tunnel._db.set_setting(SETTING_TUNNEL_KNOWN_HOSTS, KNOWN_LINE)


# --- 1. validación --------------------------------------------------------


def test_parse_form_limpia_y_acepta_valores_validos() -> None:
    values, errors = parse_form(
        " tunel ", " servidor.example ", " 2222 ", " rastro ", set()
    )
    assert errors == {}
    assert values == {
        "tunnel_name": "tunel",
        "tunnel_host": "servidor.example",
        "tunnel_port": 2222,
        "tunnel_user": "rastro",
    }


def test_parse_form_acepta_ipv6_que_empieza_por_dos_puntos() -> None:
    values, errors = parse_form("tunel", "::1", "22", "rastro", set())
    assert errors == {}
    assert values["tunnel_host"] == "::1"


@pytest.mark.parametrize(
    "host",
    [
        "-oProxyCommand=id",
        "host con espacio",
        "host\ncon\nsalto",
        "host.example;id",
        "",
        "a" * 256,
    ],
)
def test_parse_form_rechaza_hosts_peligrosos_o_invalidos(host: str) -> None:
    _, errors = parse_form("tunel", host, "22", "rastro", set())
    assert "tunnel_host" in errors


@pytest.mark.parametrize(
    "user",
    ["-oProxyCommand=id", "con espacio", "con\nsalto", "", "a" * 65, "a;b"],
)
def test_parse_form_rechaza_usuarios_peligrosos_o_invalidos(user: str) -> None:
    _, errors = parse_form("tunel", "servidor.example", "22", user, set())
    assert "tunnel_user" in errors


@pytest.mark.parametrize("port", ["0", "65536", "abc", "-1", ""])
def test_parse_form_rechaza_puertos_invalidos(port: str) -> None:
    _, errors = parse_form("tunel", "servidor.example", port, "rastro", set())
    assert "tunnel_port" in errors


@pytest.mark.parametrize(
    ("name", "reserved"),
    [
        ("directa", set()),
        ("mia", {"mia"}),
        ("Mia", set()),
        ("-mal", set()),
        ("con espacio", set()),
        ("", set()),
        ("a" * 65, set()),
    ],
)
def test_parse_form_rechaza_nombres_invalidos(name: str, reserved: set[str]) -> None:
    _, errors = parse_form(name, "servidor.example", "22", "rastro", reserved)
    assert "tunnel_name" in errors


# --- 2. orden de ssh -------------------------------------------------------


def test_orden_de_ssh_con_argumentos_exactos(tmp_path: Path) -> None:
    spawn = ScriptedSpawn()
    probe = FakeProbe(spawn)
    tunnel, _ = _tunnel(tmp_path, spawn=spawn, probe=probe)
    _enable_tunnel(tunnel)

    tunnel.start()
    assert _wait_for(lambda: tunnel.status().kind == "connected")
    tunnel.stop()

    data = tmp_path / "data"
    assert spawn.calls == [
        [
            "ssh",
            "-F",
            "none",
            "-N",
            "-D",
            "127.0.0.1:18080",
            "-p",
            "2222",
            "-i",
            str(data / "tunnel" / "id_ed25519"),
            "-l",
            "rastro",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={data / 'tunnel' / 'known_hosts'}",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "--",
            "servidor.example",
        ]
    ]
    assert (data / "tunnel" / "known_hosts").read_text(encoding="utf-8") == (
        KNOWN_LINE + "\n"
    )


def test_orden_de_ssh_entrecomilla_ruta_con_espacios(tmp_path: Path) -> None:
    spawn = ScriptedSpawn()
    events = Events()
    tunnel = Tunnel(
        _db(tmp_path),
        tmp_path / "data con espacio",
        18080,
        events,
        lambda: NOW,
        spawn=spawn,
        scan=lambda host, port: None,
        probe=FakeProbe(spawn),
    )
    tunnel.save(enabled=True, name="tunel", host="servidor.example", port=22, user="rastro")
    tunnel._db.set_setting(SETTING_TUNNEL_KNOWN_HOSTS, KNOWN_LINE)

    tunnel.start()
    assert _wait_for(lambda: tunnel.status().kind == "connected")
    tunnel.stop()

    options = [
        spawn.calls[0][index + 1]
        for index, value in enumerate(spawn.calls[0])
        if value == "-o"
    ]
    expected = str(tmp_path / "data con espacio" / "tunnel" / "known_hosts")
    assert f'UserKnownHostsFile="{expected}"' in options


# --- 3. huella -------------------------------------------------------------


def test_sin_huella_aceptada_no_se_lanza_ssh(tmp_path: Path) -> None:
    spawn = ScriptedSpawn()
    tunnel, _ = _tunnel(tmp_path, spawn=spawn, probe=FakeProbe(spawn))
    tunnel.save(enabled=True, name="tunel", host="servidor.example", port=2222, user="rastro")

    tunnel.start()
    assert _wait_for(lambda: tunnel.status().kind == "untrusted")
    time.sleep(0.03)
    assert spawn.calls == []
    assert tunnel.status().kind == "untrusted"
    assert tunnel.route() is None
    tunnel.stop()


def test_trust_rechaza_texto_distinto_y_acepta_el_pendiente(tmp_path: Path) -> None:
    tunnel, _ = _tunnel(tmp_path)
    tunnel.save(enabled=True, name="tunel", host="servidor.example", port=2222, user="rastro")
    tunnel._db.set_setting(SETTING_TUNNEL_PENDING_HOSTS, KNOWN_LINE)

    assert tunnel.trust("otra huella") is False
    assert tunnel.settings().known_hosts == ""
    assert tunnel.trust("") is False
    assert tunnel.settings().known_hosts == ""

    assert tunnel.trust(KNOWN_LINE) is True
    settings = tunnel.settings()
    assert settings.known_hosts == KNOWN_LINE
    assert settings.pending_hosts == ""


def test_cambiar_host_o_puerto_borra_huella_y_pendiente(tmp_path: Path) -> None:
    tunnel, _ = _tunnel(tmp_path)
    tunnel.save(enabled=True, name="tunel", host="servidor.example", port=2222, user="rastro")
    tunnel._db.set_setting(SETTING_TUNNEL_KNOWN_HOSTS, KNOWN_LINE)
    tunnel._db.set_setting(SETTING_TUNNEL_PENDING_HOSTS, KNOWN_LINE)

    tunnel.save(enabled=True, name="tunel", host="servidor.example", port=2222, user="rastro")
    assert tunnel.settings().known_hosts == KNOWN_LINE

    tunnel.save(enabled=True, name="tunel", host="otro.example", port=2222, user="rastro")
    assert tunnel.settings().known_hosts == ""
    assert tunnel.settings().pending_hosts == ""

    tunnel._db.set_setting(SETTING_TUNNEL_KNOWN_HOSTS, KNOWN_LINE)
    tunnel._db.set_setting(SETTING_TUNNEL_PENDING_HOSTS, KNOWN_LINE)
    tunnel.save(enabled=True, name="tunel", host="otro.example", port=2223, user="rastro")
    assert tunnel.settings().known_hosts == ""
    assert tunnel.settings().pending_hosts == ""


def test_scan_host_guarda_solo_lineas_que_no_son_comentario(tmp_path: Path) -> None:
    calls: list[tuple[str, int]] = []

    def scan(host: str, port: int) -> str:
        calls.append((host, port))
        return f"# comentario\n\n{KNOWN_LINE}\n"

    tunnel, _ = _tunnel(tmp_path, scan=scan)
    tunnel.save(enabled=True, name="tunel", host="servidor.example", port=2222, user="rastro")

    assert tunnel.scan_host() is True
    assert calls == [("servidor.example", 2222)]
    assert tunnel.settings().pending_hosts == KNOWN_LINE


def test_scan_host_falso_si_no_hay_respuesta(tmp_path: Path) -> None:
    tunnel, _ = _tunnel(tmp_path, scan=lambda host, port: "# solo comentario\n")
    tunnel.save(enabled=True, name="tunel", host="servidor.example", port=2222, user="rastro")

    assert tunnel.scan_host() is False
    assert tunnel.settings().pending_hosts == ""


# --- 4. supervisor: cae y reconecta ---------------------------------------


def test_conecta_cae_y_reconecta_con_espera_creciente_y_reinicio(
    tmp_path: Path,
) -> None:
    spawn = ScriptedSpawn(
        [
            ("fail", "ssh: connect to host servidor.example port 2222: Connection refused"),
            ("fail", "ssh: connect to host servidor.example port 2222: Connection timed out"),
            "alive",
            "alive",
        ]
    )
    probe = FakeProbe(spawn)
    tunnel, events = _tunnel(tmp_path, spawn=spawn, probe=probe)
    recorded: list[float] = []
    _fast_wait(tunnel, recorded)
    _enable_tunnel(tunnel)

    tunnel.start()
    assert _wait_for(lambda: len(spawn.calls) == 3)
    assert _wait_for(lambda: tunnel.status().kind == "connected")
    warnings_before = [item for item in events.items if item[0] == "warning"]
    assert len(warnings_before) == 1
    assert "caído" in warnings_before[0][1]
    assert "rechazó" in warnings_before[0][1]
    assert tunnel.route() == Route("tunel", "socks5h://127.0.0.1:18080")

    spawn.processes[2].crash()
    assert _wait_for(lambda: len(spawn.calls) == 4)
    assert _wait_for(lambda: tunnel.status().kind == "connected")
    tunnel.stop()

    assert recorded[:3] == [5.0, 10.0, 5.0]
    warnings = [item for item in events.items if item[0] == "warning"]
    assert len(warnings) == 2
    infos = [item for item in events.items if item[0] == "info"]
    assert [message for _, message, _ in infos] == [
        "Túnel tunel conectado",
        "Túnel tunel conectado",
    ]


def test_puerto_ocupado_es_error_y_no_lanza_ssh(tmp_path: Path) -> None:
    spawn = ScriptedSpawn()
    tunnel, _ = _tunnel(tmp_path, spawn=spawn, probe=lambda port: True)
    _fast_wait(tunnel)
    _enable_tunnel(tunnel)

    tunnel.start()
    assert _wait_for(lambda: tunnel.status().kind == "error")
    status = tunnel.status()
    assert status.detail.startswith("El puerto local 18080 está ocupado")
    assert spawn.calls == []
    tunnel.stop()


def test_falta_ssh_da_error_claro(tmp_path: Path) -> None:
    def spawn(argv, stderr_file):
        raise FileNotFoundError("ssh")

    tunnel, _ = _tunnel(tmp_path, spawn=spawn, probe=lambda port: False)
    _fast_wait(tunnel)
    _enable_tunnel(tunnel)

    tunnel.start()
    assert _wait_for(lambda: tunnel.status().kind == "error")
    assert tunnel.status().detail == (
        "Falta el programa ssh en esta máquina (paquete openssh-client)"
    )
    tunnel.stop()


def test_fallo_inesperado_del_hilo_no_lo_mata(tmp_path: Path, caplog) -> None:
    probes = {"count": 0}

    def probe(port: int) -> bool:
        probes["count"] += 1
        if probes["count"] == 1:
            raise RuntimeError("explosión de prueba")
        return False

    spawn = ScriptedSpawn()
    tunnel, _ = _tunnel(tmp_path, spawn=spawn, probe=probe)
    _fast_wait(tunnel)
    _enable_tunnel(tunnel)

    with caplog.at_level("ERROR"):
        tunnel.start()
        assert _wait_for(lambda: tunnel.status().kind == "error")
        assert "explosión de prueba" in tunnel.status().detail
        assert _wait_for(lambda: len(spawn.calls) >= 1)
        assert tunnel._thread is not None and tunnel._thread.is_alive()
        tunnel.stop()
    assert any("Fallo inesperado del hilo del túnel" in record.message for record in caplog.records)


# --- 5. route() y modo mock ------------------------------------------------


def test_route_solo_cuando_esta_conectado(tmp_path: Path) -> None:
    spawn = ScriptedSpawn()
    tunnel, _ = _tunnel(tmp_path, spawn=spawn, probe=FakeProbe(spawn))
    assert tunnel.route() is None
    _enable_tunnel(tunnel)
    tunnel.start()
    assert _wait_for(lambda: tunnel.status().kind == "connected")
    assert tunnel.route() == Route("tunel", "socks5h://127.0.0.1:18080")
    tunnel.stop()
    assert tunnel.route() is None
    assert tunnel.status().kind == "off"


def test_modo_mock_no_lanza_ssh_ni_ssh_keyscan(tmp_path: Path) -> None:
    spawn = ScriptedSpawn()
    scans: list[tuple[str, int]] = []
    tunnel, _ = _tunnel(
        tmp_path,
        spawn=spawn,
        scan=lambda host, port: scans.append((host, port)) or KNOWN_LINE,
        probe=FakeProbe(spawn),
        enabled_in_mode=False,
    )
    _enable_tunnel(tunnel)
    tunnel.start()
    time.sleep(0.03)
    assert tunnel.status().kind == "off"
    assert tunnel.route() is None
    assert tunnel.scan_host() is False
    assert spawn.calls == []
    assert scans == []
    tunnel.stop()
    assert tunnel.status().kind == "off"


# --- 6. clave --------------------------------------------------------------


def test_clave_privada_0600_y_publica_estable_hasta_renew(tmp_path: Path) -> None:
    tunnel, _ = _tunnel(tmp_path)
    public = tunnel.public_key()
    assert public.startswith("ssh-ed25519 ")
    assert public.endswith(" rastro")
    assert tunnel.public_key() == public

    key_path = tmp_path / "data" / "tunnel" / "id_ed25519"
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(key_path.parent.stat().st_mode) == 0o700
    key = serialization.load_ssh_private_key(key_path.read_bytes(), password=None)
    assert key is not None

    tunnel.renew_key()
    renewed = tunnel.public_key()
    assert renewed != public
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert serialization.load_ssh_private_key(key_path.read_bytes(), password=None)


# --- 7. fingerprints y explain --------------------------------------------


def test_fingerprints_contra_valor_conocido() -> None:
    text = f"# comentario\nservidor.example ssh-ed25519 {KEY_BLOB}\n"
    assert fingerprints(text) == [("ED25519", KEY_FINGERPRINT)]


def test_fingerprints_ignora_lineas_raras() -> None:
    assert fingerprints("") == []
    assert fingerprints("basura\nhost ssh-ed25519 !!!\n") == []


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("Permission denied (publickey).", "authorized_keys"),
        ("Host key verification failed.", "huella"),
        ("REMOTE HOST IDENTIFICATION HAS CHANGED!", "huella"),
        ("ssh: Could not resolve hostname x", "No se encuentra"),
        ("ssh: connect to host x port 22: Connection refused", "puerto"),
        ("Operation timed out", "tiempo"),
        ("ssh: connect to host x: No route to host", "red"),
        ("Network is unreachable", "red"),
        ("channel 0: open failed: administratively prohibited", "reenviar puertos"),
    ],
)
def test_explain_traduce_los_errores_conocidos(stderr: str, expected: str) -> None:
    assert expected in explain(stderr)


def test_explain_usa_la_ultima_linea_o_el_mensaje_por_defecto() -> None:
    assert explain("linea uno\n\nlinea dos\n") == "linea dos"
    assert explain("") == "ssh terminó sin decir por qué"
    assert explain("  \n ") == "ssh terminó sin decir por qué"


# --- 9. stop() -------------------------------------------------------------


def test_stop_termina_el_proceso_y_el_hilo(tmp_path: Path) -> None:
    spawn = ScriptedSpawn()
    tunnel, _ = _tunnel(tmp_path, spawn=spawn, probe=FakeProbe(spawn))
    _enable_tunnel(tunnel)
    tunnel.start()
    assert _wait_for(lambda: tunnel.status().kind == "connected")
    thread = tunnel._thread
    process = spawn.processes[0]
    assert not process.terminated.is_set()

    tunnel.stop()

    assert process.terminated.is_set()
    assert thread is not None and not thread.is_alive()
    assert tunnel.status() == TunnelStatus("off")


def test_stop_sin_arrancar_no_falla(tmp_path: Path) -> None:
    tunnel, _ = _tunnel(tmp_path)
    tunnel.stop()
    assert tunnel.status().kind == "off"


# --- 10. fallos hallados en la revisión --------------------------------------


def test_trust_admite_los_saltos_crlf_del_navegador(tmp_path: Path) -> None:
    lines = f"{KNOWN_LINE}\notro.example ssh-ed25519 {KEY_BLOB}"
    tunnel, _ = _tunnel(tmp_path, scan=lambda host, port: lines)
    tunnel.save(enabled=False, name="tunel", host="a.example", port=22, user="u")
    assert tunnel.scan_host()
    assert tunnel.trust(lines.replace("\n", "\r\n"))
    assert tunnel.settings().known_hosts == lines


def test_scan_descarta_la_huella_si_el_servidor_cambia_mientras_lee(tmp_path: Path) -> None:
    def scan(host, port):
        tunnel.save(enabled=False, name="tunel", host="b.example", port=22, user="u")
        return KNOWN_LINE

    tunnel, _ = _tunnel(tmp_path, scan=scan)
    tunnel.save(enabled=False, name="tunel", host="a.example", port=22, user="u")
    assert not tunnel.scan_host()
    assert tunnel.settings().pending_hosts == ""


def test_scan_fallido_cuenta_la_causa_en_actividad(tmp_path: Path) -> None:
    def scan(host, port):
        raise RuntimeError("El servidor no contestó a tiempo.")

    tunnel, events = _tunnel(tmp_path, scan=scan)
    tunnel.save(enabled=False, name="tunel", host="a.example", port=22, user="u")
    assert not tunnel.scan_host()
    assert "no contestó a tiempo" in events.items[0][1]


def test_un_cambio_durante_el_fallo_no_espera_al_reintento(tmp_path: Path) -> None:
    spawn = ScriptedSpawn([("fail", "Connection refused"), "alive"])
    changed = threading.Event()

    class ChangeOnWarning(Events):
        def __call__(self, level, message, at, *args, **kwargs) -> None:
            super().__call__(level, message, at)
            if level == "warning" and not changed.is_set():
                changed.set()
                tunnel.renew_key()  # llega justo antes de dormir

    tunnel, _ = _tunnel(
        tmp_path, spawn=spawn, probe=FakeProbe(spawn), events=ChangeOnWarning()
    )
    _enable_tunnel(tunnel)
    tunnel.start()
    try:
        assert _wait_for(lambda: tunnel.status().kind == "connected")  # el reintento es a los 5 s
    finally:
        tunnel.stop()


def test_apagado_no_consulta_la_base_sin_cesar(tmp_path: Path, monkeypatch) -> None:
    tunnel, _ = _tunnel(tmp_path)
    reads: list[int] = []
    original = tunnel.settings
    monkeypatch.setattr(tunnel, "settings", lambda: reads.append(1) or original())
    tunnel.start()
    time.sleep(0.4)
    tunnel.stop()
    assert len(reads) == 1


def test_parse_form_rechaza_digitos_que_no_son_decimales() -> None:
    _, errors = parse_form("tunel", "a.example", "²", "u", set())
    assert "tunnel_port" in errors


def test_parse_form_rechaza_puerto_con_mas_de_cinco_cifras() -> None:
    for port in ("123456", "9" * 5000):
        _, errors = parse_form("tunel", "servidor.example", port, "rastro", set())
        assert "tunnel_port" in errors
