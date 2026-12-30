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
python3 scripts/install_skill.py --target ~/.codex/skills/dolphinscheduler-ops --replace-static-copy
```

其他客户端使用自己的技能目录。MCP 工具不绑定客户端类型。

## MCP 接入

### 本机 stdio

适用于 MCP 和 Agent 在同一台机器：

```bash
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入>" \
python3 scripts/run_mcp_deployment.py stdio
```

### Streamable HTTP

适用于多个兼容 MCP 客户端共享；具体客户端配置由各产品自行实现：

```bash
DS_MCP_HTTP_API_KEY="<HTTP key>" \
DS_API_URL="<DS API 地址>" \
DS_ACCESS_TOKEN="<由安全环境注入>" \
python3 scripts/run_mcp_deployment.py http --host 0.0.0.0 --port 8790
```

客户端配置：

```text
URL: http://<MCP_HOST>:8790/mcp
Header: Authorization: Bearer <DS_MCP_HTTP_API_KEY>
```

客户端只保存 HTTP API key。DS Access Token 不进入客户端、模型上下文、仓库或日志。

部署入口在启动时将干净的 `main` checkout 快进到 GitHub 最新提交。HTTP MCP 每日首次受保护请求也会检查；发现更新后会回 503/`Retry-After: 2`，完成当前响应并等待在途请求结束后重启进程；客户端适配层需按 `Retry-After` 策略重试。合并到 `main` 后可用带 `DS_MCP_GITHUB_WEBHOOK_SECRET` 的 GitHub push webhook 立即触发同一更新流程。Skill checkout 每次 Skill 任务开始时运行 `python3 scripts/update_checkout.py`；若更新，重新读取更新后的 `SKILL.md` 再操作。静态 Skill 副本需首次用安装器转换为 Git 管理目录；带 `--replace-static-copy` 时会保留原目录备份。

## 运行维护

HTTP MCP 的普通管理端点需 `x-api-key` 或 `Authorization: Bearer`；GitHub webhook 单独用 HMAC 签名：

- `/healthz`：健康状态和优化摘要
- `/metrics`：请求量、错误率、p95 和建议
- `/admin/reload`：热加载 runtime JSON 配置
- `/admin/source/repair`：受控源码修复上传，默认关闭
- `/admin/github/push`：GitHub main push 更新触发器

源码修复只推送 `repair/ds-mcp/*` 分支，必须修改允许目录并与基线 `test_ds_mcp.py` 一起通过回归测试（不能跳过）；补丁上限 1 MiB，不允许符号链接或 `..`。源码上传后由 supervisor/systemd 重启进程；runtime 配置支持热加载，`autoReload` 可关闭自动读取。`/healthz`、`/metrics`、`/mcp`、管理接口均需 API key；运行配置中的 `maxRequestBodySize` 在每个请求上生效。

## 实例、资源与业务验证

项目、工作流及实例操作的授权由 DS Token 用户 ACL 决定；MCP 不叠加项目、工作流、动作 allowlist 或通用写入开关，仍执行 operation 契约、身份/状态、幂等、审计及写后回读校验。资源路径前缀白名单可选：配置后限制路径，留空时由 DS ACL 决定资源中心权限。启动/补数结果按 trigger 回读；不确定回执进入 `reconcile_required`。资源删除要求完整工作流引用扫描。只读实例诊断不修改 DS；业务验证器只调用服务端注册的 Python adapter，未注册时返回 `unverified`。审批和 reconcile 使用独立 operator key/allowlist，不能把该密钥放入浏览器或 Agent 配置。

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
