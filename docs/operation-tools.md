# 按幂等键核对 DS 操作

写请求超时或客户端中断时，保留原幂等键。先核对本地作业，再检查 DS 的当前状态。下列两个工具只读，不改变作业状态，不触发重试，不根据对象不存在自动决定重发。审计仅记录查询结果分类。

## 查询本地记录

`dolphinscheduler_get_operation_status` 使用原始 `idempotency_key`，长度 16–128 字符。以下为模拟参数。

```json
{"idempotency_key":"example-operation-0001"}
```

`scopeVerified=true` 表示查到与当前 DS 地址及 Token 匹配的本地记录。`operation.localStatus`、`stage`、`revision`、`updatedAt` 及最近 20 次调用的操作名和结果用于核对执行过程。`callsTruncated` 表示还有更早的调用。`succeeded` 是本地操作记录状态，`reconcile_required` 表示派发后仍需核对。不要将二者直接用于判断业务结果。

本功能仅适用于升级后已建立连接绑定的作业。绑定利用原有审计表保存含随机作业 ID 的单向摘要，不写入 DS 地址和 Token 原文。历史记录、地址或 Token 变更、记录缺失及数据库不可读都可能得到 `unverified`。无法核实连接时不返回作业元数据。没有本地记录不能证明请求未派发。

## 只读回查当前状态

`dolphinscheduler_reconcile_operation` 使用相同的幂等键。按原作业类型选择额外参数。

| 作业 | 补充输入 | 核对范围 |
| --- | --- | --- |
| 项目创建、工作流删除 | 无 | 根据已有编码核对当前账号可见目录。`not_visible` 不能证明已删除 |
| 工作流定义、发布、下线、版本切换 | 无 | 当前版本及发布状态，适用时与目标状态或版本比较 |
| 调度启停 | 无 | 唯一调度 ID 及当前状态。不会将状态一致视作 Cron 等完整配置一致 |
| 实例动作 | 无 | 仅回查原实例及所属工作流、版本、当前状态 |
| 工作流启动、补数 | 补数需 `expected_count`，1–50 | 按原 trigger 查询一次。不推测缺失的 trigger，实例数量不能证明日期覆盖完整 |
| 单个资源写入、删除、创建目录 | 原 `tenant_code` 和 `full_name` | 核对绑定的完整路径及租户。文本写入可比较 DS 返回的文本内容摘要 |
| 批次或缺少目标编码的操作 | 无 | 仅供核对本地作业。资源批次另用 `dolphinscheduler_compare_resource_directory` 逐项核对 |

以下为模拟的资源回查参数。

```json
{"idempotency_key":"example-operation-0002","tenant_code":"demo","full_name":"/demo/a.sql"}
```

`observation` 描述这一次回查，`evidence` 为读到的有限字段。`pending` 表示尚未查获实例，`identity_mismatch` 表示目标身份不符，`unverified` 表示没有足够证据。当前状态可能受后续变更影响，两个工具均返回 `operationSuccessVerified=false` 和 `retryAllowed=false`。请结合原请求、回执、版本、实例和业务结果人工确认，勿更换幂等键盲目重试。
