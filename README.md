<div align="center">

<h1>Ez Pull</h1>

<strong>A lightweight, self-hosted three-tier Docker deployment system.</strong>

<p>
  <strong>Server</strong> control plane &nbsp;·&nbsp;
  <strong>Relay</strong> package cache &nbsp;·&nbsp;
  <strong>Edge</strong> Docker Compose runtime
</p>

<p>
  <a href="https://github.com/Sanchez023/ez-pull/actions/workflows/tests.yml"><img alt="tests" src="https://github.com/Sanchez023/ez-pull/actions/workflows/tests.yml/badge.svg"></a>
  <a href="https://github.com/Sanchez023/ez-pull/releases"><img alt="release" src="https://img.shields.io/github/v/release/Sanchez023/ez-pull?display_name=tag&sort=semver&logo=github"></a>
  <a href="LICENSE"><img alt="license" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="python" src="https://img.shields.io/badge/python-3.12-blue">
  <a href="https://github.com/Sanchez023/ez-pull/pkgs/container/ez-pull"><img alt="ghcr" src="https://img.shields.io/badge/ghcr.io-ez--pull-2496ed"></a>
  <a href="https://github.com/Sanchez023/ez-pull/issues"><img alt="issues" src="https://img.shields.io/github/issues/Sanchez023/ez-pull"></a>
</p>

<p>
  <a href="README.zh-CN.md">简体中文</a> · <strong>English</strong>
</p>

</div>

<p align="center">
  <img src="docs/architecture.svg" alt="Ez Pull architecture" width="100%">
</p>

> [!NOTE]
> Ez Pull is designed for private, offline and single-tenant deployments. It ships with its own control plane, package storage, authentication and audit trail.

## ✨ Why Ez Pull?

| Feature | Description |
| --- | --- |
| 📦 **Hosted packages** | Upload once; versions are immutable by `app + version + arch`. |
| 🎯 **Targeted releases** | Roll out explicitly to relay groups, not to the whole fleet. |
| 🛰️ **Relay caching** | Factories pull packages from a local relay, not the control plane. |
| 🐳 **Compose-native edges** | Every edge deploys with `docker compose up -d`. |
| 🗄️ **SQLite or PostgreSQL** | Start small with SQLite, move to PostgreSQL when needed. |
| 🔐 **Least-privilege tokens** | Separate admin, registration, relay and edge credentials. |
| 🔁 **Self-update** | Control-program updates use the same package pipeline. |
| 🧾 **Audit & history** | Deployment events, commands and admin actions are recorded. |

## 📊 At a Glance

| Item | Value |
| --- | --- |
| Roles | Server · Relay · Edge |
| Control plane | Python 3.12 HTTP API |
| Edge runtime | Docker Engine + Compose v2 |
| Package storage | Local directory (`/var/lib/ez-pull/files`) |
| Database | SQLite or PostgreSQL |
| Container image | `ghcr.io/sanchez023/ez-pull` |
| License | Apache-2.0 |

## 🧭 Architecture

<p align="center">
  <img src="docs/release-flow.svg" alt="Ez Pull release flow" width="100%">
</p>

| Role | Responsibility |
| --- | --- |
| **Server** | Management API, package metadata, targeted releases, audit and deployment history. |
| **Relay** | Syncs desired state, caches packages by architecture and buffers edge telemetry. |
| **Edge** | Registers with a relay, downloads packages locally and keeps Compose workloads healthy. |

> [!TIP]
> Server never talks to edges directly. Relays isolate factories from the control plane and serve packages locally.

## 🚀 Quick Start

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), and Docker only for edge nodes.

```bash
git clone https://github.com/Sanchez023/ez-pull.git
cd ez-pull
uv sync --locked
```

Start a local three-node stack with SQLite:

```bash
# Terminal 1 — control plane
uv run --locked python ez_pull.py server \
  --db ./data/server.db --token dev-token --secret-key dev-secret

# Terminal 2 — relay
uv run --locked python ez_pull.py relay \
  --server http://127.0.0.1:8080 --db ./data/relay.db \
  --packages ./data/packages --token dev-token --port 8081

# Terminal 3 — edge
uv run --locked python ez_pull.py edge \
  --relay http://127.0.0.1:8081 --data ./data/edge --token dev-token
```

