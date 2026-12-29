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

适合多个兼容 MCP 客户端共享：

```text
URL: http://<MCP_HOST>:8790/mcp
Header: Authorization: Bearer <DS_MCP_HTTP_API_KEY>
```

服务端启动：

```bash
DS_MCP_HTTP_API_KEY='<HTTP MCP key>' \
DS_API_URL='<DS API 地址>' \
DS_ACCESS_TOKEN='<DS Access Token>' \
python3 scripts/run_mcp_deployment.py http --host 0.0.0.0 --port 8790
```

HTTP MCP 的 API key 只认证客户端到 MCP 的访问；它不替代 DS Access Token，也不改变 DS ACL。客户端可选用 `x-api-key` 或 `Authorization: Bearer` 传递 MCP key；也接受 `?key=` 或 `?api_key=`，供只能配置 URL 的客户端使用。URL 查询参数可能进入代理访问日志，部署方应结合网络边界和日志策略评估后选择传递方式。

MCP HTTP 入口支持每请求 DS 配置头：`x-ds-api-url`、`x-ds-access-token`、`x-ds-write-enabled`、`x-ds-allowed-write-actions`、`x-ds-allowed-project-codes`、`x-ds-allowed-workflow-codes`、`x-ds-allowed-workflow-create-names`、`x-ds-allowed-project-create-names`、`x-ds-allowed-resource-prefixes`。连接地址与 Token 必须成对传入；请求级字段覆盖对应进程环境值，未传的策略白名单沿用进程配置。白名单为逗号分隔值，各值先 URL 解码。

这些字段属于 MCP 服务端协议能力。具体客户端或编排软件需要自行实现配置管理、凭据保护和请求头注入；本协议不代表某个产品已支持该适配，也不规定其用户界面或存储方式。

## GitHub main 自动更新

MCP 部署通过仓库根目录的 `scripts/run_mcp_deployment.py` 启动。启动时检查 GitHub `main`；HTTP MCP 运行期间每 24 小时在首个受保护请求上再次检查。发现新提交后，HTTP 入口先返回 503 与 `Retry-After: 2`，待响应发送且已进入的请求完成后重启当前进程，客户端适配层需读取 `Retry-After` 并按自身重试策略处理。stdio MCP 由启动器在进程启动时检查并更新。

要在 `main` 合并后立即部署，可配置 GitHub `push` webhook 到 `/admin/github/push`，服务端设置独立 `DS_MCP_GITHUB_WEBHOOK_SECRET`，事件范围仅限 `main`。端点验证 `X-Hub-Signature-256`、仓库名和分支后强制更新并重启。源码修复工具只推 repair 分支，不会跳过 PR 合并。

Skill 以 Git checkout 部署时，每项任务开始运行 `python3 scripts/update_checkout.py`；若更新了提交，重新读取 Skill 文件。静态 Skill 副本用 `scripts/install_skill.py --replace-static-copy` 转换，旧目录保留为备份。

自动更新只接受官方仓库 `origin` 的 `main`，且仅对干净 checkout 做 fast-forward。存在本地改动、分支偏离或网络失败时不覆盖文件，HTTP MCP 保持已运行版本并在 `/healthz` 报告检查结果。

## 具名工具边界

项目和工作流读取直接由 DS 按当前 Token 用户权限返回。401、403、业务错误、分页不完整和版本契约不一致必须保留并停止后续动作。工具不提供 raw HTTP passthrough，不把 Token 或任务脚本回传给客户端。

当前提供项目/工作流读取、能力发现、工作流摘要、实例和任务状态、调度读取、脱敏日志、变更预览、写策略状态，以及默认拒绝的项目创建与工作流上线写工具。`dolphinscheduler_discover_capabilities` 同时返回当前已验证可写任务类型 `writableTaskTypes`，客户端据此核对方案节点类型，不能从写工具参数 schema 猜测。数据源中心只读工具 `dolphinscheduler_list_data_sources` 返回当前 DS Token 用户可见的数据源 `id`、`name`、`type` 和分页完整性，不回传 `connectionParams`、用户名、备注或密码。

