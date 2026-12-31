# 可信客户端的加密备份和离线恢复

只用本地 CLI，不向模型、MCP 或日志返回原始定义。使用 Python 3.12 以上及项目锁定依赖，运行时由安全环境注入 `DS_API_URL` 与 `DS_ACCESS_TOKEN`。示例中的目录请替换为个人独占的绝对路径，密钥与归档分开保管。文件必须在仓库外，不能是符号链接，读取仅允许当前用户拥有且组和其他人无权限的普通文件。密钥丢失无法还原备份。命令不会覆盖已有文件。

```bash
uv run --locked --project platform/apps/api python scripts/workflow_archive.py keygen --key /private/keys/ds.key
uv run --locked --project platform/apps/api python scripts/workflow_archive.py backup --key /private/keys/ds.key --archive /private/backups/demo.ds --project 12 --code 42
uv run --locked --project platform/apps/api python scripts/workflow_archive.py verify --key /private/keys/ds.key --archive /private/backups/demo.ds
uv run --locked --project platform/apps/api python scripts/workflow_archive.py restore --key /private/keys/ds.key --archive /private/backups/demo.ds --project 12 --tenant demo --name demo_restored
```

`backup` 只读取 DS 3.2.0 当前定义的 `data`，含任务参数与脚本，采用 cryptography 的 Fernet 在内存加密后写入本地文件。文件上限 8 MiB。备份不含独立的调度、外部资源文件、数据源配置和实例记录。`verify` 在本地检查密文和定义摘要，无法证明目标环境兼容。

`restore` 默认只生成预览。仅支持[导入契约](workflow-tools.md)能无损表达的定义，未知字段或不支持的节点直接拒绝。不可将备份视为任意工作流的一键还原。请先在隔离环境验证预览。目标不得重名，必须另取新名称，确认目标参数和源、目标摘要后，明确获授权才可在同一条命令追加 `--apply true --expected-digest <planDigest> --idempotency-key <唯一键>`。正式请求会重新核验和回读，只新建 OFFLINE 定义，不覆盖、发布、启动或恢复定时。结果未知时先回查目标，不要重放。

## 跨环境或跨项目

恢复时使用目标环境凭据，提供 `--mapping /private/maps/demo.json`。只映射声明的结构化字段，禁止猜测 ID 或批量替换脚本。以下为模拟格式，实际文件仅填写定义中使用的映射。切换项目或 DS 地址时需明确映射每一项，即使目标值相同。无法映射或有剩余未使用映射时停止。目标资源和依赖必须预先存在，数据源类型不能自动切换。SQL、脚本内部的库名、路径和业务日期需由用户单独审核。

```json
{
  "workers": {"default": "worker-demo"},
  "sources": {"3": 9},
  "children": {"24": {"code": "52", "version": 3}},
  "resources": {"/old/app.jar": {"path": "/new/app.jar", "id": 7}},
  "environments": {"123": "456"},
  "queues": {"old": "new"}
}
```
