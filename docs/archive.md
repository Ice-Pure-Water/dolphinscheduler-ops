# 可信客户端的加密备份和离线恢复

只用本地 CLI，不向模型、MCP 或日志返回原始定义。使用 Python 3.12 以上及项目锁定依赖，运行时由安全环境注入 `DS_API_URL` 与 `DS_ACCESS_TOKEN`。示例中的目录请替换为个人独占的绝对路径，密钥与归档分开保管。文件必须在仓库外，不能是符号链接，读取仅允许当前用户拥有且组和其他人无权限的普通文件。密钥丢失无法还原备份。命令不会覆盖已有文件。

```bash
uv run --locked --project platform/apps/api python scripts/workflow_archive.py keygen --key /private/keys/ds.key
uv run --locked --project platform/apps/api python scripts/workflow_archive.py backup --key /private/keys/ds.key --archive /private/backups/demo.ds --project 12 --code 42
uv run --locked --project platform/apps/api python scripts/workflow_archive.py verify --key /private/keys/ds.key --archive /private/backups/demo.ds
uv run --locked --project platform/apps/api python scripts/workflow_archive.py restore --key /private/keys/ds.key --archive /private/backups/demo.ds --project 12 --tenant demo --name demo_restored
```

`backup` 只读取 DS 3.2.0 当前定义的 `data`，含任务参数与脚本，采用 cryptography 的 Fernet 在内存加密后写入本地文件。文件上限 48 MiB。备份不含独立的调度、外部资源文件、数据源配置和实例记录。`verify` 在本地检查密文和定义摘要，无法证明目标环境兼容。

`restore` 默认只生成预览。仅支持[导入契约](workflow-tools.md)能无损表达的定义，未知字段或不支持的节点直接拒绝。不可将备份视为任意工作流的一键还原。请先在隔离环境验证预览。目标不得重名，必须另取新名称，确认目标参数和源、目标摘要后，明确获授权才可在同一条命令追加 `--apply true --expected-digest <planDigest> --idempotency-key <唯一键>`。正式请求会重新核验和回读，只新建 OFFLINE 定义，不覆盖、发布、启动或恢复定时。结果未知时先回查目标，不要重放。

## 项目备份与恢复顺序

```bash
uv run --locked --project platform/apps/api python scripts/workflow_archive.py backup-project --key /private/keys/ds.key --archive /private/backups/project.ds --project 12 --tenant demo
uv run --locked --project platform/apps/api python scripts/workflow_archive.py verify --key /private/keys/ds.key --archive /private/backups/project.ds
uv run --locked --project platform/apps/api python scripts/workflow_archive.py plan --key /private/keys/ds.key --archive /private/backups/project.ds
uv run --locked --project platform/apps/api python scripts/workflow_archive.py restore --key /private/keys/ds.key --archive /private/backups/project.ds --code 42 --project 45 --tenant demo --name demo_restored --mapping /private/maps/demo.json
```

`backup-project` 读取指定项目在当前账号下可见的全部当前定义（1–1000 个）、按定义 ID 与编码核对的当前调度配置、任务显式引用的指定租户 FILE 资源。归档在内存中生成，Fernet 加密后独占写入，密文总上限 48 MiB。分页缺失、身份不一致、只有资源 ID 而无法绑定路径、权限不足或超限都会中止。读取期间应暂停编辑，DS 多次读取没有事务快照。不会备份历史版本、脚本中隐含的路径、未被引用的目录文件、数据源凭据或实例。

