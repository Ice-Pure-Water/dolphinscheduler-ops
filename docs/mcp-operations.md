# MCP 运维工具使用指南

以下编码、租户和文件均为模拟示例。示例 JSON 是 `tools/call` 的 `arguments`。只读检查不能证明 DS 账号具备写权限。出现 `unverified`、`complete=false` 或分页不全时，请核实缺失项后再做变更。

## 依赖与版本

### dolphinscheduler_get_workflow_impact

```json
{"project_code":"12","definition_code":"42","additional_project_codes":["13"],"max_depth":5,"max_workflows":20}
```

分析可见当前定义中的 `SUB_PROCESS` 与 `DEPENDENT`。被调用或被依赖的工作流列入上游，引用方列入下游。结果包含深度、引用任务、版本和一个环示例。默认仅扫描当前项目，最多额外指定 4 个项目。每项目只查首 50 条目录，最多读取 40 个工作流详情、10 层、500 条引用。跨范围的目标不会自动读取。检查 `incompleteReasons`，范围外反向引用、条件分支实际运行和历史版本执行关系均不能由静态图确定。

### dolphinscheduler_compare_workflow_versions

```json
{"project_code":"12","definition_code":"42","from_version":3,"to_version":4}
```

省略 `to_version` 时与当前版本比较。工具通过最多 10 页、每页 50 条的历史日志确认版本。DS 3.2.0 的 [按版本号访问接口](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/ProcessDefinitionController.java) 会切换版本，本工具不会调用它。缺少历史定义时仅比较共有的元数据，`requiredSnapshots` 提示需要补充的 `from_snapshot` 或 `to_snapshot`。快照包含 `processDefinition`、`taskDefinitionList` 和 `processTaskRelationList`。请使用可信且已清理凭据的快照。工具检查身份与版本，无法独立验证快照内容真实性。结果列出任务及依赖边增删和变化字段，不回传 SQL、脚本和参数值。

## 上线前检查

### dolphinscheduler_preflight_workflow

```json
{"project_code":"12","workflow_name":"demo","tenant_code":"demo","worker_group":"default","steps":[{"id":"a","name":"extract","command":"echo demo","dependencies":[]}],"resource_paths":["/demo/resources/example.sql"]}
```

使用新建工作流的步骤格式，按依赖顺序提交 1–100 个步骤。复用定义生成校验，在本地使用临时编号。核对 DS 版本、项目目录、[租户](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/TenantController.java)、[Worker Group](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/WorkerGroupController.java)、SQL 数据源 ID 和类型、同项目子流程上线状态与指定版本，以及显式引用的资源路径。租户和工作组需要部署提供相应只读接口。每个分页目录最多核验 250 项，资源和子流程合计最多 20 项。无法读取目录、缺少默认配置、版本或资源无法核实时不会返回 `ready=true`。脚本内隐式依赖需通过 `resource_paths` 显式提供。不会生成真实任务编号或试写 DS。

## 运行监控

### dolphinscheduler_batch_workflow_status

```json
{"project_code":"12","definition_codes":["42","43"],"page_size":5}
```

每次查询同一项目 1–20 个不同工作流，每个取第一页 1–20 个实例。`observedStates` 仅汇总已返回的记录，单项错误保留在该项。`possibleDuplicates` 列出同一工作流调度时间相同的实例，重跑与补数也可能产生相同时间。请先核实实例原因。

### dolphinscheduler_analyze_task_failure

```json
{"project_code":"12","definition_code":"42","instance_id":"7","task_instance_id":"9","skip_line_num":0,"limit":200}
```

验证任务归属后对脱敏日志片段按规则匹配内存、权限、对象缺失、SQL、超时、网络和磁盘线索。每类返回最多五处参考行号和排查建议。脱敏或截断可能改变行号。未命中返回 `unknown`，可使用下一偏移继续分析。不返回日志正文，不自动重试或修复任务。

### dolphinscheduler_check_schedule_conflicts

```json
{"project_code":"12","definition_codes":["42","43"],"start_utc":"2026-01-01T00:00:00Z","hours":24}
```

指定 UTC 整分钟起点，窗口左闭右开，最长 168 小时。最多 10 个工作流、合计 20 条调度。按调度时区和起止时间检查在线调度的同秒碰撞，返回首次时间和总次数。支持数字五段 cron 及六、七段 Quartz 的常用数字、列表、范围和步长，Quartz 日期和星期需恰有一个 `?`。名称、`L/W/#` 等扩展表达式或缺失时区会标记未核实。结果以 `scheduleScanComplete` 为准，不预测任务运行时长重叠或引擎补触发。`history` 独立检查各工作流实例首页的重复调度时间，最多 20 条，不受预测窗口过滤。

## 资源中心

### dolphinscheduler_batch_upload_resources 和 dolphinscheduler_sync_resource_directory

```json
{"project_code":"12","tenant_code":"demo","target_dir":"/demo/resources","files":[{"relative_path":"daily/a.sql","content":"SELECT 1"}]}
```

两个工具默认预览。批量上传仅新建或跳过相同内容，同名不同内容会阻止整批。目录同步可更新同名文件，保留清单外资源。仅接受明确的非根 DS 目录，支持绝对路径、`hdfs://` 与 `s3a://`，不读取本地文件、不创建目录、不删除资源。配置资源前缀时同时受前缀限制。父目录须已存在。

1. 提交相对路径和文本清单。最多 50 项，单项最多 1 MiB，合计最多 4 MiB，另受 HTTP 请求体大小及每分钟请求额度约束。建议每批 3–5 个文件。
2. 审核 `items`、`planDigest`、`minimumApplyRequests` 和 `remainingRequests`。额度为即时估计，多页目录、长文件和并发调用可能消耗更多额度。
3. 取得明确授权后原样提交清单，追加布尔值 `confirm=true`、`expected_digest` 使用预览返回的 `planDigest`、`idempotency_key` 使用本批次唯一的 16–128 字符标识。变更基线后必须重新预览。
4. 逐项写入并回读校验。批次不具备事务原子性。出现异常会停止，之前的成功项保留。先回读实际状态，再针对剩余项重新预览，切勿直接更换幂等键重放。

## 部署核对

### dolphinscheduler_get_mcp_version

```json
{"limit":10}
```

返回模块加载时间、加载时提交、磁盘当前提交、是否需要重启及最近的本地 Git HEAD 变更（1–50 条）。仅查询本地 Git，记录来自 reflog，包含手动切换，不代表每次部署均成功。无 Git 或 reflog 时明确返回未知或无记录。远端自动检查状态请查看已认证的 `/healthz` 中 `optimization.githubUpdate`。
