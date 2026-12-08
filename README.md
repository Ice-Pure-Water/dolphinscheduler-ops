# DolphinScheduler 运维 skill

本仓库发布 `dolphinscheduler-ops` skill，通过交互式 CLI 初始化 DS Access Token 并安全写入本机 Keychain；初始化取得的服务地址和资源默认上传目录保存在仓库外的本机配置中，并由包装器注入环境变量。日常 API 只用 `token` 请求头。Skill 覆盖查询诊断、变更预览、受控写入和写后验收；本地 CLI 面向 DS 3.2.0，所有连接和写能力仍以目标服务 `/v3/api-docs` 为准。

本仓库还包含 [`platform/`](platform/)，用于构建基于 DolphinScheduler 原生能力的 Agent 任务管理平台。Skill 是可复用的 DS 操作能力层；平台提供本地 API、Agent 作业状态和工作台入口。平台不会替代 DS 的 DAG、调度或运行记录页面。

skill 的执行规则以 [`SKILL.md`](SKILL.md) 为准；安装步骤见[使用指南](docs/usage.md)，发布步骤见[维护说明](docs/maintenance.md)。

## 快速使用

从 GitHub 安装到 Codex 用户技能目录：

```bash
mkdir -p ~/.codex/skills
git clone https://github.com/Ice-Pure-Water/dolphinscheduler-ops.git ~/.codex/skills/dolphinscheduler-ops
```

安装后，在支持 Agent Skills 的助手中调用：

```text
使用 $dolphinscheduler-ops 检查目标工作流的定义、子流程引用和调度状态。先核对服务端版本和只读接口。
```

## 反馈与贡献

[GitHub 仓库](https://github.com/Ice-Pure-Water/dolphinscheduler-ops) 提供源码、Issue 和 PR。根据本机使用结果生成维护候选任务，见[反馈与升级](docs/maintenance.md#反馈与升级)。

在其他环境使用时发现问题，可直接[提交 Issue](https://github.com/Ice-Pure-Water/dolphinscheduler-ops/issues/new)；修复文档或脚本可从 GitHub 网页创建分支并提交 [Pull Request](https://github.com/Ice-Pure-Water/dolphinscheduler-ops/pulls)，不需要本机项目副本。合入 `main` 后，再从仓库更新 skill 安装副本。

提交时请提供 skill 提交版本、DolphinScheduler 版本、复现步骤和脱敏证据。不要附带密码、令牌、Webhook、内网地址、未脱敏 SQL 参数或原始日志。

## 运维能力

`projects`、`workflows` 和 `monitor` 提供目标定位、活动实例、运行历史、关联调度与触发预览。`inspect-instance` 诊断失败任务，`check-workflow` 检查 DAG 结构。部署、补数、实例处置与修复按 [执行与恢复](references/execution-runbook.md) 选择 CLI 或受控 REST API。

[运维场景与能力边界](references/recent-operations.md)覆盖 OFFLINE 布置、链路切换、实例日志与数据验收；[DS CLI](references/ds-ops-cli.md)提供查询与部分运维命令，并列出尚未自动实现的写入门禁。

Skill 自带 REST API 客户端与终端初始化脚本。日常调用由本机包装器注入 Keychain Token，直接使用配置的 DolphinScheduler 地址。

[REST API 能力目录](references/api-capability-map.md)列出项目、工作流、DAG、调度、实例、资源和监控能力，标明 CLI 覆盖程度及写操作验收要求。

## 文件导航

- [`SKILL.md`](SKILL.md)：适用范围、运维流程和安全边界。
- [`references/api-3.2.0-safety.md`](references/api-3.2.0-safety.md)：当前部署接口语义和副作用门禁；执行前仍需核验目标 OpenAPI。
- [`references/sql-global-parameters.md`](references/sql-global-parameters.md)：SQL Task 参数、日期、假成功排障及环境回归证据。
- [`scripts/check_workflow.py`](scripts/check_workflow.py)：受限接口白名单的只读结构预检，包含 Task 清单一致性和 DAG 坐标/依赖检查。
- [`agents/openai.yaml`](agents/openai.yaml)：助手界面元数据。
- [`docs/usage.md`](docs/usage.md)：安装、调用和脚本使用细节。
- [`docs/maintenance.md`](docs/maintenance.md)：校验、主题分支和 PR 发布流程。
- [`platform/README.md`](platform/README.md)：平台架构、开发启动和验证命令。

本仓库当前公开。部分参考内容源于私有部署环境；提交公开反馈或修复前，请去除凭据、Webhook、内网地址、实例标识和未脱敏运行证据。
