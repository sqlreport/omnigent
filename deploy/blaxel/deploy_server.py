"""Deploy an Omnigent server into a Blaxel sandbox behind a public preview URL.

Configuration comes from environment variables so secrets never appear in argv:
``OMNIGENT_BLAXEL_SERVER_NAME``, ``OMNIGENT_BLAXEL_SERVER_TTL`` (default ``24h``),
``OMNIGENT_BLAXEL_SERVER_PORT`` (default ``8000``), ``OMNIGENT_BLAXEL_HOST_IMAGE``,
``OMNIGENT_ADMIN_PASSWORD`` and ``OMNIGENT_FEATURES`` (forwarded to the server).
Sign-in settings (``OMNIGENT_AUTH_PROVIDER``, ``OMNIGENT_DOMAIN``,
``OMNIGENT_ADMIN_LIST_PATH`` and every ``OMNIGENT_OIDC_*``) are forwarded too, so
an OIDC server never starts in first-admin-signup accounts mode.

Persistence: ``OMNIGENT_BLAXEL_SERVER_VOLUME`` names a Blaxel volume to mount at
``/data``; session workspaces and the database then survive sandbox deletion.
A missing volume is created with ``OMNIGENT_BLAXEL_SERVER_VOLUME_SIZE_MB``
(default ``4096``) in ``OMNIGENT_BLAXEL_SERVER_REGION`` (or ``BL_REGION``).
``OMNIGENT_BLAXEL_SERVER_DATABASE`` selects ``sqlite`` (default) or ``postgres``
(a local Postgres whose data directory lives on the volume).
``OMNIGENT_BLAXEL_SERVER_REPLACE=true`` first deletes an existing server sandbox
of the same name that this script deployed, freeing the volume for the new one.
Prints ``server_url=<url>`` on success.
"""

from __future__ import annotations

import os
import shlex
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from omnigent.onboarding.sandboxes import build_wheels, ship_wheels
from omnigent.onboarding.sandboxes.blaxel import DEFAULT_BLAXEL_HOST_IMAGE, BlaxelSandboxLauncher
from omnigent.onboarding.sandboxes.bootstrap import DEFAULT_WHEELS_TGZ

_HEALTH_TIMEOUT_S = 300
_REPLACE_TIMEOUT_S = 300
DEPLOY_LABEL = {"managed-by": "omnigent-server-deploy"}
DEFAULT_VOLUME_SIZE_MB = 4096
DATA_MOUNT_PATH = "/data"
POSTGRES_DATA_DIR = f"{DATA_MOUNT_PATH}/postgres"
POSTGRES_DATABASE_URI = "postgresql+psycopg://postgres@127.0.0.1:5432/omnigent"

# Installs Postgres without the package's default cluster, then initializes the
# data directory on the volume once. Trust auth is safe: it only listens on loopback.
_POSTGRES_INSTALL_COMMAND = f"""set -e
if ! ls /usr/lib/postgresql/*/bin/postgres >/dev/null 2>&1; then
  mkdir -p /etc/postgresql-common
  echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq postgresql >/dev/null
fi
PG_BIN=$(ls -d /usr/lib/postgresql/*/bin | sort -V | tail -1)
# The volume mounts root-only; the postgres user must traverse it.
chmod 755 {DATA_MOUNT_PATH}
mkdir -p {POSTGRES_DATA_DIR}
chown postgres:postgres {POSTGRES_DATA_DIR}
chmod 700 {POSTGRES_DATA_DIR}
if [ ! -f {POSTGRES_DATA_DIR}/PG_VERSION ]; then
  su postgres -s /bin/sh -c "$PG_BIN/initdb -D {POSTGRES_DATA_DIR} -U postgres --auth=trust"
fi
pip install --quiet --no-warn-script-location 'psycopg[binary]>=3.1,<4'
"""

_POSTGRES_START_COMMAND = (
    "PG_BIN=$(ls -d /usr/lib/postgresql/*/bin | sort -V | tail -1); "
    "exec su postgres -s /bin/sh -c "
    f'"exec $PG_BIN/postgres -D {POSTGRES_DATA_DIR} -c listen_addresses=127.0.0.1 -k /tmp"'
)

_POSTGRES_CREATE_DATABASE_COMMAND = """set -e
for _ in $(seq 60); do pg_isready -q -h 127.0.0.1 && break; sleep 1; done
psql -h 127.0.0.1 -U postgres -tAc "SELECT 1 FROM pg_database WHERE datname='omnigent'" \
  | grep -q 1 || createdb -h 127.0.0.1 -U postgres omnigent
"""


_AUTH_ENV_NAMES = ("OMNIGENT_AUTH_PROVIDER", "OMNIGENT_DOMAIN", "OMNIGENT_ADMIN_LIST_PATH")
_AUTH_ENV_PREFIX = "OMNIGENT_OIDC_"


