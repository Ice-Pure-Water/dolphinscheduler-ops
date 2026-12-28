# 维护与发布

[返回首页](../README.md)

## 内容维护

1. 修改前核对本地 Skill 与仓库内容，文档保留当前支持的 API 契约和适用边界。
2. 修改接口规则时重新核验目标版本的 OpenAPI；不要把当前部署实测结论推广到其他版本。
3. 凭据不得写入 skill、脚本、示例、日志或提交。若计划公开仓库，先移除内网地址、实例标识和环境专属运行证据。
4. 同步更新 `README.md` 与 `docs/usage.md` 中受影响的安装、适用范围或退出码说明，避免入口文档与细节规则冲突。

## 验证

在仓库根目录运行：

```bash
python3 scripts/check_workflow.py --help
node --check scripts/ds_ops.mjs
python3 tests/local_api_smoke.py
git diff --check
```

[GitHub Actions](https://github.com/Ice-Pure-Water/dolphinscheduler-ops/actions) 使用 GitHub 托管的 `ubuntu-latest` runner，在 push 与 PR 时运行 Node CLI 语法检查和 Skill CLI 对本机 mock DS API 的回归。该 workflow 不启动或部署 MCP HTTP 服务，也不依赖自建 runner 或 DS 环境。远端是否已运行以对应提交的检查状态为准。

另需确认：

- Python 脚本语法有效，命令帮助可显示。
- Markdown 相对链接都指向仓库内存在的文件。
- 涉及 DAG 画布规则时，核对节点坐标覆盖全部 Task Code、主链与分支泳道符合依赖拓扑，并明确说明脚本预检不检测连线交叉，需由 API 回读后本机渲染确认。
- 更新 `check_workflow.py` 时，至少核对工作流详情与 Task 列表接口交叉验证、空/缺失/重复坐标、节点间距、关系端点和 Task 版本一致性；若目标部署可读，使用只读脚本预检确认实际回读通过。
- 待提交差异只包含本次 skill 变更，不含凭据、个人目录路径或不应上传的环境数据。
- 对运行脚本的验证使用静态检查或 mock，不为了验收文档而触发真实工作流或向部署执行写操作。

## 反馈与升级

1. 想积累使用反馈时，以 `DS_SKILL_FEEDBACK=1` 运行日常 CLI 包装器。本机应用支持目录的 `usage.jsonl` 只写入已知命令名和退出结果，预检发现问题记录为 `finding`。使用记录独立于仓库。
2. 使用 `python3 scripts/skill_feedback.py --threshold 3` 生成候选任务。同一命令重复报错达到阈值时，报告将列出命令和次数。计数只能帮助排序，接下来应先从当前环境契约和脱敏复现定位原因。
3. 当用户要求优化 Skill 时，Agent 先读候选报告，在本机模拟 API 中重现一项可解释的故障，再添加回归并生成可审阅差异。现有用例与新用例都通过后，整理修改说明和测试结果。
4. 发布时使用 [GitHub](https://github.com/Ice-Pure-Water/dolphinscheduler-ops) 的主题分支和 PR。候选报告只在本机生成，发布差异须经过审阅。

## Pull Request 发布

每项更新从主题分支提交并通过 Pull Request 合入 `main`；不要直接向 `main` 推送。PR 中说明变更范围、接口/版本证据和验证结果。合并后核对远端 `main` 提交与本地发布版本。

仓库管理员应为 `main` 配置保护规则并要求 Pull Request 合并。保护功能受 GitHub 仓库可见性和套餐限制；若 GitHub 拒绝为私有仓库启用规则，保持仓库私有并记录限制，待套餐支持后再配置，不要擅自公开仓库。
