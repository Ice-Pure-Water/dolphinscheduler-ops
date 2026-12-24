# DolphinScheduler MCP 与 Skill 接入约定

本文规定 Skill、MCP 和不同 Agent 客户端之间的边界。MCP 不绑定 Codex；任何兼容 MCP 的客户端都可以使用同一组具名工具。

## 职责

- Skill 负责 DS 版本确认、对象定位、证据核对、操作顺序和业务验收说明。
- MCP 负责提供经过版本契约验证的具名 API 能力。
- DS API 地址和 Access Token 只由 MCP 服务端运行环境持有。
- 项目、工作流、资源、调度和实例权限由当前 DS Access Token 用户的 DS ACL 决定。
- DS 原生 Web 负责人工工作流管理；本平台不复制 DS 管理页面。

## 传输方式

### stdio

适合 MCP 与 Agent 在同一台机器：

```text
command: uv
args: [run, --project, /path/to/platform/apps/api, python, -m, app.mcp.server]
env: DS_API_URL / DS_ACCESS_TOKEN 由安全启动器注入
```

Codex、Pi、Claude Code、Cursor 和其他兼容客户端都可以注册该进程。

### Streamable HTTP

适合 Data Loop 和多客户端共享：

```text
URL: http://<MCP_HOST>:8790/mcp
Header: Authorization: Bearer <DS_MCP_HTTP_API_KEY>
```

服务端启动：

```bash
DS_MCP_HTTP_API_KEY='<HTTP MCP key>' \
DS_API_URL='<DS API 地址>' \
DS_ACCESS_TOKEN='<DS Access Token>' \
uv run --project apps/api uvicorn app.mcp.http_server:app --host 0.0.0.0 --port 8790
```

HTTP MCP 的 API key 只认证客户端到 MCP 的访问；它不替代 DS Access Token，也不改变 DS ACL。

## 具名工具边界

项目和工作流读取直接由 DS 按当前 Token 用户权限返回。401、403、业务错误、分页不完整和版本契约不一致必须保留并停止后续动作。工具不提供 raw HTTP passthrough，不把 Token 或任务脚本回传给客户端。

当前提供项目/工作流读取、能力发现、工作流摘要、实例和任务状态、调度读取、脱敏日志、变更预览、写策略状态，以及默认拒绝的项目创建与工作流上线写工具：

| 写工具 | 用途 | 边界 |
|---|---|---|
| `dolphinscheduler_create_project` | 创建指定名称的 DS 项目 | 默认拒绝；需 `project.create` 动作白名单、`DS_ALLOWED_PROJECT_CREATE_NAMES` 精确名称白名单和完全匹配的确认短语 |
| `dolphinscheduler_create_workflow_offline` | 按步骤创建 OFFLINE 工作流；首批支持 SQL、SHELL、SUB_PROCESS | 默认拒绝；需 `definition.create` 动作白名单、项目白名单与新建工作流名称白名单 `DS_ALLOWED_WORKFLOW_CREATE_NAMES`；幂等，不覆盖 |
| `dolphinscheduler_save_workflow_offline` | 核对既有 OFFLINE 工作流与步骤一致 | 目标不存在或定义不一致时拒绝，不覆盖其他工作流 |
| `dolphinscheduler_update_workflow_offline` | 更新 OFFLINE 工作流中 SQL/SHELL/SUB_PROCESS 的类型参数 | 默认拒绝；保留其他任务和 DAG；要求无活动实例、版本基线一致和写后回读 |
| `dolphinscheduler_delete_workflow_offline` | 删除 OFFLINE 工作流 | 默认拒绝；要求无活动实例、无调度、无共享任务、且项目内无 SUB_PROCESS 引用；`expected_instance_count` 必须等于当前可见历史实例数，写前再次扫描引用；定义读取不完整时拒绝 |
| `dolphinscheduler_release_workflow` | 发布工作流为 ONLINE | 默认拒绝；需 `definition.release` 动作白名单与项目/工作流白名单；幂等 |
| `dolphinscheduler_set_schedule_state` | 启用或停用工作流定时 | 默认拒绝；需 `schedule.create/update/online/offline` 动作白名单；按现有告警/失败策略基线更新并写后回读验收，多条调度时拒绝自动变更 |

