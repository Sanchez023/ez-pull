# Ez Pull 部署手册

本手册说明如何部署 Ez Pull 的 Server / Relay / Edge 三层结构。

## 1. 运行环境

| 角色 | 要求 |
| --- | --- |
| Server | Linux + Python 3.12，或 Docker；SQLite 或 PostgreSQL |
| Relay | Linux + 编译后的 `ez-pull` 二进制；无需 Python |
| Edge | Linux + Docker Engine + Docker Compose v2；编译后的 `ez-pull` 二进制 |

网络要求：

- Server 能被管理端和所有 Relay 访问。
- Relay 能访问 Server，并能被所属 Edge 访问。
- Edge 只需主动访问 Relay，不需要开放入站端口。

## 2. 目录与文件

```text
/opt/ez-pull/
├── ez_pull.py               # Python 入口（Server 或源码模式）
├── ez_pull/                 # Python 包（Server）
├── ez-pull                  # 编译二进制（Relay / Edge）
├── data/
│   ├── server.db            # Server SQLite
│   ├── relay.db             # Relay SQLite
│   └── edge/                # Edge release 与当前版本指针
├── packages/                # Relay 包缓存
└── files/                   # Server 托管包与静态下载目录

/etc/ez-pull-server.env      # Server 环境变量
/etc/ez-pull-edge.env        # Edge 业务 Compose 插值环境
/etc/systemd/system/ez-pull.service
```

## 3. 部署 Server

### 3.1 源码 / 二进制方式

```bash
sudo ./install.sh server
```

或手动：

```bash
mkdir -p /opt/ez-pull/data /opt/ez-pull/files
cp ez_pull.py /opt/ez-pull/
cp -a ez_pull /opt/ez-pull/
cd /opt/ez-pull
EZ_PULL_TOKEN='<random-admin-token>' \
EZ_PULL_REGISTER_TOKEN='<random-register-token>' \
EZ_PULL_SECRET_KEY='<random-secret>' \
python3 ez_pull.py server --host 0.0.0.0 --port 8080 \
  --db /opt/ez-pull/data/server.db --files /opt/ez-pull/files
```

生产环境至少替换：

| 变量 | 用途 |
| --- | --- |
| `EZ_PULL_TOKEN` | 管理 API Bearer Token |
| `EZ_PULL_REGISTER_TOKEN` | Relay 注册专用 Token，不得与管理 Token 相同 |
| `EZ_PULL_SECRET_KEY` | 包源凭据加密密钥 |
| `EZ_PULL_DB` | SQLite 路径或 `postgresql://...` |

健康检查：

```bash
curl http://127.0.0.1:8080/healthz
curl http://127.0.0.1:8080/readyz
```

`/readyz` 在仍使用默认 Token/Secret 或存储不可写时返回 503。

### 3.2 Docker Compose

```bash
export EZ_PULL_TOKEN="$(openssl rand -hex 24)"
export EZ_PULL_REGISTER_TOKEN="$(openssl rand -hex 24)"
export EZ_PULL_SECRET_KEY="$(openssl rand -hex 32)"
docker compose up -d
```

宿主机 `./files` 映射到容器 `/var/lib/ez-pull/files`。

## 4. 部署 Relay

Relay 使用编译后的 `ez-pull` 二进制：

```bash
sudo ./install.sh relay \
  --server http://server:8080 \
  --relay-token '<relay-token>' \
  --server-token '<register-token>'
```

或手动：

```bash
/opt/ez-pull/ez-pull relay \
  --server http://server:8080 \
  --id relay-01 --name relay-01 \
  --server-token '<register-token>' \
  --relay-token '<relay-token>' \
  --db /opt/ez-pull/data/relay.db \
  --packages /opt/ez-pull/packages \
  --host 0.0.0.0 --port 8080
```

说明：

- `--server-token` 只用于 `POST /api/v1/register/relay`。
- `--relay-token` 是 Relay 后续访问 Server 的专属凭据，服务端只保存摘要。
- Relay 首次注册后即可在管理端为它分配中继分组。

验证：

```bash
curl http://127.0.0.1:8080/healthz
```

## 5. 部署 Edge

Edge 需要 Docker 与 Compose v2：

```bash
sudo ./install.sh edge \
  --relay http://relay:8080 \
  --token '<edge-token>'
```

或手动：

```bash
/opt/ez-pull/ez-pull edge \
  --relay http://relay-a:8080,http://relay-b:8080 \
  --token '<edge-token>' \
  --id edge-01 --name edge-01 \
  --arch arm64 \
  --data /opt/ez-pull/data/edge \
  --env-file /etc/ez-pull-edge.env
```

Edge 第一次启动会注册，之后按间隔轮询 desired。部署成功后会记录当前版本；同一版本不会重复部署。

手动管理当前 release：

```bash
/opt/ez-pull/ez-pull service status
/opt/ez-pull/ez-pull service start
/opt/ez-pull/ez-pull service stop
/opt/ez-pull/ez-pull service restart
```

`--env-file` 指向 systemd `EnvironmentFile`，用于 Compose 插值；业务容器内的 `.env` 由发布包或 `edge.env.update` 命令维护。

## 6. 发布应用包

1. 构建应用包（至少包含 `manifest.yaml` 与 `compose.yaml`）。
2. 上传到 Server：

```bash
curl -X POST http://server:8080/api/v1/packages/upload \
  -H 'Authorization: Bearer <admin-token>' \
  -F app=demo -F version=1.0.0 -F arch=arm64 \
  -F file=@demo-1.0.0-arm64.tar.gz
```

3. 创建中继分组并绑定 Relay：

```bash
curl -X POST http://server:8080/api/v1/relay-groups \
  -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -d '{"id":"factory-a","name":"工厂 A"}'

curl -X POST http://server:8080/api/v1/relays/relay-01/group \
  -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -d '{"group_id":"factory-a"}'
```

4. 创建定向发布：

```bash
curl -X POST http://server:8080/api/v1/targeted-releases \
  -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -d '{"app":"demo","version":"1.0.0","group_ids":["factory-a"]}'
```

5. 观察 Relay 缓存与 Edge 部署：

```bash
python3 ez_pull.py admin relay desired relay-01
python3 ez_pull.py admin deployment list
```

## 7. 升级与自更新

- Server 更新：上传新的 `ez_pull.py` 与 `ez_pull/` 后执行 `deploy/apply-remote-update.sh`，或重建镜像。
- Relay / Edge 控制程序更新：把 `app=ez-pull` 的控制包上传并定向发布。节点会校验摘要、替换程序并在启动失败时回滚。
- 应用包升级：上传新版本后创建新的定向发布；回滚即再次定向到旧版本。

## 8. 常见问题

| 现象 | 排查 |
| --- | --- |
| `/readyz` 503 | 是否仍使用默认 Token/Secret；`--files` 是否可写；数据库是否可连接 |
| Relay 注册 403 | `--server-token` 是否等于 Server 的 `EZ_PULL_REGISTER_TOKEN` |
| Relay 没有 desired | Relay 是否已分配到中继分组；是否有定向发布 |
| Edge 一直 PULLING | Relay 是否已缓存对应架构的包；网络是否可达 |
| 部署失败 | 查看 `docker compose ps` 与 Edge 日志；失败版本会退避重试 |
| 下载 401 | 使用管理 Token，或 Server 开启 `--public-download` |
