# Running an Omnigent server and host on Blaxel

Use this to run an Omnigent server and a host, each in its own Blaxel sandbox,
from the GitHub Actions workflows in this repository. The server sandbox uses
local SQLite, so treat it as a dev or demo deployment: its data is deleted with
the sandbox.

## Prerequisites

- Repository secrets `BL_API_KEY` and `BL_WORKSPACE`. Optional secret
  `OMNIGENT_ADMIN_PASSWORD` sets the first-run admin password; optional
  repository variable `OMNIGENT_FEATURES` sets server feature flags.
- The Blaxel CLI on your machine, for inspecting and fixing sandboxes:

  ```bash
  brew tap blaxel-ai/blaxel
  brew trust blaxel-ai/blaxel   # Homebrew refuses third-party taps until trusted
  brew install blaxel
  bl login                      # browser sign-in; confirm the workspace it prints
  bl get sandboxes
  ```

## 1. Start the server

Run the [Blaxel Server workflow](#blaxel-server-workflow) from **Actions →
Blaxel Server → Run workflow**, or:

```bash
gh workflow run blaxel-server.yml -f sandbox_name=omnigent-server -f ttl=24h
```

The job summary prints the server's public URL
(`https://<preview-id>.preview.bl.run`) and the sandbox name. Check it:

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://<preview-id>.preview.bl.run/health   # expect 200
```

## 2. Create the host sandbox

Run the [Blaxel Host workflow](#blaxel-host-workflow) with `server_url` set to
the URL from step 1:

```bash
gh workflow run blaxel-host.yml -f server_url=https://<preview-id>.preview.bl.run
```

The job summary prints the sandbox ID. The workflow installs this checkout and
the harness CLIs, but does **not** sign in or start the host.

## 3. Sign in and start the host

Sign in once from an interactive terminal in the sandbox:

```bash
bl connect sandbox <host-sandbox>
omnigent login <server-url>
exit
```

Then start the host as a Blaxel-managed process rather than from that terminal.
A host started inside `bl connect` stops when the terminal closes; a managed
process keeps running and restarts if it crashes. `"timeout": 0` matters:
without it, Blaxel stops a `keepAlive` process after 10 minutes. Write the request to a file
to avoid shell-quoting problems:

```bash
cat > host.json <<'EOF'
{
  "command": "omnigent host --server <server-url> --no-open --non-interactive",
  "name": "omnigent-host",
  "workingDir": "/root",
  "waitForCompletion": false,
  "keepAlive": true,
  "timeout": 0,
  "restartOnFailure": true,
  "maxRestarts": 25
}
EOF
bl run sandbox <host-sandbox> --path /process --file host.json
```

## Check and restart the host

```bash
# Status and log tail; look for "✓ Connected as ..."
bl run sandbox <host-sandbox> --path /process/omnigent-host --method GET

# Every process in the sandbox
bl run sandbox <host-sandbox> --path /process --method GET
```

To restart the host, stop the process, then rerun the `--path /process` command
from step 3:

```bash
bl run sandbox <host-sandbox> --path /process/omnigent-host --method DELETE
bl run sandbox <host-sandbox> --path /process --file host.json
```

The Blaxel CLI has no command that restarts a whole sandbox. Restarting the
`omnigent-host` process is enough when the sandbox itself shows `DEPLOYED`.

## GitHub Actions workflows

Both workflows are manual (`workflow_dispatch`), read the repository with
`contents: read` only, and use the `BL_API_KEY` and `BL_WORKSPACE` secrets to
call Blaxel. The sandboxes they create outlive the job, so delete them yourself
(see [Clean up](#clean-up)). Watch a run with `gh run watch`, and read its
summary on the run page or with `gh run view <run-id>`.

### Blaxel Server workflow

`.github/workflows/blaxel-server.yml` starts an Omnigent server in a Blaxel
sandbox behind a public preview URL. Job `deploy` runs on `ubuntu-24.04` with a
20-minute timeout.

| Input          | Default           | Notes                                                                    |
| -------------- | ----------------- | ------------------------------------------------------------------------ |
| `sandbox_name` | `omnigent-server` | Name of the server sandbox. Use a name no existing sandbox has. |
| `ttl`          | `24h`             | Lifetime, such as `24h` or `7d`. The server and its data are deleted at this age. |
| `image`        | (empty)           | Base image override. Must contain Blaxel sandbox-api and pip. Empty uses the default Omnigent host image. |

| Secret or variable                 | Required | Effect                                          |
| ---------------------------------- | -------- | ----------------------------------------------- |
| `BL_API_KEY`, `BL_WORKSPACE`       | Yes      | Blaxel credentials and workspace.               |
| `OMNIGENT_ADMIN_PASSWORD` (secret) | No       | First-run admin password for the server.        |
| `OMNIGENT_FEATURES` (variable)     | No       | Comma-separated server feature flags.           |

What the `Deploy server` step does, through `deploy/blaxel/deploy_server.py`:

1. Creates the sandbox with 4 GiB of memory, the chosen `ttl`, port 8000 and
   the label `managed-by: omnigent-server-deploy`.
2. Builds wheels from this checkout, web UI included, ships them into the
   sandbox and installs them over the image's copy of Omnigent.
3. Starts `omnigent server --host 0.0.0.0 --port 8000 --no-open` as a kept-alive
   process named `omnigent-server`, passing the admin password and feature flags.
4. Creates a public preview for port 8000 and waits up to 5 minutes for
   `/health` to return 200.
5. Writes the URL and sandbox name to the job summary.

If any of steps 2–4 fails, the step prints the server logs and **deletes the
sandbox**, so a failed run leaves nothing behind. To rerun with the same
`sandbox_name` after a successful run, delete the old sandbox first.

### Blaxel Host workflow

`.github/workflows/blaxel-host.yml` creates a sandbox ready to act as a host for
a server. Job `host` runs on `ubuntu-24.04` with a 30-minute timeout.

| Input          | Default                               | Notes                                                    |
| -------------- | ------------------------------------- | -------------------------------------------------------- |
| `server_url`   | (required)                            | Public URL of the server the sandbox registers with.     |
| `sandbox_name` | `omnigent-actions-<run id>-<attempt>` | Unique per run, so reruns don't collide with old sandboxes. |
| `region`       | `us-pdx-1`                            | Blaxel region, such as `us-pdx-1`, `eu-lon-1` or `us-was-1`. |
| `sandbox_env`  | (empty)                               | Comma-separated names of job env vars to copy into the sandbox. |

What the `Create sandbox and install harness CLIs` step does:

1. Refuses to run if `sandbox_env` names `BL_API_KEY` or `BL_CLIENT_CREDENTIALS`:
   Blaxel control credentials never enter a sandbox.
2. Runs `omnigent sandbox create --provider blaxel`, which creates the sandbox
   and installs this checkout's Omnigent into it, then reads the sandbox ID from
   the output.
3. Uploads `deploy/docker/install-harness-cli.sh` and installs the latest
   claude, codex and pi from npm, cursor-agent from its installer, and agy at
   the version and SHA-256 pinned in `deploy/docker/Dockerfile`.
4. Links each CLI into `/usr/local/bin`, so shells opened with `bl connect`
   find them, and prints each version.
5. Writes the sandbox ID and the `omnigent login` and `omnigent host` commands
   to the job summary.

The workflow does not sign in or start the host, because an Actions job is
short-lived. Finish with [step 3](#3-sign-in-and-start-the-host). For hosts that
a long-lived server starts and stops on its own, set `sandbox.provider: blaxel`
in the server config instead (see `deploy/blaxel/README.md`).

## Troubleshooting

| Symptom                                           | Cause and fix                                                                                         |
| ------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Host shows offline; no `omnigent host` in `ps`    | It was started from a `bl connect` terminal that closed. Start it as a managed process (step 3).      |
| `omnigent host` fails asking to sign in           | `--non-interactive` never prompts. Run `omnigent login <server-url>` in `bl connect`, then restart.   |
| Host connects as `(none)`                         | No host name is set in `~/.omnigent/config.yaml` in the sandbox. Harmless, but hard to spot in the UI. |
| `bl run ... --data` returns `400 invalid character` | Nested quotes in inline JSON. Put the payload in a file and pass `--file`.                          |
| Blaxel Server run fails                           | The step log ends with the server's own logs, and the sandbox is already deleted. Fix the cause and rerun. |
| Blaxel Host run fails reading the sandbox ID      | `omnigent sandbox create` failed before printing `--sandbox-id`; its output is just above the error in the step log. |
| Server URL stops responding                       | The server sandbox reached its `ttl` and was deleted with its data. Rerun step 1, then point hosts at the new URL. |

## Clean up

Sandboxes outlive the workflow jobs. Delete each one by its exact name when you
are done; deletes are immediate and permanent:

```bash
bl delete sandbox <host-sandbox>
bl delete sandbox <server-sandbox>
```

See `deploy/blaxel/README.md` for running hosts from a long-lived server with
`sandbox.provider: blaxel`.
