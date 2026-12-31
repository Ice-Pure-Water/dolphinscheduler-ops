# MCP 与 Skill 升级说明

本次使用 DS 3.2.0 接口源码、模拟响应和隔离数据库验证。部署方仍需确认已安装的任务插件、目录权限和接口版本。工具名均带 `dolphinscheduler_` 前缀。MCP 调用与本机 CLI 的执行开关相互独立。

## 兼容性

- [CLI](../references/ds-ops-cli.md) 写命令默认预览。`--dry-run`、`--dry-run true`、`--dry-run=true` 都不会写入。执行时保留原目标和补丁，删除预览参数，显式使用 `--apply true`。混合开关、未知参数和非法 SQL 目标会阻止提交。
- `discover_capabilities` 新增可选 `refresh=true`，强制重新读取 OpenAPI。默认缓存 300 秒。动作授权仍由 DS 决定。
- `write_resource_text` 更新时可传 `expected_sha256`，来自 `get_resource_checksum`。派发前再次核对资源 ID 与原文摘要。DS 未提供原子条件写，最后一次核对到派发间仍可能发生竞争。写后异常必须先回读。
- `get_task_log` 的 10000 字符总预算按整行截取，续读请使用返回的 `nextSkipLineNum`。单行仍限 500 字符，结果已脱敏，不可当作原始日志备份。分页工具在中间页或末页缺行时同时返回 `complete=false` 和 `hasMore=false`，应停止依赖完整目录的操作。

## 执行环境

| 工具后缀 | 用途与限制 |
| --- | --- |
| `list_tenants`、`list_worker_groups` | 返回可见租户编码、队列 ID 或工作组名称 |
| `list_environments`、`list_queues` | 返回环境编码、名称或队列标识，不返回环境配置 |
| `test_data_source` | 使用 DS 保存的正整数 `data_source_id` 发起连接测试，会实际连接对应服务。无需提交连接参数 |
| `get_task_capabilities` | 可选 `observed_types`，返回 `create`、`update`、`updateFields`、`singleUpdateFields` 和 `limitations`。未核验类型保持只读 |
| `list_business_validators` | 查询部署方已注册的验收器。空列表表示无可用业务规则，不能根据任务成功推断数据正确 |
| `get_request_budget` | 当前 DS 客户端每分钟剩余额度、等待时间和 OpenAPI 缓存年龄。客户端缓存最多 8 组连接身份，进程重启或缓存淘汰后计数重置 |

四个目录工具接受 `offset` 和 `limit`（默认 50，上限 100），按 `nextOffset` 续读。DS 接口返回完整列表后在 MCP 侧分页。目录可能并发变化，提交前重新核对身份。DS 未声明预期路径或 operationId 时停止。

### 新增离线节点

以下为模拟 `steps`，需另行指定工作流及项目。任务参数只用于离线定义，不会因此执行脚本。上线前用 `preflight_workflow` 核对资源、队列、租户、环境和工作组。

```json
[
  {"id":"p","name":"prepare","dependencies":[],"task_type":"PYTHON","task_params":{"rawScript":"print(123)","resourceList":[],"localParams":[]}},
  {"id":"s","name":"aggregate","dependencies":["p"],"task_type":"SPARK","task_params":{"programType":"JAVA","mainJar":{"resourceName":"/demo/main.jar"},"mainClass":"demo.Main","deployMode":"cluster","mainArgs":"","driverMemory":"2g"}}
]
```

PYTHON 使用 `rawScript`，更新仅接受 `rawScript` 和 `localParams`。新建 SPARK 支持 JAVA、SCALA 的 `.jar` 和 PYTHON 的 `.py` 文件，要求显式 `mainJar.resourceName`、`mainClass`、`deployMode` 和 `mainArgs`，不接收额外命令片段、内联脚本或 Spark SQL 模式。已有 SPARK 任务还可调整执行器数量、内存和核心数，详见[插件契约](plugin-contracts.md)。不要在参数中填写凭据。当前克隆工具仍按自身支持的任务类型检查。切换已固定版本的 SUB_PROCESS 目标必须显式指定同项目当前 ONLINE 版本，写前重新核实。

## 资源操作

- `get_resource_references(full_name, tenant_code, project_code?)` 核对可见项目当前定义中的显式引用。省略项目时扫描可见项目，结果不保证覆盖不可见项目或脚本内动态路径。ID、字符串路径、`fullName`、`resourceName` 和 `mainJar` 采用统一解析。无法完整确认时不删除。
- `get_resource_checksum(full_name, tenant_code)` 返回 DS `viewResource` 文本的 UTF-8 摘要，最多 1 MiB。该结果不能证明存储层二进制一致。
- `compare_resource_directory` 接受与批量工具相同的清单和 `mode=sync` 或 `upload`，仅比较清单内文件，不枚举目录额外文件。确认时调用对应的[批量工具](mcp-operations.md)。
- `create_resource_directory` 只创建单级目录。提交 `project_code`、`tenant_code`、`parent_dir`、`parent_id` 和 `name` 先预览。根目录 `/` 的父 ID 为 `-1`。非根目录需要实测 ID。确认时追加 `confirm=true`、`expected_digest` 等于预览 `planDigest` 和 16–128 字符的 `idempotency_key`。回读失败先人工核对。

## 服务运维

已鉴权的 `/healthz`、`/metrics` 不触发自动更新，不等待更新锁。等待现有请求排空最多 2 秒，超时后返回 `githubUpdate.status=deferred`，60 秒后由后续业务请求或已验签推送通知重试。业务请求等待更新锁超过 3 秒返回 503 和 `Retry-After: 2`。提交结果未知的写请求仍要先回读。

`/metrics` 的 `tools` 返回进程内每个具名工具的调用数、异常数、错误率和最近 128 个样本的 p95。工具正常返回的 `unverified` 等业务状态需另查结果。统计不记录参数、日志或账户。同一次工具调用内复用相同 DS 身份及超时配置的 HTTP 连接，调用结束时关闭。
