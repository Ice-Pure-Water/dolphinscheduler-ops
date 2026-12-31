# 工作流定义、版本与血缘工具

以下是 DS 3.2 工作流工具的模拟示例。示例只含虚拟编码和演示命令。生产调用应由受信任的客户端在安全通道提交，避免把脚本、参数和凭据粘贴到聊天或日志中。MCP 只返回结构、编码、类型、摘要与核验状态。工具不会将原定义、SQL 或脚本存入普通数据库。

## 保存与导出

- `dolphinscheduler_snapshot_workflow` 读取当前工作流，并在本进程保存脱敏结构快照。返回 `snapshotId`、`capturedAt`、`ttlSeconds` 和 `snapshot`。再次调用时附加 `previous_snapshot_id`，可以查看任务、关系的增删与摘要变化。比较前重新读取 DS，限定同一服务地址、Token、项目和工作流。
- `dolphinscheduler_export_workflow_definition` 生成可由调用端保存的 `ds-structure-v1` 结构，包含工作流版本、发布状态、按拓扑排序的任务编码、类型、依赖关系和摘要。`createCompatible` 只判断当前定义能否通过创建契约表达，不能证明目标账号有写权限。

两个工具接受以下参数。

```json
{"project_code":"12","definition_code":"41"}
```

进程缓存最多 64 份，每份保留 1 小时。重启、切换进程、Token 轮换或超出容量后需重新采集。需要长期留存时，请由调用端保管导出结果。摘要覆盖元数据、任务和关系，时间、顺序或 JSON 文本表示发生变化也可能改变摘要。摘要无法还原原文。脱敏结构的 `executable=false`，不能作为完整定义传入导入工具或 `dolphinscheduler_compare_workflow_versions`。

## 校验与新建离线工作流

`dolphinscheduler_validate_workflow_definition` 仅在本地校验。传入 `definition`，可附加 `expected_digest` 核对导出结果的 `snapshot.definitionDigest`。检查对象身份、编码、依赖端点、重复、环、任务版本引用、拓扑、任务配置和可表达性。`structuralValid` 表示基础图结构通过，`createCompatible` 表示可转换为新建步骤，`valid` 还要求所提供的摘要匹配。请另用上线预检确认环境和资源。

`dolphinscheduler_import_workflow_definition` 默认仅预览。要求在同一项目中新建不同名称的工作流。由用户通过受信任的客户端提供完整 `definition`，采用 DS 详情中的 `data` 对象格式。以下示例用于演示预览。

```json
{
  "project_code": "12",
  "workflow_name": "new_demo",
  "definition": {
    "processDefinition": {"projectCode": 12, "code": 41, "version": 2, "name": "demo", "releaseState": "ONLINE"},
    "taskDefinitionList": [
      {"code": 31, "name": "first", "taskType": "SHELL", "taskParams": {"rawScript": "echo demo", "resourceList": [], "localParams": []}}
    ],
    "processTaskRelationList": [{"preTaskCode": 0, "postTaskCode": 31}]
  }
}
```

1. 先核对 `source.definitionDigest` 与用户认可的源定义、目标项目、目标名称摘要及预期 DAG。名称摘要为目标名称 JSON 字符串的 UTF-8 SHA-256。预览检查目录和静态创建契约，不申请任务编码。
2. 获得明确授权后才可原样提交，追加布尔值 `confirm=true`、`expected_digest` 取本次预览返回的 `planDigest`、`idempotency_key` 使用 16–128 字符的唯一值。确认绑定进程、DS 连接、账号、完整输入和目标。跨进程或重启后请重新预览。
3. 提交复用 `Deployment.create`。目标已有同名对象或项目目录不完整时停止。新定义使用新编码，按任务依赖重新映射，读取并核实 `created=true`、`verified=true`、`releaseState=OFFLINE`。不会更新已有对象、发布、运行、复制调度或回滚。若结果不明，先按目标项目和名称回读，再核对审计。不要更换幂等键盲目重发。