| 写工具 | 用途 | 边界 |
|---|---|---|
| `dolphinscheduler_create_project` | 创建指定名称的 DS 项目 | 默认拒绝；需 `project.create` 动作白名单、`DS_ALLOWED_PROJECT_CREATE_NAMES` 精确名称白名单，调用即确认指定名称 |
| `dolphinscheduler_create_workflow_offline` | 按步骤创建 OFFLINE 工作流；首批支持 SQL、SHELL、SUB_PROCESS | 默认拒绝；需 `definition.create` 动作白名单、项目白名单与新建工作流名称白名单 `DS_ALLOWED_WORKFLOW_CREATE_NAMES`；幂等，不覆盖 |
| `dolphinscheduler_save_workflow_offline` | 核对既有 OFFLINE 工作流与步骤一致 | 目标不存在或定义不一致时拒绝，不覆盖其他工作流 |
| `dolphinscheduler_update_workflow_offline` | 更新 OFFLINE 工作流中 SQL/SHELL/SUB_PROCESS 的类型参数 | 默认拒绝；保留其他任务和 DAG；要求无活动实例、版本基线一致和写后回读 |
| `dolphinscheduler_delete_workflow_offline` | 删除 OFFLINE 工作流 | 默认拒绝；要求无活动实例、无调度、无共享任务、且项目内无 SUB_PROCESS 引用；`expected_instance_count` 必须等于当前可见历史实例数，写前再次扫描引用；定义读取不完整时拒绝 |
| `dolphinscheduler_offline_workflow` | 下线已有工作流 | 需 `definition.offline`、项目和工作流白名单、精确版本及已停用的定时，回读版本和调度 |
| `dolphinscheduler_release_workflow` | 发布工作流为 ONLINE | 默认拒绝；需 `definition.release` 动作白名单与项目/工作流白名单；幂等 |
| `dolphinscheduler_set_schedule_state` | 启用或停用工作流定时 | 默认拒绝；需 `schedule.create/update/online/offline` 动作白名单；按现有告警/失败策略基线更新并写后回读验收，多条调度时拒绝自动变更 |

维护定义时默认拒绝暂停实例。停用或恢复定时、下线、更新任务及发布可以显式指定 `paused_instance_id` 和 `workflow_version`。只允许一条已暂停实例，必须逐次核对其全部任务归属和状态，仅接受 SUCCESS 与 PAUSE 且至少有一项 PAUSE。服务端核对动作授权、额度和实例状态。新 MCP 调用即确认当前请求，由 DS 账号权限决定能否执行。已进入审批的历史作业不会自动批准或重放。不会恢复实例，也不放宽新启动、回滚或删除的检查。

SQL/SHELL/SUB_PROCESS 支持更新参数。PySpark 作业按当前已验证能力使用 `SHELL` 节点调用 `spark-submit` 或项目已有启动脚本，不映射为未验证的原生 SPARK/PYTHON 节点；脚本路径或资源不可由 DS Worker 访问时必须阻止上线，不能假定 DataLoop 任务目录会自动挂载。`SWITCH` 仅支持用 `remapTargets` 将单个失效编号映射到已存在的直接下游，条件、顺序和默认分支属性保持不变。重建任务时禁止直接替换 SWITCH 的下游节点。其余未适配类型只读。

`start_workflow` 的接续模式要求明确版本、`paused_instance_id`、`start_task_code` 和 `replay_outputs`（输出名到已成功的上游任务实例 ID）。只支持单链上游、同名同类型且原先已成功的起点。用 `preview_only=true` 检查参数长度和数组数量，再用同一组请求和 `expected_replay_digest` 启动新版的起点与下游。原实例保持暂停，禁止并行恢复。运行批次的持有权和有效期仍需业务侧核实。提交后仅按 trigger 轮询，回读延迟不重发启动。

所有写工具还需通过服务端 `DS_WRITE_ENABLED`、项目/工作流/动作 allowlist 和额度校验。全局审批开关与生产项目标记不会为新 MCP 调用创建审批单，生产项目仍受专用频率限制。派发失败/回执不明置为 `reconcile_required`，写后回读验收未通过时停止并保留证据，不盲目重试。

只读工具包括工作流/任务历史版本、项目内任务类型观察、资源列表和脱敏文本摘要、实例诊断以及业务结果验证。实例诊断只汇总定义/实例/任务状态，不自动修改 DS。业务验证仅调用服务端显式注册的 Python validator；未注册时返回 `unverified`，不接受模型提供的 SQL。

