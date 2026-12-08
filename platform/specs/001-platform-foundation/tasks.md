# 平台基础框架任务

**规格**：[spec.md](spec.md)\
**计划**：[plan.md](plan.md)

## 阶段一：基础结构

- [X] T001 更新项目开发约定，登记 Web/API/契约目录与本地命令。
- [X] T002 创建 Vue 3 + TypeScript + Vite 前端应用及依赖锁文件。
- [X] T003 创建 FastAPI 服务包、配置入口和本地运行说明。
- [X] T004 创建共享 Project/Task/Unit/Run JSON Schema 和 demo fixture。

## 阶段二：工作台与任务详情

- [X] T005 构建项目工作台页面，突出任务/模块/连接/运行入口及演示标记。
- [X] T006 构建 JP 官方周更任务详情和单任务 DAG。
- [X] T007 构建节点选择检查器，显示职责、版本、输入输出与后端类型。
- [X] T008 添加响应式布局和 API 不可用提示，不伪造实时状态。

## 阶段三：API 与联调

- [X] T009 实现 `/api/v1/health` 与 demo projects/tasks 只读端点。
- [X] T010 前端接入 API 查询；保留明确的 demo fixture fallback 与来源说明。
- [X] T011 更新 quickstart；进行前端构建和 API 本地读回验证。
- [X] T012 复核秘密/外部副作用边界，并记录验证证据。