def auth_env(environ: dict[str, str]) -> dict[str, str]:
    """Return the non-empty sign-in settings to forward to the server.

    :param environ: The deploy process environment, e.g. ``dict(os.environ)``.
    :returns: ``OMNIGENT_AUTH_PROVIDER``, ``OMNIGENT_DOMAIN``,
        ``OMNIGENT_ADMIN_LIST_PATH`` and ``OMNIGENT_OIDC_*`` entries that are set.
    """
    return {
        name: value
        for name, value in environ.items()
        if value and (name in _AUTH_ENV_NAMES or name.startswith(_AUTH_ENV_PREFIX))
    }


def server_command(port: int, server_env: dict[str, str]) -> str:
    """Return the shell command that starts ``omnigent server``.

    ``omnigent server`` ignores ``OMNIGENT_DATABASE_URI``, so a configured
    database is passed as ``--database-uri``.

    :param port: Port to listen on, e.g. ``8000``.
    :param server_env: Environment from :func:`persistence_env`.
    :returns: The command for the sandbox process.
    """
    command = f"omnigent server --host 0.0.0.0 --port {port} --no-open"
    database_uri = server_env.get("OMNIGENT_DATABASE_URI")
    if database_uri:
        command += f" --database-uri {shlex.quote(database_uri)}"
    return f"export PATH=$HOME/.local/bin:$PATH; {command}"


def _wait_healthy(url: str) -> None:
    deadline = time.monotonic() + _HEALTH_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=10) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(5)
    raise RuntimeError(f"server did not become healthy within {_HEALTH_TIMEOUT_S}s at {url}")


def persistence_env(volume_name: str | None, database: str) -> dict[str, str]:
    """Return the server environment that places its state on the mounted volume.

    :param volume_name: Blaxel volume mounted at ``/data``, or ``None`` for none.
    :param database: ``"sqlite"`` or ``"postgres"``.
    :returns: Environment variables for the ``omnigent server`` process.
    :raises ValueError: If *database* is unsupported, or Postgres lacks a volume.
    """
    if database not in ("sqlite", "postgres"):
        raise ValueError(f"unsupported database {database!r}; use 'sqlite' or 'postgres'")
    if volume_name is None:
        if database == "postgres":
            raise ValueError("database 'postgres' needs OMNIGENT_BLAXEL_SERVER_VOLUME")
        return {}
    env = {
        # SQLite chat.db and the artifact store live under the data dir.
        "OMNIGENT_DATA_DIR": f"{DATA_MOUNT_PATH}/omnigent",
        "OMNIGENT_RUNNER_OS_ENV_ROOT": f"{DATA_MOUNT_PATH}/workspaces",
    }
    if database == "postgres":
        env["OMNIGENT_DATABASE_URI"] = POSTGRES_DATABASE_URI
    return env


def _ensure_volume(volume_name: str, size_mb: int, region: str | None) -> str | None:
    """Create the volume unless it exists, and return its region."""
    from blaxel.core import SyncVolumeInstance
    from blaxel.core.volume.volume import VolumeAPIError

    try:
        volume = SyncVolumeInstance.get(volume_name)
    except VolumeAPIError as exc:
        if exc.status_code != 404:
            raise
        config: dict[str, object] = {"name": volume_name, "size": size_mb, "labels": DEPLOY_LABEL}
        if region:
            config["region"] = region
        volume = SyncVolumeInstance.create(config)
    if region and volume.region != region:
        raise RuntimeError(f"volume {volume_name!r} is in {volume.region}, not {region}")
    return volume.region


def _replace_existing_sandbox(name: str, volume_name: str | None) -> None:
    """Delete this deploy's previous sandbox and wait until its name and volume are free."""
    from blaxel.core import SyncSandboxInstance, SyncVolumeInstance
    from blaxel.core.sandbox.default.sandbox import SandboxAPIError

    try:
        existing = SyncSandboxInstance.get(name)
    except SandboxAPIError as exc:
        if exc.status_code not in (None, 404):
            raise
        return
    labels = (existing.metadata.labels or {}) if existing.metadata else {}
    labels = getattr(labels, "additional_properties", labels)
    if labels.get("managed-by") != DEPLOY_LABEL["managed-by"]:
        raise RuntimeError(f"sandbox {name!r} was not created by this deploy; refusing to delete")
    print(f"deleting previous server sandbox {name}", file=sys.stderr)
    SyncSandboxInstance.delete(name)
    deadline = time.monotonic() + _REPLACE_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            SyncSandboxInstance.get(name)
            sandbox_gone = False
        except SandboxAPIError:
            sandbox_gone = True
        volume_state = SyncVolumeInstance.get(volume_name).volume.state if volume_name else None
        volume_free = not (volume_state and volume_state.attached_to)
        if sandbox_gone and volume_free:
            return
        time.sleep(5)
    raise RuntimeError(f"sandbox {name!r} was not released within {_REPLACE_TIMEOUT_S}s")


