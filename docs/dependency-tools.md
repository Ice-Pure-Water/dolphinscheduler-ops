# DolphinScheduler 工作流依赖与删除检查

三个只读工具均接受 `project_code` 和 `definition_code` 两个正整数串。以下示例检查项目 12 的工作流 44。

```json
{"project_code":"12","definition_code":"44"}
```

| 工具 | 如何判断结果 |
| --- | --- |
| `dolphinscheduler_validate_recursive_dependencies` | `complete` 和 `valid` 都为真时，`dependencies` 列出已核验的全部目标项目和工作流编码。失败时查看 `reason`。 |
| `dolphinscheduler_get_reverse_dependencies` | 检查 `complete`，再查看 `projectCount`、`workflowCount` 和 `references`。每条记录给出来源项目、工作流、任务编码和类型。 |
| `dolphinscheduler_preview_workflow_deletion` | 包含反向引用结果。查看 `canDelete`、`blockers`、`releaseState`、`version`、`scheduleCount` 和 `instanceCount`。`expectedInstanceCount` 是实际删除时需要核对的可见历史实例数量。 |

## 递归检查

根工作流可以离线。创建预检、变更预览、创建和任务参数更新使用相同的递归检查，实际写入前重新读取。更新检查合并补丁后的全部依赖，仍要求更换已固定目标时显式指定版本。

- 按项目和工作流编码识别节点。当前路径回到任何祖先都构成环，包括根以外的 B → C → B。不同路径可以共用已检查的工作流。每条边都检查任务归属和版本要求。
- `SUB_PROCESS` 只允许同项目、当前已上线的子流程。指定版本时需与当前版本一致，并在完整版本历史中查到。
- `DEPENDENT` 可以直接声明其他项目。间接引用范围限于根项目及根定义直接声明的依赖项目。单节点更新时，补丁引用的子图仅可访问根项目和该节点直接声明的项目。`depTaskCode=0` 表示整个工作流。
- 每次最多校验 20 个不同的依赖工作流。一个定义须有 1–1000 个可识别任务。无法读取、任务列表不完整、依赖参数不受支持或超限都会使核验失败。

## 删除前核对

反向扫描逐页读取当前账号可见的所有项目和当前工作流定义，包括离线定义。直接引用类型为 `SUB_PROCESS`、`DEPENDENT` 或共享任务 `SHARED_TASK`。其他项目的子流程只提供工作流编码且在来源项目找不到该编码时，匹配目标编码的记录会标记 `ambiguousProject=true` 并阻止删除。扫描不覆盖账号不可见的项目、历史版本或脚本中的动态调用。

分页每页 100 条，每个列表最多 50 页。扫描合计最多 5000 个工作流、5000 条引用。任何列表缺页、身份冲突、详情不可见、引用无法解析或超限都会返回 `complete=false`。删除预览此时返回 `canDelete=false`，实际删除也会停止。

只有工作流离线、无任何调度、无活动或未知状态实例且无反向引用时，预览才返回 `canDelete=true`。历史实例会随删除一起清理，应核对数量后再决定是否授权。预览不验证写权限，也不会执行删除。实际删除会在授权前和提交前分别扫描，复核工作流、调度和历史实例数。DS 多次读取之间没有原子快照，请避免并发修改相关定义。
