# DS Agent 能力层实施任务

**规格**：[spec.md](spec.md) · **计划**：[plan.md](plan.md)

> 当前授权边界（T060）：DS 项目、工作流及动作授权由当前 DS Access Token 用户 ACL 决定，不使用 MCP 本地 allowlist 或通用写入开关。资源路径前缀非空时按白名单约束，留空时使用 DS ACL 可见的全局资源范围。历史阶段任务中“default-deny / allowlist”表述记录的是旧设计，按 T060 与当前 `spec.md`、`plan.md` 为准。

## 阶段 0：API 连接与能力发现

- [x] T001 按“DS 原生任务 Web + Agent API/MCP”重定向规格，移除自建任务运行监控面板和 endpoint；任务管理路由改由 DS 原生 Web 承接。
- [x] T002 在 `apps/api/app/ds/client.py` 实现仅请求 `/v3/api-docs` 的异步客户端、Token header、公网 HTTPS/内网 HTTP 地址校验、重定向拒绝和错误脱敏。
- [x] T003 在 `apps/api/app/ds/router.py` 提供 `/api/v1/ds/capabilities`，从服务端环境读取配置并返回版本及未分级的 OpenAPI operation 清单。
- [x] T004 在 `apps/api/tests/test_ds_client.py` 覆盖 OpenAPI 发现、Token 不回显、远程 HTTP 拒绝、重定向拒绝和认证错误分类。
- [x] T005 在 `apps/web/src/pages/DolphinSchedulerPage.vue` 和 Agent 首页加入只链接 DS 原生 Web 的入口，使用 `VITE_DS_WEB_URL`，不嵌入 DS 或自建任务页面。
- [x] T006 补充 OpenAPI operation 参数/响应结构采集、DS 业务 code 解析、分页契约、TLS/连接错误验证和能力快照脱敏测试。
- [x] T007 建立当前已观察 DS 3.2.0 版本的脱敏 OpenAPI 合约摘录与 operation 风险人工分级；未分级 operation 不进入 MCP 工具注册表。真实目标权限仍需 T008 验证。
- [ ] T008 在专用只读 Token 可用后，读取目标实例版本/API并验证连接；保存脱敏验收记录，当前条件未满足时保持 unverified。

**验收门槛**：fake DS 测试通过；无 DS 配置时无外部请求；真实连接只有版本与只读权限验证后才标记 verified。

## 阶段 1：具名只读 MCP 与 Skill 复用

- [x] T009 在 `apps/api/pyproject.toml` 接入官方 MCP Python SDK 2.x，提供具名 MCP server；默认本机 stdio，并增加受 API key 保护的 Streamable HTTP 入口。
- [x] T010 在 `apps/api/app/mcp/server.py` 注册首批具名只读 tools：能力发现、工作流摘要、分页实例及任务实例状态；只返回白名单字段。
- [x] T011 为每个 tool 固定输入输出 schema、由 DS 当前 Token 用户权限控制项目/工作流读取、分页上限、超时、速率和敏感信息过滤；禁止 raw HTTP tool。
- [x] T012 用 fake DS 合约测试覆盖工具参数、任务参数/脚本不回传、跨工作流实例拒绝和历史分页不完整标识。
- [x] T012a 增加 schedule/log 分页能力、错误状态与未知字段的 fake DS 回归覆盖。
- [x] T013 更新本仓库部署文档及 `dolphinscheduler-ops` Skill 接入说明；Skill 调用具名 MCP 并按证据闭环工作，不复制 Skill 或传递 DS Token。
- [x] T014 在 Agent 操作台展示 MCP/API 连接状态、工具能力和审计入口，不显示自建 DAG、任务运行列表或 DS 日志。

**验收门槛**：AI 仅能经具名只读工具查询 DS；DS 原始状态和来源标识可追溯；Token 不进入模型上下文。

## 阶段 2：任务类型适配与变更预览

- [ ] T015 按目标实例插件目录建立 `TaskTypeRegistry`，记录 DS 版本、类型 schema、读写/测试等级和验证状态。
- [x] T016 实现 unknown task type 原始 payload 保留、摘要状态和写入拒绝。
- [ ] T017 按类型逐类实现输入 schema 校验、定义 diff、无损序列化与隔离测试；覆盖目标环境最常用类型。
- [ ] T018 对 workflow code、task code、关系、参数、资源、tenant、worker group、发布和 schedule 进行基线对比及变更预检。
- [ ] T019 加入 DS 版本升级兼容矩阵与代表性 definition round-trip 测试，确认未修改字段不丢失。
- [x] T033 将 `create_workflow_offline` 步骤契约扩展为 SQL、SHELL、SUB_PROCESS；按 DS 3.2.0 类型 schema 校验 taskParams，保留并回读 workflow-level globalParams/description/timeout/executionType，未知字段/任务类型 fail closed。
- [x] T034 新增离线工作流任务参数更新工具；支持已验证类型的白名单字段更新、定义/DAG/调度基线检查和写后回读。
- [x] T035 新增 OFFLINE 工作流删除工具；完整扫描项目引用并拒绝删除仍被 SUB_PROCESS 引用的流程。
- [x] T036 为 SQL/SHELL/SUB_PROCESS 创建、SUB_PROCESS 引用切换、无引用删除和更新失败回读补齐 fake DS 回归用例。

