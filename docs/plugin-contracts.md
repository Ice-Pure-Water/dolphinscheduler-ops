# DS 3.2.0 任务插件契约

这些用例已对照 Apache DolphinScheduler 3.2.0 官方代码，并在模拟 DS 中完成创建、原地更新和回读验证。示例 ID 为虚拟数据。使用前请确认目标部署的版本和插件能力。创建通过 `dolphinscheduler_create_workflow_offline` 的 `steps` 提交，原地修改通过 `dolphinscheduler_update_workflow_offline` 的 `task_updates` 提交。提交写请求前必须获得目标和动作授权。

## DEPENDENT

以下步骤等待项目 12、工作流 22 内的任务 99 在当日完成。`depTaskCode=0` 表示目标工作流整体。项目、工作流和任务编码也可由调用端以十进制字符串传入，防止大整数舍入。

```json
{
  "id":"gate", "name":"等待上游", "task_type":"DEPENDENT", "dependencies":[],
  "task_params":{"dependence":{
    "relation":"AND", "checkInterval":10, "failurePolicy":"DEPENDENT_FAILURE_FAILURE",
    "dependTaskList":[{"relation":"OR", "dependItemList":[
      {"projectCode":"12", "definitionCode":"22", "depTaskCode":"99", "cycle":"day", "dateValue":"today"}
    ]}]
  }}
}
```

两层关系均支持 `AND` 和 `OR`。单节点总计最多 20 项。检查间隔范围 1–3600，默认 10，仅支持失败即停止。支持官方 UI 与 `DependentUtils` 共有的时、日、周、月日期选项，包括 `currentHour`、`last1Days`、`thisWeek`、`lastMonth`。拒绝混用周期和日期。

预检和提交前按项目、定义、任务编码复核已上线的依赖。最多遍历 20 个目标定义，递归检查 DEPENDENT 及子流程。遇到环、超限、未知模式、间接依赖超出显式项目范围时停止。仅做静态核对，不推断某日的依赖任务是否已成功运行。删除工作流会扫描当前账号可见项目的 DEPENDENT 和 SUB_PROCESS 引用，检查不完整时拒绝删除。不可见项目需另行核实。

原地更新需明确版本，仅提交一个节点并完整替换 `patch.dependence`。不支持重建任务编码。新建和更新会将 `dependence` 编码为 DS 使用的嵌套 JSON 字符串。

## SWITCH

新建时 `nextNode` 填写后续步骤的 `id`，按任务编码分配结果映射。以下为一组 `steps`。`flag` 需由工作流提供有效数值。

```json
[
  {"id":"choose","name":"选择分支","task_type":"SWITCH","dependencies":[],
   "task_params":{"switchResult":{"nextNode":["other"],"dependTaskList":[
     {"condition":"${flag} == 1","nextNode":["one"]}
   ]}}},
  {"id":"one","name":"分支一","dependencies":["choose"],"command":"echo one"},
  {"id":"other","name":"默认分支","dependencies":["choose"],"command":"echo other"}
]
```

必须包含默认分支与至少一个条件分支。支持单变量与数值的比较，运算符包括 `==`、`!=`、`>`、`>=`、`<`、`<=`。工具不执行表达式。各目标必须唯一且完整覆盖直接下游。工具将 `switchResult` 序列化为嵌套 JSON 字符串。

原地更新需明确版本且仅提交一个节点。`patch.switchResult` 使用实际任务编码完整替换分支配置，保留 DAG。原有 `patch.remapTargets` 仍可单独修复一个失效目标编码。两个操作不能同时传入，不允许重建编码。

## SPARK

已有离线节点可修改 `mainArgs` 及执行资源字段。以下为 `task_updates` 示例。

```json
[{"task_code":"101","task_type":"SPARK","patch":{"driverCores":2,"driverMemory":"4g","executorCores":4,"executorMemory":"8G","numExecutors":5}}]
```

核心与执行器数量仅接受正整数。内存须为正整数加 `m`、`M`、`g` 或 `G`。拒绝修改 `deployMode`、`mainJar`、`others` 等字段。资源参数仍需符合实际集群约束。首次创建可参阅[升级说明](operations-upgrade.md)。

## 官方版本依据

- [TaskInstance 解析 dependence 与 switchResult](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-dao/src/main/java/org/apache/dolphinscheduler/dao/entity/TaskInstance.java)
- [DEPENDENT 字段和日期选项](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-ui/src/views/projects/task/components/node/fields/use-dependent.ts)
- [DependentUtils 时间窗口映射](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-task-plugin/dolphinscheduler-task-api/src/main/java/org/apache/dolphinscheduler/plugin/task/api/utils/DependentUtils.java)
- [SWITCH 执行顺序和默认分支](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-master/src/main/java/org/apache/dolphinscheduler/server/master/runner/task/switchtask/SwitchLogicTask.java)
- [SparkTask 执行参数](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-task-plugin/dolphinscheduler-task-spark/src/main/java/org/apache/dolphinscheduler/plugin/task/spark/SparkTask.java)
