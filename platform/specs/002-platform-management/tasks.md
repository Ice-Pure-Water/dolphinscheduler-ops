# 平台管理页面与本地可用功能分段任务

**规格**：[spec.md](spec.md)\
**计划**：[plan.md](plan.md)

## 阶段 0：基础设施、契约与自动化

- [x] T001 [P] 增补 Pydantic 实体/请求 schema 与 SQLAlchemy 模型：Project、Task、Connection、Module、Run、Attempt、Audit。
- [x] T002 [P] 实现 SQLite URL 配置、隔离测试数据库、Alembic 初始 migration 与受控 demo seed。
- [x] T003 实现 API 错误结构、revision 冲突、列表 limit 和审计记录。
- [x] T004 [P] 配置 pytest、httpx 和隔离 API fixture。
- [x] T005 [P] 配置 Vitest、Vue Test Utils 和 jsdom 组件测试。
- [x] T006 创建 Vue Router、侧边导航、深链接页面及页面级加载/空/错误状态。

## 阶段 1：项目管理（US1）

- [x] T007 [P] 项目列表/搜索/详情 API 与创建/更新/归档 API 测试。
- [x] T008 项目列表、创建/编辑表单、详情和归档确认 UI。
- [x] T009 项目仅软归档、不提供硬删除；归档后任务历史仍保留并验证。

## 阶段 2：任务管理（US2）

- [x] T010 [P] 任务 CRUD、revision、DAG 无环及节点引用校验 API 与测试。
- [x] T011 任务列表、项目筛选、创建/编辑/归档表单。
- [x] T012 任务详情页集成 Vue Flow、单元列表/检查器、输入输出和执行归属。
- [x] T013 测试任务无效边、循环 DAG 和并发 revision 冲突。

## 阶段 3：连接管理（US3）

- [x] T014 [P] 连接 CRUD、连接类型、修订冲突和安全输入 API 测试。
- [x] T015 连接列表/创建编辑表单、项目筛选、密钥引用状态和 archive。
- [x] T016 配置完整性检查只读元数据，不发网络请求；验证秘密字段不写入/回显。

## 阶段 4：模块目录（US4）

- [x] T017 [P] 模块目录和项目模块启停 API/测试。
- [x] T018 模块目录、能力/依赖/单元摘要与项目启停 UI。
- [x] T019 验证缺少依赖时拒绝启用、被任务引用时拒绝停用。

## 阶段 5：运行监控（US5）

- [x] T020 [P] Run/UnitAttempt/audit 查询 API 与记录测试。
- [x] T021 实现本地模拟运行 service 和标记，证明不会触发执行后端。
- [x] T022 运行列表、运行详情、节点尝试和审计视图。
- [x] T023 测试 unknown/failed/succeeded/simulated 显示语义与错误状态。

## 阶段 6：集成与全量验收（US6）

- [x] T024 打通深链路由、刷新恢复、导航和项目/任务/连接/模块/运行跨页面操作。
- [x] T025 运行 pytest、前端组件测试、TS 检查和 production build。
- [x] T026 使用 Ego Lite 从空白项目执行项目→任务→连接→模块→模拟运行浏览器验收。
- [x] T027 修复验收发现的问题并完整重跑；检查 secret sentinel 不进入 API/SQLite/log。
- [x] T028 更新 README 和任务状态，记录测试证据和未实现边界。

## 段间门禁

每一阶段完成后必须：该段自动化测试通过、目标页面/API可用、演示/真实状态标识正确、安全边界通过，再开始下一段。最后阶段全量测试和真实浏览器验收均通过才标为完成。

## 连接器模块化修订（当前追加范围）

- [x] R001 将 Hive、PostgreSQL、StarRocks、Elasticsearch、DolphinScheduler 连接器注册为 `kind=connector` 模块，并声明字段 schema 与 secret 字段。
- [x] R002 为连接记录增加 `moduleId`，编写向后兼容 migration 并映射旧连接类型。
- [x] R003 API 从模块注册表返回连接器；校验连接记录引用 connector 模块，兼容旧 `connectionType`/`typeId`。
- [x] R004 连接表单按模块 schema 渲染字段；DS 只提供 API Key 认证与 secretRef，不接收明文 API Key。
- [x] R005 补模块目录、连接实例、迁移回填、旧 API 兼容及敏感字段测试，完成浏览器回归。

## UI 功能导向重设计（当前范围）

