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


@pytest.mark.parametrize(("volume_name", "database"), [(None, "postgres"), ("server-data", "mysql")])
def test_rejects_unsupported_persistence(
    deploy_server: ModuleType, volume_name: str | None, database: str
) -> None:
    with pytest.raises(ValueError):
        deploy_server.persistence_env(volume_name, database)
