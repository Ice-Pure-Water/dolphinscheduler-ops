---
name: dolphinscheduler-ops
description: "通过 DolphinScheduler REST API 查询和操作资源、工作流定义、实例与任务；涵盖当前部署 SQL 全局变量解析、假成功排障、工作流发布/修改/删除和重跑。先确认服务端版本与实际 API。"
---

# DolphinScheduler 运维操作

## 当前目标部署版本

本 Skill 的 CLI 契约以 DolphinScheduler 3.2.0 为准。在线操作先用配置地址读取 `/v3/api-docs`，核对版本、操作标识和参数。连接失败时报告原地址与错误，按配置通过 REST API 操作。

## 能力模型：Token 认证、查询、变更、验收

本 Skill 的执行入口是仓库自带 CLI 与 DolphinScheduler 原生 REST API。运行 CLI 时由本机包装器读取配置和 Keychain，直接请求配置中的 DS 地址。常规 DS API 操作只使用 Access Token 请求头 `token`，不使用用户名/密码或 Cookie 登录。首次签发 Token 时例外：运行随附的终端初始化脚本，由用户在交互式终端输入一次账号密码；脚本以临时会话调用 DS Token 创建接口，密码只在内存中使用，不保存。DolphinScheduler 3.2.0 的 Token 创建接口要求已认证的 `SESSION_USER`，因此无既有 Token 时不能仅靠 Token 自举；若不允许一次性终端登录，需管理员预先签发 Token。读取 `/v3/api-docs` 取得版本和 operationId，并通过 Access Token 验证只读权限。未知版本/API 默认只读探测，不执行写入。

将具体能力视为以下四类：

1. **读取与诊断**：项目、用户权限（限接口可见范围）、资源、工作流定义/版本/任务/依赖、调度、实例、任务状态和分页日志；支持结构检查、参数追踪、父子实例追踪、失败根因归类。只输出完成判断所需的脱敏字段。
2. **草拟与预览**：生成 SQL/任务参数/DAG/调度变更，显示目标 code、变更前后差异、影响工作流与实例、预计状态变化；支持 dry-run，不产生 DS 状态改变。
3. **受控写入**：在明确用户授权的对象、动作和范围内保存资源/任务/定义、发布或下线、创建/修改调度、启动/重跑/暂停/恢复实例。授权必须涵盖具体动作；“登录”“检查”“修复”等泛化表达不自动覆盖发布、运行或删除。
4. **写后验收**：重新读取定义/资源/调度/实例，核对版本、状态、关系、关键参数及业务验收证据；区分请求已接受、配置已保存、实例已启动、任务已成功和业务数据正确。

## 首次初始化：CLI 终端签发并本机保存 Token

初始化只用本 Skill 随附脚本、交互式终端、macOS 登录钥匙串和 Python/Swift/Node.js 标准运行时；不要求预置 `.env`、shell profile 或外部 SecretStore。首次初始化时输入 DS 服务根地址和 DS 账号；脚本用当前账号的 `GET /resources/base-dir?type=FILE` 自动获取文件资源默认目录，不让用户猜目录格式。若本机已有 Token，可用 `--reuse-existing-keychain` 只验证并复用它，不登录、不签发新 Token；此模式优先读取进程环境变量 `DS_URL`，未设置时在终端询问。服务地址与目录保存在本机 `~/Library/Application Support/dolphinscheduler-ops/environment.json`，权限为 `0600`；运维包装器每次运行时注入环境变量 `DS_URL`、`DS_DEFAULT_UPLOAD_DIR`。具体地址和目录不写入 Skill 仓库。

从空配置运行：

```bash
python3 --version
swift --version
python3 "<SKILL_DIR>/scripts/init_ds_token.py"
```

已有 Keychain Token 时，运行 `python3 "<SKILL_DIR>/scripts/init_ds_token.py" --reuse-existing-keychain --environment ds-current`，通过当前进程的 `DS_URL` 和现有 Keychain 项完成只读身份校验及环境配置；该模式不会创建 Token。