**验收门槛**：每种能写的 task type 有目标版本 schema 与回归用例；未验证类型 fail closed。当前类型结构与安全门禁已实现，MCP fake DS 回归待完成，生产写入仍默认拒绝。

## 阶段 3：受控写操作和可恢复 AgentJob

- [x] T020 原操作风险矩阵与 PolicyService 项目/工作流/动作门禁由 T060 替代；DS ACL 授权，MCP 保留操作正确性校验。
- [x] T021 增加 AgentJob、ChangeSet、Approval、ToolCall、AuditEvent 与幂等检查点模型及迁移。
- [ ] T022 分别实现定义修改、发布、调度变更、运行、暂停/恢复/停止、重跑/补数的 MCP write tools；不开放 force-success、skip 和任意 REST。
- [ ] T023 写操作执行前读取并保存基线、展示 diff、审批/策略判定；执行后按 DS 返回 ID 回读对象与实例终态。
- [ ] T024 覆盖超时/重试幂等、未知请求结果 reconcile、服务重启恢复、审批等待、审计脱敏和部分失败测试。
- [ ] T025 在 Agent UI 展示计划、diff、审批、DS object ID、job 阶段和审计，不实现 DS 原生管理面板。

**验收门槛**：隔离 DS 项目中每类动作可审计与回读；生产写操作仍默认关闭。

## 阶段 4：诊断、纠错和自动生命周期

- [ ] T026 实现基于 DS definition/run/task/log 证据的诊断报告和修复提案；日志按不可信输入处理。
- [ ] T027 实现 RepairPolicy，默认仅提案；暂态重试须满足幂等、allowlist、无活动重复实例、次数/冷却与读回条件。
- [ ] T028 建立隔离运行/补数及结果校验工具；区分 DS 终态与业务正确性。
- [ ] T029 实现 AgentJob worker 持久化、检查点、取消、人工接管与重启恢复。
- [ ] T030 用 fake DS 与隔离 DS 工作流完成端到端验收：读定义、改动 diff、验证、审批、发布/调度、运行、故障诊断、修复和业务结果回读。
- [ ] T031 按 task type 和动作 allowlist 逐步启用可审计的自主处理；未覆盖类型和未确认业务逻辑禁止自动改写。
- [ ] T032 接入 Pi、Codex、Claude CLI 的安全对话适配器；各自验证认证继承、无工具/MCP 模式、会话隔离、超时/取消和输出限制。MCP 工具面不绑定特定 CLI，任何兼容 MCP 的客户端均可使用；对话适配器仍按客户端分别验收。

**验收门槛**：完成一类代表性任务完整闭环后再推广；仅报告有 DS 与业务证据支持的结果。


## 阶段 5：版本、类型和资源只读面（US5）

- [x] T037 在 `apps/api/app/ds/client.py` 增加工作流/任务版本分页、任务类型观察、资源分页/文本摘要只读方法，并按 3.2.0 脱敏 fixture 核对 operationId/字段。
- [x] T038 在 `apps/api/app/mcp/server.py` 增加 `discover_task_types`、`list_workflow_versions`、`list_task_versions`、`list_resources`、`view_resource`；未知字段不回传，缺 total/重复 ID 明示不完整。
- [x] T039 在 `apps/api/tests/test_ds_client.py` 与 `test_ds_mcp.py` 覆盖分页边界、权限失败、非法 ID、路径/tenant 身份和敏感内容脱敏。

## 阶段 6：审批、重启恢复和审计（US5）

- [x] T040 在 `app/ds/jobs.py` 添加原子审批决策与作业终态测试；拒绝/过期使 job 终结，批准只可消费一次。
- [x] T041 在 `app/ds/router.py` 增加受独立 approval key 保护的待审/批准/拒绝 API；校验 approver allowlist、不可自批、digest、租户/项目 scope 与请求大小。
- [x] T042 在 `app/ds/jobs.py` 增加只回收过期 executing/dispatched 状态为 reconcile_required 的恢复函数；不调用 DS 写 API；为并发/重复恢复补测。
- [x] T043 为 reconcile 作业增加人工结清 API：必须携带 DS 只读核验摘要、操作者、明确状态和匹配对象；禁止提交新 DS 写请求。

