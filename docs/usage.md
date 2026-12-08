# 使用指南

[返回首页](../README.md)

## 适用场景

使用 `dolphinscheduler-ops` 处理 DolphinScheduler 资源、工作流定义、工作流实例、任务实例和运行日志的查询或运维。开始前先确认目标地址、部署版本、项目和目标对象身份。接口路径、参数与副作用以目标部署的 OpenAPI 为准。

本 Skill 对应 DolphinScheduler 3.2.0。对生产写操作，必须先明确授权目标和范围，再查询当前状态、保存可回退基线、预览请求、执行并复查。加载 skill 不代表对发布、运行、重跑、删除等操作的授权。

## 与 Agent 工作台协作

本仓库的 `platform/` 是可选的 DS Agent 工作台和 MCP 服务。需要 Agent 使用具名只读 DS 工具时，先检查 [`platform/README.md`](../platform/README.md) 和 [Skill 集成约定](../platform/specs/003-agent-ds-orchestration/skill-integration.md)，再确认平台服务端的 DS 地址、Access Token 和项目白名单来自受保护配置。平台 MCP 可查询能力、工作流摘要、实例/任务状态、计划配置和脱敏日志，也可生成定义变更预览；预览不代表执行。

本机 Skill 的 Keychain Token 与平台服务端凭据是两套独立配置。不要把 Token 作为模型输入或 MCP 参数。定义发布、调度变更、运行控制、重跑、补数与修复，仍须通过本 Skill 的操作门禁及目标 DS API 回读；平台未实现的工具不应假定可用。真实 DS 权限需在目标环境单独验证，fake DS 回归不能替代真实验收。

## 安装

把本仓库根目录复制到 Codex 的用户 skills 目录：

```bash
mkdir -p ~/.codex/skills
cp -R ~/Downloads/projects/dolphinscheduler-ops ~/.codex/skills/dolphinscheduler-ops
```

如果目标目录已存在，先检查本地修改，再同步更新，避免覆盖本地专有内容。安装后在新会话调用 `$dolphinscheduler-ops`。

## 本地回归

在 macOS 安装 Python 3.10+ 和 Node.js 22+ 后，从仓库或 Skill 目录运行 `python3 tests/local_api_smoke.py`。脚本使用临时配置、模拟 Keychain 和本机回环 API。覆盖离线初始化、Token 注入、目录发现、实例分页、日志摘要、DAG 预检、变更预览、启动、补数、实例处置、上传校验、接口版本与失败退出。回归结果仅适用于模拟服务。真实 Token、资源写入、调度执行和自动修复需单独验收。

## 只读工作流预检

脚本 `scripts/check_workflow.py` 只面向文档已核验的 DolphinScheduler 3.2.0 API。运行前确认：

- Python 版本为 3.10 或更高。
- `DS_URL` 在首次初始化时从终端读取；`DS_DEFAULT_UPLOAD_DIR` 由 DS `GET /resources/base-dir?type=FILE` 自动取得。两者保存在本机配置，并由 CLI 包装器运行时注入。Skill 仓库不包含具体地址或目录。
- 日常认证使用 `DS_TOKEN` Access Token，请求头为 `token`，由 Keychain wrapper 安全注入。首次签发时，初始化脚本才会在终端隐藏读取密码并创建临时登录会话；不设置 `DS_USER` 或 `DS_PASSWORD`。
- `PROJECT_CODE` 和 `WORKFLOW_CODE` 是从目标环境确认的数字编码。
- 目标 `/v3/api-docs` 返回版本 3.2.0，且相关 `operationId` 与参考文档一致。

初始化与执行命令：

```bash
python3 scripts/init_ds_token.py
# 已有 Keychain Token 并希望复用时，不创建新 Token：
python3 scripts/init_ds_token.py --reuse-existing-keychain --environment ds-current
python3 scripts/run_with_keychain_token.py check-workflow \
  --project-code "$PROJECT_CODE" \
  --workflow-code "$WORKFLOW_CODE"
```

脚本检查当前工作流定义结构、工作流详情与独立 Task 列表的一致性、直接子流程和关联调度。它不会创建、修改或运行 DS 对象，也不检查所有父流程引用、活动实例、SQL 结果或业务数据。单 Task 详情接口返回 `50043` 时，脚本使用 `getNodeListByDefinitionCode` 读取完整 Task 清单并与工作流详情核对。

脚本可检查 `locations` 是否覆盖每个 Task Code、坐标是否重复或间距过近，并核对依赖边及 Task 版本，但不检测 DAG 连线交叉。每次保存工作流定义后都要运行脚本，修复所有坐标或拓扑问题后再结束操作。修改图布局或任务关系后，用 API 回读的坐标和依赖在本机渲染并检查 DAG。无法渲染时明确说明视觉核验未完成。

| 退出码 | 含义 | 后续处理 |
| --- | --- | --- |
| `0` | 预检完成，没有发现结构问题 | 仍需按目标任务验证业务逻辑和运行结果 |
| `1` | 预检发现需要人工核对的问题 | 检查脚本列出的结构问题，再决定是否修复 |
| `2` | 检查未完成，或目标接口与已核验契约不符 | 停止依赖本次结果的操作，先检查服务端版本和 OpenAPI |

退出码 `0` 只表示该脚本覆盖的结构检查没有报错，不代表工作流运行成功或业务验收通过。

## 参考资料怎么选

- 当前部署为 3.2.0 时，从 [`api-3.2.0-safety.md`](../references/api-3.2.0-safety.md) 查接口语义、副作用和操作前检查；使用前重新核对部署 OpenAPI。
- 排查 SQL Task 全局参数、日期或假成功时，阅读 [`sql-global-parameters.md`](../references/sql-global-parameters.md)。其中部署实测结论只适用于文档标注的环境与时间。

## 安全边界

脚本凭据只能由环境变量提供。日志可能包含密码、Webhook、SQL 参数或连接信息，输出时只保留必要的脱敏证据。GET 请求也可能改变状态；不能根据 HTTP 方法判断接口只读。遇到未知 `operationId`、接口版本不匹配、目标对象身份不符或响应异常时，停止后续写操作并重新查询状态。

## DS 3.2.0 运维 CLI

macOS 首次初始化时按 SKILL.md 的终端流程录入服务地址、默认资源目录并将新 Token 写入 Keychain；之后用 `scripts/run_with_keychain_token.py` 调用允许的只读/运维脚本，Token 不会显示在命令行或输出中。使用 Node.js 22+ 运行 `scripts/ds_ops.mjs`（需要原生 fetch 与 JSON 数字原文读取，以精确保留 DS 超大触发号）。命令、环境变量和限制见 [CLI 使用说明](../references/ds-ops-cli.md)。写命令运行前仍须完成 SKILL.md 的授权、基线与状态检查。布置、切换和排障流程见 [运维场景](../references/recent-operations.md)。
