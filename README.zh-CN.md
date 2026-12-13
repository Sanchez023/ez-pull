<div align="center">

<h1>Ez Pull</h1>

<strong>轻量、自托管的三层 Docker 分布式部署系统。</strong>

<p>
  <strong>Server</strong> 控制面 &nbsp;·&nbsp;
  <strong>Relay</strong> 包缓存 &nbsp;·&nbsp;
  <strong>Edge</strong> Docker Compose 运行时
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
  <strong>简体中文</strong> · <a href="README.md">English</a>
</p>

</div>

<p align="center">
  <img src="docs/architecture.svg" alt="Ez Pull architecture" width="100%">
</p>

> [!NOTE]
> Ez Pull 面向私有化、离线和单租户部署，自带控制面、包存储、鉴权和审计记录。

## ✨ 为什么选择 Ez Pull？

| 能力 | 说明 |
| --- | --- |
| 📦 **托管包** | 一次上传，按 `app + version + arch` 保持不可变。 |
| 🎯 **定向发布** | 显式发布到中继分组，而不是全量推送。 |
| 🛰️ **Relay 缓存** | 工厂从本地 Relay 拉包，不直接占用控制面带宽。 |
| 🐳 **Compose 原生 Edge** | 每个 Edge 都通过 `docker compose up -d` 部署。 |
| 🗄️ **SQLite 或 PostgreSQL** | 小规模先用 SQLite，需要时切换 PostgreSQL。 |
| 🔐 **最小权限 Token** | 管理、注册、Relay、Edge 凭据彼此分离。 |
| 🔁 **控制程序自更新** | 控制程序更新复用同一套包发布链路。 |
| 🧾 **审计与历史** | 部署事件、远程命令和管理操作都有记录。 |

## 📊 项目概览

| 项目 | 内容 |
| --- | --- |
| 角色 | Server · Relay · Edge |
| 控制面 | Python 3.12 HTTP API |
| Edge 运行时 | Docker Engine + Compose v2 |
| 包存储 | 本地目录（`/var/lib/ez-pull/files`） |
| 数据库 | SQLite 或 PostgreSQL |
| 容器镜像 | `ghcr.io/sanchez023/ez-pull` |
| 许可证 | Apache-2.0 |

## 🧭 架构

<p align="center">
  <img src="docs/release-flow.svg" alt="Ez Pull release flow" width="100%">
</p>

| 角色 | 职责 |
| --- | --- |
| **Server** | 管理 API、包元数据、定向发布、审计和部署历史。 |
| **Relay** | 同步 desired、按架构缓存包、缓冲 Edge 遥测。 |
| **Edge** | 向 Relay 注册、本地下载包、维持 Compose 业务容器健康。 |

> [!TIP]
> Server 不直接访问 Edge。Relay 隔离工厂与控制面，并在本地提供包下载。

## 🚀 快速开始