SQL/SHELL/SUB_PROCESS 是当前首批具名写任务类型；SWITCH 与其他任务类型仍只读。其他实例启动、重跑、补数、资源写入仍未开放。所有写工具还需通过服务端 `DS_WRITE_ENABLED`、项目/工作流/动作 allowlist 和审批策略；审批拒绝或过期会把未执行作业置为 `failed`，派发失败/回执不明置为 `reconcile_required`，写后回读验收未通过时停止并保留证据，不盲目重试。

创建步骤契约示例（省略幂等键与项目参数）；workflow-level `global_params`、`description`、`timeout`、`execution_type` 作为创建工具的独立参数传入并回读核验：

```json
[
  {"id":"ods","name":"ODS同步","task_type":"SQL","dependencies":[],"task_params":{"type":"STARROCKS","datasource":34,"sqlType":"1","sql":"INSERT INTO ...","localParams":[],"preStatements":[],"postStatements":[],"resourceList":[],"displayRows":10}},
  {"id":"dws","name":"DWS加工","task_type":"SQL","dependencies":["ods"],"task_params":{"type":"STARROCKS","datasource":34,"sqlType":"1","sql":"INSERT INTO ...","localParams":[],"preStatements":[],"postStatements":[],"resourceList":[],"displayRows":10}}
]
```

`SHELL` 保持兼容现有 `command` 字段；`SUB_PROCESS` 使用 `task_type` 和 `task_params.processDefinitionCode`。全局参数示例：`[{"prop":"run_date","value":"$[yyyyMMdd]","direct":"IN","type":"VARCHAR"}]`。更新任务参数时，`task_updates` 项包含 `task_code`、`task_type` 和字段白名单内的 `patch`，例如切换子流程 code：`{"task_code":"<task code>","task_type":"SUB_PROCESS","patch":{"processDefinitionCode":123456789}}`。目标子流程必须属于同项目且可读取。

创建步骤可传 `description`、`environment_code`、`fail_retry_times` 和 `fail_retry_interval`（分钟）。模板使用 BATCH 和 NO 缓存。创建后按 code 回读任务执行配置。发布新流程使用已验收的创建幂等键作为 `creation_key`，服务端仍校验项目、名称、动作和审批。调度权限独立控制。命中 `10001` 时按 `references/update-failure-diagnosis.md` 核对最终任务和关系 JSON。

## 运行优化和热加载

HTTP MCP 提供：

- `/healthz`：健康状态与优化摘要（需 API key）。
- `/metrics`：请求数、错误数、错误率、p95 和建议。
- `/admin/reload`：热加载 runtime JSON 配置。
- `/admin/source/repair`：受控源码修复上传，默认关闭。

运行指标只生成建议，不自动修改 DS Token、DS 地址、DS ACL 或 DS 写策略。`autoReload` 控制 runtime 配置自动读取；`maxRequestBodySize` 在每个请求上限制请求体。Python 源码修复在临时 worktree 中校验路径、分支、补丁上限与普通文件，先以清理掉凭据的环境运行基线 `test_ds_mcp.py`，再运行当前测试，通过后推送 `repair/ds-mcp/*` 分支；不直接推送 `main`，上传后由 supervisor/systemd 重启服务加载新源码。

## 多账号

一个 DS 账号对应一个 MCP HTTP 实例和一个 API key。Data Loop Profile 绑定 MCP 服务名，从而可以让不同 Profile 使用不同 DS 账号。MCP 不跨账号读取对象，不把 GitHub 账号权限映射为 DS 权限。

## 客户端接入验收

每种客户端都应至少验证：

1. 能发现 MCP 工具。
2. 能读取能力版本和项目列表。
3. 能读取指定工作流摘要和实例状态。
4. Token 不出现在客户端配置、模型上下文、返回内容或日志中。
5. 未授权客户端收到 401。
6. DS 账号无权限时保留 DS 的 401/403，不切换身份或扩大范围。
