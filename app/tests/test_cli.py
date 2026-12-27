"""Pruebas del módulo `cli`."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from rastro import __version__
from rastro import cli
from rastro.config import Config, ConfigError
from rastro.db import Database
from rastro.web.auth import hash_password, verify_password


class FakeGetpass:
    """`getpass` falso que devuelve los valores en orden."""

    def __init__(self, *values: str) -> None:
        self._values = list(values)

    def __call__(self, prompt: str = "") -> str:
        return self._values.pop(0)


def _database(tmp_path: Path) -> Database:
    db = Database(tmp_path / "rastro.db")
    db.init()
    return db


def test_version_prints_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_without_subcommand_prints_help_and_returns_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main([]) == 2
    assert "rastro" in capsys.readouterr().out


def test_version_does_not_load_config(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--config", "no-existe.toml", "version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_run_with_missing_config_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--config", "no-existe.toml", "run"]) == 2
    assert "Error de configuración" in capsys.readouterr().err


def test_run_applies_options_and_mock(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, object] = {}

    def fake_create_app(config: Config) -> object:
        captured["config"] = config
        return object()

    def fake_run(app: object, **kwargs: object) -> None:
        captured["app"] = app
        captured["kwargs"] = kwargs

    monkeypatch.setattr(cli, "load_config", lambda path: Config())
    monkeypatch.setattr(cli, "create_app", fake_create_app)
    monkeypatch.setattr(cli.uvicorn, "run", fake_run)
    monkeypatch.setattr(cli.logging, "basicConfig", lambda **kwargs: None)

    assert cli.main(["run", "--host", "127.0.0.1", "--port", "9001", "--mock"]) == 0

    config = captured["config"]
    assert isinstance(config, Config)
    assert config.host == "127.0.0.1"
    assert config.port == 9001
    assert config.mode == "mock"
    assert captured["kwargs"] == {
        "host": "127.0.0.1",
        "port": 9001,
        "workers": 1,
        "proxy_headers": True,
    }
    assert "modo mock" in capsys.readouterr().out


def test_run_without_options_keeps_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        cli,
        "load_config",
        lambda path: Config(host="0.0.0.0", port=8079, mode="live"),
    )
    monkeypatch.setattr(cli, "create_app", lambda config: captured.update(config=config))
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: None)
    monkeypatch.setattr(cli.logging, "basicConfig", lambda **kwargs: None)

    assert cli.main(["run"]) == 0
    config = captured["config"]
    assert isinstance(config, Config)
    assert (config.host, config.port, config.mode) == ("0.0.0.0", 8079, "live")


def test_set_password_creates_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda path: Config(data_dir=tmp_path))
    monkeypatch.setattr(cli, "_getpass", FakeGetpass("secreto123", "secreto123"))

    assert cli.main(["set-password", "ana"]) == 0

    user = _database(tmp_path).get_user_by_name("ana")
    assert user is not None
    assert verify_password(user.password_hash, "secreto123") is True
    assert "Contraseña guardada para ana" in capsys.readouterr().out


def test_set_password_updates_existing_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _database(tmp_path)
    antiguo = db.create_user(
        "ana", hash_password("vieja1234"), datetime.now(timezone.utc)
    )
    monkeypatch.setattr(cli, "load_config", lambda path: Config(data_dir=tmp_path))
    monkeypatch.setattr(cli, "_getpass", FakeGetpass("nueva1234", "nueva1234"))

    assert cli.main(["set-password", "ana"]) == 0

    user = db.get_user(antiguo.id)
    assert user is not None
    assert verify_password(user.password_hash, "nueva1234") is True
    assert verify_password(user.password_hash, "vieja1234") is False


def test_set_password_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda path: Config(data_dir=tmp_path))
    monkeypatch.setattr(cli, "_getpass", FakeGetpass("secreto123", "otra1234"))

    assert cli.main(["set-password", "ana"]) == 1
    assert _database(tmp_path).get_user_by_name("ana") is None
    assert "no coinciden" in capsys.readouterr().err


@pytest.mark.parametrize("password", ["12345", "1234567"])
def test_set_password_too_short(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: str,
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda path: Config(data_dir=tmp_path))
    monkeypatch.setattr(cli, "_getpass", FakeGetpass(password, password))

    assert cli.main(["set-password", "ana"]) == 1
    assert _database(tmp_path).get_user_by_name("ana") is None
    assert f"{cli.MIN_PASSWORD_LENGTH} caracteres" in capsys.readouterr().err


def test_set_password_minimum_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password = "a" * cli.MIN_PASSWORD_LENGTH
    monkeypatch.setattr(cli, "load_config", lambda path: Config(data_dir=tmp_path))
    monkeypatch.setattr(cli, "_getpass", FakeGetpass(password, password))

    assert cli.main(["set-password", "ana"]) == 0

    user = _database(tmp_path).get_user_by_name("ana")
    assert user is not None
    assert verify_password(user.password_hash, password) is True


def test_run_muestra_error_de_configuracion_de_create_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda path: Config())
    monkeypatch.setattr(cli.logging, "basicConfig", lambda **kwargs: None)

    def fake_create_app(config: Config) -> object:
        raise ConfigError("clave secreta dañada")

    monkeypatch.setattr(cli, "create_app", fake_create_app)
    monkeypatch.setattr(
        cli.uvicorn,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no arranca")),
    )

    assert cli.main(["run"]) == 2
    captured = capsys.readouterr()
    assert "Error de configuración: clave secreta dañada" in captured.err
    assert "Rastro en http://" not in captured.out
