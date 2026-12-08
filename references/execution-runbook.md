# DolphinScheduler 3.2.0 执行与恢复

从配置的服务地址读取 OpenAPI 和用户身份，再按项目和工作流代码定位目标。下面的端点用于经授权的 REST API 操作，执行前用目标 OpenAPI 核对方法、参数与允许值。API 客户端只能使用已配置地址和 Token。

| 场景 | 入口 | 执行与验收 |
| --- | --- | --- |
| 部署工作流 | 项目下的 `/process-definition` | 创建前查同名对象和资源依赖。先保存 OFFLINE 定义。回读任务、依赖、版本、坐标和资源引用，再按授权发布。 |
| 资源目录和文件 | `GET /resources/base-dir`、`GET /resources`、`POST /resources/directory`、`POST /resources` | 从配置读取默认目录，核对租户和目标完整资源路径。上传前比较现有内容与引用，写后回读名称、路径和内容摘要。 |
| 人工启动 | `POST /projects/{projectCode}/executors/start-process-instance` | 核对工作流 ONLINE 状态和版本。提供 API 要求的 `processDefinitionCode`、`scheduleTime`、`failureStrategy`、`warningType`，并明确任务范围、运行参数和环境。提交后分页查询实例并确认唯一目标。 |
| 补数与回测 | 同启动端点，使用 OpenAPI 的补数命令类型 | 明确日期闭区间、时区、串并行、执行顺序和依赖传播范围。预览预计批次数、覆盖数据和重跑策略。执行后逐批核对实例、终态与目标数据。 |
| 停止、暂停、恢复、重跑 | `POST /projects/{projectCode}/executors/execute` | 使用精确的 `processInstanceId` 和 OpenAPI 中的 `executeType`。操作前读取状态、版本、外部计算和已写数据。操作后核对目标实例和任务状态。 |
| 预计触发 | `POST /projects/{projectCode}/schedules/preview` | 用已上线的 Cron、时区和有效期计算预览。到期后的实际实例以实例列表为准。 |

请求成功后的返回值可能是命令标识。实例尚未可查时，先在约定的查询窗口内读取定义代码、批次和实例时间。没有唯一证据时报告“请求已接受，实例待确认”。状态变更失败后先读回，禁止自动重发。

## CLI 预览与应用

以下命令默认只预览，授权覆盖具体对象和动作后，加 `--apply true` 发出请求。命令从 Skill 根目录运行。

```bash
python3 scripts/run_with_keychain_token.py ds-ops upload-resource --file LOCAL_FILE
python3 scripts/run_with_keychain_token.py ds-ops start --project PROJECT_CODE --code WORKFLOW_CODE
python3 scripts/run_with_keychain_token.py ds-ops backfill --project PROJECT_CODE --code WORKFLOW_CODE --from '2035-01-01 00:00:00' --to '2035-01-02 00:00:00'
python3 scripts/run_with_keychain_token.py ds-ops instance-action --project PROJECT_CODE --code WORKFLOW_CODE --id INSTANCE_ID --action retry-failed
```

- 上传在已核对的 FILE 根目录内创建新文件，单次最大 10 MiB。实际上传后按完整路径回查并核对 SHA-256。覆盖或删除采用单独的授权和操作流程。
- 启动、补数前确认定义 ONLINE 且没有活动实例。补数按 DS 时间解释日期，CLI 限制为不超过 30 天的闭区间并使用串行模式。核对预览中的工作组和租户，可显式提供 `--worker-group` 和 `--tenant`。
- 实例处置支持 `pause`、`stop`、`resume`、`rerun` 和 `retry-failed`，先验证工作流归属及当前状态。回读结果是当前观察值，终态需要后续查询。

## 跟踪实例与验收

启动或补数后保存返回的 `triggerCode`。CLI 通过 `GET /projects/{projectCode}/process-instances/trigger` 查本次提交的实例并校验归属。实例尚未出现时返回待确认状态。

```bash
python3 scripts/run_with_keychain_token.py ds-ops wait-run --project PROJECT_CODE --code WORKFLOW_CODE --trigger TRIGGER_CODE --expected-count 1 --wait-seconds 120
python3 scripts/run_with_keychain_token.py ds-ops wait-run --project PROJECT_CODE --code WORKFLOW_CODE --id INSTANCE_ID --result-check CHECK.json
```

补数使用事先确认的预期批次数，避免把已出现的部分实例当成全部完成。退出码 `0` 表示所有预期实例成功且已配置的结果检查通过，`1` 表示运行或结果检查失败，`2` 表示仍在等待。结果规则文件示例为 `{"taskCode":"TASK_CODE","output":"rows_written","equals":"42"}`。它只验证成功任务的 DS OUT 变量，独立业务验收仍需按业务口径读取目标数据。

## 失败处理与修复

1. 以工作流代码和查询窗口调用 `monitor`，用 `inspect-instance` 定位失败实例、任务和错误类别。子流程继续追到子实例和对应定义版本。
2. 区分参数、SQL、权限、资源缺失、外部计算和调度问题。证据只保留必要字段。参数问题按 [SQL Task 参数指南](sql-global-parameters.md) 检查运行值。
3. 生成修复提案，列出故障证据、目标版本、字段差异、影响范围、回滚点和验收条件。用模拟 API、结构预检或 CLI dry-run 核对提案。
4. 在具体修复动作和对象获授权后保存、回读并验证结构。若需要上线、启动或重跑，分别核对这些动作的授权范围。
5. 确定运行终态后，再按业务日期、目标分区和业务主键验收数据。失败时保留证据，并明确剩余处理事项。

参考 [执行器源码](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/ExecutorController.java) 和 [资源控制器源码](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/ResourcesController.java)。
