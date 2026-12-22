"""The Blaxel server deploy places its state on the mounted volume."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY_SERVER_PY = _ROOT / "deploy" / "blaxel" / "deploy_server.py"


@pytest.fixture(scope="module")
def deploy_server() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_blaxel_deploy_server", _DEPLOY_SERVER_PY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_without_volume_server_keeps_default_paths(deploy_server: ModuleType) -> None:
    assert deploy_server.persistence_env(None, "sqlite") == {}


def test_sqlite_data_and_workspaces_live_on_volume(deploy_server: ModuleType) -> None:
    assert deploy_server.persistence_env("server-data", "sqlite") == {
        "OMNIGENT_DATA_DIR": "/data/omnigent",
        "OMNIGENT_RUNNER_OS_ENV_ROOT": "/data/workspaces",
    }


def test_postgres_uses_local_database_on_volume(deploy_server: ModuleType) -> None:
    env = deploy_server.persistence_env("server-data", "postgres")
    assert env["OMNIGENT_DATABASE_URI"] == (
        "postgresql+psycopg://postgres@127.0.0.1:5432/omnigent"
    )
    assert env["OMNIGENT_RUNNER_OS_ENV_ROOT"] == "/data/workspaces"


@pytest.mark.parametrize(
    ("volume_name", "database"), [(None, "postgres"), ("server-data", "mysql")]
)
def test_rejects_unsupported_persistence(
    deploy_server: ModuleType, volume_name: str | None, database: str
) -> None:
    with pytest.raises(ValueError):
        deploy_server.persistence_env(volume_name, database)


def test_postgres_server_command_passes_database_uri(deploy_server: ModuleType) -> None:
    env = deploy_server.persistence_env("server-data", "postgres")
    command = deploy_server.server_command(8000, env)
    assert command.endswith(
        "omnigent server --host 0.0.0.0 --port 8000 --no-open "
        "--database-uri postgresql+psycopg://postgres@127.0.0.1:5432/omnigent"
    )


def test_sqlite_server_command_keeps_default_database(deploy_server: ModuleType) -> None:
    env = deploy_server.persistence_env("server-data", "sqlite")
    assert "--database-uri" not in deploy_server.server_command(8000, env)


def test_auth_env_forwards_only_set_sign_in_settings(deploy_server: ModuleType) -> None:
    environ = {
        "OMNIGENT_AUTH_PROVIDER": "oidc",
        "OMNIGENT_DOMAIN": "omnigent.example.com",
        "OMNIGENT_OIDC_CLIENT_ID": "client-id",
        "OMNIGENT_OIDC_ALLOWED_DOMAINS": "",
        "OMNIGENT_FEATURES": "beta",
        "BL_API_KEY": "control-key",
    }
    assert deploy_server.auth_env(environ) == {
        "OMNIGENT_AUTH_PROVIDER": "oidc",
        "OMNIGENT_DOMAIN": "omnigent.example.com",
        "OMNIGENT_OIDC_CLIENT_ID": "client-id",
    }
