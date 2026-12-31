# DolphinScheduler MCP 服务部署

以下命令从仓库根目录运行。依赖 Python 3.12–3.14 和 uv。

本目录提供面向 Agent 的 DolphinScheduler 具名 MCP 工具。它不绑定 Codex，也不复制 DS 原生的工作流、DAG、调度、实例和日志页面。

## MCP 传输

### 本机 stdio

适合 MCP 服务与 Agent 客户端位于同一台机器的场景：

```bash
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入的 Access Token>" \
python3 scripts/run_mcp_deployment.py stdio
```

Codex、Pi、Claude Code、Cursor 等客户端都可以注册该 stdio 进程。客户端配置不保存 DS Access Token 时，应由启动器或 SecretStore 注入。

### 远程 Streamable HTTP

远程 MCP 客户端通过受 API key 保护的入口接入；是否支持请求级配置由客户端自行实现：

```bash
DS_MCP_HTTP_API_KEY="<人工生成的 HTTP MCP key>" \
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入的 Access Token>" \
python3 scripts/run_mcp_deployment.py http --host 0.0.0.0 --port 8790
```

客户端配置：

```text
URL: http://<MCP_HOST>:8790/mcp
Header: Authorization: Bearer <DS_MCP_HTTP_API_KEY>
```

MCP HTTP 入口可按请求接收可选 DS 连接头 `x-ds-api-url`、`x-ds-access-token`；两者必须成对提供。资源写入还可通过 `x-ds-allowed-resource-prefixes` 指定本请求允许的资源路径前缀。资源前缀为逗号分隔值，各条目先 URL 解码；未提供时使用进程环境中的 `DS_ALLOWED_RESOURCE_PREFIXES`。资源前缀为空时，MCP 不收窄路径范围，由 DS Token 用户 ACL 决定资源中心权限。

项目、工作流和动作不接受 MCP 请求级白名单或写入总开关。DS 项目与工作流授权由当前 DS Access Token 用户 ACL 决定。

这些是 MCP 服务端接受的协议字段。各 MCP 客户端或上游编排产品是否支持收集用户配置并注入这些请求头，由对应产品自行适配；本仓库不假设特定产品已经支持。

HTTP 入口支持：

- `/healthz`：服务健康与运行优化摘要（同样要求 API key）
- `/metrics`：请求数、错误率、p95 和优化建议
- `/admin/reload`：重新加载 runtime JSON 配置
- `/admin/source/repair`：受控源码修复上传，默认关闭；忽略调用方的跳过测试参数
- `/admin/github/push`：GitHub main push webhook；通过独立 HMAC secret 验签

未使用请求级 DS 请求头时，`DS_API_URL` 和 `DS_ACCESS_TOKEN` 从 MCP 服务端运行环境读取。若上游客户端负责提供请求级配置，应通过受保护的连接传递，并由客户端适配层负责安全存储与注入；MCP 不规定该适配层的产品配置方式。

## 客户端和账号边界

MCP 工具面不绑定某个 AI 客户端。Codex、Pi、Claude Code、Cursor、Data Loop 和其他兼容 MCP 的客户端都可以复用同一个 HTTP endpoint。

不同 DS 账号使用不同 MCP HTTP 实例：

```text
http://mcp-host:8790/mcp  -> DS account A
http://mcp-host:8791/mcp  -> DS account B
```

客户端可通过不同 MCP endpoint 选择对应 DS 账号；客户端的 Profile、配置界面和请求头映射由客户端实现。DS 项目、工作流、调度和实例权限仍由对应 DS Access Token 用户的 DS ACL 决定。MCP 不扩展账号权限，不跨账号读取对象。

## 自动更新

