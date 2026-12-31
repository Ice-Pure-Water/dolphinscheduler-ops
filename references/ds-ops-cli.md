# DolphinScheduler 3.2.0 CLI

日常 API 使用 `DS_URL` + `DS_TOKEN`，通过 `token` 请求头认证；包装器从仓库外的本机初始化配置取得 `DS_URL`、`DS_DEFAULT_UPLOAD_DIR`，并从 macOS Keychain 注入 Token。首次签发按 [SKILL.md](../SKILL.md) 在终端交互完成。直接运行底层 CLI 时，须由受控进程注入环境变量，不能将凭据写入命令行、文件或日志。脚本重新读取 `/v3/api-docs`，只在版本为 3.2.0 且 operationId 匹配时工作。

## 预览与正式执行

所有修改 DS 状态的 CLI 命令都默认预览，包括发布、调度创建和上下线、工作流和任务修改、启动、补数、实例操作和资源上传。旧自动化命令如果省略执行参数，升级后将只返回计划。请核对目标、计划和授权，再在同一命令中显式指定 `--apply true` 或 `--apply=true`。如果目标已处于请求状态，发布和调度命令返回 `changed=false`。

- 预览可省略开关，也可使用 `--dry-run`、`--dry-run true`、`--dry-run=true` 或 `--apply false`。`dryRun=true` 表示未提交变更。
- `--dry-run false`、裸 `--apply`、同时指定两个开关、未知选项和参数缺值均会报错。重复选项仅允许用于启动和补数的 `--global-param`。
- 参数值以 `--` 开头时使用 `--description=--示例` 这类写法，避免被误读为选项。

## 项目、工作流与任务监控

```bash
python3 scripts/run_with_keychain_token.py ds-ops projects --search PROJECT_NAME
python3 scripts/run_with_keychain_token.py ds-ops workflows --project PROJECT_CODE
python3 scripts/run_with_keychain_token.py ds-ops monitor --project PROJECT_CODE --code WORKFLOW_CODE --from '2035-01-01 00:00:00' --to '2035-01-31 23:59:59' --preview-next true
```

搜索结果可能包含重名或部分匹配，后续操作前用唯一项目和工作流代码定位目标。`monitor` 分别输出活动实例、已结束实例与调度。日期窗口按 DS 实例 API 解释，并约束两类实例。省略日期窗口可检查窗口之外仍未结束的实例。只有工作流和定时均为 ONLINE 时，才可用 `--preview-next true` 让 DS 计算接下来的触发时刻。预览使用无状态变更的 POST 接口，结果可能为空，也可能受引擎可用性和定时状态变化影响。[DS 3.2.0 调度控制器](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/SchedulerController.java)

## 发布和定时

```bash
python3 scripts/run_with_keychain_token.py ds-ops inspect --project PROJECT_CODE --code WORKFLOW_CODE
python3 scripts/run_with_keychain_token.py ds-ops release --project PROJECT_CODE --code WORKFLOW_CODE
python3 scripts/run_with_keychain_token.py ds-ops create-schedule --project PROJECT_CODE --code WORKFLOW_CODE --schedule '{"processDefinitionCode":WORKFLOW_CODE,"crontab":"0 0 16 * * ? *","startTime":"2035-01-01 00:00:00","endTime":"2099-12-31 23:59:59","timezoneId":"Asia/Shanghai","releaseState":"OFFLINE"}'
python3 scripts/run_with_keychain_token.py ds-ops online-schedule --project PROJECT_CODE --code WORKFLOW_CODE --id SCHEDULE_ID
```

以上命令只读取或预览。先 `inspect` 确认定义、实例和调度基线，获授权后在相应变更命令末尾加 `--apply true`。`release` 在状态变化前检查目标和活动实例，写后回读定义和调度。`create-schedule` 拒绝重复配置并回读 OFFLINE 状态、Cron、时区和有效期。上下线定时前，CLI 核对调度 ID 的工作流归属并检查活动实例，写后回读目标状态。需要验证工作流运行和业务结果时，另行查询实际实例、任务和结果数据。

## 其他已有命令与限制

实例诊断：`inspect-instance --id INSTANCE_ID`（也支持精确 `--name`）；SQL 导出：`show-sql --out FILE`；调度下线：`offline-schedule --id SCHEDULE_ID`。

定义修改支持先预览再提交：

