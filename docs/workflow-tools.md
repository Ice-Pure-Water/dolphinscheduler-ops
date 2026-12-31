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

先调用 `dolphinscheduler_snapshot_workflow`。部署后将原 `snapshotId` 作为 `snapshot_id` 传入 `dolphinscheduler_get_deployment_diff`，使用相同的 `project_code` 和 `definition_code`。可传 `expected_version` 及 `expected_digest` 核对预期的当前版本与完整定义摘要。未给预期时 `expectationMatched` 为空。返回定义状态、任务和依赖边增删及变化字段名，不输出原文。`definitionChanged` 覆盖完整定义，时间等非比对字段变化也会影响完整摘要。缓存有效期、账号与对象隔离和快照工具一致。`schedule` 附带当次调度观测，不参与 `expectationMatched`。资源实际内容和业务产出需另查。

### 调度观测历史

`dolphinscheduler_get_schedule_history` 返回本进程采集的调度配置，**不代表 DS 完整历史**。按服务地址、Token、项目和工作流隔离，保留最近使用的 64 组，每组至多 32 次成功观测。重启、切换进程或凭据、缓存淘汰都会导致历史不可见。时间 `observedAt` 为本地读取完成的 UTC 时间，不能据此推断 DS 的实际修改时间、修改人或两次观测间发生过哪些操作。

```json
{"project_code":"12","definition_code":"41","limit":10,"refresh":true}
```

- `refresh` 默认开启。传 `false` 只查缓存，`current=null`。`limit` 范围为 1–32，默认 10。`items` 按采集时间倒序，`hasMore` 仅指缓存内还有更早记录，`complete` 始终为 `false`。
- `snapshot_workflow`、`get_deployment_diff`、`verify_deployment_result` 和本工具分别产生 `snapshot`、`diff`、`verify`、`query` 观测。读取定义 ID 后按工作流查询调度，每页 20 条，最多 5 页。结果包括工作流版本、定义 ID、调度 ID 与发布状态、配置摘要。`comparison` 对照同一定义 ID 的上一次成功观测，首次观测为空。只返回变动字段名，不返回表达式、时区、租户、工作组或参数原文。
- 定义 ID 缺失、权限不足、身份冲突、分页不完整、缺少调度状态、表达式或时区等情况会标记 `available=false`，不写入历史。历史为空无法证明从未配置调度。只有完整成功的空列表才表示本次未观察到调度。快照及差异工具仍可返回已核实的定义结果。

### 部署结果验收

部署前保存 `dolphinscheduler_snapshot_workflow` 的 `snapshotId`。检查 `snapshot.schedule` 和 `snapshot.bindings` 各项的 `available`。部署后用同一连接与账号调用 `dolphinscheduler_verify_deployment_result`。以下示例要求版本为 3，仅超时和任务 31 的参数发生变化，调度、环境和资源绑定保持原样。

```json
{
  "project_code":"12",
  "definition_code":"41",
  "snapshot_id":"部署前返回的 snapshotId",
  "expected_version":3,
  "expected_changes":["metadata.timeout","tasks.31.taskParams"]
}
```

`expected_version` 必填。`expected_changes` 是精确字段路径集合，省略表示不允许所比对的字段变化。可填 `metadata.releaseState`、`tasks.31.workerGroup`、`relations.0.31.conditionParams` 等。任务或边整体增删使用 `tasks.31.added`、`relations.31.32.removed` 等。`taskParams` 作为一个字段比较。生成的版本引用、操作时间等字段不计入路径。未知扩展字段变化以固定名称 `otherFields` 或 `otherSections` 提示，不回显实际键名，不能直接放行。`actualChanges`、`unexpectedChanges`、`missingChanges` 分别列出实际、额外和未发生的预期变化。

仅校验字段名不能证明修改后的具体值符合预期。需要确认目标值时，请传入独立可信的目标完整定义摘要 `expected_digest`。三个可选目标摘要默认取部署前快照，对应关系如下。摘要均为 64 位小写十六进制。添加或移除任务也会改变按任务编码汇总的绑定摘要。

| 预期参数 | 快照字段 | 核对内容 |
| --- | --- | --- |
| `expected_schedule_digest` | `snapshot.schedule.digest` | 定义 ID、各调度 ID、状态、表达式、时区、起止时间和返回的策略、执行环境等配置 |
| `expected_environment_digest` | `snapshot.bindings.environment.digest` | 工作流 tenantId 与任务工作组、环境编码，支持默认环境 -1 |
| `expected_resource_digest` | `snapshot.bindings.resources.digest` | 任务及参数中的 resourceIds、resourceList、mainJar，保留引用位置及 ID 与路径的配对 |

`checks` 按项返回匹配结果，`evidence` 提供三组前后观测及目标摘要。调度中的 `comparison` 始终指相邻成功观测，验收的 `changed` 和 `matched` 分别依据指定基线与目标摘要。若任一项明确不符，`verified=false`。缺证且无明确不符时 `verified=null`。只有全部检查通过时 `verified=true`。任一侧无法核实调度、环境或资源绑定（如资源只有 ID 无路径）时 `complete=false`，请查看 `unverifiedChecks`。定义与调度分次读取，不保证原子性。验收仅反映回读的静态配置，不能证明环境可用、文件内容一致、部署动作归属或业务执行成功。

## 大目录续查

单项目搜索结果含 `nextCursor` 时，原样保留项目、搜索词和状态，带 `cursor` 读取下一批。结果仅含当前批次。每个游标仅使用一次，进程内保存 10 分钟，最多 32 个待续查游标。累计最多扫描 10000 条。跨页重复、页码异常、条数变化、凭据变化、重启或 `restartRequired=true` 时丢弃已读结果并重新读取。单页 `complete` 不能独立证明此前所有页面已读。多项目搜索遇到未完成项时逐项目重查。DS 不提供跨页事务快照，写前仍要重新核实对象。