需要离线初始化时，运行 `python3 "<SKILL_DIR>/scripts/init_ds_token.py" --offline --environment ds-current`。它原样保存 `DS_URL`，只检查 Keychain 项是否存在，不发起网络请求。已知默认目录时，通过 `DS_DEFAULT_UPLOAD_DIR` 一并录入。目录未知时留空，上传前须在本机环境配置中填入明确的目录。离线保存不验证 API 或 Token 有效性。日常运行只使用原配置地址调用 DS API，连通性检查失败时报告该地址和错误，不改写地址。

`<SKILL_DIR>` 是当前加载的 `SKILL.md` 所在目录，命令不依赖当前工作目录。若脚本缺失则重新安装本 Skill；Python、Swift 或 Node.js 22+ 缺失时停止并请用户安装相应运行时。脚本要求 DS 3.2.0 OpenAPI 和交互式终端。DS 地址必须使用 HTTPS；仅 localhost 可用 HTTP。若目标环境只有非本机 HTTP，停止，不通过明文网络发送密码。

首次初始化时，脚本以隐藏输入提示获取密码，通过 HTTPS 表单建立一次性 DS 会话，核对 DS 用户、读取文件资源默认目录并创建有效期 3650 天的 Token；随后用 `token` 请求头验证，并通过 stdin 将 Token 写入 macOS Keychain。密码、Cookie 和 Token 不进入 shell 参数、环境文件、命令历史或输出。脚本会在创建本机环境配置和 Keychain 项目前检查同名目标；已存在时拒绝覆盖。写入失败时不打印 Token；若 DS 已签发但 Keychain 保存失败，提示仅撤销本次新 Token。复用已有 Token 时只执行身份和资源目录只读校验，再生成环境配置。

初始化后，日常 CLI 只从 Keychain 读取 Token。所有携带凭据的请求均拒绝重定向，远程地址须使用 HTTPS。离线可以保存尚未就绪的配置，配置为远程 HTTP 时 CLI 会在读取 Token 前停止并报告原地址。已有 Token 而本机配置写入失败时，用 `--reuse-existing-keychain` 恢复。

本机配置已存在但默认上传目录为空时，运行 `python3 "<SKILL_DIR>/scripts/init_ds_token.py" --refresh`。它使用配置原地址与 Keychain 项做只读身份验证，读取 DS 文件资源根目录，再补填缺失值。仅在明确取得新的服务地址时更新本机 `DS_URL`，并确认 Keychain 凭据属于该环境。

```bash
python3 "<SKILL_DIR>/scripts/run_with_keychain_token.py" ds-ops inspect --project PROJECT_CODE --code WORKFLOW_CODE
python3 "<SKILL_DIR>/scripts/run_with_keychain_token.py" check-workflow --project-code PROJECT_CODE --workflow-code WORKFLOW_CODE
```

