# DS Agent 能力层技术计划

## 技术决策

- **DolphinScheduler 是任务控制台与事实源**：Web 通过配置的 `VITE_DS_WEB_URL` 打开 DS 原生 Web；不另做任务、DAG、调度、运行和日志页面，也不复制运行快照。
- **Agent 以 API/MCP 操作 DS**：FastAPI 承担版本化 DS Adapter、MCP 工具、动作策略、作业记录与审计；Agent CLI 作为可配置模型提供方，不能绕过适配器直接请求 DS。
- **Skill 作为流程说明**：复用现有 `dolphinscheduler-ops` Skill，逐步补入本平台 MCP 工具用法。Skill 不持有凭据，不是授权边界。
- **任务类型可插拔**：通用工作流结构保留 DS 原始 payload；任务类型适配器可按 DS 版本与插件版本独立注册。未知类型只读，不尝试重建。
- **凭据只在服务端**：首期从部署环境变量注入 `DS_API_URL` / `DS_ACCESS_TOKEN`；上线部署需迁移到系统 SecretStore。公网远程地址必须 HTTPS；loopback 与私有/链路本地内网 IP 按部署信任约定允许 HTTP。HTTP 会明文传送 Token。请求不跟随重定向。

## 模块边界

| 模块 | 职责 | 首期不负责 |
|---|---|---|
| `DolphinSchedulerClient` | token header、OpenAPI 发现、HTTP/业务错误、超时、分页和脱敏 | 任意 URL/path 透传 |
| `CapabilityRegistry` | 按实例版本登记 API operation 的契约与风险状态 | 把 OpenAPI 全量自动变 MCP 工具 |
| `TaskTypeRegistry` | 任务类型 schema、校验器、序列化与测试适配器 | 将所有类型强行规范成损失信息的公共对象 |
| `DolphinMCPServer` | 暴露经验证的具名 read/write tools | 暴露 Token 或 raw HTTP 工具 |
| `PolicySettings` | 资源路径前缀与资源删除全局扫描确认 | 项目/工作流/动作授权；这些权限由 DS Token 用户 ACL 决定 |
| `AgentJobService` | 长作业阶段、审批、DS ID、检查点、审计和恢复 | 复制 DS 实例状态机 |
| Web | Agent 操作、审批/审计和 DS 原生 Web 跳转 | DS 任务和运行管理页面 |

## 首期只读 API 契约

1. `DSSettings.from_environment()` 同时要求 API 地址和 Token；两项均未设置返回 `not_configured`，不触发网络请求。
2. 连接探测只请求 `{DS_API_URL}/v3/api-docs`，经 `token` header 发送 Access Token。公网远程 URL 使用 HTTPS；内网私有地址按部署信任策略允许 HTTP；不允许 URL 中含凭据、query、fragment；拒绝重定向。
3. 发现结果只包含 title/version/operationId/method/path/summary/tags 和默认 `unclassified` 风险。HTTP GET 不因此自动变安全工具。
4. 连接层错误不回传 DS 响应正文或请求 headers；MCP schema 不能传 Token。
5. 真实 DS 权限验证由目标环境最小权限只读调用完成；未验证前能力状态不是“可执行”。

## 任务类型覆盖策略

先枚举目标实例实际安装类型，再按风险分批适配。首批覆盖已从 DS 3.2.0 定义读取到的 `SQL`、`SHELL`、`SUB_PROCESS`；每种类型限制可写 `taskParams` 字段，保留未修改任务与 DAG。其他类型（包括控制流 SWITCH、Spark/Flink/大数据、HTTP/通用插件、自定义插件）仍只读，禁止自动重建。插件新增或 DS 升级先进入 `unknown/unverified`，不自动写入。

工作流删除必须基于完整项目分页清单，确认目标 OFFLINE、无活动实例、无调度，并扫描全部 workflow 的 SUB_PROCESS 引用；存在引用或定义读取不完整时 fail closed。

## 分阶段路线

### 阶段 0：连接、版本和能力发现

只读客户端、安全 URL/Token handling、OpenAPI 发现接口、fake DS 测试、原生 DS Web 启动入口。真实远程 DS 未配置时状态为空，不请求外网。

### 阶段 1：只读 MCP 和 Skill 复用

接入官方 MCP SDK，提供本机 stdio 和受 API key 保护的 Streamable HTTP 两种传输；提供版本能力、工作流安全摘要、分页实例和任务实例状态、schedule 查询、脱敏日志摘要及变更预览工具。按目标 OpenAPI 校验 operationId；不回传任务参数/脚本。项目和工作流读写均由 DolphinScheduler 按当前 Access Token 用户 ACL 授权，保留并清楚返回 DS 的认证、ACL 和业务拒绝；MCP 不叠加项目、工作流、动作 allowlist 或通用写入开关。资源路径前缀仍单独受限。日志内容视为不可信文本。HTTP 入口使用独立 API key，DS Access Token 仍只由服务端持有；跨机运行指标、配置热加载和受控源码修复上传已实现，独立审计服务和其他 DS 写入仍需后续阶段。

