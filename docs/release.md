# 发布流程

当前版本：`0.1.0`；Tag：`v0.1.0`。

## 1. 版本号

发布前确认以下位置一致：

- `ez_pull/constants.py` 的 `APP_VERSION`
- `pyproject.toml` 的 `project.version`
- Git tag `v<version>`
- GitHub Release 标题

## 2. 构建发布资产

```bash
# 单文件控制程序（仅标准库）
python3 scripts/build-ez-pull-single.py

# Relay / Edge 控制包（带 manifest/compose/checksums）
python3 scripts/build-ez-pull-package.py --single --arch amd64 --version 0.1.0 --output dist/release
python3 scripts/build-ez-pull-package.py --single --arch arm64 --version 0.1.0 --output dist/release

# 原生二进制：在匹配架构的 Linux 构建机上执行
python3 scripts/build-ez-pull-binary.py --arch amd64 --mode native --package
python3 scripts/build-ez-pull-binary.py --arch arm64 --mode native --package

# 校验文件
cd dist/release && sha256sum * > SHA256SUMS
```

产物：

| 文件 | 说明 |
| --- | --- |
| `ez_pull.py` | 单文件控制程序，仅依赖 Python 标准库 |
| `ez-pull-0.1.0-amd64.tar` | Relay/Edge 控制包（amd64 manifest） |
| `ez-pull-0.1.0-arm64.tar` | Relay/Edge 控制包（arm64 manifest） |
| `ez-pull-server-0.1.0.tar.gz` | Server 源码分发包（Python 包、依赖锁、安装脚本与文档） |
| `ez-pull-0.1.0-amd64-all.tar.gz` | 统一分发包：amd64 原生二进制 + Server Python 包 |
| `ez-pull-0.1.0-arm64-all.tar.gz` | 统一分发包：arm64 原生二进制 + Server Python 包 |
| `ez-pull` | Nuitka 原生二进制（在对应 Linux 构建机产出） |
| `SHA256SUMS` | 发布资产摘要 |

## 3. 打 Tag 并创建 Release

```bash
git tag -a v0.1.0 -m "Ez Pull v0.1.0"
git push origin main
git push origin v0.1.0
```

在 GitHub Release 中上传 `dist/release/` 下的资产，并附上 `SHA256SUMS`。

## 4. 发布说明建议

- 首个独立版本
- Server / Relay / Edge 三层部署
- 本地包存储与下载
- 定向发布与中继分组
- SQLite / PostgreSQL
- 控制程序自更新

## 5. GitHub Actions

| Workflow | 触发 | 作用 |
| --- | --- | --- |
| `tests.yml` | push / PR | 运行单元测试 |
| `build.yml` | push / PR | 构建单文件与控制包，上传 artifact |
| `release.yml` | tag `v*` | 构建 amd64/arm64 原生二进制与控制包，创建 GitHub Release |
| `container.yml` | main / tag | 构建并推送 GHCR 容器镜像 |

推送 `v0.1.0` tag 后，`release.yml` 会自动产出并上传：

- `ez_pull.py`
- `ez-pull-linux-amd64`
- `ez-pull-linux-arm64`
- `ez-pull-0.1.0-amd64.tar`
- `ez-pull-0.1.0-arm64.tar`
- `ez-pull-server-0.1.0.tar.gz`
- `ez-pull-0.1.0-amd64-all.tar.gz`
- `ez-pull-0.1.0-arm64-all.tar.gz`
- `SHA256SUMS`

容器镜像地址：`ghcr.io/sanchez023/ez-pull:0.1.0`。
