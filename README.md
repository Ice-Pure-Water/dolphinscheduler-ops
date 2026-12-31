# dolphinscheduler-ops

一个面向 Agent 的 DolphinScheduler 运维能力层。Skill 同时提供本机 CLI（Keychain Token）和 MCP 服务端能力。

本仓库提供两部分能力：

1. `dolphinscheduler-ops` Skill：负责版本核对、对象定位、只读诊断、变更预览、授权门禁和写后验收。
2. `platform` MCP 服务：提供经过版本契约校验的具名工具，供 Data Loop、Codex、Pi、Claude Code、Cursor 和其他兼容 MCP 的客户端调用。

MCP 不绑定某一个 AI 客户端。默认由服务端注入 DS Access Token。受信任的上游也可按请求同时提供 `x-ds-api-url` 和 `x-ds-access-token`，跨机传输应使用 HTTPS。

## 升级前必读

CLI 变更命令现在默认预览。旧自动化脚本需要核对输出中的 `dryRun`，确认操作和目标后再显式传入 `--apply true`。MCP 工具沿用各自的确认规则。单文件更新可传 `expected_sha256`。切换已固定版本的子流程时必须同时指定目标版本。

- [能力矩阵、资源操作及运行指标](docs/operations-upgrade.md)
- [工作流快照、导入导出、搜索与血缘](docs/workflow-tools.md)
- [触发追踪、时间线、关键路径与运行趋势](docs/instance-tools.md)

## 部署与运行验收

- [单项与批量预检、资源绑定核实](docs/preflight-tools.md)
- [按幂等键查询和只读核对](docs/operation-tools.md)
- [调度日历、疑似漏跑与补数日期覆盖](docs/calendar-tools.md)
- [按时间查询实例、失败任务与健康报告](docs/health-tools.md)
- [DEPENDENT、SWITCH 与 Spark 参数契约](docs/plugin-contracts.md)
- [本地加密备份、映射和离线恢复](docs/archive.md)

## 可靠性与迁移

- [递归依赖、跨可见项目反向引用与删除预览](docs/dependency-tools.md)
- [资源盘点与孤立对象候选](docs/inventory-tools.md)
- [项目迁移、恢复顺序、操作历史及健康检查](docs/reliability.md)
- [升级前离线自检](docs/upgrade-checks.md)

## 目录与升级说明

| 位置 | 用途 |
| --- | --- |
| [SKILL.md](SKILL.md)、`agents/` 和 `references/` | Skill 入口、客户端描述、DS 操作手册和 API 契约 |
| `scripts/` 与 `tests/` | 本机 CLI、凭据注入、Skill 安装、MCP 部署更新及本地模拟回归 |
| [platform/apps/api/](platform/apps/api/) | MCP 的 stdio 与 HTTP 服务、DS 客户端、审计存储和测试 |
| [docs/](docs/) | 使用指南、工具示例和维护流程 |

本仓库仅发布 DolphinScheduler MCP 和 Skill。升级后继续使用现有 MCP 启动命令和 `PLATFORM_DATABASE_URL`。默认审计库仍为 `platform/apps/api/data/platform-local.db`。新建库只初始化作业、变更集、工具调用和审计表，已有库中的历史表和数据不会被删除。旧 Web 工作台、独立 REST 管理服务及其审批接口已移除。仍依赖这些入口的部署请先保留旧版本并完成迁移。

## 能力边界

[上线预检、版本比较、跨工作流依赖、批量监控与资源同步示例](docs/mcp-operations.md)

已实现：

- DS 3.2.0 OpenAPI 版本与 operationId 发现
- 项目、工作流定义、实例、任务实例、调度和脱敏日志读取
- 工作流变更预览与受策略约束的定义更新、发布、调度和实例生命周期操作
- 资源查询、受控资源写入与引用检查
- 本机 stdio MCP 和受 API key 保护的 Streamable HTTP MCP
- HTTP 健康检查、运行指标、runtime 配置热加载和受控源码修复上传
- 本机 CLI、Keychain Token 初始化、只读 DAG 预检和写后回读

安全边界：

- 项目和工作流写入由 DS ACL 授权，资源写入还支持目录前缀限制。写操作保留身份、状态、幂等和回读检查。
- 不提供任意 REST passthrough，也不自动扩大 DS 账号权限

## 架构

```mermaid
flowchart LR
    C[Agent 客户端\nData Loop / Codex / Pi / Claude / Cursor]
    S[DS MCP\n具名工具与策略]
    D[DolphinScheduler API]
    G[GitHub 修复分支]

    C -->|stdio 或 Streamable HTTP| S
    S -->|DS Access Token| D
    S -->|受控 repair 分支上传| G
```

不同 DS 账号使用不同 MCP 实例和 API key。客户端可用不同 MCP endpoint 选择对应 DS 账号；Profile 配置和请求头适配由客户端自行实现。DS 项目、工作流、调度和实例权限完全由对应 Access Token 用户的 DS ACL 决定。

## 快速开始

### 本机 stdio

```bash
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入的 Token>" \
python3 scripts/run_mcp_deployment.py stdio
```

### Streamable HTTP

```bash
DS_MCP_HTTP_API_KEY="<HTTP MCP key>" \
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入的 Token>" \
python3 scripts/run_mcp_deployment.py http --host 0.0.0.0 --port 8790
```

客户端填写：

```text
URL: http://<MCP_HOST>:8790/mcp
Authorization: Bearer <DS_MCP_HTTP_API_KEY>
```

不要把 `DS_ACCESS_TOKEN` 写进客户端配置、仓库、普通数据库或模型上下文。

