# DolphinScheduler 运维 skill

本仓库发布 `dolphinscheduler-ops` skill，并提供 DolphinScheduler MCP 能力层。Skill 通过受保护的运行环境使用 DS Access Token；Token 不进入客户端配置、模型上下文、普通数据库或日志。MCP 提供具名查询、预览和受控动作，连接与写能力仍以目标服务 `/v3/api-docs`、DS ACL 和服务端策略为准。

skill 的执行规则以 [`SKILL.md`](SKILL.md) 为准；安装步骤见[使用指南](docs/usage.md)，发布步骤见[维护说明](docs/maintenance.md)。

## 快速使用

从 GitHub 安装到任意支持 Agent Skills 的客户端技能目录。下面以 Codex 为例；Claude Code、Pi、Cursor 或其他兼容客户端请使用它们各自的 skills 目录：

```bash
mkdir -p ~/.codex/skills
git clone https://github.com/Ice-Pure-Water/dolphinscheduler-ops.git ~/.codex/skills/dolphinscheduler-ops
```

安装后，在支持 Agent Skills 的助手中调用：

```text
使用 $dolphinscheduler-ops 检查目标工作流的定义、子流程引用和调度状态。先核对服务端版本和只读接口。
```

## 反馈与贡献

[GitHub 仓库](https://github.com/Ice-Pure-Water/dolphinscheduler-ops) 提供源码、Issue 和 PR。根据本机使用结果生成维护候选任务，见[反馈与升级](docs/maintenance.md#反馈与升级)。

在其他环境使用时发现问题，可直接[提交 Issue](https://github.com/Ice-Pure-Water/dolphinscheduler-ops/issues/new)；修复文档或脚本可从 GitHub 网页创建分支并提交 [Pull Request](https://github.com/Ice-Pure-Water/dolphinscheduler-ops/pulls)，不需要本机项目副本。合入 `main` 后，再从仓库更新 skill 安装副本。

提交时请提供 skill 提交版本、DolphinScheduler 版本、复现步骤和脱敏证据。不要附带密码、令牌、Webhook、内网地址、未脱敏 SQL 参数或原始日志。

## 运维能力

`projects`、`workflows` 和 `monitor` 提供目标定位、活动实例、运行历史、关联调度与触发预览。`inspect-instance` 诊断失败任务，`check-workflow` 检查 DAG 结构。部署、补数、实例处置与修复按 [执行与恢复](references/execution-runbook.md) 选择 CLI 或受控 REST API。

[运维场景与能力边界](references/recent-operations.md)覆盖 OFFLINE 布置、链路切换、实例日志与数据验收；[DS CLI](references/ds-ops-cli.md)提供查询与部分运维命令，并列出尚未自动实现的写入门禁。

Skill 自带 REST API 客户端与终端初始化脚本。日常调用由本机包装器注入 Keychain Token，直接使用配置的 DolphinScheduler 地址。

[REST API 能力目录](references/api-capability-map.md)列出项目、工作流、DAG、调度、实例、资源和监控能力，标明 CLI 覆盖程度及写操作验收要求。

## 文件导航

- [`SKILL.md`](SKILL.md)：适用范围、运维流程和安全边界。
- [`references/api-3.2.0-safety.md`](references/api-3.2.0-safety.md)：当前部署接口语义和副作用门禁；执行前仍需核验目标 OpenAPI。
- [`references/sql-global-parameters.md`](references/sql-global-parameters.md)：SQL Task 参数、日期、假成功排障及环境回归证据。
- [`scripts/check_workflow.py`](scripts/check_workflow.py)：受限接口白名单的只读结构预检，包含 Task 清单一致性和 DAG 坐标/依赖检查。
- [`agents/openai.yaml`](agents/openai.yaml)：助手界面元数据。
- [`docs/usage.md`](docs/usage.md)：安装、调用和脚本使用细节。
- [`docs/maintenance.md`](docs/maintenance.md)：校验、主题分支和 PR 发布流程。

## MCP 接入方式

MCP 不绑定某一个客户端，支持 Codex、Pi、Claude Code、Cursor 和其他兼容 MCP 的客户端：

- 本机 stdio：适合 MCP 与 Agent 位于同一台机器的场景。
- 远程 Streamable HTTP：使用 `http_server.py`，通过 API key 保护 `/mcp` endpoint，适合 Data Loop 和多客户端共享。

远程入口还提供 `/healthz`、`/metrics`、`/admin/reload` 和受控源码修复上传接口。源码修复默认关闭，只允许 `repair/ds-mcp/*` 分支、MCP 相关目录和测试目录，并要求回归测试通过。DS Access Token 只由 MCP 服务端持有；GitHub 源码上传权限和 DS 账号权限彼此独立。

本仓库当前公开。提交公开反馈或修复前，请去除凭据、Webhook、内网地址、实例标识和未脱敏运行证据。