包装器自动设置 `DS_URL`、`DS_DEFAULT_UPLOAD_DIR` 和 `DS_TOKEN`，不要求用户预先设置 shell 环境变量。`DS_DEFAULT_UPLOAD_DIR` 是 DS 资源中心的默认上传目录；资源写入时仍需确认具体目标路径与授权。Token 管理 API 在 DS 3.2.0 中要求已认证的 `SESSION_USER`，所以终端初始化的一次密码登录只负责签发首个 Token，不用于日常认证。实现依据见 [AccessTokenController](https://github.com/apache/dolphinscheduler/blob/3.2.0/dolphinscheduler-api/src/main/java/org/apache/dolphinscheduler/api/controller/AccessTokenController.java) 和 [DolphinScheduler 3.2.0 Security Guide](https://github.com/apache/dolphinscheduler/blob/3.2.0/docs/docs/en/guide/security/security.md)。

用户明确要求清理令牌时，先验证新 Token，再按指定保留规则删除其他记录并读回核对；权限不足即停止，不绕过 DS 权限。

## 统一写操作门禁

任何非只读动作按此顺序：目标身份和授权范围 → 实时状态与完整分页查询 → 影响面和活动实例检查 → 可恢复基线/备份 → 字段级差异与 dry-run → 执行一次 → 重新读取验收。任一环节目标不唯一、分页不完整、版本/API 不匹配、活动任务冲突、回滚基线缺失或响应含糊时停止。写失败后先回读确认是否部分成功；禁止盲目重试。高影响动作（启动、补数、重跑、强制成功、跳过失败节点、调度上线、删除）必须核实用户授权覆盖该精确动作和目标。不能以“AI 已确认”代替授权。

恢复基线要覆盖实际受影响对象：定义版本、任务参数、资源引用、发布状态、调度 Cron/时区/告警/失败策略。若无法可靠恢复，不执行状态切换。并发修改或读取期间版本发生变化，停止并重新生成预览。

## REST API 执行路线

1. 有现成 CLI 命令时，从本仓库的 `run_with_keychain_token.py` 进入。
2. CLI 未覆盖时，按 [REST API 能力目录](references/api-capability-map.md) 和对应操作手册核对目标 OpenAPI 方法、路径、参数及副作用，使用本项目维护的客户端直接请求 DS。需要反复执行时，将该动作实现为仓库内的命名命令并添加本地回归。
3. 地址以初始化配置为准。连接失败时报告原地址和错误。第三方 Web UI 和 SSH 均不参与 DS API 操作；MCP 只通过具名工具提供结构化能力。
4. 本仓库平台提供本机 stdio 和受 API key 保护的 Streamable HTTP MCP。Codex、Pi、Claude Code、Cursor、Data Loop 或其他兼容 MCP 的客户端都可以接入。客户端只持有 MCP endpoint 的访问凭据，DS Access Token 只由 MCP 服务端持有。

### MCP 与多账号

不同 DS 账号运行不同 MCP 实例，并使用不同 HTTP endpoint/API key。Data Loop Profile 绑定 MCP 服务名后，所有项目、工作流、实例、日志和写策略检查都在该 MCP 服务对应的 DS Access Token 权限内完成。MCP 不扩展 DS ACL、不跨账号读取对象，也不把 GitHub 权限映射成 DS 权限。

HTTP MCP 还提供运行指标、runtime 配置热加载和受控源码修复上传。源码修复默认关闭，只能推送 `repair/ds-mcp/*` 分支，并且必须通过 MCP 测试；不会直接修改 `main` 或自动打开 DS 写权限。

## 技能来源与反馈

要根据实际使用改进 Skill，按 [反馈与升级](docs/maintenance.md#反馈与升级) 汇总本机计数、生成候选任务并运行回归。

本 skill 的规范源和更新入口是 [GitHub 仓库](https://github.com/Ice-Pure-Water/dolphinscheduler-ops)。在其他环境使用时发现错误或需要改进，可直接通过 [Issues](https://github.com/Ice-Pure-Water/dolphinscheduler-ops/issues/new) 报告，或从 GitHub 网页创建分支并提交 [Pull Request](https://github.com/Ice-Pure-Water/dolphinscheduler-ops/pulls)；无需访问本机项目副本。合并到 `main` 的内容是后续安装和同步的来源。

反馈请注明 skill 提交版本、DolphinScheduler 版本、相关 OpenAPI `operationId`、复现步骤和脱敏结果。不要提交密码、令牌、Webhook、内网地址、未脱敏 SQL 参数或原始日志。

使用已配置的 REST API。先检查目标部署 `/v3/api-docs` 的版本和 OpenAPI；本 skill 的 3.2.0 接口核对记录见 [3.2.0 接口安全速查](references/api-3.2.0-safety.md)。不要根据大版本机械替换路由或认证。DS 对象操作通过 DS API 客户端或脚本执行。SQL 和全局参数任务必须读取 [当前部署 SQL 全局变量与回归证据](references/sql-global-parameters.md)。

## 按场景读取

涉及部署、资源上传、启动、补数、实例处置或故障修复时，读取 [执行与恢复手册](references/execution-runbook.md)，再核对目标 OpenAPI 和操作权限。

验收 Skill 或复查认证、分页、DAG 预检和变更预览时，按 [本地回归说明](docs/usage.md#本地回归) 运行模拟 API 检查。需要核对真实环境时，另外通过配置地址执行只读身份和目标对象检查，并标明证据来自哪个环境。

涉及仅布置 OFFLINE、旧新链路切换、父子实例排障、日志分页、通知送达或 StarRocks 超时与重试时，读取 [运维场景与能力边界](references/recent-operations.md)。该文档说明当前 CLI 已实现能力。

需要选取项目、工作流、DAG、调度、实例、资源和监控接口时，先读 [REST API 能力目录](references/api-capability-map.md)，区分服务端 API 和本地 CLI 覆盖。

## 操作顺序

先确认 DS 地址、Token 所属用户、项目编码、目标对象的 code/id，以及操作属于读操作还是写操作。优先按名称查询并记录唯一 code/id，再执行后续动作；不要用名称模糊匹配直接删除或修改。

读操作包括项目、资源、工作流、工作流实例、任务实例和日志查询。读操作完成标准是返回结果与目标项目/对象身份一致，并保留 code/id、状态和版本信息。

本技能提供 `scripts/ds_ops.mjs` 处理 DS 3.2.0 工作流上线和定时：运行前须检查脚本所用 operationId 与目标 `/v3/api-docs` 一致；认证只用 `DS_TOKEN` Access Token（`token` 请求头），凭据从 Keychain 读取后注入子进程。先用 `inspect` 查定义、活动实例和关联调度；只有活动实例为零且工作流/项目身份匹配时才继续。发布用 `release`，创建调度必须先创建 OFFLINE，再用 `online-schedule` 上线。创建后回读调度列表确认 Cron、时区、状态、告警组和失败策略。命令详见 [ds-ops-cli.md](references/ds-ops-cli.md)。

日常 API Token 认证不依赖 DS Web 登录会话；`/login` 只在首次 CLI 初始化时由用户交互调用，用于签发首个 Token。

写操作按“确认授权范围 → 查询 → 保存可回退基线 → 预览请求 → 执行 → 复查”处理。只读预检可用本 skill 的 `scripts/check_workflow.py`：

```bash
python3 "$SKILL_DIR/scripts/run_with_keychain_token.py" check-workflow \
  --project-code "$PROJECT_CODE" --workflow-code "$WORKFLOW_CODE"
```

此预检需 Python 3.10+，仅使用已校验 `operationId` 的只读接口；包装器从本机配置和 Keychain 注入 `DS_URL`、`DS_DEFAULT_UPLOAD_DIR`、`DS_TOKEN`。返回 0 为结构预检通过、1 为发现问题、2 为检查未完成。工作流写入后必须运行该预检；只要仍有坐标、节点、依赖或状态问题，就继续修正并复查，不能把未通过的预检当作完成。它不验证业务运行、SQL 结果或全部父流程引用，不得代替发布验收。先将 `SKILL_DIR` 设为本 `SKILL.md` 所在目录的绝对路径，勿在脚本中写死机器路径。

1. 执行前查询当前对象详情、状态、版本和引用关系。
2. 资源写入默认根目录从初始化配置注入的 `DS_DEFAULT_UPLOAD_DIR` 读取；每次仍须核对最终目标路径、资源引用和用户授权。
3. 已存在资源优先更新内容并复用 resource id；只有确认目标不存在时才创建或上传。
4. 工作流修改使用现有 definition code，记录修改前版本；创建新工作流时先确认名称不存在。
5. 发布、运行、重跑、删除、停止、暂停、恢复和资源删除属于外部状态变更，执行前明确目标和范围。
6. 工作流每次保存、切换版本或发布状态后，重新查询对象并运行 `check_workflow.py`。核对新版本、发布状态、任务数、任务类型、任务版本、依赖边和调度状态；预检会报告重复边、循环依赖和坐标问题。
7. 完成后重新查询对象，确认实例状态或删除结果；失败时只清理本次新建且已确认无引用的资源。

## 资源操作

支持资源目录和文件查询、创建目录、文本创建、二进制上传、内容更新、重命名、下载和删除。路径必须使用 DS 资源中心的完整路径；创建、上传和重命名时校验路径前缀，禁止通过 `..`、根目录或随机目录绕过约束。

资源管理的完成标准是：查询到唯一资源、返回 resource id 和完整路径，或删除后再次查询确认不存在。工作流删除、版本回滚和实例删除不会自动清理资源中心文件，因此资源清理必须单独确认引用关系。

## 工作流操作

支持工作流定义查询、创建、修改、版本查询、发布/下线、运行、克隆和删除。创建或修改 DAG 时保留任务 code、依赖关系、全局参数、租户、worker group、资源引用和 `SUB_PROCESS` 参数；不要仅凭名称重建已有生产工作流。

修改工作流前读取当前定义并保存版本号。修改完成后查询 definition 详情和版本，确认任务数量、任务类型、依赖关系、资源 id 和关键参数没有意外变化。历史版本会保留，不能把“修改成功”误认为“旧版本已删除”。

使用 `scripts/ds_ops.mjs update-definition` 修改完整 DAG、SQL、SHELL 或子流程参数时，先用 `--dry-run true` 预览白名单补丁。只修改工作流说明可用 `update-workflow-info`，该命令通过 V2 API 写入并回读节点和依赖。单个 SQL/SHELL 任务可使用 `update-task`：要求工作流 OFFLINE、无活动实例，并扫描项目定义确认该任务仅被目标工作流引用；先成功读取任务详情，再调用单任务更新接口；详情查询失败时报告存在性未知，不自动创建替代任务。SQL 文本通过 `--sql-updates-file` 更新；`--task-params-updates-file` 按任务类型只允许 SQL 的 `description`/`localParams`、SHELL 的 `rawScript`/`description`/`localParams`、SUB_PROCESS 的 `localParams`/`processDefinitionVersion`。`--global-param` 可选。Task `taskParams` 按 DS `TaskDefinition` 的字符串 JSON 格式提交；完整 DAG 更新时保留当前 Task 版本号，由 DS 根据参数变更生成下一版，不要在客户端预先递增。写后回读任务参数、版本、关系版本和数量。更新失败自动读回一次后停止；核对工作流、任务及版本接口能观测到的变化，区分事实与假设，再修复和预览，不直接重放原请求。完整参数格式见 [ds-ops-cli.md](references/ds-ops-cli.md)。

### DAG 画布布局

修改画布前先从 `processTaskRelationList` 还原实际拓扑，再安排 `locations`：

- 按依赖顺序从左向右分列；连续主链保持在同一水平泳道。
- 分支放在分流节点旁的独立上下泳道；汇合节点放在所有入边之后，避免支线穿过主链、节点或其他边。
- 按 DS 画布节点尺寸留出稳定间距；不能用坐标齐整替代连线检查。多个分支时调整同一层节点顺序以减少交叉。
- 坐标必须与当前 Task Code 一一对应且不重复。只调整布局时只改 `locations`，并把任务定义和依赖原样带回；回读确认任务参数、边和版本关系未意外变化。
- 保存前确认 `locations` 是非空 JSON 列表，且每个现存 Task Code 恰有一个坐标；按预检阈值留出节点间距（横向至少 480、纵向至少 160 坐标单位）。不要把空串或空列表传回定义，否则 DS 会把节点堆在一起。
- 每次工作流写入后立即回读 `locations`，运行 `check_workflow.py`，直到没有坐标缺失、重复或间距问题。用 API 回读的坐标和依赖在本机渲染 DAG，检查节点遮挡、连线交叉和分支汇合。仅运行结构脚本时，报告“布局视觉核验未完成”。

若 ONLINE 定义拒绝修改，先回读确认状态、版本、活动实例和关联调度。存在活动实例时等待结束；只有明确获准在活动实例期间维护时才走例外流程。没有活动实例后，按已核验 API 暂时下线定义再修改，并恢复原发布状态。下线或重新上线可能改变关联调度状态；保存调度发布状态、Cron、时区和告警等基线，并在修改后逐项恢复与复查。若 update 请求因 URL 过长返回 HTTP 414，先回读确认没有部分写入，再按目标 API 的参数契约尝试表单请求体，不盲目重放原请求。

## 实例和任务实例

用 `projects` 与 `workflows` 定位目标，用 `monitor` 获取查询窗口内的活动实例、历史实例和定时。显式启用 `--preview-next true` 后，输出 DS 的预计触发时刻。查询窗口会同时限制活动和历史结果，要检查跨窗口的活动实例时另做不带窗口的查询。

启动和补数后使用服务端返回的触发号关联实例，再用 `wait-run` 跟踪已知实例或明确批次数。需要核对任务输出时，按 [跟踪实例与验收](references/execution-runbook.md#跟踪实例与验收) 提供结果规则。

工作流实例操作包括分页查询、详情、停止、暂停、恢复、重跑、从失败节点重跑、补数和删除。任务实例操作包括查询任务状态、读取日志、定位失败节点及必要时执行任务级运维动作。

处理失败实例时先检查实例状态、任务状态、外部 Spark/YARN 应用和日志；存在活动任务或活动应用时不要直接删除实例。对 `READY_STOP` 等未收尾实例，通过 API 记录状态并排查；API 无法处理时交给部署管理员。

重跑或补数前记录 process instance id、definition code、run date 和任务范围。完成标准是新实例已创建且状态可查询，或目标失败节点已经进入预期状态；不要因 API 返回成功就跳过实例和任务复查。

## SQL Task 全局参数与日期（当前部署必读）

- SQL 直接以 `SELECT` / `WITH` / `INSERT` 开始，说明放 description/Markdown。当前 3.2.0 SQL splitter 会跳过以 `--` 开始的整个分段，非查询任务可能空执行却 SUCCESS；不要误判成参数失效。
- 全局 IN 参数可直接通过 `'${batch_date}'` 等引用，无须同名本地 IN。避免同名自引用；不要通过硬编码本地参数绕过排障。
- T：`${system.biz.curdate}` 或全局值 `$[yyyyMMdd]`；T-1：`${system.biz.date}` 或 `$[yyyyMMdd-1]`。均为 `yyyyMMdd`，SQL 用 `STR_TO_DATE('${batch_date}', '%Y%m%d')`。T 以调度基准/时区为准，补数另核 scheduleTime。
- 定义/实例保存占位符、`varPool=[]` 均不能证明解析失败。检查 Worker `prepareParamsMap`、JDBC `?` 绑定值、实际 SQL 执行日志和查询结果。
- 只读探针设 `sqlType=0`；INSERT 设 `sqlType=1`，可声明一个 OUT 返回 affected rows。SUCCESS、无效 CAST 或除零不构成有效断言；必须验证返回列及目标数据。
- 日志：`GET /log/detail?taskInstanceId={id}&skipLineNum=0&limit=2000`。只摘取白名单参数与执行结果，日志上下文含敏感凭据，禁止原样输出。
- 参数用法、排障步骤及源码见 [sql-global-parameters.md](references/sql-global-parameters.md)。不要把该部署发现未经验证推广至其他版本。

## SQL Task OUT → 下游 Task 变量传递

SQL Task 可通过 `localParams` 声明输出变量（当前部署探针已验证 SELECT 列别名到 OUT 的回传）：

```text
direct = OUT
```

上游 SQL Task 执行成功后，这些 OUT 变量会进入下游任务的 VarPool。下游任务默认接收这些变量，不需要再次配置同名 `localParams` 或显式声明 IN 参数。脚本中可直接使用占位符：

```text
${pg_value}
${sr_results_json}
```

对于受控且确认不含三引号终止符的 JSON，原始三引号可避免双引号和反斜杠破坏 Python 语法。它不是任意输入的安全序列化；包含任意文本时优先经文件或可靠编码传递，再解析。受控值示例：

```python
inputs = {
    "pg_value": "${pg_value}",
    "sr_results_json": r'''${sr_results_json}''',
}
```

配置下游任务时，应避免重复声明上游 OUT 变量；排查时优先检查上游 OUT 定义、下游 VarPool 和最终生成的脚本内容。

## 当前部署字符限制

保存到当前 DS 部署的工作流名称、描述、任务名称、SQL、Shell/Python 脚本、全局参数和通知模板，均不得包含四字节 Unicode 字符（码点大于 U+FFFF），包括美国旗帜 emoji（U+1F1FA U+1F1F8）。使用普通中文、ASCII 或 BMP 字符替代。

提交前检查完整待保存内容，而不仅是消息标题。可用 Python 检查 `any(ord(c) > 0xFFFF for c in content)`；结果为真时先替换，再保存。通知正文仍保留机器人要求的关键词“监控告警”。

这是当前部署的操作约束；存储字符集与保存失败原因以目标环境证据为准。

## 凭据和失败处理

凭据通过目标环境已有环境变量或安全配置提供，不写入脚本、日志、skill、命令历史或最终回复。API 返回非零业务 code、HTTP 4xx/5xx、对象身份不一致或版本变化异常时停止后续写操作，保存响应摘要并重新查询状态。

DS 元数据与运行状态通过 REST API 管理。

保存或任务详情 API 返回通用错误时，读取 [保存失败诊断](references/update-failure-diagnosis.md)。先取得响应和服务端异常证据，再决定修复范围；页面与 API 同错不等于已定位数据库根因。