仅接受创建契约能无损表达的 SHELL、SQL、SUB_PROCESS、PYTHON 和文件型 SPARK 子集，最多 100 个任务。SHELL 的 `localParams` 和 `resourceList` 必须显式为空数组。保留描述、全局参数、超时、执行方式、统一工作组、环境、重试和可映射坐标。显式提供坐标时要求覆盖全部任务。服务端重新生成对象身份、版本、作者与时间，目标名称和离线状态由本次创建决定。未知定义字段、不可映射参数、非默认条件边、非默认任务配置等均会拒绝导入。请勿通过直接删除未知字段来规避校验。调用方提供的完整定义仅作为输入，不自动从 DS 获取缺失脚本，不证明其与当前线上版本一致。

## 查询与分析

| 工具 | 参数示例 | 范围与限制 |
| --- | --- | --- |
| `dolphinscheduler_search_workflows` | `{"project_codes":["12","13"],"query":"demo","release_state":"ONLINE","max_pages":2}` | 1–5 个明确项目，按名称子串或精确编码、发布状态筛选。返回工作流编码和名称摘要。每项目最多 5 页，每页 50 条。异常或超限项目列入 `incompleteProjects`。 |
| `dolphinscheduler_batch_get_workflow_summary` | `{"project_code":"12","definition_codes":["41","42"]}` | 同一项目 1–20 个不同编码。返回版本、任务和边数量、发布状态、摘要。单项失败独立标记 `unverified`。关系计数包含虚拟起点。 |
| `dolphinscheduler_get_workflow_change_history` | `{"project_code":"12","definition_code":"41","max_pages":2}` | 最多 10 页，每页 50 条。只读分页历史，按版本倒序返回可用时间、数字操作者编码和相邻版本共有元数据的变化字段。缺少相邻版本时 `changedFields=null`。不会切换历史版本。 |
| `dolphinscheduler_get_workflow_lineage` | `{"project_code":"12","definition_code":"41","additional_project_codes":["13"],"max_depth":5,"max_workflows":20}` | 复用 `get_workflow_impact` 的项目范围和限额，提供 SUB_PROCESS、DEPENDENT 静态引用、目标任务 DAG 与目标 SQL 表读写线索。 |

血缘的 `sqlSignals` 只按简单 SQL 的 `FROM`、`JOIN`、`INSERT`、`UPDATE` 提取候选，表名与数据源编号组合后仅输出摘要。带引号、动态变量、注释和部分复杂语法会跳过，列入 `unparsedSqlTasks`。达到 500 个线索会截断。只看目标工作流 SQL，不解析脚本和运行时变量，不推断实际执行分支。静态线索可能漏报或误报，顶层 `complete=false`。`workflowImpact.complete` 单独表示工作流引用扫描在指定范围内是否完整。

## 核对部署前后差异

先调用 `dolphinscheduler_snapshot_workflow`。部署后将原 `snapshotId` 作为 `snapshot_id` 传入 `dolphinscheduler_get_deployment_diff`，使用相同的 `project_code` 和 `definition_code`。可传 `expected_version` 及 `expected_digest` 核对预期的当前版本与完整定义摘要。未给预期时 `expectationMatched` 为空。返回定义状态、任务和依赖边增删及变化字段名，不输出原文。`definitionChanged` 覆盖完整定义，时间等非比对字段变化也会影响完整摘要。缓存有效期、账号与对象隔离和快照工具一致。调度、资源实际内容和业务产出需另查。

## 大目录续查

单项目搜索结果含 `nextCursor` 时，原样保留项目、搜索词和状态，带 `cursor` 读取下一批。结果仅含当前批次。每个游标仅使用一次，进程内保存 10 分钟，最多 32 个待续查游标。累计最多扫描 10000 条。跨页重复、页码异常、条数变化、凭据变化、重启或 `restartRequired=true` 时丢弃已读结果并重新读取。单页 `complete` 不能独立证明此前所有页面已读。多项目搜索遇到未完成项时逐项目重查。DS 不提供跨页事务快照，写前仍要重新核实对象。
