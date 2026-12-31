# 调度日历、漏跑检测和补数覆盖核对

三个工具均为只读。下列 `arguments` 使用模拟标识。项目、工作流和触发编码均传十进制字符串，避免大整数舍入。只使用指定账号可见的 DS 数据。结果不触发工作流，不提交补数或重跑。

## `dolphinscheduler_get_schedule_calendar`

```json
{"project_code":"12","definition_code":"42","start_utc":"2026-01-01T00:00:00Z","end_utc":"2026-01-08T00:00:00Z"}
```

按当前在线计划和各计划的时区、有效时间计算候选触发时间。输入 UTC 整分钟，窗口含起点、不含终点，最多 31 天。单个工作流限 20 条调度、1000 次触发。超出时返回错误，请缩短时间窗口。同一时刻触发的多个计划合并为一个 `events` 项，保留全部 `scheduleIds`。

使用与调度冲突检查相同的数字五段 cron 和六、七段 Quartz 子集。日期与星期二选一，复杂扩展表达式、缺失时区、未知状态等通过 `unverifiedScheduleIds` 标明。未核实的计划不参与预测。工作流不在线时，结果标为未核实。预测没有考虑历史配置、停机补触发、引擎跳过策略、节假日或夏令时歧义，不能证明实际产生了实例。

## `dolphinscheduler_detect_missing_runs`

```json
{"project_code":"12","definition_code":"42","start_utc":"2026-01-01T00:00:00Z","end_utc":"2026-01-08T00:00:00Z","ds_timezone":"Asia/Shanghai","grace_minutes":10,"max_pages":10}
```

日历窗口规则同上。`ds_timezone` 用于解释 DS 返回的不带偏移量的实例时间。`grace_minutes` 取 0–1440，默认 10。未来和宽限期内的计划不参与比较。`max_pages` 取 1–10，默认 10，每页 50 个实例。分页缺行、重叠、超限等情况停止核对。实例接口按原始目录分页，缩短查询窗口未必能减少目录页数。

以定时实例 `SCHEDULER` 的 `scheduleTime` 与计划时间精确匹配。失败的定时实例也算触发过。手动启动和补数不能抵消原计划的疑似缺口。遇到同秒多个计划或多个定时实例无法唯一匹配，时间、命令类型或版本证据不足，以及调度记录显示窗口开始后发生过变更等情况，`comparisonComplete=false`，不生成疑似缺口清单。

`matchedTimes` 和 `suspectedMissing` 只表示基于当前配置的观察。DS 当前调度接口无法证明每个历史时点的配置及上线状态，因此 `verified=false`，原因包含 `historical_schedule_not_proven`。请结合发布、调度变更和运行记录人工核实，勿直接根据疑似缺口发起补数。

## `dolphinscheduler_verify_backfill_coverage`

```json
{"project_code":"12","definition_code":"42","trigger_code":"9007199254740993","start_date":"2026-01-01","end_date":"2026-01-03","ds_timezone":"Asia/Shanghai","workflow_version":3}
```

仅查询原始触发编码一次。按指定时区将实例 `scheduleTime` 归入自然日期，含起止两天，限 1–31 天、500 个实例。可用 `workflow_version` 约束定义版本。若触发编码、定义、项目或版本冲突，或实例 ID 重复，返回错误。若尚未返回实例，或未回显触发编码、命令类型并非 `COMPLEMENT_DATA`、工作流版本混合、时间无法可靠解释、时间越界或结果不完整，则保留未核实原因，不判定已完成。

- `verified` 仅在回执可信、所有日期都有实例且执行结果明确时为真。失败也属于明确的结果。`allDatesObserved` 要求每个自然日至少有一个匹配实例。重复日期不能填补缺失日期。
- `dates` 给出每日 `success`、`failed`、`in_progress`、`not_observed` 或 `unverified` 以及实例证据。`allDatesSucceeded` 要求每天都有实例且所列实例全部成功。
- 不评估一天内每个小时的批次、非每日调度的例外日或业务表产出，`businessResultVerified` 始终为假。出现未齐或未完成状态时只重查原 trigger，勿自动重发写操作。
