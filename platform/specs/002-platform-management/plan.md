# 平台管理页面与本地可用功能实施计划

**功能编号**：002-platform-management\
**日期**：2026-12-07\
**规格**：[spec.md](spec.md)

## 摘要

将当前仅有的工作台演示页扩展为具备真实路由与本机持久化 API 的项目管理界面。分段交付项目、任务、连接、模块目录和运行监控页面，并增加 CRUD、模拟运行、审计、自动化测试和浏览器验收。所有页面通过 API 工作；API 只读写本机隔离 SQLite，不接外部业务库或 DolphinScheduler。

## 技术上下文

- **前端**：Vue 3、TypeScript、Vite、Vue Router、Vue Flow、TanStack Vue Query、Vitest、Vue Test Utils、jsdom。
- **后端**：FastAPI、Pydantic、SQLAlchemy 2.x、Alembic、SQLite（本地开发）。
- **测试**：pytest + FastAPI TestClient/httpx；Vitest + Vue Test Utils；Ego Lite 浏览器端到端验收。
- **存储**：`apps/api/data/platform-local.db`，由 `.gitignore` 排除；测试使用临时 SQLite DB。
- **外部系统**：明确禁止连接真实 DB/DS、提交真实任务或保存凭据；连接检查仅校验配置结构。
- **运行**：API/Web 只绑定 `127.0.0.1`。
- **性能**：首版仅面向本机单用户中小数据集；实现分页/limit 和基础索引。

## 分段设计

1. **基础路由与数据层**：实体、迁移、种子演示数据、统一错误和 revision 并发控制；添加 CRUD API。
2. **项目页**：项目列表、搜索、创建/编辑/归档、详情和约束提示。
3. **任务页**：任务列表/表单、项目筛选、任务详情 DAG、单元检查器、定义校验和归档。
4. **连接页**：类型/环境/项目筛选，连接元数据 CRUD，密钥引用占位，秘密拒绝校验和非联网配置检查。
5. **模块目录**：平台级共享模块详情、能力/版本/依赖；与项目级模块启用关系分开展示。
6. **运行监控**：按条件筛选、Run 详情/节点 attempt/审计；本地模拟运行。
7. **测试/浏览器验收**：API、前端组件、构建、Ego Lite 全路径；修复问题后复验。

每段完成后更新 `tasks.md`，运行该段相关自动化验证并保留结果，再进入下一段。

## 数据模型

`Project`, `Task`, `ConnectionInstance`, `ModuleDefinition`, `ProjectModule`, `Run`, `UnitAttempt`, `AuditEvent`。SQLite 外键开启；软归档字段保护历史引用；DAG 和配置用 SQLAlchemy JSON 字段保存。连接器是 `kind=connector` 的模块，连接实例以 `module_id` 引用模块 manifest；旧 `connection_type` 字段暂作兼容。模块 manifest 声明 `connectionKind`、`configFields`、`secretFields` 和认证模式；明文密码/令牌/私钥不得进入配置 JSON，只能以外部 `secretRef` 作为占位引用。

模块定义属于全局平台目录；`ProjectModule` 只保存项目启用状态，不能把目录内容呈现为项目私有资源。平台级模块可以在没有项目时浏览；只有选择项目后才开放项目启用配置。

## API 结构

`/api/v1/projects`, `/projects/{id}`, `/projects/{id}/tasks`, `/tasks/{id}`, `/connections`, `/connections/{id}`, `/connection-types`（connector modules 的兼容视图）, `/modules`（含 connector manifest）、`/projects/{id}/modules`, `/runs`, `/runs/{id}`, `/tasks/{id}/simulate`。

写接口返回校验错误和 revision 冲突；删除历史对象时采用 archive 或 409，避免破坏审计链。

## 文件结构

```text
apps/api/app/
  main.py
  models.py
  database.py
  schemas.py
  repositories/
  routers/
  services/
  migrations/
  tests/
apps/web/src/
  router/
  pages/
  components/
  api/
  composables/
  tests/
```

## 风险控制

- SQLite 文件路径固定在 `apps/api/data` 并 gitignore；测试使用 temp path，避免碰到用户数据库。
- 列表查询有最大 limit，所有更新用 revision 条件，删除用归档/外键检查。
- Secret 输入在 Pydantic 层额外字段拒绝；日志不打印请求体；响应只显示有/无引用及尾部不可逆标识，不回显 secret。
- 模拟运行不调用 Adapter、不使用 DS API、不表示真实执行成功，UI/API 结果都携带 `isSimulated=true`。
- 路由和状态展示不使用静态首页 fallback 冒充 API 成功；网络错误可重试并明确提示。