### 阶段 2：任务类型适配和变更预览

按目标 DS 3.2.0 代表定义实现 SQL、SHELL、SUB_PROCESS 的 taskParams contract；新增 create/update 离线工作流具名写工具，完整定义无损回读；未知类型拒写。删除工具要求无活动、无调度、无 SUB_PROCESS 引用，DS ACL 负责操作授权，MCP 校验身份、状态和回读。

### 阶段 3：受控写入和 Agent 作业

分开发布/调度/运行/停止/重试等工具；加入 AgentJob、审批、幂等键、策略判定、服务重启恢复、变更审计和 DS 写后回读。

### 阶段 4：AI 修复闭环

建立有证据引用的失败诊断、修复 diff、隔离回测、审批/策略执行、运行终态和业务验收。自动修复逐 workflow allowlist 开启，默认关闭。


## 2026-12-24 生命周期能力扩展

### 目标实例 OpenAPI 发现

目标 DS 3.2.0 实际 OpenAPI 声明以下 operation（声明存在不代表授权/可直接开放）：

- `startProcessInstance` / `batchStartProcessInstance`：`POST /projects/{projectCode}/executors/...`。
- `execute_1`：`POST /projects/{projectCode}/executors/execute`；真实 enum 以目标 OpenAPI 读取值为准。
- `queryProcessDefinitionVersions`、`queryTaskDefinitionVersions`：只读版本元数据。
- `copyProcessDefinition`：批量复制到项目，不包含目标名称参数；只有源码/返回行为验证后才允许封装克隆。
- 资源 API `queryResourceListPaging`、`queryResourceList`、`viewResource`、`onlineCreateResource`、`updateResourceContent`、`deleteResource` 为 `unclassified`，不得自动写入。

所有新增 operation 在 `client.py` 显式映射、检查目标 `/v3/api-docs` 的 version/method/path/operationId/required fields；客户端测试使用脱敏 fixture。HTTP method 本身不决定安全分级。

### 操作与状态边界

- 写策略仍默认 deny。每种新动作单独绑定 project/workflow/resource allowlist、operation contract、幂等键、基线和审计；生产项目需要独立摘要审批。
- `start`/`backfill` 使用 `startProcessInstance`，只允许受支持 enum、明确日期窗口和已存在全局参数；backfill 最多 30 天。返回 trigger 后按 trigger API 回读 instance，不能按时间猜测。
- 实例 `pause/stop/resume/rerun/retry-failed` 通过 `execute_1` 和状态 allowlist，回读 instance/task。DS 返回未知时不重复派发。
- Clone 使用本平台已审阅的 OFFLINE create payload builder，不直接把 `copyProcessDefinition` 的推测语义暴露给 Agent。未适配节点拒绝克隆。
- Workflow/task history 只读；版本切换是写操作，不复用 history GET，也不作为自动回滚兜底。
- 资源只读以 DS identity 定界。资源写/删可配置 `DS_ALLOWED_RESOURCE_PREFIXES`：非空时限制到列出的路径前缀，空值时使用 DS Token ACL 可见的资源范围。写入仍按目标 DS operation 契约执行；删除必须完成可见项目的引用扫描。
- Approval API 使用独立 `DS_APPROVAL_API_KEY` 和 `DS_APPROVER_IDS`；空配置即拒绝。approval decision 与 AgentJob 终态在单一 DB transaction 更新，调用者通过 DS MCP 不能自批。
- Recovery worker 只把 TTL 过期的 `executing` 作业标为 `reconcile_required`，并终结遗留 `dispatched` ToolCall；不对 DS 发送重试请求。人工通过 DS 读回后才能清结。
- 诊断输出只包含错误类别、状态和有限脱敏日志。业务验证 adapter 默认空注册；不支持任意 SQL 或把 DS SUCCESS 等同于业务正确。

### 实施排序

1. 实例版本/类型/资源只读工具及响应身份校验。
2. Approval operator API 与作业状态恢复。
3. Start/backfill/instance-action具名写工具，fake DS 全覆盖并保持默认 deny。
4. Clone、受控资源文本写入/删除、诊断工具。
5. Skill/Spec/README/Workbench 状态同步；真实目标 operation 或业务 adapter 未验证时标为 unverified。

真实生产写入及隔离 DS end-to-end 不纳入本地回归；API/业务操作 allowlist 必须由部署者逐项开启。

## 2026-12-24 生命周期能力扩展

### 目标 3.2.0 operation 适配

只调用目标 `/v3/api-docs` 实测的具名 operation；未列入 client 映射的 operation 仍 fail closed。

