# 时间范围、失败任务与运行健康度

四个工具均为只读。示例为模拟项目在北京时间 2026 年 1 月 1 日全天的调用参数。输出只含 ID、版本、状态、计数和时间等核对信息，不包含任务参数、脚本或日志正文。

## 选择统计窗口

`start_utc` 与 `end_utc` 要求明确的 UTC 偏移（`Z` 或 `+00:00`），窗口包含起点、不含终点，最长 366 天。`time_field` 可选 `startTime`（默认，按实际开始时间）或 `scheduleTime`（按 DS 标记的业务调度时间）。DS 返回无偏移时间时，请把 `ds_timezone` 设为 DS 服务器使用的 IANA 时区。未提供时区、时间缺失、夏令时出现歧义或不存在的时间会计入 `unknownTimeCount`，这类记录无法判断是否落在窗口内，结果会标明不完整。

明确时区的 `startTime` 查询可使用服务端开始时间筛选，起止各外扩一秒后按 UTC 再次精确过滤。时间边界处于夏令时重复区间、两端偏移不同、DS 未提供相应筛选契约或依据 `scheduleTime` 查询时，使用分页历史在本地核对。`scanned` 是实际扫描数，`total` 是落入窗口的记录数。每页 50 项，缺行、重复 ID、身份冲突、总数变化或超过扫描上限时不使用残缺分页推断结论。遇到单项查询失败，请检查窗口、权限及分页容量，分批重新读取。

## dolphinscheduler_list_instances_by_time_range

```json
{"project_code":"12","definition_code":"41","start_utc":"2025-12-31T16:00:00Z","end_utc":"2026-01-01T16:00:00Z","ds_timezone":"Asia/Shanghai","time_field":"startTime","max_pages":5}
```

按所选时间字段升序返回实例，同一时刻再按实例 ID 排序。最多 10 页，默认 5 页。缺少工作流版本或状态不明确时 `verified=false`。使用 `scheduleTime` 可能同时看到计划、手动运行、补数等实例，不能据此判定某次定时已实际触发。核对计划时另用 `dolphinscheduler_detect_missing_runs`。

## dolphinscheduler_get_workflow_health_report

```json
{"project_code":"12","definition_code":"41","start_utc":"2025-12-31T16:00:00Z","end_utc":"2026-01-01T16:00:00Z","ds_timezone":"Asia/Shanghai"}
```

汇总 `states`、`failed`、成功耗时中位数 `medianSuccessSeconds` 和参与耗时统计的样本数。与范围查询使用同一分页上限。只在有记录且证据完整、所有实例状态为 `SUCCESS` 时返回 `all_succeeded`。`failures_observed` 表示观察到 `FAILED` 或 `FAILURE`，即使部分证据缺失也保留这一发现。`other_states_observed` 表示存在运行中、停止或其他状态。无记录或缺少必要证据时标记 `unverified`。`businessVerified=false` 表示业务产出还需单独验收。

## dolphinscheduler_get_project_health_report

```json
{"project_code":"12","start_utc":"2025-12-31T16:00:00Z","end_utc":"2026-01-01T16:00:00Z","ds_timezone":"Asia/Shanghai","offset":0,"max_pages":4}
```

自动核对当前账号可见的目录，最多 250 个工作流。按工作流编码升序分组，每次最多 10 个。继续查询时使用 `nextOffset`，在目录可能发生变动时请重新核对编码。也可显式指定 `definition_codes`（1–10 个不同编码，不可附加非零偏移）。每个工作流最多扫描 4 页。`observedStatuses` 仅统计本次返回的工作流，不包含未扫描项。分组选取或手工指定工作流时顶层 `complete=false`，请按各项的 `verified` 和 `unverifiedReasons` 判断。工作流访问失败时保留可用项，不代表全部项目已验收。

## dolphinscheduler_batch_get_failed_tasks

```json
{"project_code":"12","definition_codes":["41","42"],"start_utc":"2025-12-31T16:00:00Z","end_utc":"2026-01-01T16:00:00Z","ds_timezone":"Asia/Shanghai","max_pages":3}
```

按指定顺序检查 1–10 个工作流，每个最多扫描 3 页。仅对窗口内状态为 `FAILED` 或 `FAILURE` 的实例查询失败任务。成功实例中过去的失败重试不在此次统计范围。整个调用最多核对 8 个失败实例，最多返回 200 项失败任务。超限、实例状态或版本变化、任务归属不明、重试数缺失、未定位失败任务或上游读取失败时均标明未核实。查看 `workflows[].details` 了解具体实例的结果。超过上限时，可缩小窗口或使用 `dolphinscheduler_get_failed_tasks` 逐实例补查。