Run the test suite:

```bash
NO_PROXY=localhost,127.0.0.1 uv run --locked python -m unittest discover -s test -p "test_*.py" -q
```

## 🧱 Core Concepts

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

`--server-token` is only used for enrollment; `--relay-token` is the relay's dedicated credential for later server calls.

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

```bash
python3 ez_pull.py service status
python3 ez_pull.py service start
python3 ez_pull.py service stop
python3 ez_pull.py service restart
```

## 📦 Package Format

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

```yaml
app: demo
version: 1.0.0
arch: arm64
```

The server validates every upload:

- `manifest.yaml` and `compose.yaml` must exist.
- Upload app/version must match the manifest.
- No symlinks, hard links or path traversal.
- Expanded size is capped at 8 GiB; a single upload at 2 GiB.
- Files listed in `checksums.sha256` must exist and match.

> [!NOTE]
> Versions are immutable by `app + version + arch`. Re-uploading identical bytes returns `unchanged`; different bytes require a new version.

### Manifest Helper

`scripts/package-manifest.py` is a generic manifest inspection and normalization tool:

```bash
# Inspect app/version/arch and verify checksums
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz --verify

# Compute a SHA-256 from a local file and write it to any field
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --hash artifact_sha256=./build/artifact.bin --fix

# Write a literal field
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --set release_channel=stable --fix

# Require fields to exist
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --require app --require version --require arch
```

## 🎯 Targeted Releases

Uploading a package only hosts it. A relay pulls it only after a targeted release assigns the package to the relay's group:

```bash
curl -X POST http://127.0.0.1:8080/api/v1/targeted-releases \
  -H 'Authorization: Bearer dev-token' \
  -H 'Content-Type: application/json' \
  -d '{"app":"demo","version":"1.0.0","group_ids":["factory-a"]}'
```

A factory normally maps to one relay group. A group can contain multiple relays; ungrouped relays receive no packages.

## 🔐 Security Model

| Credential | Scope |
| --- | --- |
| `EZ_PULL_TOKEN` | Full management API. Never distribute to relays or edges. |
| `EZ_PULL_REGISTER_TOKEN` | Only `POST /api/v1/register/relay`. |
| Relay token | Its own `desired`, `commands`, `heartbeat`, `telemetry`, package downloads and acknowledgements. |
| Edge token | Relay API only. |

Server-to-relay requests carry a timestamp, node ID, body SHA-256 and HMAC-SHA256 signature under `X-EzPull-*` headers.

> [!IMPORTANT]
> Replace all default tokens and secrets before exposing the server. Use TLS at a reverse proxy and restrict management API source networks.

## 🗄️ Storage & Database

Server-hosted packages and static files live in `/var/lib/ez-pull/files` and are served at `/download/`:

```bash
mkdir -p /var/lib/ez-pull/files/demo
cp demo-1.0.0.tar.gz /var/lib/ez-pull/files/demo/
```

The download endpoint supports directory indexes, `HEAD`, `Range`, `ETag`, `Last-Modified` and path-traversal protection. For production, let nginx terminate TLS and serve large files directly; see [`deploy/nginx.ez-pull.conf`](deploy/nginx.ez-pull.conf).

SQLite is the default. Set `EZ_PULL_DB=postgresql://...` to use PostgreSQL. The schema is created automatically on startup and uses 19 tables with the `ez_pull_` prefix. See [`docs/database-schema.md`](docs/database-schema.md).

## 🧰 Admin CLI

```bash
export EZ_PULL_SERVER=https://ez-pull.example.com
export EZ_PULL_TOKEN=<token>

python3 ez_pull.py admin status
python3 ez_pull.py admin relay list
python3 ez_pull.py admin package upload --app demo --version 1.0.0 --arch amd64 ./demo.tar.gz
python3 ez_pull.py admin target upsert --app demo --version 1.0.0 --groups factory-a
```

Resources: `relay`, `edge`, `group`, `target`, `package`, `audit`, `deployment`, `download`, `source`.

## 🛠️ Build & Install

### Single-file control program