def main() -> None:
    from blaxel.core import SyncSandboxInstance

    name = os.environ.get("OMNIGENT_BLAXEL_SERVER_NAME") or "omnigent-server"
    port = int(os.environ.get("OMNIGENT_BLAXEL_SERVER_PORT") or "8000")
    image = os.environ.get("OMNIGENT_BLAXEL_HOST_IMAGE") or DEFAULT_BLAXEL_HOST_IMAGE
    ttl = os.environ.get("OMNIGENT_BLAXEL_SERVER_TTL") or "24h"
    volume_name = os.environ.get("OMNIGENT_BLAXEL_SERVER_VOLUME") or None
    database = os.environ.get("OMNIGENT_BLAXEL_SERVER_DATABASE") or "sqlite"
    region = os.environ.get("OMNIGENT_BLAXEL_SERVER_REGION") or os.environ.get("BL_REGION")
    volume_size_mb = int(
        os.environ.get("OMNIGENT_BLAXEL_SERVER_VOLUME_SIZE_MB") or DEFAULT_VOLUME_SIZE_MB
    )
    replace = os.environ.get("OMNIGENT_BLAXEL_SERVER_REPLACE", "").lower() in ("1", "true", "yes")
    server_env = persistence_env(volume_name, database)

    if replace:
        _replace_existing_sandbox(name, volume_name)
    sandbox_config: dict[str, object] = {
        "name": name,
        "image": image,
        "memory": 4096,
        "ttl": ttl,
        "ports": [{"name": "omnigent", "target": port, "protocol": "HTTP"}],
        "labels": DEPLOY_LABEL,
    }
    if region:
        sandbox_config["region"] = region
    if volume_name is not None:
        # A volume only attaches to a sandbox in its own region, at creation time.
        sandbox_config["region"] = _ensure_volume(volume_name, volume_size_mb, region)
        sandbox_config["volumes"] = [{"name": volume_name, "mount_path": DATA_MOUNT_PATH}]
    sandbox = SyncSandboxInstance.create(sandbox_config)
    sandbox_id = str(sandbox.metadata.name or name)
    try:
        # The stock host image has no web UI; install this checkout's wheels (built with it).
        launcher = BlaxelSandboxLauncher()
        launcher.attach(sandbox_id)
        wheels_tgz = Path(DEFAULT_WHEELS_TGZ)
        build_wheels(
            Path(__file__).resolve().parents[2],
            tgz_path=wheels_tgz,
            pypi_proxy=launcher.wheel_build_index_url,
        )
        ship_wheels(launcher, sandbox_id, wheels_tgz=wheels_tgz)
        # The overlay skips dependencies; add any the checkout needs beyond the image's.
        launcher.run(
            sandbox_id,
            "pip install --quiet --no-warn-script-location /tmp/oa-wheels/omnigent-*.whl",
        )
        if database == "postgres":
            launcher.run(sandbox_id, _POSTGRES_INSTALL_COMMAND)
            sandbox.process.exec(
                {
                    "name": "postgres",
                    "command": _POSTGRES_START_COMMAND,
                    "wait_for_completion": False,
                    "keep_alive": True,
                    "timeout": 0,
                }
            )
            launcher.run(sandbox_id, _POSTGRES_CREATE_DATABASE_COMMAND)
        env = dict(server_env)
        if os.environ.get("OMNIGENT_ADMIN_PASSWORD"):
            env["OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD"] = os.environ["OMNIGENT_ADMIN_PASSWORD"]
        if os.environ.get("OMNIGENT_FEATURES"):
            env["OMNIGENT_FEATURES"] = os.environ["OMNIGENT_FEATURES"]
        env.update(auth_env(dict(os.environ)))
        sandbox.process.exec(
            {
                "name": "omnigent-server",
                "command": server_command(port, server_env),
                "env": env,
                "wait_for_completion": False,
                "keep_alive": True,
                "timeout": 0,
            }
        )
        preview = sandbox.previews.create(
            {
                "metadata": {"name": "omnigent-server"},
                "spec": {"port": port, "public": True},
            }
        )
        url = str(preview.spec.url).rstrip("/")
        _wait_healthy(url)
    except Exception:
        try:
            print(sandbox.process.logs("omnigent-server"), file=sys.stderr)
        except Exception as log_exc:  # noqa: BLE001
            print(f"could not read server logs: {log_exc}", file=sys.stderr)
        # Deleting the sandbox detaches the volume; its data is kept.
        SyncSandboxInstance.delete(sandbox_id)
        raise
    print(f"sandbox_id={sandbox_id}")
    print(f"server_url={url}")


if __name__ == "__main__":
    main()
