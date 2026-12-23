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
| `PolicyService` | 环境/项目/对象 allowlist、动作授权、审批、幂等和回读门槛 | 仅靠 Skill 提示词控制权限 |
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

接入官方 MCP SDK，提供本机 stdio 和受 API key 保护的 Streamable HTTP 两种传输；提供版本能力、工作流安全摘要、分页实例和任务实例状态、schedule 查询、脱敏日志摘要及变更预览工具。按目标 OpenAPI 校验 operationId；不回传任务参数/脚本。只读项目/工作流查询直接由 DolphinScheduler 按当前 Access Token 用户权限授权，保留并清楚返回 DS 的认证、ACL 和业务拒绝；`DS_ALLOWED_PROJECT_CODES` 仅属于未来写策略门禁。日志内容视为不可信文本。HTTP 入口使用独立 API key，DS Access Token 仍只由服务端持有；跨机运行指标、配置热加载和受控源码修复上传已实现，独立审计服务和其他 DS 写入仍需后续阶段。

### 阶段 2：任务类型适配和变更预览

按目标 DS 3.2.0 代表定义实现 SQL、SHELL、SUB_PROCESS 的 taskParams contract；新增 create/update 离线工作流具名写工具，完整定义无损回读；未知类型拒写。删除工具要求无活动、无调度、无 SUB_PROCESS 引用，并保持默认拒绝策略。

### 阶段 3：受控写入和 Agent 作业

分开发布/调度/运行/停止/重试等工具；加入 AgentJob、审批、幂等键、策略判定、服务重启恢复、变更审计和 DS 写后回读。

### 阶段 4：AI 修复闭环

建立有证据引用的失败诊断、修复 diff、隔离回测、审批/策略执行、运行终态和业务验收。自动修复逐 workflow allowlist 开启，默认关闭。

## 关键验证

- fake DS 覆盖 401/403、HTTP 错误、非零 DS 业务 code、超时、TLS、重定向、重复页、缺字段、恶意日志和敏感信息。
- Adapter contract 用目标 `/v3/api-docs` 的脱敏 fixture 固定版本回归；不能以当前 upstream docs 代表目标部署。
- 写操作用隔离 DS 项目逐项验证 operationId、权限、幂等和回读；禁止生产 smoke write。
- 测试定义无损：DS 原始 code/字段/关系/调度/资源/参数不变部分保持一致。
- Web 检查只验证 native URL 跳转与 Agent 页面，不测试或复制 DS 自身业务界面。