```bash
python3 scripts/build-ez-pull-single.py
# dist/single/ez_pull.py

python3 scripts/build-ez-pull-package.py --single --arch arm64 --output dist/single-pkg
```

### Native binary

```bash
python3 scripts/build-ez-pull-binary.py --arch arm64 --mode docker --package
# dist/bin/arm64/ez-pull
# dist/bin/arm64/package/ez-pull-<version>-arm64.tar
```

### systemd

```bash
sudo ./install.sh server
sudo ./install.sh relay --server http://server:8080 --token change-me
sudo ./install.sh edge --relay http://relay:8080 --token change-me
```

The installer creates `/opt/ez-pull`, data directories and `/etc/systemd/system/ez-pull.service`.

## 📥 Releases & Container

| Channel | Link |
| --- | --- |
| GitHub Release | [`v0.1.0`](https://github.com/Sanchez023/ez-pull/releases/tag/v0.1.0) |
| Container image | `ghcr.io/sanchez023/ez-pull:0.1.0` |
| Source bundle | `ez-pull-server-0.1.0.tar.gz` |
| Unified bundles | `ez-pull-0.1.0-<arch>-all.tar.gz` (native binary + server package) |

```bash
docker pull ghcr.io/sanchez023/ez-pull:0.1.0
docker run --rm ghcr.io/sanchez023/ez-pull:0.1.0 server --help
```

The image contains the full `ez_pull` package and supports **server, relay, edge, service and admin** roles.

> [!NOTE]
> Standalone native binaries and control packages cover Relay/Edge only. Use the `*-all.tar.gz` bundles or the container image when you need Server + Relay + Edge together.

## 🔁 Self-update

The server can host a control package with `app=ez-pull` and deliver it through a targeted release. A control package contains `manifest.yaml`, `compose.yaml`, `checksums.sha256` and either `ez_pull.py` or the `ez-pull` binary. Nodes verify checksums, replace the program and roll back if startup fails.

## 🧪 Development

```bash
uv sync --locked
NO_PROXY=localhost,127.0.0.1 uv run --locked python -m unittest discover -s test -p "test_*.py" -q
```

| Workflow | Trigger | Purpose |
| --- | --- | --- |
| `tests.yml` | push / PR | Unit tests |
| `build.yml` | push / PR | Single file + control packages |
| `release.yml` | `v*` tag | Native amd64/arm64 binaries and GitHub Release |
| `container.yml` | `main` / tag | GHCR container image |

## 📚 Documentation

| Document | Description |
| --- | --- |
| [`docs/ez-pull-deployment-guide.md`](docs/ez-pull-deployment-guide.md) | Step-by-step deployment guide |
| [`docs/database-schema.md`](docs/database-schema.md) | Tables, indexes and initialization |
| [`docs/release.md`](docs/release.md) | Maintainer release checklist |
| [`docs/architecture.svg`](docs/architecture.svg) | Architecture diagram |
| [`docs/release-flow.svg`](docs/release-flow.svg) | Release flow diagram |

## 🗺️ Roadmap

- [x] Three-tier Server / Relay / Edge deployment
- [x] Local package storage and `/download/`
- [x] Targeted releases and relay groups
- [x] SQLite and PostgreSQL backends
- [x] Native amd64/arm64 binaries
- [x] GHCR container image
- [ ] Additional storage backends
- [ ] More deployment examples

## 🤝 Contributing

Contributions are welcome.

1. Fork the repository.
2. Create a feature branch: `git checkout -b feat/your-feature`.
3. Keep changes focused and add tests.
4. Run `uv run --locked python -m unittest discover -s test -p "test_*.py" -q`.
5. Open a pull request.

Please keep public behavior, configuration names and package formats backward compatible unless the change explicitly requires a migration.

## 📄 License

Licensed under the [Apache License 2.0](LICENSE). See [`NOTICE`](NOTICE) for attribution.

## ⭐ Star History

[![Star History Chart](https://api.star-history.com/svg?repos=Sanchez023/ez-pull&type=Date)](https://star-history.com/#Sanchez023/ez-pull&Date)

<div align="center">
  <sub>Built with ❤️ for private, offline and single-tenant deployments.</sub>
</div>
