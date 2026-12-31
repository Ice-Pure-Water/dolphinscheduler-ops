# 时间范围、失败任务与运行健康度

六个工具均为只读。示例为模拟项目在北京时间 2026 年 1 月 1 日全天的调用参数。输出只含 ID、版本、状态、计数和时间等核对信息，不包含任务参数、脚本或日志正文。

## 选择统计窗口

`start_utc` 与 `end_utc` 要求明确的 UTC 偏移（`Z` 或 `+00:00`），窗口包含起点、不含终点，最长 366 天。`time_field` 可选 `startTime`（默认，按实际开始时间）或 `scheduleTime`（按 DS 标记的业务调度时间）。DS 返回无偏移时间时，请把 `ds_timezone` 设为 DS 服务器使用的 IANA 时区。未提供时区、时间缺失、夏令时出现歧义或不存在的时间会计入 `unknownTimeCount`，这类记录无法判断是否落在窗口内，结果会标明不完整。

明确时区的 `startTime` 查询可使用服务端开始时间筛选，起止各外扩一秒后按 UTC 再次精确过滤。时间边界处于夏令时重复区间、两端偏移不同、DS 未提供相应筛选契约或依据 `scheduleTime` 查询时，使用分页历史在本地核对。每页 50 项。缺行、单片内重复 ID、身份冲突或分页总数变化时，拒绝将残缺分页用于推断。健康报告与批量失败任务仍采用单窗口严格校验，超出分页上限时请缩小窗口。

## dolphinscheduler_list_instances_by_time_range

```json
{"project_code":"12","definition_code":"41","start_utc":"2025-12-31T16:00:00Z","end_utc":"2026-01-01T16:00:00Z","ds_timezone":"Asia/Shanghai","time_field":"startTime","max_pages":5}
```

每批 `items` 按所选时间字段升序返回实例，同一时刻再按实例 ID 排序。`total` 仅计本批。需要全局排序时，收齐各批再排序。缺少工作流版本或状态不明确时 `verified=false`。使用 `scheduleTime` 可能同时看到计划、手动运行、补数等实例，不能据此判定某次定时已实际触发。核对计划时另用 `dolphinscheduler_detect_missing_runs`。

### 长窗口与断点续查

范围列表和下面两个统计工具使用相同的参数与续查规则。指定 `ds_timezone` 且可按开始时间筛选时，按 UTC 每 `slice_days` 天分片（默认 7，范围 1–31）。分片左闭右开，外扩重叠处的相同实例只计一次。同一分片内 ID 重复、跨片同 ID 的时间或统计证据冲突、页码或总数异常时，停止查询并报错。`scheduleTime`、未指定时区或分片边界存在偏移变化或歧义时，改为单次历史分页。DS 客户端若回退至全历史，可能在每片读取更多行。DS 分页没有快照保证，运行中实例发生变化时应重新查询。

1. 首次省略 `cursor`。`max_pages` 控制单次跨所有分片共读多少页，默认 5，范围 1–10。`pagesRead` 为本次页数，`scanned` 为累计读取行数（含外扩记录），`observed` 为累计窗口内不同实例数，`completedSlices` 和 `totalSlices` 标明进度。
2. 收到 `nextCursor` 时，保留原工具、项目、工作流、时间窗口、时区、时间字段和分片长度，将它作为下一次的 `cursor`。可以调整 `max_pages`。遇到 `rate_limited`，先等待 `retryAfterSeconds` 秒，后续从未读页继续。即使首个请求已无额度，也可取得游标。
3. 游标绑定当前服务进程与 DS 客户端，有效期 15 分钟。每个游标缓存最多保留 32 个检查点、合计 10 万个实例标识，超限淘汰最早的检查点。重启、过期、切换客户端或淘汰后须从头查询。每条续查链累计最多 1000 页（至多 5 万行），触顶仍有数据时 `hasMore=true`、`nextCursor=null`、原因含 `scan_limit`，请缩小窗口并尽可能启用开始时间筛选。
4. `coverageComplete` 表示页已读完且能判断每条记录是否在窗口内。结合 `complete`、`verified`、`unverifiedReasons` 检查统计证据。即使 `hasMore=false`，未知状态、缺失版本等仍可能导致结果无法核实。列表只合并每批新增 `items`，两个统计工具只取最新一批的累计值，逐批相加会重复计数。

## dolphinscheduler_get_execution_statistics

```json
{"project_code":"12","definition_code":"41","start_utc":"2025-12-31T16:00:00Z","end_utc":"2026-01-31T16:00:00Z","ds_timezone":"Asia/Shanghai","slice_days":7,"max_pages":3}
```

`states` 给出各状态计数。`succeeded` 仅计 `SUCCESS`，`failed` 计 `FAILED` 和 `FAILURE`，其他状态计入 `other`。`successRate` 和 `failureRate` 使用所有已观测实例作为分母，范围 0–1，无记录时为 `null`。耗时统计仅使用成功或失败且开始、结束时间有效的实例，返回 `durationSamples`、`averageDurationSeconds`、`medianDurationSeconds` 和 `maxDurationSeconds`。缺样本时对应统计量为 `null`，无观测时不判定业务成功。

## dolphinscheduler_analyze_failure_patterns

```json
{"project_code":"12","definition_code":"41","start_utc":"2025-12-31T16:00:00Z","end_utc":"2026-01-31T16:00:00Z","ds_timezone":"Asia/Shanghai","slice_days":7,"max_pages":3}
```

仅分析 `FAILED` 和 `FAILURE` 实例。`byUtcHour` 依据所选时间字段统计 UTC 小时，`byCommandType` 统计已知命令类型。`failureTypes` 仅采用实例明确提供的 `failureType` 值 `TIMEOUT`、`OUT_OF_MEMORY`、`NETWORK`、`PERMISSION_DENIED`、`SQL_ERROR` 或 `DISK_FULL`。若 DS 未提供该字段或值不在列表，归为 `UNKNOWN`，并标记 `missing_failure_type_evidence`。不从耗时或命令推断原因，不读取日志，不输出主机、人员、实例名或任务参数。`rootCauseVerified=false` 表示这些分布只用于排查。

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