```bash
node scripts/ds_ops.mjs update-definition --project PROJECT_CODE --code WORKFLOW_CODE \
  --sql-updates-file SQL_PATCH.json --task-params-updates-file TASK_PATCH.json --description '更新后的说明' --dry-run true
node scripts/ds_ops.mjs update-definition --project PROJECT_CODE --code WORKFLOW_CODE \
  --sql-updates-file SQL_PATCH.json --task-params-updates-file TASK_PATCH.json --description '更新后的说明' --apply true
node scripts/ds_ops.mjs update-task --project PROJECT_CODE --code WORKFLOW_CODE --task-code TASK_CODE \
  --sql-updates-file SQL_PATCH.json --task-params-updates-file TASK_PATCH.json --dry-run true
node scripts/ds_ops.mjs update-task --project PROJECT_CODE --code WORKFLOW_CODE --task-code TASK_CODE \
  --sql-updates-file SQL_PATCH.json --task-params-updates-file TASK_PATCH.json --apply true
node scripts/ds_ops.mjs update-workflow-info --project PROJECT_CODE --code WORKFLOW_CODE \
  --description '更新后的工作流说明' --dry-run
```

启动或补数命令可重复传 `--global-param name=value`，脚本按 DS API 格式将这些参数编码为 `startParams`。含 `=` 的值保留分隔符后的完整内容；参数会进入 DS 实例，执行前须在 dry-run 计划中复核，不能放入凭据。定义更新也可用单个 `--global-param name=value` 新增或替换全局 IN 参数。

SQL 补丁使用 JSON 对象，例如 `{"10":"SELECT 1","11":"SELECT 2"}`。每个键必须是当前工作流内唯一的正整数 SQL 任务编码，值必须是非空白字符串。任一项非法会在写入前拒绝整批修改。正式提交后逐项核对任务编码、类型、参数、版本和数量。回读异常时先核对 DS 实际状态，不自动重试。

任务参数 patch 是 `{ "TASK_CODE": {"rawScript": "...", "description": "...", "localParams": [...] } }`。SHELL 仅允许 `rawScript`、`description`、`localParams`；SQL 仅允许 `description`、`localParams`；SUB_PROCESS 仅允许 `localParams`、`processDefinitionVersion`。未知任务、字段或字段类型会在写请求前拒绝。所有 taskParams 按 DS 的字符串 JSON 字段编码，提交时保留原 task version：DS 3.2.0 的 `saveTaskDefine` 按 `(taskCode, version)` 判断更新，并为变更任务生成下一版；客户端预先递增会被当成新任务版本。任务匹配与版本判定依赖 code/version；CLI 对变更任务省略版本日志 ID，不能将此当作已证实的故障修复；依赖关系保留 code/version 和条件，但不提交数据库关系 ID，由 DS 为新关系行生成 ID。更新 API 的 OpenAPI 把参数声明为 query；为避免两个大 JSON 数组触发网关 414，CLI 将 `name`、`globalParams`、`locations` 等标量放在 query，仅将 `taskRelationJson` 和 `taskDefinitionJson` 放入 URL-encoded form body，并在提交前核对全部字段仍受当前 OpenAPI 契约支持。dry-run 显示工作流基线、将发生的任务版本变化和修改字段，不发送写请求；正式更新后回读定义版本、任务参数、任务/边版本及数量。更新失败后 CLI 自动回读一次并停止，不自动重试。实现依据：[DS 3.2.0 `saveTaskDefine` 和 `saveTaskRelation`](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-service/src/main/java/org/apache/dolphinscheduler/service/process/ProcessServiceImpl.java#L1928-L2103)。

`update-task` 用于单个 SQL/SHELL 任务参数变更：必须指定所属工作流，工作流必须 OFFLINE 且无活动实例；命令会扫描项目内所有工作流，只有该任务唯一属于目标工作流时才可继续。先成功读取 task-definition 详情，再调用更新接口。详情查询失败时停止写入并报告存在性未知；按 [保存失败诊断](update-failure-diagnosis.md) 收集证据，不从通用错误码推断缺行或自动创建新任务。每次只处理一个 `TASK_CODE`，正式写入前先 dry-run。遇到其他工作流引用、多个引用、写后版本或参数不符时立即停止。

`update-workflow-info` 只通过 V2 API 修改工作流说明；须先 OFFLINE 且无活动实例，写后检查定义版本、节点 code 集合、关系数量和关系归属版本。

上线修改前先核对活动实例为零、定义 OFFLINE，并保留关联定时状态；更新后按原 Cron/时区恢复 ONLINE。命令均需 project/code，并遵守 SKILL.md 的写操作基线和状态恢复顺序。

实例和调度列表现在遍历分页，分页异常或超过 1000 页时报错；日志摘要仅覆盖前 2000 行，不能据此排除后续错误。定义修改与发布的自动化门禁仍不完整，详见 [能力范围](recent-operations.md#自动化能力范围)。这些命令的存在不代表完成了生产运行验证。
