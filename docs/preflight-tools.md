# 工作流与资源绑定预检

以下均为模拟输入。工具只读取 DS 元数据，按需读取文本资源以核对摘要。预检不申请任务编码，不启动工作流，不证明有写入权限。DS 账号默认工作目录和项目 ACL 仍由 DS 决定。

## 单工作流预检

`dolphinscheduler_preflight_workflow` 继续接收原有的 `steps` 和可选 `resource_paths`。

- `resourceList` 和 Spark `mainJar` 同时指定 ID 与完整路径时，必须在指定租户的 FILE 目录中匹配同一文件。引用中明确提供的租户、类型也必须匹配。路径相同而编号不同、同一文件绑定多个编号、引用指向目录均不能通过。只传路径时仅验证该路径当前存在，无法检测同路径重建。仅传 ID 无法定位完整路径，预检标记未核实。目录查询显式限定租户与 FILE。`evidence` 分别标识 `tenantCode` 与 `type` 的证据来源。`response` 表示 DS 回显，`request_scope` 表示仅有已指定的请求过滤条件，不证明 DS 逐行回显，出现相反证据时阻止通过。
- 资源查询按完整路径精确匹配，每个租户目录最多读取 5 页，每页 50 行。目录缺行、总数变化、路径或 ID 重复时不确认通过。资源和子流程合计最多 20 项。
- `SUB_PROCESS` 复用部署校验并检查子流程依赖。固定版本须为同项目当前 ONLINE 版本，且存在于完整有效的版本历史中。没有固定版本时仍要求直接目标 ONLINE。`DEPENDENT` 预检复用目标与任务归属校验。
- `ready=false` 时检查 `checks`。`blocked` 表示目标不匹配或不可见，`unverified` 表示缺少充分证据。两种状态都应先核对再决定是否提交。

## 独立检查资源

`dolphinscheduler_validate_resource_bindings` 逐项核对同一租户的 1–20 项绑定。`resource_id` 推荐使用正整数字符串。`full_name` 使用规范完整路径。需要校验文本内容时可附带 `expected_sha256`，取自已认可的 `dolphinscheduler_get_resource_checksum` 结果。摘要对应 DS `viewResource` 的 UTF-8 文本，限 1 MiB，不适用于二进制 JAR。

```json
{"tenant_code":"demo","bindings":[{"resource_id":"123","full_name":"/demo/app.jar"},{"resource_id":"456","full_name":"/demo/example.sql"}]}
```

`items[].index` 从 1 开始，对应输入顺序。仅在每项 `status` 均为 `passed` 时 `verified=true`。工具不回显资源内容。绑定随时可能变化，提交写入前应重新核对。

## 同项目批量预检

`dolphinscheduler_batch_preflight_workflows` 接受同一项目的 1–10 份方案。每项字段与单工作流预检一致，项目编码在外层传入。每项最多 100 个步骤。按依赖顺序提供步骤，不要在脚本中嵌入凭据。

```json
{"project_code":"12","workflows":[{"workflow_name":"prepare","tenant_code":"demo","steps":[{"id":"p","name":"prepare","dependencies":[],"command":"echo demo"}]},{"workflow_name":"publish","tenant_code":"demo","worker_group":"default","steps":[{"id":"sub","name":"child","dependencies":[],"task_type":"SUB_PROCESS","task_params":{"processDefinitionCode":42,"processDefinitionVersion":2}}]}]}
```

各项独立执行并按输入顺序返回结果。顶层 `ready=true` 需要全部方案通过。项目、租户、工作组、数据源、环境、队列和能力目录及完整资源目录页仅在当前批次内复用。工作流详情和版本历史逐项重新读取。每个资源绑定独立核对，读取文本摘要后重新检查资源元数据。预检仍受客户端请求额度限制，出现未核实时请缩小批次，并检查 `dolphinscheduler_get_request_budget`。批量预检不会自动创建批次中尚不存在的依赖项。
