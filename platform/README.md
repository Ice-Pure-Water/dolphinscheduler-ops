# DolphinScheduler AI 操作平台

本仓库目标是建设可复用的 DolphinScheduler Agent 能力层。DS 原生 Web 继续提供工作流、DAG、调度、运行和日志页面；本平台提供 Agent 对话、API/MCP 能力、操作策略、审批与审计，不重复实现 DS 任务管理界面。

## 开发

需要 Node.js、pnpm、Python 3.12–3.14 和 uv。

启动 API（默认 `127.0.0.1:8765`）：

```sh
uv sync --project apps/api
uv run --project apps/api uvicorn app.main:app --reload --host 127.0.0.1 --port 8765
```

另开终端启动 Web（默认 `127.0.0.1:5173`，`/api` 代理到本地 API）：

```sh
pnpm install
pnpm dev:web
```

打开 <http://127.0.0.1:5173>。API 文档位于 <http://127.0.0.1:8765/docs>。

构建前端：

```sh
pnpm build:web
```

运行验证：

```sh
pnpm --dir apps/web test
uv run --project apps/api pytest apps/api/tests -q
```

## 当前实现与目标边界

- 首段实现包含只读 `/v3/api-docs` 能力发现：服务端读取 `DS_API_URL` / `DS_ACCESS_TOKEN`，无配置时不访问外部系统；远程 HTTP 和重定向被拒绝。
- API/MCP、任务类型适配器、受控变更、作业恢复和纠错按 `specs/003-agent-ds-orchestration/` 分段开发，当前不代表已连接真实 DS。
- Web 设置 `VITE_DS_WEB_URL` 以打开 DS 原生 Web；该变量只含页面地址，不含 Token。API Access Token 通过受保护的服务端环境或部署 SecretStore 提供。
- 只读 MCP 使用本机 stdio，可通过 `uv run --project apps/api python -m app.mcp.server` 启动。DS 地址、Token 和 `DS_ALLOWED_PROJECT_CODES` 项目白名单通过该进程的受保护环境注入；未配置项目白名单时拒绝读取项目数据。
- MCP 现提供具名能力发现、工作流摘要、实例分页、任务状态、计划配置分页和脱敏日志摘要工具。计划列表只呈现 DS 已保存配置，不调用预览/触发 API；日志文字标记为不可信输入。工具调用审计只保存工具名与结果，不保存参数、日志或 Token。
- 工作流变更预览会返回 digest、脱敏字段差异和结构检查结果；未验证任务类型不得写入。当前所有 DS 写操作 MCP 均未开放，策略默认关闭；可配置 `DS_WRITE_ENABLED`、动作/项目/工作流 allowlist 和审批要求，但配置策略本身不会创建写工具。
- [脱敏 DS 3.2.0 OpenAPI 合约摘录](apps/api/tests/fixtures/ds-3.2.0-openapi-contract.json)记录当前实例已观察到的六个只读操作；工作流权限和任务插件覆盖仍需按具体部署验证。
- [Skill 集成约定](specs/003-agent-ds-orchestration/skill-integration.md)说明工具用法、分页和日志边界。
- fake DS 只用于隔离测试；目标 DS 版本、API 权限及插件类型必须现场验证。
- Agent 对话首个可用适配器为 Pi CLI JSONL RPC，禁用内置工具、MCP、扩展、skills、上下文文件和会话持久化；聊天记录仅保留在浏览器组件内存，不写入平台数据库。Codex、Claude 当前只做版本发现，安全适配完成前不可对话。
- `/api/v1/agents/chat` 是本机开发接口：API 只能绑定 loopback，且检查 loopback 客户端与 `AGENT_CHAT_ALLOWED_ORIGINS`。这不是生产身份认证；远程部署前必须接入真实认证/授权和 CSRF 防护。CLI 默认只继承最小环境；只有明确列在 `AGENT_CLI_ENV_ALLOWLIST` 的变量才会传入子进程。
- 当前 Codex CLI 的 MCP 安装命令和环境要求见 [Skill 集成约定](specs/003-agent-ds-orchestration/skill-integration.md#当前-codex-cli-注册)。初始空配置仅验证工具发现与 fail-closed，不代表 DS 连通性验证。

## 设计资料

- [DolphinScheduler 能力与接入调研](specs/003-agent-ds-orchestration/dolphinscheduler-capability-research.md)
- [DolphinScheduler 平台技术方案](specs/003-agent-ds-orchestration/plan.md)
- [自建数据工作流平台技术调研（历史背景）](04-自建数据工作流平台技术调研.md)
- [平台基础框架规格](specs/001-platform-foundation/spec.md)
- [本地开发快速开始](specs/001-platform-foundation/quickstart.md)
- [平台管理功能规格](specs/002-platform-management/spec.md)
- [平台管理实施任务](specs/002-platform-management/tasks.md)
- [DolphinScheduler 任务运营与 Agent 运维规格](specs/003-agent-ds-orchestration/spec.md)
- [DolphinScheduler 分段实施任务](specs/003-agent-ds-orchestration/tasks.md)
