# 平台基础框架实施计划

**功能编号**：001-platform-foundation\
**日期**：2026-12-07\
**规格**：[spec.md](spec.md)

## 摘要

搭建一个本机可运行的模块化平台骨架：Vue 3/TypeScript 工作台、FastAPI/Pydantic API、共享 JSON Schema、JP 官方周更示例任务与单任务 DAG。首期不持久化业务数据、不连接 DB/DS；后续以 Adapter 接入执行后端。

## 技术上下文

- **前端**：Vue 3、TypeScript、Vite、Vue Router、Vue Flow、TanStack Query Vue。
- **API**：Python 3.12+（当前本机 Python 3.14.3；以依赖实装兼容性确认）、FastAPI、Pydantic。
- **契约**：JSON Schema 文件为跨语言边界；前端类型暂以显式 TypeScript 定义维护，之后加生成校验。
- **存储**：首阶段无 DB；演示项目数据为版本控制下静态 fixture。
- **执行**：无；只展示静态示例，不模拟可能被误认为真实的 DS 成功状态。
- **验证**：前端 production build、API health/demo 请求；本任务不额外建立测试框架。
- **性能**：开发框架目标，不定义生产容量指标。
- **约束**：不连接外部数据库/DS，不加入秘密配置，不自动触发任务。

## 架构决策

1. Vue 作为前端主框架，Vue Flow 仅呈现单任务 DAG。
2. FastAPI 提供只读健康和示例数据 API；结构按路由、领域 schema、fixture 分层。
3. 首阶段采用单体 API + 独立进程入口的预留边界；不引入数据库、队列或部署集群。
4. 原型首页以项目任务管理为主，任务详情展示 DAG、选中单元检查器、输入输出、连接引用和运行说明。
5. 所有演示数据带 `isDemo`/`source` 提示；不伪装实时连接状态。

## 目录结构

```text
apps/web/                  Vue 前端
apps/api/app/              FastAPI 服务
packages/contracts/        JSON Schema
packages/demo-data/        仅演示的项目/任务定义
deployments/local/         后续本地容器配置
specs/001-platform-foundation/
```

## 风险

- 本机 Python 3.14 对个别依赖的 wheel 兼容：固定兼容范围并执行 import/服务启动验证。
- 图形布局与语义定义耦合：JSON 定义只存 node/edge/ports/config，viewport 独立。
- 示例数据被误认为运行态：UI/API 明确返回 demo 标记并展示提示。
- DAG 首屏化：首页任务治理为主，画布只在任务详情使用。
