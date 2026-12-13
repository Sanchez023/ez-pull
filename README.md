# Ez Pull

A lightweight three-tier Docker deployment system: **Server** owns the control plane and HTTP API, **Relay** caches packages and aggregates edge state, and **Edge** connects only to relays and runs Docker Compose deployments.

<p align="center">
  <a href="https://github.com/Sanchez023/ez-pull/actions/workflows/tests.yml"><img alt="tests" src="https://github.com/Sanchez023/ez-pull/actions/workflows/tests.yml/badge.svg"></a>
  <a href="https://github.com/Sanchez023/ez-pull/releases"><img alt="release" src="https://img.shields.io/github/v/release/Sanchez023/ez-pull?display_name=tag&sort=semver"></a>
  <a href="LICENSE"><img alt="license" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="python" src="https://img.shields.io/badge/python-3.12-blue">
  <img alt="version" src="https://img.shields.io/badge/version-0.1.0-8250df">
  <a href="https://github.com/Sanchez023/ez-pull/pkgs/container/ez-pull"><img alt="ghcr" src="https://img.shields.io/badge/ghcr.io-ez--pull-2496ed"></a>
</p>

<p align="center">
  <img src="docs/architecture.svg" alt="Ez Pull architecture" width="100%">
</p>

<p align="center">
  <a href="README.zh-CN.md">简体中文</a> · <strong>English</strong>
</p>

## Scope

Ez Pull is a lightweight deployment system for private, offline and single-tenant environments. It only depends on its own components:

- Python package `ez_pull`, entry point `ez_pull.py`, image/binary/systemd service `ez-pull`.
- Environment variables use the `EZ_PULL_*` prefix; HTTP signature headers use `X-EzPull-*`.
- Database tables use the `ez_pull_` prefix.
- The management API only accepts Bearer tokens. There is no browser session or external identity verification.

Hosted packages and static files live in a local directory persisted by a data volume.

## Architecture

The diagram above shows the Server / Relay / Edge layers and the data flow for publishing, relay caching and edge deployment.

Release flow:

<p align="center">
  <img src="docs/release-flow.svg" alt="Ez Pull release flow" width="100%">
</p>

## Version and releases