- 实例启动：`startProcessInstance`，通过 `queryProcessInstancesByTriggerCode` 按 DS trigger ID 关联实例；补数使用 `COMPLEMENT_DATA`、串行模式和最长 30 天日期窗口。
- 实例操作：`execute_1`，仅支持已核验枚举 `PAUSE/STOP/RECOVER_SUSPENDED_PROCESS/REPEAT_RUNNING/START_FAILURE_TASK_PROCESS`，按 DS 当前状态做前置检查。
- 版本读取：`queryProcessDefinitionVersions`、`queryTaskDefinitionVersions` 只返回分页元数据。`switchProcessDefinitionVersion` 虽然是 GET，但会写入定义；由单独 `definition.rollback` 动作调用，目标必须存在且工作流 OFFLINE、无活动实例、调度 OFFLINE 或不存在，写后回读版本/状态/调度。
- Clone：不使用未验证 `copyProcessDefinition`。从完整 source definition 构建 createProcessDefinition payload，适配节点只允许 SQL/SHELL/SUB_PROCESS，保留全局参数、任务配置、DAG、坐标；含未知/条件/资源/异构 worker group 时拒绝。新流程 OFFLINE，不复制调度。
- 资源读取：`queryResourceListPaging`、`queryResourceList`、`viewResource`，显式核验 target OpenAPI 和响应身份，文本受上限与日志脱敏约束。
- 资源写入：只允许 exact FILE 路径前缀和 tenant，所有资源操作都受精确路径前缀限制。在线创建/更新把文本放表单 body，先核验资源不存在/存在和 DS FILE 根目录，后回查路径与内容哈希。删除必须核验项目全量定义里无资源引用；不能证明时拒绝。

### 审批、作业和诊断

- 审批操作通过 `/api/v1/ds/approvals` operator API；使用独立 `DS_APPROVAL_API_KEY` 和 `DS_APPROVER_IDS`。审批人和 requester principal 不同；decision、change digest、Job terminal state 同事务提交。API key 缺失默认拒绝。
- 过期 executing ToolCall 由本地 recovery pass 置为 `reconcile_required`，不发送 DS 重试。取消在 DS dispatch 前可终止；dispatch 后仅请求取消并等待 readback。
- Diagnosis tool 只读聚合 workflow/version/instance/tasks/log evidence，输出错误类别、时间和证据来源，不猜测根因或自动写入。
- Business validators 是显式注册的 Python adapter，不接受 model-provided SQL。没有业务 adapter 时返回 `unverified`，这是插件缺失，不是成功。

### 交付排序

1. 先加入审批/作业恢复、版本与类型发现、resource read tools 和完整回归。
2. 再实现 start/backfill/instance-action、clone、resource text write/delete、rollback。
3. 最后补诊断与 validator adapter、workbench approval state、Skill/API/operation contract 文档。
4. MCP 不再通过本地项目、工作流、动作 allowlist 或全局写开关授权；所有写工具仍须通过 fake DS 回归、目标 operation contract、身份/状态/幂等/审计与写后回读校验。真实生产运行及业务数据写入不属于本地验收。

## GitHub main 自动更新部署

仓库根目录提供统一部署更新入口。它只对 `origin` 指向本仓库、当前分支为 `main` 且工作区干净的 checkout 执行 `fetch` 与 `merge --ff-only`；本地 ahead/diverged、脏工作区、错误 remote 或网络失败均停止，不重置或覆盖文件。

HTTP MCP 在启动前更新一次，随后由受保护请求触发每日检查。若发现更新，当前请求返回 503/Retry-After；响应完成并等待已进入的请求结束后，HTTP 进程以新代码重启。可选 GitHub `main` push webhook 用独立 HMAC secret 验签并强制触发同一更新流程。stdio MCP 启动器在启动前检查。Skill 安装器把静态目录备份后转换为 Git 管理的 `main` checkout；Skill 每次任务开始也可调用更新脚本并在更新后重读。

HTTP 自重启通过 `exec` 复用当前服务进程，不依赖特定 systemd/supervisor 部署；服务管理器仍可按自身策略监控失败退出。DS 凭据只由现有环境注入流程持有，更新脚本不读取或传递凭据。

## 关键验证

- fake DS 覆盖 401/403、HTTP 错误、非零 DS 业务 code、超时、TLS、重定向、重复页、缺字段、恶意日志和敏感信息。
- Adapter contract 用目标 `/v3/api-docs` 的脱敏 fixture 固定版本回归；不能以当前 upstream docs 代表目标部署。
- 写操作用隔离 DS 项目逐项验证 operationId、权限、幂等和回读；禁止生产 smoke write。
- 测试定义无损：DS 原始 code/字段/关系/调度/资源/参数不变部分保持一致。
- Web 检查只验证 native URL 跳转与 Agent 页面，不测试或复制 DS 自身业务界面。