新增默认拒绝写工具包括工作流启动、最长 30 天补数、状态受限的实例动作、OFFLINE 工作流克隆、历史版本切换和资源文本创建/更新/删除。资源写入按 tenant 与路径前缀 allowlist、幂等键及写后摘要回读；资源删除还要求显式设置 `DS_RESOURCE_DELETE_GLOBAL_SCAN_CONFIRMED=true`，并完整扫描当前 DS Token 可见的全部项目和工作流引用；无法确认该 Token 具备全局项目读取范围时必须保持 false。版本切换是 DS 3.2.0 GET 形式的写操作，仍走写策略与审计。

审批 operator API 使用独立 `DS_APPROVAL_API_KEY` 和 `DS_APPROVER_IDS`，与 DS Token 分离，禁止发起者自批。过期作业恢复只把本地执行状态转入 `reconcile_required`，不会重放 DS 写入；人工结清需要 allowlist 操作者和 DS 核对证据。审批凭据不得放入前端 bundle 或普通日志。


创建步骤契约示例（省略幂等键与项目参数）；workflow-level `global_params`、`description`、`timeout`、`execution_type` 作为创建工具的独立参数传入并回读核验：

```json
[
  {"id":"ods","name":"ODS同步","task_type":"SQL","dependencies":[],"task_params":{"type":"STARROCKS","datasource":34,"sqlType":"1","sql":"INSERT INTO ...","localParams":[],"preStatements":[],"postStatements":[],"resourceList":[],"displayRows":10}},
  {"id":"dws","name":"DWS加工","task_type":"SQL","dependencies":["ods"],"task_params":{"type":"STARROCKS","datasource":34,"sqlType":"1","sql":"INSERT INTO ...","localParams":[],"preStatements":[],"postStatements":[],"resourceList":[],"displayRows":10}}
]
```

`SHELL` 保持兼容现有 `command` 字段；`SUB_PROCESS` 使用 `task_type` 和 `task_params.processDefinitionCode`。全局参数示例：`[{"prop":"run_date","value":"$[yyyyMMdd]","direct":"IN","type":"VARCHAR"}]`。更新任务参数时，`task_updates` 项包含 `task_code`、`task_type` 和字段白名单内的 `patch`，例如切换子流程 code：`{"task_code":"<task code>","task_type":"SUB_PROCESS","patch":{"processDefinitionCode":123456789}}`。目标子流程必须属于同项目且可读取。

创建步骤可传 `description`、`environment_code`、`fail_retry_times` 和 `fail_retry_interval`（分钟）。模板使用 BATCH 和 NO 缓存。创建后按 code 回读任务执行配置。发布新流程使用已验收的创建幂等键作为 `creation_key`，服务端仍校验项目、名称与动作。调度权限独立控制。命中 `10001` 时按 `references/update-failure-diagnosis.md` 核对最终任务和关系 JSON。

## 运行优化和热加载

HTTP MCP 提供：

- `/healthz`：健康状态与优化摘要（需 API key）。
- `/metrics`：请求数、错误数、错误率、p95 和建议。
- `/admin/reload`：热加载 runtime JSON 配置。
- `/admin/source/repair`：受控源码修复上传，默认关闭。

运行指标只生成建议，不自动修改 DS Token、DS 地址、DS ACL 或 DS 写策略。`autoReload` 控制 runtime 配置自动读取；`maxRequestBodySize` 在每个请求上限制请求体。Python 源码修复在临时 worktree 中校验路径、分支、补丁上限与普通文件，先以清理掉凭据的环境运行基线 `test_ds_mcp.py`，再运行当前测试，通过后推送 `repair/ds-mcp/*` 分支；不直接推送 `main`，上传后由 supervisor/systemd 重启服务加载新源码。

## 多账号

一个 DS 账号对应一个 MCP HTTP 实例和一个 API key。客户端如何用 Profile 绑定 endpoint、存储 MCP 配置并注入请求头由客户端实现。MCP 不跨账号读取对象，不把 GitHub 账号权限映射为 DS 权限。

## 客户端接入验收

每种客户端都应至少验证：

1. 能发现 MCP 工具。
2. 能读取能力版本和项目列表。
3. 能读取指定工作流摘要和实例状态。
4. Token 不出现在客户端配置、模型上下文、返回内容或日志中。
5. 未授权客户端收到 401。
6. DS 账号无权限时保留 DS 的 401/403，不切换身份或扩大范围。

### 按实例 ID 查询

已知项目、工作流和实例 ID 时，可用 `dolphinscheduler_get_workflow_instance` 读取状态、工作流版本和执行时间。工具通过 DS 核对归属，仅返回摘要字段，变量池和任务参数不包含在结果中。