Current version: `0.1.0`. See [GitHub Releases](https://github.com/Sanchez023/ez-pull/releases) for native amd64/arm64 binaries, relay/edge control packages, the server source bundle, unified per-arch `all` bundles, `SHA256SUMS` and release notes. Maintainer build steps are in [docs/release.md](docs/release.md).

## Quick start

The project uses Python 3.12 and uv:

```bash
uv sync --locked
```

SQLite local development (no automatic `.env` loading):

```bash
uv run --locked python ez_pull.py server --db ./data/server.db --token dev-token --secret-key dev-secret
uv run --locked python ez_pull.py relay --server http://127.0.0.1:8080 --db ./data/relay.db --packages ./data/packages --token dev-token --port 8081
uv run --locked python ez_pull.py edge --relay http://127.0.0.1:8081 --data ./data/edge --token dev-token
```

Run tests:

```bash
uv run --locked python -m unittest discover -s test -p "test_*.py" -q
```

If a system proxy interferes with local HTTP tests, set `NO_PROXY=localhost,127.0.0.1`.

## Roles and commands

```bash
python3 ez_pull.py server --help
python3 ez_pull.py relay --help
python3 ez_pull.py edge --help
python3 ez_pull.py service --help
python3 ez_pull.py admin --help
```

### Server

```bash
python3 ez_pull.py server \
  --db /var/lib/ez-pull/server.db \
  --files /var/lib/ez-pull/files \
  --token "$EZ_PULL_TOKEN" \
  --register-token "$EZ_PULL_REGISTER_TOKEN" \
  --secret-key "$EZ_PULL_SECRET_KEY" \
  --host 0.0.0.0 --port 8080
```

- `--db` accepts a SQLite path or a `postgresql://` DSN.
- `--files` is the package and static-file root, also served at `/download/`.
- `--public-download` allows anonymous downloads; the default requires a token.
- `--metrics-public` exposes `/metrics` without authentication.

### Relay

```bash
python3 ez_pull.py relay \
  --server http://server:8080 \
  --relay-token "$EZ_PULL_RELAY_TOKEN" \
  --db /var/lib/ez-pull/relay.db \
  --packages /var/lib/ez-pull/packages \
  --id relay-01 --name relay-01 \
  --host 0.0.0.0 --port 8080
```

Relay `--server-token` is only used for enrollment; `--relay-token` is the relay's dedicated credential for later server calls.

### Edge

```bash
python3 ez_pull.py edge \
  --relay http://relay-a:8080,http://relay-b:8080 \
  --token "$EZ_PULL_TOKEN" \
  --data /var/lib/ez-pull/edge \
  --env-file /etc/ez-pull-edge.env \
  --arch arm64
```

Edge accepts multiple comma-separated relays and fails over in order. It polls every 60 seconds by default; failed versions use exponential backoff and eventually enter a quarantine period.

Manage the active release containers:

```bash
python3 ez_pull.py service status
python3 ez_pull.py service start
python3 ez_pull.py service stop
python3 ez_pull.py service restart
```

## Package format

An application package is a tar/tar.gz archive containing at least:

```text
demo-1.0.0-arm64.tar.gz
├── manifest.yaml
├── compose.yaml
├── runtime.env.example   # optional
├── checksums.sha256      # optional
└── images/
    └── arm64/
        └── demo.tar
```

Example `manifest.yaml`:

```yaml
app: demo
version: 1.0.0
arch: arm64
```

The server validates uploads:

- `manifest.yaml` and `compose.yaml` must exist.
- Upload app/version must match the manifest.
- No symlinks, hard links or path traversal inside the archive.
- Expanded size is capped at 8 GiB; a single upload is capped at 2 GiB.
- Files listed in `checksums.sha256` must exist and match.

Versions are immutable by `app + version + arch`. Re-uploading identical bytes returns `unchanged`; different bytes require a new version.

### Manifest helper

`scripts/package-manifest.py` is a generic manifest inspection and normalization tool with no application-specific fields:

```bash
# Inspect app/version/arch and verify checksums.sha256
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz --verify

# Compute a SHA-256 from a local file, write it to any field, update checksums and repack
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --hash artifact_sha256=./build/artifact.bin --fix

# Write a literal field
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --set release_channel=stable --fix

# Require fields to exist
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --require app --require version --require arch
```

## Targeted releases and relay groups

Uploading a package only hosts it on the server. A relay pulls it only after a targeted release assigns the package to the relay's group:

```bash
curl -X POST http://127.0.0.1:8080/api/v1/targeted-releases \
  -H 'Authorization: Bearer dev-token' \
  -H 'Content-Type: application/json' \
  -d '{"app":"demo","version":"1.0.0","group_ids":["factory-a"]}'
```

A factory normally maps to one relay group. A group can contain multiple relays; ungrouped relays receive no packages.

## Authentication

The management API uses Bearer tokens:

```bash
curl -H 'Authorization: Bearer dev-token' \
  http://127.0.0.1:8080/api/v1/relays
```

Server-to-relay requests carry a timestamp, node ID, body SHA-256 and HMAC-SHA256 signature under `X-EzPull-*` headers. Relay-to-edge requests only use a Bearer token.

Two levels of least privilege:

- `EZ_PULL_REGISTER_TOKEN` / `--register-token` can only call `POST /api/v1/register/relay`.
- A relay submits its `--relay-token` during enrollment; the server stores only its digest. That token can only access its own relay's `desired`, `commands`, `heartbeat`, `telemetry`, package downloads, source lookup and command acknowledgements.
- The server `EZ_PULL_TOKEN` should never be distributed to relays or edges.

## Local storage and downloads

The server includes an nginx-like static download directory at `/var/lib/ez-pull/files`, served at `/download/`:

```bash
mkdir -p /var/lib/ez-pull/files/demo
cp demo-1.0.0.tar.gz /var/lib/ez-pull/files/demo/
```

Features:

- Directory index, file download and `HEAD`.
- `Range` resume.
- `ETag`, `Last-Modified` and `Accept-Ranges`.
- Path traversal and out-of-root symlink protection.

For production, terminate TLS and rate-limit uploads at nginx and serve `/download/` directly; see [deploy/nginx.ez-pull.conf](deploy/nginx.ez-pull.conf).

## Database

SQLite is the default. Set `EZ_PULL_DB=postgresql://...` to use PostgreSQL. The schema is created automatically on startup.

There are 19 tables, all prefixed with `ez_pull_`:

| Table | Purpose |
| --- | --- |
| `ez_pull_relays` | Relay identity, token digest, group and online state |
| `ez_pull_edges` | Edge registration, relay assignment, current/target version and status |
| `ez_pull_package_artifacts` | app/version/arch artifact index and digests |
| `ez_pull_targeted_releases` | Targeted release targets |
| `ez_pull_targeted_release_groups` | Release-to-group mapping |
| `ez_pull_relay_groups` | Relay groups |
| `ez_pull_relay_group_sources` | Group-to-source bindings |
| `ez_pull_relay_group_policies` | Legacy application policy compatibility |
| `ez_pull_relay_group_policy_sources` | Policy-to-source bindings |
| `ez_pull_package_sources` | Package source configuration and credentials |
| `ez_pull_commands` | Remote commands and acknowledgements |
| `ez_pull_telemetry_snapshots` | Relay snapshots pending upload |
| `ez_pull_deployment_events` | Deployment history and pending events |
| `ez_pull_relay_event_cursors` | Event sequence cursors |
| `ez_pull_telemetry_batches` | Telemetry batch idempotency |
| `ez_pull_audit_events` | Management audit log |
| `ez_pull_signed_requests` | Signed request replay protection |
| `ez_pull_retired_nodes` | Retired node tombstones |
| `ez_pull_desired_releases` | Legacy release table, retained only |

See [docs/database-schema.md](docs/database-schema.md).

## Admin CLI

The `admin` subcommand manages everything through the HTTP API:

```bash
export EZ_PULL_SERVER=https://ez-pull.example.com
export EZ_PULL_TOKEN=<token>

python3 ez_pull.py admin status
python3 ez_pull.py admin relay list
python3 ez_pull.py admin package upload --app demo --version 1.0.0 --arch amd64 ./demo.tar.gz
python3 ez_pull.py admin target upsert --app demo --version 1.0.0 --groups factory-a
```

Resources include `relay`, `edge`, `group`, `target`, `package`, `audit`, `deployment`, `download` and `source`.

## Single-file and native binaries

The relay/edge control program can be built as a standard-library-only single file:

```bash
python3 scripts/build-ez-pull-single.py
# output: dist/single/ez_pull.py

python3 scripts/build-ez-pull-package.py --single --arch arm64 --output dist/single-pkg
```

Nuitka native binary:

```bash
python3 scripts/build-ez-pull-binary.py --arch arm64 --mode docker --package
# output: dist/bin/arm64/ez-pull
#         dist/bin/arm64/package/ez-pull-<version>-arm64.tar
```

## Install and service

Linux + systemd:

```bash
sudo ./install.sh server
sudo ./install.sh relay --server http://server:8080 --token change-me
sudo ./install.sh edge --relay http://relay:8080 --token change-me
```

The installer creates `/opt/ez-pull`, data directories and `/etc/systemd/system/ez-pull.service`. Relay and edge nodes require the compiled `ez-pull` binary.

Full deployment steps are in [docs/ez-pull-deployment-guide.md](docs/ez-pull-deployment-guide.md).

## Docker

```bash
docker build -t ez-pull:local .
docker run --rm ez-pull:local --help
docker compose up -d
```

Docker Compose maps the host `./files` directory to `/var/lib/ez-pull/files` and keeps SQLite/runtime state in the `server-data` volume.

## Container image

Images are published to GitHub Container Registry:

```bash
docker pull ghcr.io/sanchez023/ez-pull:0.1.0
docker run --rm ghcr.io/sanchez023/ez-pull:0.1.0 --help
```

The image contains the full `ez_pull` package and supports **server, relay, edge, service and admin** roles:

```bash
docker run --rm ghcr.io/sanchez023/ez-pull:0.1.0 server --help
```

The `container` workflow builds and pushes `main` and version tags.

## Control-program self-update

The server can host a control package with `app=ez-pull` and deliver it to relays and edges through a targeted release. A control package contains `manifest.yaml`, `compose.yaml`, `checksums.sha256` and either `ez_pull.py` or the `ez-pull` binary. Nodes verify checksums, replace the program and roll back if startup fails.

## Security notes

- Replace `EZ_PULL_TOKEN`, `EZ_PULL_REGISTER_TOKEN` and `EZ_PULL_SECRET_KEY` in production.
- Terminate TLS at a reverse proxy and restrict management API source networks.
- Package-source Basic Auth passwords are encrypted with a key derived from `EZ_PULL_SECRET_KEY`.
- Never bake management or relay tokens into images or frontends.

## License

Licensed under the [Apache License 2.0](LICENSE).