## 查询任务影响范围

调用只读工具 `dolphinscheduler_get_task_impact`，传入项目、工作流定义和任务的编码。示例使用模拟编码。

```json
{"project_code":"12","definition_code":"42","task_code":"2"}
```

返回当前定义版本、任务摘要、直接依赖 `directUpstream` 和 `directDownstream`，以及按拓扑顺序去重的 `allUpstream` 和 `allDownstream`。全部依赖包含直接依赖，不包含目标自身和虚拟起点 `0`。结果仅覆盖本工作流的静态依赖边，不展开子工作流、不推断条件分支执行情况，也不返回脚本或任务参数。缺少依赖列表、目标身份不符或存在环时返回工具错误。

## 自动更新部署

`run_mcp_deployment.py` 在启动 HTTP 或 stdio MCP 前，将干净的仓库 checkout 快进到 GitHub `main`。HTTP MCP 在每日首次受保护的业务请求（不含健康与指标探针）时再检查一次；检测到新提交后返回 503/`Retry-After: 2`，发送完响应并等待其他请求结束后以新代码重启自身；MCP 客户端适配层需按 `Retry-After` 策略重试该请求。也可将 GitHub `push` webhook 指向 `/admin/github/push`，配置服务端 `DS_MCP_GITHUB_WEBHOOK_SECRET` 并只订阅 `main`，让合并后立即更新。更新只允许官方 `origin`、`main` 分支和无本地改动的 checkout；网络失败、分支偏离或工作区有改动时保留当前版本并记录检查状态。

Skill 安装/更新入口：

```bash
python3 scripts/install_skill.py --target ~/.codex/skills/dolphinscheduler-ops --replace-static-copy
```

首次接管静态 Skill 副本时加 `--replace-static-copy`；旧目录会保留为带时间戳的备份。Git 管理的安装目录之后会安全快进到 `main`。

## HTTP MCP 运维接口

| 地址 | 用途 | 认证 |
| --- | --- | --- |
| `/mcp` | MCP 工具调用 | API key |
| `/healthz` | 健康状态和优化摘要 | API key |
| `/metrics` | 请求数、错误率、p95、优化建议 | API key |
| `/admin/reload` | 热加载 runtime JSON 配置 | API key |
| `/admin/source/repair` | 受控源码修复上传 | API key |
| `/admin/github/push` | GitHub main push 更新触发器 | GitHub HMAC signature |

源码修复默认关闭。开启后只能创建 `repair/ds-mcp/*` 分支，只能改 MCP 源码和测试目录；补丁上限 1 MiB，不允许符号链接或 `..`。上传前使用清理后的环境运行基线 `test_ds_mcp.py` 与当前 MCP 测试，不能由调用方跳过测试；禁止直接推送 `main`、force push 或删除分支。

## 安全模型

- DS 权限由 DS Access Token 账号决定；MCP 不扩权、不跨账号读取。
- HTTP API key 只负责客户端访问 MCP，不替代 DS Access Token。
- 项目与工作流写操作按 DS Token 用户 ACL 授权；MCP 保留 API operation 契约、目标身份、状态、幂等、审计和写后回读校验，不叠加项目/工作流/动作 allowlist 或全局写开关。
- 日志是外部不可信文本，工具返回限长并脱敏（含密码、token、Bearer/Basic、Cookie、URL 凭据和私钥块）。
- 未知 DS 版本、未知 operation、分页不完整、重复或身份不一致、回执含糊时停止后续写操作。删除需 `expected_instance_count` 与当前历史数量匹配；项目创建失败时按派发前后区分 `failed` 与 `reconcile_required`，避免遗留未决作业。
- 运行指标用于生成建议，HTTP runtime 配置支持热加载。部署更新由独立的 GitHub 检查执行，保留 DS 连接配置。

- 版本历史、任务类型观察、资源只读、按 ID 查询实例和实例诊断都是具名能力；没有显式注册业务 validator 时结果必须为 `unverified`。
- 实例启动、补数、处置、历史版本切换、克隆和资源写入按 DS Token 用户 ACL 授权，仍须核对 DS 3.2.0 operation、幂等与写后回读。资源路径前缀白名单可选：非空时限制路径，留空时由 DS ACL 决定资源中心权限。资源删除还要求 `DS_RESOURCE_DELETE_GLOBAL_SCAN_CONFIRMED=true`，并完整读取 DS Token 可见的全部项目引用；无法确认全局读取范围时保持 false。
- 新的具名 MCP 写调用即确认，项目/工作流授权由 DS 账号权限决定。历史待审批作业保留原状态。回执不明时先核对 DS 实际状态，禁止重放写请求。

## 文档

- [Skill 使用与接入](SKILL.md)
- [本机 CLI 使用说明](references/ds-ops-cli.md)
- [客户端和 MCP 接入约定](docs/skill-integration.md)
- [MCP 部署与运维](platform/README.md)
- [使用指南](docs/usage.md)
- [运维执行手册](references/execution-runbook.md)
- [API 能力目录](references/api-capability-map.md)
- [3.2.0 安全接口速查](references/api-3.2.0-safety.md)
- [维护与回归](docs/maintenance.md)

## 开发验证

```bash
uv run --locked --project platform/apps/api pytest platform/apps/api/tests -q
python3 tests/local_api_smoke.py
```

真实 DS 验收必须单独记录目标地址、版本、Token 用户、ACL、只读证据和写操作授权。fake DS 测试不能替代真实环境验收。

## 贡献

修复请创建主题分支和 Pull Request。不要提交 Token、密码、Webhook、HTTP MCP key、未脱敏日志或内网运行证据。