## 阶段 7：实例生命周期（US5）

- [x] T044 在 `app/ds/client.py` 加入 start、trigger-readback 与 execute action 客户端方法；逐项验证 `startProcessInstance`/`execute_1` OpenAPI enum/required fields。
- [x] T045 在 deployment service 为 start/backfill/instance actions 校验活动状态、目标版本、幂等和回读；动作授权由 DS ACL 决定。
- [x] T046 在 `app/mcp/server.py` 注册 start/backfill/instance-action tools；backfill 限 30 天，返回 trigger/instance correlation，未知结果进入 reconcile。
- [x] T047 在 fake DS 测试覆盖状态矩阵、无效 enum、权限拒绝、重复幂等键、超时/未知响应和回读失败。

## 阶段 8：Clone、资源写入和诊断（US6）

- [x] T048 实现 `clone_workflow_offline`：只允许已适配 task types，复制全局参数/节点配置/DAG/坐标，生成新 task code，OFFLINE 且不复制调度。
- [x] T049 为资源写入/删除添加可选路径前缀限制、tenant 校验、完整路径校验、文件大小/字符集上限、引用核对和回读；未验证 operation fail closed。
- [x] T050 实现只读 instance diagnostic 工具，聚合工作流/实例/任务/脱敏日志证据；输出带时间与来源，不自动改写定义。
- [x] T051 为业务验证器建立无 SQL 执行权限的注册接口与结果模型；无注册器时显式未验证，使用 fake validator 测试。
- [x] T052 更新 `platform/apps/api/app/ds/router.py` workbench-status 与 `AgentChatPanel` 能力列表/审批入口；补真实作业状态和工具访问测试。

## 阶段 9：跨版本和交付验收（US6）

- [ ] T053 更新 DS 3.2.0 contract fixture，标记每个新增 operation 的 read/write risk、required fields、enum 和响应结构。阻塞：已只读确认目标 DS 为 3.2.0 且 operation inventory 有 327 项，但当前 MCP 能力发现只返回 operationId/method/path，不含新增写 operation 的 required fields、enum 和 response schema；仓库 fixture 仍是 2026-12-08 的只读摘录。不能从客户端代码反向伪造完整合同。新工具仍按运行时 3.2.0 operationId/path/字段 fail closed，fake contract 覆盖主要读写路径。
- [x] T054 在 Skill / README / OpenAPI 契约文档更新新增具名工具、审批、资源删除、实例动作和未验证边界。
- [x] T055 运行全量 API/Web/Skill fake 回归；只读验证目标 DS 与 Magpie schema，不连接真实 DS 或运行实例。

**依赖顺序**：T037–T039 → T040–T043 → T044–T047 → T048–T052 → T053–T055。
**并行机会**：T040 与 T037 可并行；T050 与 T048 可并行；跨阶段接口先冻结 OpenAPI 模型再并行测试。
**验收门槛**：具名动作须由 DS ACL 授权；不完整分页、未知 enum、共享任务、未验收 operation、审批身份不明、超时和回读不一致均 fail closed。生产操作未得到 DS ACL 授权时保持未验证。

## 阶段 5：版本、类型和资源只读能力

- [x] T037 [P] [US6] 在 `platform/apps/api/app/ds/client.py` 增加 workflow/task version、trigger readback、resource list/view 具名只读方法并验证 3.2.0 operationId。
- [x] T038 [P] [US6] 在 `platform/apps/api/app/mcp/server.py` 增加版本列表、项目观察 task type、resource list/view 工具；输出 total/complete/hasMore 和受限字段。
- [x] T039 [US6] 在 `platform/apps/api/tests/test_ds_client.py` 与 `test_ds_mcp.py` 覆盖版本、trigger、资源分页、身份、缺 total、重复 ID 和敏感内容。

## 阶段 6：审批与 AgentJob 恢复

- [x] T040 [US5] 为拒绝、过期、撤销审批补齐 `AgentJob` 与审批状态原子转换，并覆盖并发/重复决策测试。
- [x] T041 [US5] 在 `platform/apps/api/app/ds/router.py` 增加需 `DS_APPROVAL_API_KEY` 与 `DS_APPROVER_IDS` 的待审列表、批准/拒绝 operator API；禁止 self approval。
- [x] T042 [US5] 在 `platform/apps/api/app/ds/jobs.py` 实现 stale `executing/dispatched` 回收；只能写本地 reconcile 状态，永不重放 DS mutation。
- [x] T043 [US5] 实现 operator 只读 reconcile endpoint，返回 DS tool-call/remote object association 和明确的部分写入状态。
- [x] T044 [US5] 在 `platform/apps/api/tests/test_ds_router.py` / `test_agent_jobs.py` 覆盖 missing key、reviewer scope/self approval、digest drift、expiry、reject 和 duplicate race。

