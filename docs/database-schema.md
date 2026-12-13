# 数据库表结构

Ez Pull 支持 SQLite（默认）与 PostgreSQL。表结构在 Store 初始化时自动创建；所有表使用 `ez_pull_` 前缀。

当前共 **19 张表**：

| 表名 | 主键 | 用途 |
| --- | --- | --- |
| `ez_pull_relays` | `id` | Relay 身份、Token 摘要、分组、在线与同步状态 |
| `ez_pull_edges` | `id` | Edge 登记、归属 Relay、当前/目标版本与状态 |
| `ez_pull_package_artifacts` | `app, version, arch` | 托管包索引、相对路径、SHA-256、大小与 manifest 元数据 |
| `ez_pull_targeted_releases` | `id` | 定向发布：app、version、config |
| `ez_pull_targeted_release_groups` | `release_id, group_id` | 定向发布与中继分组的多对多关系 |
| `ez_pull_relay_groups` | `id` | 中继分组（一个工厂通常对应一个分组） |
| `ez_pull_relay_group_sources` | `group_id, source_id` | 分组与外部包源绑定 |
| `ez_pull_relay_group_policies` | `group_id, app` | 历史应用级策略，仅为兼容保留 |
| `ez_pull_relay_group_policy_sources` | `group_id, app, source_id` | 历史策略与包源绑定 |
| `ez_pull_package_sources` | `id` | 外部包源 URL、认证方式与加密凭据 |
| `ez_pull_commands` | `id` | 远程命令（如 edge.env.read/update）及回执 |
| `ez_pull_telemetry_snapshots` | `edge_id` | Relay 待上传快照；Server 最新原始快照 |
| `ez_pull_deployment_events` | `id` | Relay 待 ACK 事件队列；Server 部署历史 |
| `ez_pull_relay_event_cursors` | `edge_id` | 跨重启单调事件序号 |
| `ez_pull_telemetry_batches` | `batch_id` | 遥测批次幂等去重与原响应 |
| `ez_pull_audit_events` | `id` | 管理动作与操作人审计 |
| `ez_pull_signed_requests` | `request_id` | 签名请求防重放 |
| `ez_pull_retired_nodes` | `node_id, kind` | 删除节点墓碑 |
| `ez_pull_desired_releases` | `app, channel` | 历史全局发布表，仅保留，不参与当前下发 |

## 索引

| 索引 | 表 |
| --- | --- |
| `idx_deployment_events_relay_created` | `ez_pull_deployment_events(relay_id, created_at)` |
| `idx_deployment_events_edge_created` | `ez_pull_deployment_events(edge_id, created_at)` |
| `idx_audit_events_created` | `ez_pull_audit_events(created_at)` |
| `idx_edges_relay_status_seen` | `ez_pull_edges(relay_id, status, last_seen)` |
| `idx_signed_requests_expires` | `ez_pull_signed_requests(expires_at)` |
| `idx_relays_group` | `ez_pull_relays(group_id)` |
| `idx_group_sources_source` | `ez_pull_relay_group_sources(source_id)` |
| `idx_group_policies_app` | `ez_pull_relay_group_policies(app)` |
| `idx_group_policy_sources_source` | `ez_pull_relay_group_policy_sources(source_id)` |
| `idx_targeted_releases_app` | `ez_pull_targeted_releases(app)` |
| `idx_targeted_release_groups_group` | `ez_pull_targeted_release_groups(group_id)` |

## 初始化与兼容性

- SQLite 使用 `BEGIN IMMEDIATE` 事务；PostgreSQL 使用 advisory lock。
- 启动时会校验已存在的 `ez_pull_*` 表结构；列或主键不符合预期时拒绝启动，不自动改表。
- 不会自动重命名或迁移 `fabric_*`、`relays`、`edges` 等旧表，也不会删除未知表。
- 旧版本 SaaS 相关表（License、手表 OTA）不再创建，也不会读取。
- 时间戳统一为 UTC 毫秒；PostgreSQL 下整数列使用 `BIGINT`。