- [x] UI001 [P] 按 `ui-review-and-design.md` 重做平台壳层、资源导航、颜色/字体/间距系统和响应式页面框架。
- [x] UI002 [P] 按功能重整工作台、项目、任务、连接、模块和运行页面的层级与状态反馈，明确每种资源的所有权边界。
- [x] UI003 将平台全局模块定义与项目启用关系分开呈现；连接实例仍按项目持有。
- [x] UI004 为任务详情实现可复用 DAG 单元卡片、方向边、选择联动检查器和桌面画布布局。
- [x] UI005 为窄屏 DAG 增加基于依赖边的拓扑纵向布局，并保留原始任务定义不变。
- [x] UI006 补全全站关键交互、键盘焦点、错误/空/加载/模拟状态组件测试。
- [x] UI007 完成最终桌面/平板/手机 Ego Lite 验收，更新截图和本文档验收记录。
- [ ] UI008 将项目/任务表单改为原生模态对话框，支持初始焦点、焦点限制和关闭后焦点归还。

## 后续阶段（不属于本轮验收）

- [ ] N001 设计版本化模块 manifest，包含可发现单元、输入/输出端口、连接器能力和依赖约束。
- [ ] N002 在任务详情加入单元检索、拖入画布、连线、端口映射、删除和 revision 保存；增加撤销与无效 DAG 提示。
- [ ] N003 将任务引用的模块和连接能力纳入配置校验，禁止停用仍被任务 DAG 使用的模块。
- [ ] N004 单独定义 DolphinScheduler 3.x API Key Adapter；先做只读能力发现，再经明确授权实现提交/监控，并加入环境隔离与状态读回。
- [ ] N005 设计真实 Vault secretRef 集成和访问控制；连接检查提供不可记录凭据的安全执行边界。

## 验证记录

- `uv run --project apps/api pytest apps/api/tests -q`：4 passed；覆盖项目生命周期、任务列表/模拟运行、DAG 无效边与循环校验、模块依赖与占用约束、连接秘密哨兵和修订冲突。仅有 Starlette/httpx deprecation 提示。
- `pnpm --dir apps/web test`：8 passed；覆盖项目/任务表单、项目内容、连接 API 错误态、模块配置、运行空态及 failed/succeeded/unknown 状态映射。
- `pnpm --dir apps/web build`：`vue-tsc -b` 与 Vite production build 均通过。
- Ego Lite 浏览器：实际创建项目、任务、连接；执行离线字段检查与模块启用；查看 JP 示例任务 6 单元 DAG/检查器；创建 `isSimulated=true` 运行并检查详情；项目/任务深链接和任务刷新均可用。
- 所有验收操作只使用 `127.0.0.1` 与本地 SQLite；未连接真实数据库或 DolphinScheduler。浏览器验收的本地演示数据库中保留了浏览器 QA 项目、任务、连接及对应本地模块/模拟运行记录。
- 连接器模块化修订验证：`pnpm --dir apps/web test`（9 passed）、`pnpm --dir apps/web build`、`uv run --project apps/api pytest apps/api/tests -q`（7 passed）、Alembic 当前版本 `0002_connection_module (head)`。Ego Lite 本地浏览器验证模块目录及 DolphinScheduler API Key 引用登记；不代表真实 DS/Vault 连通性。

- 本轮现代化 UI 全面改造：`pnpm --dir apps/web test`（12 passed，含 2 项 DAG 布局测试）与 `pnpm --dir apps/web build` 通过（含 `vue-tsc -b`）。
- Ego Lite 最终验收：工作台、项目、任务、连接、模块、运行 6 个主页面分别在 320、375、768、1024、1440px 检查，均无横向溢出且有页面标题；JP 周更任务 DAG 在相同宽度下 6 个节点均完整位于画布内。手机画布按依赖关系纵向排列；桌面按拓扑层级展示分支/汇合。
- Ego Lite 交互验收：选择 DAG 单元会高亮节点并更新检查器；模块目录区分平台全局定义和项目启用关系；连接弹窗 Escape 关闭并归还焦点、窄屏导航 Escape 关闭并归还焦点（交互回归）。
- 本轮只验证本地 `127.0.0.1` 与本地 SQLite 演示数据，不连接真实数据库或 DolphinScheduler。DAG 编辑器、真实 DS API Key 执行适配器和 Vault secretRef 集成仍属后续阶段。
- 2026-12-07 复查：`pnpm --dir apps/web test`（12 passed）及 `pnpm --dir apps/web build` 通过；Ego Lite 30 个“主路由 × 视口”检查（320/375/768/1024/1440px）无溢出，任务 DAG 单元支持键盘 Enter/Space 选择并更新检查器。复查修复了 DAG 单元键盘语义和模块页嵌套 `<main>`。项目/任务表单仍为自定义 `role=dialog`，没有完整焦点限制/恢复；跟踪为 UI008。