环境要求：Python 3.12、[uv](https://docs.astral.sh/uv/)；只有 Edge 节点需要 Docker。

```bash
git clone https://github.com/Sanchez023/ez-pull.git
cd ez-pull
uv sync --locked
```

用 SQLite 启动本地三层环境：

```bash
# 终端 1 — 控制面
uv run --locked python ez_pull.py server \
  --db ./data/server.db --token dev-token --secret-key dev-secret

# 终端 2 — 中继
uv run --locked python ez_pull.py relay \
  --server http://127.0.0.1:8080 --db ./data/relay.db \
  --packages ./data/packages --token dev-token --port 8081

# 终端 3 — 边缘节点
uv run --locked python ez_pull.py edge \
  --relay http://127.0.0.1:8081 --data ./data/edge --token dev-token
```

运行测试：

```bash
NO_PROXY=localhost,127.0.0.1 uv run --locked python -m unittest discover -s test -p "test_*.py" -q
```

## 🧱 核心概念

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

- `--db` 支持 SQLite 文件路径或 `postgresql://` DSN。
- `--files` 是包与静态文件根目录，同时提供 `/download/`。
- `--public-download` 允许匿名下载；默认需要 Token。
- `--metrics-public` 允许匿名读取 `/metrics`。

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

`--server-token` 只用于注册；`--relay-token` 是 Relay 后续调用服务端的专属凭据。

### Edge

```bash
python3 ez_pull.py edge \
  --relay http://relay-a:8080,http://relay-b:8080 \
  --token "$EZ_PULL_TOKEN" \
  --data /var/lib/ez-pull/edge \
  --env-file /etc/ez-pull-edge.env \
  --arch arm64
```

Edge 支持逗号分隔的多个 Relay，并按顺序故障切换。默认 60 秒轮询；失败版本会指数退避，连续失败后进入隔离期。

```bash
python3 ez_pull.py service status
python3 ez_pull.py service start
python3 ez_pull.py service stop
python3 ez_pull.py service restart
```

## 📦 标准包

```text
demo-1.0.0-arm64.tar.gz
├── manifest.yaml
├── compose.yaml
├── runtime.env.example   # 可选
├── checksums.sha256      # 可选
└── images/
    └── arm64/
        └── demo.tar
```

```yaml
app: demo
version: 1.0.0
arch: arm64
```

服务端会校验每次上传：

- `manifest.yaml` 与 `compose.yaml` 必须存在。
- 上传参数中的 app/version 与 manifest 一致。
- 不允许符号链接、硬链接或路径穿越。
- 解压后不超过 8 GiB；单次上传不超过 2 GiB。
- `checksums.sha256` 中的文件必须存在且摘要匹配。

> [!NOTE]
> 版本按 `app + version + arch` 不可变。重复上传相同内容返回 `unchanged`；不同内容必须发布新版本。

### 包清单辅助脚本

`scripts/package-manifest.py` 是通用的 manifest 检查/规范化工具：

```bash
# 查看 app/version/arch 并校验 checksums
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz --verify

# 用本地文件计算 SHA-256 写入任意字段
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --hash artifact_sha256=./build/artifact.bin --fix

# 写入普通字段
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --set release_channel=stable --fix

# 要求字段必须存在
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --require app --require version --require arch
```

## 🎯 定向发布

上传包只是托管。只有创建定向发布并把包分配给中继分组后，Relay 才会拉取：

```bash
curl -X POST http://127.0.0.1:8080/api/v1/targeted-releases \
  -H 'Authorization: Bearer dev-token' \
  -H 'Content-Type: application/json' \
  -d '{"app":"demo","version":"1.0.0","group_ids":["factory-a"]}'
```

一个工厂通常对应一个中继分组。分组可以包含多个 Relay；未分组 Relay 不会收到包。

## 🔐 安全模型

| 凭据 | 权限范围 |
| --- | --- |
| `EZ_PULL_TOKEN` | 完整管理 API。不要下发到 Relay 或 Edge。 |
| `EZ_PULL_REGISTER_TOKEN` | 仅允许 `POST /api/v1/register/relay`。 |
| Relay Token | 本 Relay 的 `desired`、`commands`、`heartbeat`、`telemetry`、包下载和回执。 |
| Edge Token | 仅访问 Relay API。 |

Server 与 Relay 之间的请求携带时间戳、节点 ID、请求体 SHA-256 和 HMAC-SHA256 签名，头部前缀为 `X-EzPull-*`。

> [!IMPORTANT]
> 对外暴露服务前必须替换所有默认 Token 和 Secret。使用 TLS 反向代理，并限制管理 API 的来源网段。

## 🗄️ 存储与数据库

Server 托管的包和静态文件位于 `/var/lib/ez-pull/files`，通过 `/download/` 提供：

```bash
mkdir -p /var/lib/ez-pull/files/demo
cp demo-1.0.0.tar.gz /var/lib/ez-pull/files/demo/
```

下载接口支持目录索引、`HEAD`、`Range`、`ETag`、`Last-Modified` 和路径穿越防护。生产环境建议由 nginx 终止 TLS 并直接提供大文件，参考 [`deploy/nginx.ez-pull.conf`](deploy/nginx.ez-pull.conf)。

默认使用 SQLite；设置 `EZ_PULL_DB=postgresql://...` 后使用 PostgreSQL。表结构在启动时自动创建，共 19 张表，统一使用 `ez_pull_` 前缀。详见 [`docs/database-schema.md`](docs/database-schema.md)。

## 🧰 管理 CLI

```bash
export EZ_PULL_SERVER=https://ez-pull.example.com
export EZ_PULL_TOKEN=<token>

python3 ez_pull.py admin status
python3 ez_pull.py admin relay list
python3 ez_pull.py admin package upload --app demo --version 1.0.0 --arch amd64 ./demo.tar.gz
python3 ez_pull.py admin target upsert --app demo --version 1.0.0 --groups factory-a
```

支持 `relay`、`edge`、`group`、`target`、`package`、`audit`、`deployment`、`download`、`source`。

## 🛠️ 构建与安装

### 单文件控制程序

```bash
python3 scripts/build-ez-pull-single.py
# dist/single/ez_pull.py

python3 scripts/build-ez-pull-package.py --single --arch arm64 --output dist/single-pkg
```

### 原生二进制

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

安装脚本会创建 `/opt/ez-pull`、数据目录和 `/etc/systemd/system/ez-pull.service`。

## 📥 发布与容器镜像

| 渠道 | 地址 |
| --- | --- |
| GitHub Release | [`v0.1.0`](https://github.com/Sanchez023/ez-pull/releases/tag/v0.1.0) |
| 容器镜像 | `ghcr.io/sanchez023/ez-pull:0.1.0` |
| Server 源码包 | `ez-pull-server-0.1.0.tar.gz` |
| 统一分发包 | `ez-pull-0.1.0-<arch>-all.tar.gz`（原生二进制 + Server 包） |

```bash
docker pull ghcr.io/sanchez023/ez-pull:0.1.0
docker run --rm ghcr.io/sanchez023/ez-pull:0.1.0 server --help
```

镜像内包含完整的 `ez_pull` 包，支持 **server、relay、edge、service、admin** 全部角色。

> [!NOTE]
> 独立原生二进制和控制包只覆盖 Relay/Edge。需要 Server + Relay + Edge 一起使用时，请选择 `*-all.tar.gz` 统一包或容器镜像。

## 🔁 控制程序自更新

Server 可以托管 `app=ez-pull` 的控制程序包，并通过定向发布下发给 Relay / Edge。控制包包含 `manifest.yaml`、`compose.yaml`、`checksums.sha256` 以及 `ez_pull.py` 或 `ez-pull` 二进制。节点会校验摘要、替换程序，并在启动失败时回滚。

## 🧪 开发

```bash
uv sync --locked
NO_PROXY=localhost,127.0.0.1 uv run --locked python -m unittest discover -s test -p "test_*.py" -q
```

| Workflow | 触发 | 作用 |
| --- | --- | --- |
| `tests.yml` | push / PR | 单元测试 |
| `build.yml` | push / PR | 单文件与控制包构建 |
| `release.yml` | `v*` tag | amd64/arm64 原生二进制与 GitHub Release |
| `container.yml` | `main` / tag | GHCR 容器镜像 |

## 📚 文档

| 文档 | 说明 |
| --- | --- |
| [`docs/ez-pull-deployment-guide.md`](docs/ez-pull-deployment-guide.md) | 分步部署手册 |
| [`docs/database-schema.md`](docs/database-schema.md) | 表结构、索引与初始化 |
| [`docs/release.md`](docs/release.md) | 维护者发布清单 |
| [`docs/architecture.svg`](docs/architecture.svg) | 架构图 |
| [`docs/release-flow.svg`](docs/release-flow.svg) | 发布流程图 |

## 🗺️ Roadmap

- [x] Server / Relay / Edge 三层部署
- [x] 本地包存储与 `/download/`
- [x] 定向发布与中继分组
- [x] SQLite 与 PostgreSQL
- [x] amd64/arm64 原生二进制
- [x] GHCR 容器镜像
- [ ] 更多存储后端
- [ ] 更多部署示例

## 🤝 参与贡献

欢迎贡献。

1. Fork 仓库。
2. 创建特性分支：`git checkout -b feat/your-feature`。
3. 保持改动聚焦，并补充测试。
4. 运行 `uv run --locked python -m unittest discover -s test -p "test_*.py" -q`。
5. 提交 Pull Request。

除非改动明确需要迁移，否则请保持公开行为、配置名和包格式向后兼容。

## 📄 许可证

使用 [Apache License 2.0](LICENSE)，版权归属见 [`NOTICE`](NOTICE)。

## ⭐ Star History

[![Star History Chart](https://api.star-history.com/svg?repos=Sanchez023/ez-pull&type=Date)](https://star-history.com/#Sanchez023/ez-pull&Date)

<div align="center">
  <sub>用 ❤️ 为私有化、离线和单租户部署而构建。</sub>
</div>
