# DolphinScheduler MCP 平台能力层

本目录提供面向 Agent 的 DolphinScheduler 具名 MCP 工具。它不绑定 Codex，也不复制 DS 原生的工作流、DAG、调度、实例和日志页面。

## MCP 传输

### 本机 stdio

适合 MCP 服务与 Agent 客户端位于同一台机器的场景：

```bash
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入的 Access Token>" \
uv run --project apps/api python -m app.mcp.server
```

Codex、Pi、Claude Code、Cursor 等客户端都可以注册该 stdio 进程。客户端配置不保存 DS Access Token 时，应由启动器或 SecretStore 注入。

### 远程 Streamable HTTP

远程 Data Loop 或其他 MCP 客户端使用受 API key 保护的入口：

```bash
DS_MCP_HTTP_API_KEY="<人工生成的 HTTP MCP key>" \
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入的 Access Token>" \
uv run --project apps/api \
  uvicorn app.mcp.http_server:app --host 0.0.0.0 --port 8790
```

客户端配置：

```text
URL: http://<MCP_HOST>:8790/mcp
Header: Authorization: Bearer <DS_MCP_HTTP_API_KEY>
```

HTTP 入口支持：

- `/healthz`：服务健康与运行优化摘要（同样要求 API key）
- `/metrics`：请求数、错误率、p95 和优化建议
- `/admin/reload`：重新加载 runtime JSON 配置
- `/admin/source/repair`：受控源码修复上传，默认关闭；忽略调用方的跳过测试参数

`DS_API_URL` 和 `DS_ACCESS_TOKEN` 只存在于 MCP 服务端运行环境，不能写进 Data Loop MCP 配置、客户端配置、模型上下文或日志。

## 客户端和账号边界

MCP 工具面不绑定某个 AI 客户端。Codex、Pi、Claude Code、Cursor、Data Loop 和其他兼容 MCP 的客户端都可以复用同一个 HTTP endpoint。

不同 DS 账号使用不同 MCP HTTP 实例：

```text
http://mcp-host:8790/mcp  -> DS account A
http://mcp-host:8791/mcp  -> DS account B
```

Data Loop 的 Profile 绑定 MCP 服务名；DS 项目、工作流、调度和实例权限完全由对应 DS Access Token 用户的 DS ACL 决定。MCP 不扩展账号权限，不跨账号读取对象。

## 自动修复和源码上传

HTTP MCP 的源码修复接口必须显式设置：

```text
DS_MCP_SOURCE_REPAIR_ENABLED=true
```

接口接收明确的 unified diff，在临时 Git worktree 中执行以下门禁：

1. 只允许 `repair/ds-mcp/*` 分支。
2. 只允许 MCP 源码和测试目录。
3. 使用清理后的环境先运行基线 `test_ds_mcp.py`（忽略补丁对测试的修改），再运行当前补丁测试。
4. 测试通过后提交并推送修复分支。
5. 禁止直接推送 `main`、force push 和删除分支。

源码修复在独立 worktree 中执行；补丁上限 1 MiB，拒绝符号链接、非普通文件、`..` 和未允许路径，只允许 `repair/ds-mcp/*` 分支。GitHub Token 由外部凭据提供，不写入仓库。源码上传完成后需要 supervisor/systemd 重启 MCP 进程加载新代码；runtime 配置支持热加载并可由 `autoReload` 关闭自动读取。

## DS 写入边界

项目创建、工作流创建/任务参数更新/删除、发布、调度和实例运行由服务端策略和具名工具控制。离线工作流写入首批支持 SQL、SHELL、SUB_PROCESS；未知类型只读。更新只接受任务类型白名单字段并保留其他任务/DAG，写失败或回读不一致时停止并保留核对记录。删除前核对无活动实例、无调度、无子流程引用和无共享任务，并用 `expected_instance_count` 明确确认会级联清理的历史实例数量；数量不符时拒绝。所有写能力仍受 DS_WRITE_ENABLED、项目/工作流/动作 allowlist 与审批策略控制，默认拒绝。MCP 的自我优化只生成运行建议、调整允许热加载的 HTTP runtime 配置，不会自动打开 DS 写开关、扩大 DS ACL 或把 GitHub 权限映射为 DS 权限。

## 本地验证

```bash
uv run --project apps/api pytest apps/api/tests -q
DS_MCP_HTTP_API_KEY=test DS_API_URL=http://127.0.0.1:1/ds DS_ACCESS_TOKEN=test \
  uv run --project apps/api uvicorn app.mcp.http_server:app --host 127.0.0.1 --port 8790
```
