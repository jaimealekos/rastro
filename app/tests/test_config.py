"""Pruebas del módulo `config`."""

import stat
from pathlib import Path

import pytest

from rastro.config import Config, ConfigError, load_config, load_or_create_secret


def _write_toml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_without_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RASTRO_CONFIG", raising=False)
    config = load_config()
    assert config == Config()
    assert config.db_path == Path("data/rastro.db")


def test_file_overrides_defaults(tmp_path: Path) -> None:
    path = _write_toml(tmp_path, 'port = 9000\nmode = "mock"\n')
    config = load_config(path)
    assert config.port == 9000
    assert config.mode == "mock"
    assert config.host == "0.0.0.0"


def test_backoff_list_becomes_tuple(tmp_path: Path) -> None:
    path = _write_toml(tmp_path, "backoff_minutes = [5, 10]\n")
    assert load_config(path).backoff_minutes == (5, 10)


def test_valores_por_defecto_nuevos() -> None:
    config = Config()
    assert config.backoff_minutes == (240, 480, 720)
    assert config.backoff_jitter_ratio == 0.2
    assert config.backoff_memory_hours == 12
    assert config.block_cooldown_minutes == 180
    assert config.block_cooldown_jitter_minutes == 60
    assert config.quiet_hours == "00:00-08:00"
    assert config.quiet_advance_minutes == 120
    assert config.network_retry_minutes == 60
    assert config.recovery_rest_minutes == 60
    assert config.recovery_rest_jitter_minutes == 30
    assert config.quiet_wake_spread_minutes == 90
    assert config.request_gap_seconds == 120.0
    assert config.request_jitter_seconds == 600.0
    assert config.proxies == {}


def test_wallapop_lat_lon_por_defecto() -> None:
    config = Config()
    assert config.wallapop_latitude == 40.4168
    assert config.wallapop_longitude == -3.7038


def test_wallapop_lat_lon_validos(tmp_path: Path) -> None:
    path = _write_toml(
        tmp_path, "wallapop_latitude = -90.0\nwallapop_longitude = 180.0\n"
    )
    config = load_config(path)
    assert config.wallapop_latitude == -90.0
    assert config.wallapop_longitude == 180.0


def test_proxies_validos(tmp_path: Path) -> None:
    path = _write_toml(
        tmp_path,
        "[proxies]\n"
        'secundaria = "socks5h://127.0.0.1:1080"\n'
        'otra = "http://10.0.0.1:3128"\n',
    )
    assert load_config(path).proxies == {
        "secundaria": "socks5h://127.0.0.1:1080",
        "otra": "http://10.0.0.1:3128",
    }


def test_quiet_hours_vacia_la_desactiva(tmp_path: Path) -> None:
    path = _write_toml(tmp_path, 'quiet_hours = ""\n')
    assert load_config(path).quiet_hours == ""