- 文本仅支持 txt、sql、py、sh、json、xml、properties、conf、yaml、yml、csv。按资源路径策略检查后保存 `viewResource` 返回的 UTF-8 文本和该文本的 SHA-256，每份上限 1 MiB。行尾可能被 DS 规范化。
- 默认只保存 JAR 等二进制及未识别类型的元数据，计入 `metadataOnlyCount`，不会调用文本查看接口。需通过可信存储另行保管和核对原文件。资源与调度配置只保存在本地密文，命令不上传资源、不创建或启用调度。
- `verify` 和 `plan` 均只读本地文件。`plan` 按 SUB_PROCESS 和 DEPENDENT 给出源定义编号的 `batches` 与 `order`。存在环、外部依赖、缺失任务或固定版本冲突时 `complete=false`，先处理 `cycle`、`externalDependencies` 和 `conflicts`。`complete` 只表示依赖图可排序且引用在归档内得到核实，资源内容、目标可用性与写权限需另行核对。
- 项目归档用 `restore --code` 逐个选择源定义，先恢复上游，再按已核实的新编号和版本准备每个下游的映射。同项目不传映射会保留原引用。上游上线需要单独授权。预览与提交均执行真实导入的完整目录和同名检查，重名或无法核实时拒绝。更换归档、目标或凭据后需要重新预览。

## 可选二进制备份

明确需要归档已引用的 JAR 等文件时，为 `backup-project` 追加 `--include-binary`。工具先核对目标目录中的文件身份和大小，再使用 DS 3.2.0 [downloadResource](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/ResourcesController.java) 下载。单个二进制文件最大 16 MiB，整个加密文件最大 48 MiB，包含 Base64 和加密开销。无法核实下载接口、身份、文件大小、附件响应或读取前后元数据时阻止生成归档。`binaryResourceCount` 和 `metadataOnlyCount` 分别标明已保存字节和仅有元数据的数量。摘要反映本次取得的内容，无法证明历史版本一致。

`extract-resource --key <密钥绝对路径> --archive <项目归档绝对路径> --resource <归档中完整资源路径> --output <仓库外绝对路径>` 只在本机解密指定资源。输出文件为明文，仅当前用户可读写，不覆盖现有文件，不执行或上传。文本为 DS 查看接口返回的 UTF-8 表示。请在受控目录使用并妥善保管。

## 跨环境或跨项目

恢复时使用目标环境凭据，提供 `--mapping /private/maps/demo.json`。只映射声明的结构化字段，禁止猜测 ID 或批量替换脚本。以下为模拟格式，实际文件仅填写定义中使用的映射。切换项目或 DS 地址时需明确映射每一项，即使目标值相同。无法映射或有剩余未使用映射时停止。目标资源和依赖必须预先存在，数据源类型不能自动切换。SQL、脚本内部的库名、路径和业务日期需由用户单独审核。

```json
{
  "workers": {"default": "worker-demo"},
  "sources": {"3": 9},
  "children": {"24": {"code": "52", "version": 3}},
  "dependents": {"12:44:10": {"projectCode": 45, "definitionCode": 77, "depTaskCode": 80}},
  "resources": {"/old/app.jar": {"path": "/new/app.jar", "id": 7}},
  "environments": {"123": "456"},
  "queues": {"old": "new"}
}
```

`dependents` 的键采用 `源项目:源定义:源任务`，目标必须同时指定项目、定义、任务。全流程用 `0`，禁止把全流程改成单任务或反向变更。同一源定义的目标项目和定义必须一致。预检复核目标上线状态、任务归属及传递依赖。仅接受现有 DS 3.2.0 插件契约支持的关系、检查间隔、失败策略与日期条件。

SWITCH 直接用源任务编号作为步骤 ID，创建时由序列化器把默认分支与条件分支绑定到新生成的任务编号。所有直接下游必须恰好覆盖一次。拒绝手填 SWITCH 编号映射、重复或缺失目标、非直连目标和不受支持的条件表达式。不会执行分支表达式。

归档读取遇到本客户端的 `rate_limited` 时，会按返回的等待秒数暂停后再读一次。其它错误直接停止。生成项目归档前再次核对目录中的编码及可用的名称、版本和状态。DS 不提供整个项目的原子快照，备份期间应尽量避免并发变更。