## 阶段 7：DS 实例生命周期

- [x] T045 [US5] 在 `platform/apps/api/app/ds/client.py` 加入 start/trigger 和 execute_1 具名客户端；按目标 3.2.0 OpenAPI enum/required fields fail closed。
- [x] T046 [US5] 在 `platform/apps/api/app/ds/deployment.py` 加入 start/backfill/instance action；验证版本、全局参数、活动状态、30 天窗口、trigger correlation 和未知回执 reconcile。
- [x] T047 [US5] 在 `platform/apps/api/app/mcp/server.py` 注册 start/backfill/stop/pause/resume/rerun/retry-failed tools；写入默认 deny。
- [x] T048 [US5] 在 fake DS 回归中覆盖状态矩阵、错工作流实例、重复请求、超时、trigger 无实例、状态未及时转换与已派发取消。

## 阶段 8：OFFLINE 克隆、回滚、资源和诊断

- [x] T049 [US5] 实现仅适配 SQL/SHELL/SUB_PROCESS 的 OFFLINE workflow clone；保留 DAG/layout/global params，未知任务/条件/resource/异构 worker group fail closed。
- [x] T050 [US5] 实现历史 workflow version rollback；明确这是 GET 写操作，要求 allowlist/审批、OFFLINE、无活动实例、调度基线与版本回读。
- [x] T051 [US6] 在 `platform/apps/api/app/ds/policy.py` 与 MCP 写工具增加 resource path/tenant 前缀 allowlist；实现文本创建/更新/删除和引用检查。
- [x] T052 [US6] 实现只读 instance diagnosis；仅引用 definition、instance、task 和有限脱敏 log，不自动改写。
- [x] T053 [US6] 实现业务验证器注册接口和严格结果模型；未注册 validator 返回 unverified，禁止任意 SQL。

## 阶段 9：Workbench、文档与完整验收

- [x] T054 [US5] 在 `platform/apps/api/app/ds/router.py` 与 `platform/apps/web/src/components/AgentChatPanel.vue` 展示待审审批和人工决策入口，使用独立 operator auth。
- [x] T055 [US5] 同步 `platform/specs/003-agent-ds-orchestration/skill-integration.md`、`platform/README.md`、`README.md` 与 `docs/usage.md` 的新增工具边界和 operation 合同。
- [x] T056 [US6] 用完整 API/Skill fake 回归覆盖新增所有读写动作；真实生产运行和业务数据写入保持未验证。
- [x] T057 [US6] 新增 `update_checkout.py`，只允许官方 origin/main 的干净 Git checkout fast-forward 更新；本地改动、分叉、错误 remote 和非 main 分支 fail closed。
- [x] T058 [US6] 新增 HTTP/stdio MCP 部署启动器；HTTP 运行期间每日首次受保护请求检查 main，更新后等待在途请求完成并自重启；支持验签的 main push webhook 即时触发；stdio 启动前更新。
- [x] T059 [US6] 新增 Skill 部署/迁移入口，静态副本迁移前备份，Skill 每项任务开始前刷新 checkout 并要求更新后重读。

**顺序**：T037–T039 → T040–T044 → T045–T048 → T049–T053 → T054–T056。版本/类型读取和审批模型可并行。每个写动作须独立默认拒绝、以精确 scope/operation/幂等键绑定基线、完成写后回读。

## 阶段 10：DS ACL 授权边界与资源全局路径（T060）

- [x] T060 移除 MCP 全局写入开关及项目/工作流/动作 allowlist 和请求头；工作流授权委托 DS Token ACL。保留 API operation 契约、目标身份、状态、幂等、审计与写后回读校验。资源路径前缀配置非空时限制路径，留空时按 DS ACL 使用全局可见资源范围；同步 API 测试、环境示例、workbench 状态和中文文档。

**验证**：全量 API fake 测试 149 项通过；`pnpm build:web` 成功；未连接真实 DS、未改动或重启部署中的 MCP 服务。

## 规格覆盖映射

| 规格范围 | 对应任务 |
|---|---|
| FR-001–FR-004 连接、能力和 MCP 边界 | T002–T013 |
| FR-005–FR-007 任务类型及无损定义操作 | T015–T019 |
| FR-008–FR-010 生命周期、作业恢复和诊断 | T020–T030 |
| FR-011 DS 事实来源 | T001、T006–T012、T023–T030 |
| FR-012–FR-013 原生 DS Web 和 Agent 页面 | T001、T005、T014、T025 |
| FR-014–FR-015 Skill/权限分层及 fake/真实隔离 | T002–T014、T020–T031 |
| FR-023 GitHub main 自动更新部署 | T057–T059 |
| FR-024 DS ACL 授权与可选资源路径边界 | T060 |