@pytest.mark.parametrize(
    "snippet",
    [
        '[proxies]\ndirecta = "socks5://127.0.0.1:1080"',
        '[proxies]\nMia = "socks5://127.0.0.1:1080"',
        '[proxies]\nmia = "ftp://127.0.0.1:1080"',
        '[proxies]\n-empieza = "socks5://127.0.0.1:1080"',
    ],
)
def test_proxies_invalidos(tmp_path: Path, snippet: str) -> None:
    path = _write_toml(tmp_path, snippet + "\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_env_var_selects_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write_toml(tmp_path, "port = 9001\n")
    monkeypatch.setenv("RASTRO_CONFIG", str(path))
    assert load_config().port == 9001


def test_missing_file_mentions_path(tmp_path: Path) -> None:
    missing = tmp_path / "no-existe.toml"
    with pytest.raises(ConfigError) as exc:
        load_config(missing)
    assert str(missing) in str(exc.value)


def test_unknown_key_is_rejected(tmp_path: Path) -> None:
    path = _write_toml(tmp_path, "foo = 1\n")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert "foo" in str(exc.value)


def test_broken_toml_is_rejected(tmp_path: Path) -> None:
    path = _write_toml(tmp_path, "port = \n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_non_utf8_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert str(path) in str(exc.value)


def test_directory_as_config_is_rejected(tmp_path: Path) -> None:
    directory = tmp_path / "config-dir"
    directory.mkdir()
    with pytest.raises(ConfigError) as exc:
        load_config(directory)
    assert str(directory) in str(exc.value)


@pytest.mark.parametrize(
    ("snippet", "key"),
    [
        ('mode = "falso"', "mode"),
        ('port = "a"', "port"),
        ("port = true", "port"),
        ("port = 0", "port"),
        ("port = 70000", "port"),
        ('data_dir = 3', "data_dir"),
        ("backoff_minutes = 5", "backoff_minutes"),
        ("min_refresh_hours = 0", "min_refresh_hours"),
        ("max_refresh_hours = 0", "max_refresh_hours"),
        ("min_refresh_hours = 10\nmax_refresh_hours = 5", "max_refresh_hours"),
        ("default_refresh_hours = 0", "default_refresh_hours"),
        ("default_refresh_hours = 800", "default_refresh_hours"),
        ("refresh_jitter_ratio = -0.1", "refresh_jitter_ratio"),
        ("refresh_jitter_ratio = 0.6", "refresh_jitter_ratio"),
        ("request_gap_seconds = -1.0", "request_gap_seconds"),
        ("request_jitter_seconds = -1.0", "request_jitter_seconds"),
        ("request_timeout_seconds = 0.0", "request_timeout_seconds"),
        ("backoff_minutes = []", "backoff_minutes"),
        ("backoff_minutes = [0]", "backoff_minutes"),
        ("backoff_minutes = [-5]", "backoff_minutes"),
        ("backoff_jitter_ratio = -0.1", "backoff_jitter_ratio"),
        ("backoff_jitter_ratio = 0.6", "backoff_jitter_ratio"),
        ("backoff_memory_hours = -1", "backoff_memory_hours"),
        ("block_cooldown_minutes = -1", "block_cooldown_minutes"),
        ("block_cooldown_jitter_minutes = -1", "block_cooldown_jitter_minutes"),
        ("quiet_advance_minutes = -1", "quiet_advance_minutes"),
        ("network_retry_minutes = 0", "network_retry_minutes"),
        ("recovery_rest_minutes = -1", "recovery_rest_minutes"),
        ("recovery_rest_jitter_minutes = -1", "recovery_rest_jitter_minutes"),
        ("quiet_wake_spread_minutes = -1", "quiet_wake_spread_minutes"),
        ('quiet_hours = "25:00-08:00"', "quiet_hours"),
        ("loop_interval_seconds = 4", "loop_interval_seconds"),
        ("session_days = 0", "session_days"),
        ('timezone = "Marte/Olimpo"', "timezone"),
        ("wallapop_latitude = 90.1", "wallapop_latitude"),
        ("wallapop_latitude = -90.1", "wallapop_latitude"),
        ("wallapop_longitude = 180.1", "wallapop_longitude"),
        ("wallapop_longitude = -180.1", "wallapop_longitude"),
        ('wallapop_latitude = "40"', "wallapop_latitude"),
        ("tunnel_socks_port = 0", "tunnel_socks_port"),
        ("tunnel_socks_port = 65536", "tunnel_socks_port"),
        ('tunnel_socks_port = "18080"', "tunnel_socks_port"),
    ],
)
def test_invalid_value_is_rejected(tmp_path: Path, snippet: str, key: str) -> None:
    path = _write_toml(tmp_path, snippet + "\n")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert key in str(exc.value)


def test_port_upper_boundary_is_valid(tmp_path: Path) -> None:
    path = _write_toml(tmp_path, "port = 65535\n")
    assert load_config(path).port == 65535


def test_tunnel_socks_port_por_defecto_y_limites(tmp_path: Path) -> None:
    assert Config().tunnel_socks_port == 18080
    assert load_config(_write_toml(tmp_path, "tunnel_socks_port = 1\n")).tunnel_socks_port == 1
    path = tmp_path / "otro.toml"
    path.write_text("tunnel_socks_port = 65535\n", encoding="utf-8")
    assert load_config(path).tunnel_socks_port == 65535


def test_secret_created_and_stable(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    key = load_or_create_secret(data_dir)
    assert len(key) == 32
    assert (data_dir / "secret.key").read_bytes() == key
    assert load_or_create_secret(data_dir) == key


def test_example_file_matches_defaults() -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    assert load_config(example) == Config()


def test_ebay_deletion_endpoint_por_defecto_vacio() -> None:
    assert Config().ebay_deletion_endpoint == ""


def test_ebay_deletion_endpoint_https_con_host_valido(tmp_path: Path) -> None:
    path = _write_toml(
        tmp_path, 'ebay_deletion_endpoint = "https://avisos.example.org/rastro/ebay"\n'
    )
    assert (
        load_config(path).ebay_deletion_endpoint
        == "https://avisos.example.org/rastro/ebay"
    )


@pytest.mark.parametrize(
    "value",
    [
        "http://avisos.example.org/rastro/ebay",
        "https:///rastro/ebay",
        "https://",
        "ftp://avisos.example.org/rastro/ebay",
        "no-es-url",
        "https://[abc",
    ],
)
def test_ebay_deletion_endpoint_invalido(tmp_path: Path, value: str) -> None:
    path = _write_toml(tmp_path, f'ebay_deletion_endpoint = "{value}"\n')
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert "ebay_deletion_endpoint" in str(exc.value)


def test_secret_short_file_da_error_claro(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    key_path = data_dir / "secret.key"
    key_path.write_bytes(b"corta")
    with pytest.raises(ConfigError) as exc:
        load_or_create_secret(data_dir)
    message = str(exc.value)
    assert str(key_path) in message
    assert "Bórrala" in message
    assert "sesiones" in message


def test_secret_existente_cierra_permisos_a_0600(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    key_path = data_dir / "secret.key"
    key = b"x" * 32
    key_path.write_bytes(key)
    key_path.chmod(0o644)
    assert load_or_create_secret(data_dir) == key
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600


def test_secret_nuevo_es_atomico_y_0600(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    key = load_or_create_secret(data_dir)
    key_path = data_dir / "secret.key"
    assert len(key) == 32
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert [path.name for path in data_dir.iterdir()] == ["secret.key"]
