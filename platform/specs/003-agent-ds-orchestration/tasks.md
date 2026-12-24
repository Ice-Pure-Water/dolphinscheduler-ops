# DS Agent 能力层实施任务

**规格**：[spec.md](spec.md) · **计划**：[plan.md](plan.md)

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
- [x] T036 为 SQL/SHELL/SUB_PROCESS 创建、SUB_PROCESS 引用切换、无引用删除和更新失败回读补齐 fake DS 回归用例；在验证前不启用生产写 allowlist。

**验收门槛**：每种能写的 task type 有目标版本 schema 与回归用例；未验证类型 fail closed。当前类型结构与安全门禁已实现，MCP fake DS 回归待完成，生产写入仍默认拒绝。

## 阶段 3：受控写操作和可恢复 AgentJob

- [ ] T020 定义操作风险矩阵与 PolicyService，覆盖环境/项目/workflow allowlist、角色、审批、状态前置条件、额度和冷却。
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

## 规格覆盖映射

| 规格范围 | 对应任务 |
|---|---|
| FR-001–FR-004 连接、能力和 MCP 边界 | T002–T013 |
| FR-005–FR-007 任务类型及无损定义操作 | T015–T019 |
| FR-008–FR-010 生命周期、作业恢复和诊断 | T020–T030 |
| FR-011 DS 事实来源 | T001、T006–T012、T023–T030 |
| FR-012–FR-013 原生 DS Web 和 Agent 页面 | T001、T005、T014、T025 |
| FR-014–FR-015 Skill/权限分层及 fake/真实隔离 | T002–T014、T020–T031 |
