# Ez Pull

轻量化的三层 Docker 分布式部署系统：**Server** 负责控制面与 HTTP API，**Relay** 负责包缓存与边缘状态汇聚，**Edge** 只连接 Relay 并执行 Docker Compose 部署。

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
  <strong>简体中文</strong> · <a href="README.md">English</a>
</p>

## 定位与范围

Ez Pull 是面向私有化、离线和单租户场景的轻量部署系统，只依赖自有组件：

- Python 包名 `ez_pull`，入口 `ez_pull.py`，镜像/二进制/systemd 服务名 `ez-pull`。
- 环境变量统一使用 `EZ_PULL_*`，HTTP 签名头统一使用 `X-EzPull-*`。
- 数据库表统一使用 `ez_pull_` 前缀。
- 管理 API 只接受 Bearer Token，不提供浏览器会话或外部身份核验。

服务端托管包和静态文件统一落在本地目录，由数据卷持久化。

## 架构

上图展示了 Server / Relay / Edge 三层结构，以及管理端发布、Relay 缓存和 Edge 部署的数据流。

发布流程：

<p align="center">
  <img src="docs/release-flow.svg" alt="Ez Pull release flow" width="100%">
</p>

## 版本与发布

当前版本：`0.1.0`。发布页提供 amd64/arm64 原生二进制、Relay/Edge 控制包、Server 源码分发包、按架构的 `all` 统一分发包、`SHA256SUMS` 和版本说明，见 [GitHub Releases](https://github.com/Sanchez023/ez-pull/releases)；维护者构建步骤见 [docs/release.md](docs/release.md)。

## 快速开始

项目使用 Python 3.12 和 uv：

```bash
uv sync --locked
```

SQLite 本地开发（不自动读取 `.env`）：

```bash
uv run --locked python ez_pull.py server --db ./data/server.db --token dev-token --secret-key dev-secret
uv run --locked python ez_pull.py relay --server http://127.0.0.1:8080 --db ./data/relay.db --packages ./data/packages --token dev-token --port 8081
uv run --locked python ez_pull.py edge --relay http://127.0.0.1:8081 --data ./data/edge --token dev-token
```

运行测试：

```bash
uv run --locked python -m unittest discover -s test -p "test_*.py" -q
```

若本机系统代理干扰本地 HTTP 测试，先设置 `NO_PROXY=localhost,127.0.0.1`。

## 角色与命令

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

Relay 的 `--server-token` 只用于注册；`--relay-token` 是它后续调用服务端的专属凭据。

### Edge

```bash
python3 ez_pull.py edge \
  --relay http://relay-a:8080,http://relay-b:8080 \
  --token "$EZ_PULL_TOKEN" \
  --data /var/lib/ez-pull/edge \
  --env-file /etc/ez-pull-edge.env \
  --arch arm64
```

Edge 支持逗号分隔的多个 Relay，按顺序故障切换。默认 60 秒轮询，失败版本会退避重试，连续失败进入隔离期。

当前 release 的容器启停：

```bash
python3 ez_pull.py service status
python3 ez_pull.py service start
python3 ez_pull.py service stop
python3 ez_pull.py service restart
```

## 标准包

应用包是 tar/tar.gz，至少包含：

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

`manifest.yaml` 示例：

```yaml
app: demo
version: 1.0.0
arch: arm64
```

上传时服务端会校验：

- `manifest.yaml` 与 `compose.yaml` 必须存在。
- 上传参数中的 app/version 与 manifest 一致。
- 包内不允许符号链接、硬链接或越界路径。
- 解压后体积不超过 8 GiB；单次上传不超过 2 GiB。
- `checksums.sha256` 中的文件必须存在且摘要匹配。

版本按 `app + version + arch` 不可变；重复上传相同内容返回 `unchanged`，不同内容必须发布新版本。

### 包清单辅助脚本

`scripts/package-manifest.py` 是通用的 manifest 检查/规范化工具，不包含任何业务字段：

```bash
# 查看 app/version/arch 并校验 checksums.sha256
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz --verify

# 用本地文件计算 SHA-256 写入任意字段，更新 checksums 并重新打包
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --hash artifact_sha256=./build/artifact.bin --fix

# 写入普通字段
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --set release_channel=stable --fix

# 要求字段必须存在
python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
  --require app --require version --require arch
```

## 定向发布与中继分组

应用包上传后只是托管在 Server，必须通过定向发布指定中继分组，Relay 才会拉取：

```bash
curl -X POST http://127.0.0.1:8080/api/v1/targeted-releases \
  -H 'Authorization: Bearer dev-token' \
  -H 'Content-Type: application/json' \
  -d '{"app":"demo","version":"1.0.0","group_ids":["factory-a"]}'
```

一个工厂对应一个中继分组。分组可以包含多个 Relay；未分组 Relay 不会收到任何应用包。

## 鉴权

管理 API 使用 Bearer Token：

```bash
curl -H 'Authorization: Bearer dev-token' \
  http://127.0.0.1:8080/api/v1/relays
```

服务端与 Relay 之间的请求会携带时间戳、节点 ID、请求体 SHA-256 和 HMAC-SHA256 签名，头部前缀为 `X-EzPull-*`。Relay 与 Edge 之间只校验 Bearer Token。

两级最小权限：

- `EZ_PULL_REGISTER_TOKEN` / `--register-token` 只允许调用 `POST /api/v1/register/relay`。
- Relay 注册时提交自己的 `--relay-token`；服务端只保存其摘要。该 Token 只能访问本 Relay 的 `desired`、`commands`、`heartbeat`、`telemetry`、包下载、来源查询和命令回执。
- 服务端 `EZ_PULL_TOKEN` 不应下发到 Relay 或 Edge。

## 本地存储与下载

服务端内置类似 Nginx 的静态下载目录，默认 `/var/lib/ez-pull/files`，访问路径 `/download/`：

```bash
mkdir -p /var/lib/ez-pull/files/demo
cp demo-1.0.0.tar.gz /var/lib/ez-pull/files/demo/
```

支持：

- 目录索引、文件下载、`HEAD` 探测。
- `Range` 断点续传。
- `ETag`、`Last-Modified`、`Accept-Ranges`。
- 路径穿越和越界软链接防护。

生产环境建议用 Nginx 终止 TLS、限制上传速率，并直接提供 `/download/` 大文件；参考 [deploy/nginx.ez-pull.conf](deploy/nginx.ez-pull.conf)。

## 数据库

默认 SQLite；设置 `EZ_PULL_DB=postgresql://...` 后使用 PostgreSQL。表结构在启动时自动创建。

当前 19 张表，全部使用 `ez_pull_` 前缀：

| 表 | 用途 |
| --- | --- |
| `ez_pull_relays` | Relay 身份、令牌摘要、分组、在线状态 |
| `ez_pull_edges` | Edge 登记、归属 Relay、当前版本与状态 |
| `ez_pull_package_artifacts` | app/version/arch 制品索引与摘要 |
| `ez_pull_targeted_releases` | 定向发布目标 |
| `ez_pull_targeted_release_groups` | 发布与分组多对多 |
| `ez_pull_relay_groups` | 中继分组 |
| `ez_pull_relay_group_sources` | 分组与包源绑定 |
| `ez_pull_relay_group_policies` | 历史应用策略兼容 |
| `ez_pull_relay_group_policy_sources` | 策略与包源绑定 |
| `ez_pull_package_sources` | 包源配置与凭据 |
| `ez_pull_commands` | 远程命令与回执 |
| `ez_pull_telemetry_snapshots` | Relay 待上传快照 |
| `ez_pull_deployment_events` | 部署历史与待确认事件 |
| `ez_pull_relay_event_cursors` | 事件序号 |
| `ez_pull_telemetry_batches` | 遥测批次幂等去重 |
| `ez_pull_audit_events` | 管理动作审计 |
| `ez_pull_signed_requests` | 签名请求防重放 |
| `ez_pull_retired_nodes` | 删除节点墓碑 |
| `ez_pull_desired_releases` | 历史发布表，仅保留 |

详见 [docs/database-schema.md](docs/database-schema.md)。

## 管理 CLI

`admin` 子命令通过 HTTP API 完成全部管理操作：

```bash
export EZ_PULL_SERVER=https://ez-pull.example.com
export EZ_PULL_TOKEN=<token>

python3 ez_pull.py admin status
python3 ez_pull.py admin relay list
python3 ez_pull.py admin package upload --app demo --version 1.0.0 --arch amd64 ./demo.tar.gz
python3 ez_pull.py admin target upsert --app demo --version 1.0.0 --groups factory-a
```

支持 `relay`、`edge`、`group`、`target`、`package`、`audit`、`deployment`、`download`、`source` 等资源。

## 单文件与原生二进制

Relay / Edge 控制程序可以打成只依赖 Python 标准库的单文件：

```bash
python3 scripts/build-ez-pull-single.py
# 产物：dist/single/ez_pull.py

python3 scripts/build-ez-pull-package.py --single --arch arm64 --output dist/single-pkg
```

Nuitka 原生二进制：

```bash
python3 scripts/build-ez-pull-binary.py --arch arm64 --mode docker --package
# 产物：dist/bin/arm64/ez-pull
#       dist/bin/arm64/package/ez-pull-<version>-arm64.tar
```

## 安装与服务

Linux + systemd：

```bash
sudo ./install.sh server
sudo ./install.sh relay --server http://server:8080 --token change-me
sudo ./install.sh edge --relay http://relay:8080 --token change-me
```

脚本创建 `/opt/ez-pull`、数据目录和 `/etc/systemd/system/ez-pull.service`。Relay/Edge 需要使用编译后的 `ez-pull` 二进制。

完整部署步骤见 [docs/ez-pull-deployment-guide.md](docs/ez-pull-deployment-guide.md)。

## Docker

```bash
docker build -t ez-pull:local .
docker run --rm ez-pull:local --help
docker compose up -d
```

Docker Compose 将宿主机的 `./files` 映射到容器 `/var/lib/ez-pull/files`，数据卷 `server-data` 保存 SQLite 与运行状态。

## 容器镜像（GitHub Packages）

镜像发布到 GitHub Container Registry：

```bash
docker pull ghcr.io/sanchez023/ez-pull:0.1.0
docker run --rm ghcr.io/sanchez023/ez-pull:0.1.0 --help
```

镜像内包含完整的 `ez_pull` 包，支持 **server、relay、edge、service、admin** 全部角色：

```bash
docker run --rm ghcr.io/sanchez023/ez-pull:0.1.0 server --help
```

`container` workflow 会自动构建并推送 `main` 与版本 tag。

## 控制程序自更新

Server 可以托管 `app=ez-pull` 的控制程序包，通过定向发布下发给 Relay / Edge。控制包包含 `manifest.yaml`、`compose.yaml`、`checksums.sha256` 和 `ez_pull.py` 或 `ez-pull` 二进制。节点会校验摘要、完成替换，并在启动失败时回滚。

## 安全建议

- 生产环境必须替换 `EZ_PULL_TOKEN`、`EZ_PULL_REGISTER_TOKEN`、`EZ_PULL_SECRET_KEY`。
- 使用 HTTPS 反向代理，限制管理 API 来源网段。
- 包源 Basic Auth 密码使用 `EZ_PULL_SECRET_KEY` 派生密钥加密保存。
- 不要把管理 Token、Relay Token 写入镜像或前端。

## License

本项目使用 [Apache License 2.0](LICENSE)。
