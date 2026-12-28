# 使用指南

## 适用范围

本指南适用于 DolphinScheduler 运维 Skill、DS MCP 和依赖它们的 Agent 客户端。它覆盖安装、客户端接入、只读预检、HTTP MCP 部署和安全边界。

## 本机 CLI 与 Token 初始化

本机 CLI 通过 macOS Keychain 读取 DS Access Token。首次初始化从终端输入服务地址并按提示签发、保存 Token；日常命令由包装器注入 Token 和本机环境配置，不需要把凭据写入 shell 配置或仓库。已有 Token 时可用 `--reuse-existing-keychain` 验证并复用。

```bash
python3 scripts/init_ds_token.py
python3 scripts/init_ds_token.py --reuse-existing-keychain --environment ds-current
python3 scripts/run_with_keychain_token.py check-workflow \
  --project-code "$PROJECT_CODE" --workflow-code "$WORKFLOW_CODE"
```

具体环境要求、配置位置、离线初始化、凭据处理和命令参数见 [CLI 使用说明](../references/ds-ops-cli.md)。本机 CLI 和 MCP 都遵守目标 DS 的 ACL 与操作授权。

## 客户端安装

把仓库安装到客户端的 skills 目录。下面以 Codex 为例：

```bash
mkdir -p ~/.codex/skills
git clone https://github.com/Ice-Pure-Water/dolphinscheduler-ops.git ~/.codex/skills/dolphinscheduler-ops
```

其他客户端使用自己的技能目录。MCP 工具不绑定客户端类型。

## MCP 接入

### 本机 stdio

适用于 MCP 和 Agent 在同一台机器：

```bash
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入>" \
uv run --project platform/apps/api python -m app.mcp.server
```

### Streamable HTTP

适用于 Data Loop 和多个客户端共享：

```bash
DS_MCP_HTTP_API_KEY="<HTTP key>" \
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入>" \
uv run --project platform/apps/api \
  uvicorn app.mcp.http_server:app --host 0.0.0.0 --port 8790
```

客户端配置：

```text
URL: http://<MCP_HOST>:8790/mcp
Header: Authorization: Bearer <DS_MCP_HTTP_API_KEY>
```

客户端只保存 HTTP API key。DS Access Token 不进入客户端、模型上下文、仓库或日志。

## 运行维护

HTTP MCP 提供（均需 `x-api-key` 或 `Authorization: Bearer`）：

- `/healthz`：健康状态和优化摘要
- `/metrics`：请求量、错误率、p95 和建议
- `/admin/reload`：热加载 runtime JSON 配置
- `/admin/source/repair`：受控源码修复上传，默认关闭

源码修复只推送 `repair/ds-mcp/*` 分支，必须修改允许目录并与基线 `test_ds_mcp.py` 一起通过回归测试（不能跳过）；补丁上限 1 MiB，不允许符号链接或 `..`。源码上传后由 supervisor/systemd 重启进程；runtime 配置支持热加载，`autoReload` 可关闭自动读取。`/healthz`、`/metrics`、`/mcp`、管理接口均需 API key；运行配置中的 `maxRequestBodySize` 在每个请求上生效。

## 实例、资源与业务验证

实例生命周期、历史版本切换、OFFLINE 克隆及资源写入均默认拒绝，必须使用具名 MCP 工具并通过服务端写策略。启动/补数结果按 trigger 回读；不确定回执进入 `reconcile_required`。资源删除要求完整工作流引用扫描。只读实例诊断不修改 DS；业务验证器只调用服务端注册的 Python adapter，未注册时返回 `unverified`。审批和 reconcile 使用独立 operator key/allowlist，不能把该密钥放入浏览器或 Agent 配置。

## Skill 只读预检


```bash
python3 scripts/init_ds_token.py --reuse-existing-keychain --environment ds-current
python3 scripts/run_with_keychain_token.py check-workflow \
  --project-code "$PROJECT_CODE" \
  --workflow-code "$WORKFLOW_CODE"
```

预检只检查已核验的 DS 3.2.0 接口和工作流结构，不创建、修改、发布或运行对象。

退出码：

| 代码 | 含义 |
| --- | --- |
| `0` | 结构检查完成且未发现问题 |
| `1` | 发现需要人工处理的问题 |
| `2` | 检查未完成或 API 契约不匹配 |

## 真实环境验收

真实 DS 验收必须记录：

- 目标地址和 DS 版本
- Access Token 用户和项目 ACL
- 读取证据的时间与对象 code/id
- 预览摘要
- 写操作授权范围
- 写后回读结果
- 实例终态和业务数据验收

fake DS 回归不能替代真实验收。HTTP MCP key、DS Token、GitHub Token 和数据库凭据不得写入文档。

## 参考

- `SKILL.md`：Agent 操作流程和完成条件
- `platform/README.md`：MCP 服务部署和源码修复
- `platform/specs/003-agent-ds-orchestration/skill-integration.md`：客户端、传输、多账号和具名工具边界
- `references/execution-runbook.md`：部署、恢复和运行操作
- `references/api-capability-map.md`：接口能力目录
- `references/api-3.2.0-safety.md`：3.2.0 安全接口速查
- `docs/maintenance.md`：回归和贡献流程
