# DolphinScheduler 实例监控工具

这 9 个工具均为只读。`verified=true` 仅确认本次查询范围内的证据，不代表业务数据正确。缺少证据时检查 `verified=false` 和 `unverifiedReasons`。标识冲突、重复实例、重复任务实例、越界请求和上游异常会返回工具错误。工具不启动或重试工作流，不读取日志正文、任务参数或变量池，也不访问 YARN 和 Spark 服务。

所有调用需提供 `project_code` 和 `definition_code`，使用正整数字符串，避免大整数舍入。单实例工具另需 `instance_id`，可用正整数 `workflow_version` 约束工作流定义版本。项目由 DS 请求路径限定，返回项目编码时还会核对。单实例最多处理 500 个任务实例。任务缺少归属、任务编码或版本时，结果标记未核实。

下列示例使用模拟标识。示例 JSON 为 `tools/call` 的 `arguments`。

## 从启动回执追踪实例

### `dolphinscheduler_track_trigger`

```json
{"project_code":"12","definition_code":"42","trigger_code":"9007199254740993","workflow_version":2,"expected_count":1}
```

按原始触发编码查询一次。可传 `workflow_version`，补数时显式指定 `expected_count`（1–50，默认 1）。检查工作流归属、版本、数量和实例唯一性。返回触发编码时校验是否一致。`pending` 表示实例未齐，稍后仅重查相同触发编码。`allTerminal` 仅在全部实例完成关联并处于终态时为真。比对数量无法证明每个业务分区已产出。

### `dolphinscheduler_wait_workflow_instance`

```json
{"project_code":"12","definition_code":"42","instance_id":"77","workflow_version":2,"timeout_seconds":15,"poll_seconds":2}
```

默认等待 15 秒、间隔 2 秒。允许等待 1–60 秒、间隔 1–15 秒，最多 30 次查询。第一次取得的版本约束后续观察。`outcome` 为 `terminal`、`suspended`、`timeout`、`poll_limit` 或 `unverified`。终态包括失败和停止，请再检查 `instance.state`。取消 MCP 请求只会取消等待，DS 继续运行。

## 任务证据

### `dolphinscheduler_get_failed_tasks`

```json
{"project_code":"12","definition_code":"42","instance_id":"77"}
```

返回当前响应中 `FAILURE` 和 `FAILED` 的任务实例编码、任务编码、版本、状态及重试次数。未提供重试次数时返回 `null`。工作流失败但未能定位失败任务时返回 `failure_not_localized`，不能据此判断全部任务成功。

### `dolphinscheduler_get_external_application`

```json
{"project_code":"12","definition_code":"42","instance_id":"77","task_instance_id":"101"}
```

可省略 `task_instance_id` 查询当前实例的全部任务。只接受归属和版本可核实的任务中 `appLink`、`appId`、`applicationId`、`appIds`、`applicationIds` 的完整 ID，支持数组和逗号分隔文本。识别 `application_数字_数字`、`app-数字-数字` 及 `spark-` 加 32 位十六进制字符。每字段最多 20 个，本次最多 100 个，保留 `sourceField` 供核对。URL、脚本、日志或任意描述不能作为 ID 证据。`externalStatusVerified` 始终为假。

## 时间和依赖分析

以下五个工具可传 `ds_timezone`。DS 时间无偏移量时请提供实际 IANA 时区，例如 `Asia/Shanghai`。时间统一输出为 UTC，耗时单位为秒。无法解析的时间、缺少时区、夏令时歧义或倒序时间不会推算为零。

### `dolphinscheduler_get_instance_timeline`

```json
{"project_code":"12","definition_code":"42","instance_id":"77","ds_timezone":"Asia/Shanghai"}
```

按任务提交时间排列，无提交时间时按开始时间排列。`queueSeconds` 取提交到开始的间隔，`durationSeconds` 取开始到结束的间隔。执行中任务缺少结束时间时保留已观察信息。

### `dolphinscheduler_get_critical_path`

```json
{"project_code":"12","definition_code":"42","instance_id":"77","workflow_version":2,"ds_timezone":"Asia/Shanghai"}
```

仅在成功实例与当前定义、任务版本和任务集合均匹配时计算。最多检查 3000 条关系，要求虚拟根边与实际根节点一致。遇到历史版本不匹配、分支未执行、同一任务多次尝试、时间缺失或依赖时序冲突，返回 `path=null` 和未核实原因。循环或非法边报错。结果为一条任务运行耗时之和最大的路径，`summedTaskSeconds` 不包含等待和排队时间。

### `dolphinscheduler_compare_instances`

```json
{"project_code":"12","definition_code":"42","instance_id":"77","other_instance_id":"78","ds_timezone":"Asia/Shanghai"}
```

按同一工作流下的任务编码对齐两个不同实例。分别返回状态、工作流版本、任务版本与耗时，`deltaSeconds` 为后者减前者。单侧未出现的任务在对应侧为 `null`，不能仅据此推断定义已删除。重复尝试导致任务无法唯一对齐时不返回任务对比。

### `dolphinscheduler_analyze_runtime_trend`

```json
{"project_code":"12","definition_code":"42","limit":20,"ds_timezone":"Asia/Shanghai"}
```

按定义版本分组算成功实例的耗时中位数。按开始时间选出每组最后一个样本，与该组其他样本中位数比较。样本不足或最新开始时间并列时不推断趋势。该工具及下方超时筛查均仅读取 DS 实例首页，`limit` 默认 20，范围 1–50，`scope` 给出样本和总量，不代表所有历史或全量在途实例。

### `dolphinscheduler_detect_stuck_instances`

```json
{"project_code":"12","definition_code":"42","limit":20,"threshold_seconds":3600,"ds_timezone":"Asia/Shanghai"}
```

筛查运行、提交或待调度等状态持续时间达到阈值的实例，默认阈值 3600 秒，可设 1 秒至 31 天。运行中按 `startTime`、其他在途状态按 `submitTime` 计龄。仅有单次观察，`progressVerified=false`，请结合多次观测、任务日志和外部应用状态再判断是否卡住。
