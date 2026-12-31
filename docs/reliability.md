# 迁移与运维验收

示例使用模拟编号。以下工具不写入 DS。请在具备对应读取权限的环境中运行，保留检查时间和范围。检查通过不代表具备写权限。

## 计算恢复顺序

`dolphinscheduler_get_restore_plan` 读取同一项目 1–40 个明确指定的定义。按 SUB_PROCESS 和 DEPENDENT 引用分批排列，先列出被依赖的工作流。`batches` 表示引用图中同一层的定义，不强制并行执行。`order` 是顺序列表。

```json
{"project_code":"12","definition_codes":["41","42"]}
```

`externalDependencies` 列出未在选择范围内的目标，`conflicts` 表示版本或任务绑定不匹配，`cycle` 给出一条环。发生循环时不返回可执行顺序。`complete=true` 只说明本次定义集合的静态引用可以排序，不证明环境、资源或业务日期正确。归档内的离线计算见[加密备份指南](archive.md)。

## 项目迁移预检

`dolphinscheduler_validate_project_migration` 比较同一 DS 连接上的源项目与目标项目，一次 1–10 项。读取源当前定义，检查源编码与版本、源依赖顺序、目标目录及本批同名冲突、创建契约可表达性和目标环境。每个工作流单独提交该定义用到的映射。跨项目必须显式提供全部映射，包括不变的默认工作组。映射字段见[归档说明](archive.md)。

```json
{"source_project_code":"12","target_project_code":"13","workflows":[{"definition_code":"41","target_name":"demo_copy","tenant_code":"demo","mappings":{"workers":{"default":"default"},"sources":{"3":9}}}]}
```

可在每个工作流中传入 `expected_source_digest` 固定源摘要。`ready` 要求源依赖计划完整，所有目标项均通过预检。源范围外的依赖需另行纳入核对。尚未在目标环境创建并上线的子流程不能通过检查。应分批处理依赖，按新编码更新映射再复查。该工具不会解析脚本内的隐式路径、自动发布或迁移业务数据。若两个项目位于不同的 DS 环境，请使用可信客户端的归档和映射预览。

## 操作历史

`dolphinscheduler_get_operation_history` 按作业创建时间降序返回同一 DS 地址和 Token 的本地作业。日期必须带 UTC 偏移，窗口左闭右开，最长 31 天。可用 `project_code`、`definition_code`、`status` 和 `limit` 筛选。指定工作流时必须同时指定项目。

```json
{"start_utc":"2026-01-01T00:00:00Z","end_utc":"2026-01-02T00:00:00Z","project_code":"12","limit":20}
```

单次最多返回 100 项，最多检查 2000 条带作用域标记的记录。若 `complete=false`，缩短窗口后重查。未绑定的历史作业、其他连接的作业及凭据轮换前的作业不可见。不会返回幂等键、请求参数和原始日志。作业状态与实际 DS 状态须分别核对，详见[操作核对](operation-tools.md)。

## MCP 自身健康

`dolphinscheduler_get_mcp_health_report` 默认只看本地提交、工具注册、数据库可读性、SQLite 分配容量、调用计数、额度与验收器数量。传入 `{"check_ds":true}` 后增加 DS 版本检查和项目首页只读探测，不输出项目列表。`healthy` 只覆盖已请求的项目，`dsChecked=false` 时没有探测 DS。指标为当前进程的汇总。工具不会清理数据库、修改版本、探测写入权限或判定业务数据正确。