HTTP 与 stdio MCP 部署使用仓库根目录的 `scripts/run_mcp_deployment.py` 启动。启动前会核对 GitHub `main` 并对干净 checkout 做 fast-forward 更新。HTTP MCP 运行期间每 24 小时在首个受保护的业务请求（不含健康与指标探针）上检查一次；发现更新后返回 503/`Retry-After: 2`，等请求响应完成和当前在途请求结束后用新源码自重启。客户端适配层需读取 `Retry-After` 并按自身重试策略重新发起请求。

需要合并后立即更新时，可在 GitHub 仓库配置 `push` webhook，Content type 选 JSON，Secret 配置到服务端 `DS_MCP_GITHUB_WEBHOOK_SECRET`，只订阅 `main` push。接收地址是 `/admin/github/push`；服务校验 GitHub `X-Hub-Signature-256`、事件类型、仓库名和 `refs/heads/main` 后立即更新并自重启。此端点使用独立 webhook secret 认证，不要求 MCP API key。自动源码修复只推 repair 分支，PR 合并到 main 后 webhook 才会触发部署。

检查仅接受官方 `origin` 和 `main`，不覆盖本地改动，不做 reset/rebase。检查失败时服务继续用已部署版本并在 `/healthz` 的 `optimization.githubUpdate` 标记状态。Skill 使用 `scripts/install_skill.py` 安装为 Git checkout；安装后的 Skill 在每项任务开始时运行 `scripts/update_checkout.py`，更新后重新读取 Skill 文件。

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

项目、工作流和动作不经过 MCP 自定义 allowlist 或全局写开关；DS Access Token 用户 ACL 是这些操作的授权边界。MCP 继续校验目标 DS API operation 与版本契约、输入结构、项目/工作流/实例身份、版本和状态基线、幂等键、并发变化、审计及写后回读。具名写调用即确认当前请求。历史待审批作业不会自动执行。

资源写入可额外受 `DS_ALLOWED_RESOURCE_PREFIXES` 路径前缀限制；配置非空时必须命中任一前缀，留空时由 DS Token 用户 ACL 决定资源中心可操作范围。删除还要求 `DS_RESOURCE_DELETE_GLOBAL_SCAN_CONFIRMED=true` 并完成可见项目的工作流引用全量扫描。失败或回读不确定时停止后续动作并将派发结果置为 `reconcile_required`。未注册业务验证器时结果为 `unverified`。

更新 OFFLINE 工作流中的 `SUB_PROCESS` 节点时，可显式修改 `processDefinitionVersion`。MCP 只允许绑定同项目当前 ONLINE 版本，并分页确认该版本存在于完整历史；写后回读流程版本、任务版本、目标版本和调度基线。

`dolphinscheduler_start_workflow` 可通过 `execution_mode=INCREMENTAL|FULL` 选择整条 DAG 的范围；INCREMENTAL 默认使用工作流 `run_date`，FULL 显式传空 `run_date`，会按 DAG 执行包括上游 Hive 同步在内的全部节点。`dolphinscheduler_start_workflow_task` 可从指定叶子 SQL/SHELL 节点单独启动，避免运行其上游节点；同样支持两种模式。任务级启动要求工作流 ONLINE 且无活动实例；调用前应确认所需 ODS 数据已就绪。

## MCP 升级验收

部署新提交并重启常驻 MCP 服务后，从实际客户端重新连接并查询工具清单。确认 `dolphinscheduler_offline_workflow` 和 `dolphinscheduler_get_workflow_instance` 可见，再使用已知项目、工作流及实例 ID 做一次只读查询，核对实例状态和定义版本。工作流下线前先停用关联调度，工具会在写入后回读发布状态。接续启动先用 `preview_only` 核对上游输出和摘要，再携带 `expected_replay_digest` 提交。

## 本地验证

```bash
uv run --locked --project platform/apps/api pytest platform/apps/api/tests -q
DS_MCP_HTTP_API_KEY=test DS_API_URL=http://127.0.0.1:1/ds DS_ACCESS_TOKEN=test \
  uv run --locked --project platform/apps/api uvicorn app.mcp.http_server:app --host 127.0.0.1 --port 8790
```
