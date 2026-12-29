# DolphinScheduler AI 能力层调研

**结论**：DolphinScheduler 已具备工作流定义、DAG、调度、实例运行、任务状态和日志等原生管理能力。平台应让 AI 稳定复用这些能力，不另建任务调度器或复制 DS 的 Web 管理页面。DS 原生 Web 用于人工任务管理，Agent 经 DS REST API/MCP 操作。

## 官方能力依据

Apache DolphinScheduler 官方项目介绍列出可视化工作流、API/Python/YAML 编排、多种任务类型、暂停/恢复、补数和工作流版本等能力；项目本身支持任务类型扩展。[Apache DolphinScheduler](https://dolphinscheduler.apache.org/) 官方 PyDolphinScheduler 文档展示 SQL、Shell、Spark、条件、依赖和子工作流等类型。[PyDolphinScheduler](https://dolphinscheduler.apache.org/python/index)

上述站点当前文档可能对应新版本，**不能直接作为部署中 DS 3.2.0 的契约**。目标部署的 `/v3/api-docs`、实际插件、权限及 API 响应必须重新核实。

## 能力边界

| 能力 | 权威实现 | 平台/Agent 补充 |
|---|---|---|
| 工作流、DAG、任务插件配置 | DS 定义与原生 Web | Agent 读写适配器和任务类型 schema registry |
| 发布、调度、实例执行 | DS API 与调度/执行服务 | 操作计划、审批、幂等、作业检查点和 API 回读 |
| 当前/历史实例、任务状态和日志 | DS API 与原生 Web | MCP 查询工具、证据脱敏、AI 分析与诊断提案 |
| 用户权限和实例最终状态 | DS | Agent 策略约束及其调用审计 |
| 业务结果正确性 | 下游业务数据与业务规则 | 用户确认的结果校验器；不能由 DS `SUCCESS` 推断 |

平台只保存 Agent 作业、审批、变更 diff、调用审计和必要的外部对象引用。不保存第二份 DS run/task 状态库，不自行计算并替代 DS 的运行计划。

## 适配“所有任务类型”的方式

“所有”需要以每个目标 DS 实例安装的插件清单为边界。OpenAPI 中出现 workflow endpoint 不代表平台理解其包含的所有 task type。对每个类型建立版本化 adapter：schema、敏感字段、差异与验证规则、序列化方式、测试夹具和写入等级。已有任务中的未识别类型保留原始 payload 并只读；不会被 AI 丢弃、猜字段或重建。

分批覆盖目标环境的控制流/子工作流、SQL/数据源、Shell/Python、Spark/Flink/其他计算任务，再依据安装清单处理自定义插件。新插件和 DS 升级默认标为未验证，适配和回归完成后才开放写入。

## 认证和 API 安全

- 现有 `dolphinscheduler-ops` Skill 描述目标 DS 3.2.x 使用 Access Token 的操作模式；每个实际环境都要重新确认 token header、版本、权限和 API 实际行为。
- API Token 只由 FastAPI 服务端持有。Web 仅链接 DS 原生 Web，并使用 DS 自身网页登录态；MCP 入参和模型上下文不传 Token。
- 先只读发现 OpenAPI 和测试读取权限。远程 HTTP 不发送 Token；TLS 失败、认证失败、API 业务错误或权限不足均显式失败，不尝试网页 Cookie 或用户密码回退。
- OpenAPI operation 不自动等于 Agent tool。必须按真实副作用、DS 业务 code、参数 schema 和权限逐项分级；GET method 也不能单独证明无副作用。
- 日志视为不可信输入，按限量、脱敏读取。DS `code=0` 或 HTTP 成功不一定等于实例已创建/运行终态，需按返回的 trigger/instance ID 回读。

## MCP、Skill 与 Web 分工

**MCP** 是 AI 调用具名能力的协议面，暴露经过注册的查询、预检和受控动作，不提供任意 REST passthrough。\
**Skill** 是可复用操作流程，包含环境识别、对象定位、变更基线、工具顺序、失败处理和写后验证；它不施加真实权限。\
**Web** 是 Agent 对话、操作计划、审批、作业状态和审计入口。DAG、运行和日志跳转到 DS 原生 Web，由 DS 自己认证授权。

## 当前实现状态

- **已观察（2026-12-08）**：当前已登录 DS Web 的同源 `/dolphinscheduler/v3/api-docs` 返回 OpenAPI 3.0.1、DS 3.2.0。只读 API 元数据，不含业务对象/运行数据。脱敏八操作合约摘录在 `apps/api/tests/fixtures/ds-3.2.0-openapi-contract.json`。此观察不验证 API Token 权限。
- **已实现**：本仓库 API 的 `/v3/api-docs` 能力发现、operation 参数与响应摘要、业务 code/HTTP/TLS 错误分类、公网 HTTPS 与内网 HTTP 地址校验、loopback fake DS、Token header、拒绝重定向、60 次/分钟客户端请求预算和操作脱敏分级。内网 HTTP 按部署信任约定放行，Token 不加密传输。
- **已实现首批**：官方 MCP SDK 2.x 具名工具，支持本机 stdio 和受 API key 保护的 Streamable HTTP；提供能力发现、项目与工作流定义分页枚举、工作流摘要、实例分页、任务状态、计划配置分页和脱敏日志摘要。项目/工作流读取由 DS 按当前 Token 用户权限授权，`DS_ALLOWED_PROJECT_CODES` 不限制只读工具。项目枚举按 DS 3.2.0 OpenAPI 使用 `GET /projects` → `queryProjectListPaging_1`，工作流定义枚举使用 `GET /projects/{projectCode}/process-definition` → `queryProcessDefinitionListPaging`。MCP 调用仅记录工具名和结果。
- **2026-12-29 上游 3.2.0 数据源目录契约**：Apache DolphinScheduler tag `3.2.0` 的 `dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/DataSourceController.java` 将分页查询定义为 `GET /datasources`，`operationId` 来源于 `queryDataSourceListPaging`，参数为必需 `pageNo`/`pageSize` 与可选 `searchVal`。该方法返回 `DataSource`，实体同时含 `connectionParams`；具名 MCP 工具因此只回传 `id`、`name`、`type`，不回传连接参数、用户名、备注或密码。此证据来自上游 tag，不代表当前目标 DS 实例已验证；运行时仍精确检查 3.2.0、路径、operationId 与分页契约，拒绝不匹配版本。
- **已实现 Web 边界**：Agent 操作台显示 API/MCP 工具目录状态与审计入口；DS 工作流、DAG、调度、运行和日志页面仍由 DS 原生 Web 提供。HTTP MCP 额外提供健康检查、运行指标、配置热加载和受控源码修复上传；源码上传只允许修复分支并要求 MCP 回归测试通过。
- **未实现**：完整 task type adapters、写操作策略与审批、Agent 长作业恢复、修复回测与自动生命周期。
- **未验证**：平台服务实际 Access Token、DS 项目权限、插件安装清单及 DS 原生 Web 跳转地址。T008 仍待只读 Token 验收。

## 参考

- [DolphinScheduler 官方项目](https://dolphinscheduler.apache.org/)
- [PyDolphinScheduler 官方文档](https://dolphinscheduler.apache.org/python/index)
- [DolphinScheduler 3.2.0 API 能力变更记录](https://github.com/apache/dolphinscheduler/issues/14372)
- [本仓库已安装的 dolphinscheduler-ops Skill](https://github.com/Ice-Pure-Water/dolphinscheduler-ops)
