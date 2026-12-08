# DS 3.2.0 运维场景与能力边界

## 先布置、不执行与链路切换

用户只授权布置时：保存新定义为 OFFLINE，调度保持 OFFLINE，交付 code/version、任务与依赖、参数默认值、资源引用、待执行迁移项。运行探针、发布、补数及业务表写入均需要已有授权覆盖。

替换旧链路时先列出全部目标表写入者，包括父流程、独立调度和手工入口。切换方案明确映射/DDL 前置条件、旧写入者停用顺序、新链路启动顺序、回退条件。仅新定义保存成功不能证明切换完成；切换后核查实际触发入口与业务批次，避免双写。

## 实例、日志与通知证据

按父实例 → SUB_PROCESS 任务实例 → 子实例 → 失败任务追踪，记录各自 ID、definition code/version、业务日期、开始结束时间及状态。定义更新不会改写已经启动实例的版本。

实例、调度与版本列表必须按 total/分页结束条件读完；一页没有目标不能证明不存在。日志使用 skipLineNum 分页，设置最大页数/总行数，空页结束；日志仍增长或达到上限时报告截断。仅输出错误类别、任务 ID、时间和必要脱敏上下文，过滤密码、token、Webhook、连接串和 SQL 中的敏感值。

通知分别记录任务执行、供应商响应和接收端可见证据。HTTP 200 仍须检查供应商业务码；没有接收端证据时只能报告接口已接受，不能声称送达。重试前确认是否可能重复通知。

## StarRocks SQL 排障与写入重试

先读取实际 schema 与 JDBC 执行日志，再定位失败阶段。出现 planner timeout 时区分优化器超时、query_timeout 和 insert_timeout。需要修改会话配置且获得授权时，在现有 preStatements 上增量加入 SET new_planner_optimize_timeout = 30000；先核对目标 StarRocks 支持该变量及单位。保留已有语句，不修改全局配置。

SQL/API 超时后先核对实例与目标批次计数、业务键和样本，再决定重试。计数相同不能证明业务键或字段相同。数据验收至少覆盖业务日期、唯一键、重复/空值、关键状态分布与差异样本，并说明是否实际执行。

## 自动化能力范围

现有 ds_ops.mjs 包含 inspect、inspect-instance、show-sql、release、create-schedule、online-schedule、offline-schedule、update-definition、update-task、update-workflow-info。定义更新先用 `--dry-run true` 检查白名单 patch，再提交。SQL 支持 SQL 文本与 `description`/`localParams` patch；SHELL 支持 `rawScript`/`description`/`localParams`；SUB_PROCESS 支持 `localParams`/`processDefinitionVersion`。`update-task` 仅在任务唯一属于指定 OFFLINE 工作流且没有活动实例时调用 DS 单任务更新 API，由 DS 自行生成任务/工作流版本并同步依赖。`update-workflow-info` 仅通过 V2 API 更新说明并校验拓扑。写入后回读参数、版本与关系；失败时单次回读并停止，禁止盲目重试。

该 CLI 仍是受限场景脚本，不是通用 DS 客户端；写命令不会自动备份生产配置，也不替代操作者核验身份、活动实例、基线与定时归属。创建调度需要明确的 Cron、时区和有效期。更新失败后自动回读一次，核对版本未变后方可定位原因；先修复请求或接口问题，再单独预览和重试。

show-sql 导出的 SQL 可能敏感，只在授权诊断需要时保存到受控文件。inspect-instance 仅输出错误类别摘要，原始日志另按脱敏流程按需读取。


接口契约匹配、结构预检、保存回读、画布检查、运行结果和业务数据验收分别记录结论。生产环境不可用时交付离线结果并注明未完成的实测项目。
