# MCP 自动升级检查与恢复

HTTP 每日检查、验签后的 GitHub 推送、[部署启动器](../scripts/run_mcp_deployment.py) 和 [Keychain 启动器](../scripts/run_platform_mcp_with_keychain.py) 使用 MCP 检查。首次安装请先按当前提交的锁文件准备 `platform/apps/api/.venv`。没有该环境时，启动器可用 `uv run --locked` 启动当前提交，候选提交留待下次检查。已运行的 HTTP 使用当前 Python 解释器。

Skill 安装器和直接执行 `python3 scripts/update_checkout.py` 仍按通用 Git 流程快进，无需 MCP 环境。**Skill 与 MCP 请使用独立 checkout**，共用目录时通用更新会绕过 MCP 检查。`python3 scripts/update_checkout.py --mcp` 成功时会实际切换代码，勿对运行中的服务手动执行。

## 切换条件

1. 核对官方 origin、干净的 main 和快进关系。HTTP 同时传入已加载工具名与可获得的加载提交。磁盘提交与加载提交不符时停止。
2. 在临时目录用独立 Git 索引检出候选 SHA。拒绝符号链接。比较 API 项目的 `pyproject.toml` 和 `uv.lock`，任一文件内容变化都需独立部署。核对当前环境直接运行依赖的已安装版本与锁文件。PATH 中有 uv 时另执行离线 `uv lock --check`。没有 uv 时不重新解析传递依赖。
3. 检查升级脚本能编译，检查启动器仍显式调用 `update_checkout(..., mcp=True)`，拦截误回退到无检查版本的常见情况。用当前环境在独立进程发起真实 stdio 初始化及 `tools/list`。逐页核对工具，要求游标不循环且名称非空、不重复，保留核心工具和 HTTP 已加载工具。启动阶段从旧代码的 stdio 获取基线。再用临时 Key 构建候选 HTTP 应用，核对工具集合。
4. 探针使用临时 HOME、内存 SQLite 和环境变量白名单，阻止常规 Python 套接字连接和监听，不调用 DS 工具。它仍以当前系统用户执行可信上游代码，复用现有 Python 包，无法隔离恶意代码或原生系统调用。检查不覆盖业务正确性、参数兼容性、线上凭据、数据库迁移、端口绑定或真实 DS 可用性。
5. 再查本地状态和 HEAD，按通过检查的 SHA 执行快进，禁止自动暂存和覆盖忽略文件。检查和合并之间仍存在并发窗口，每个部署目录只应有一个更新进程。保留现有请求排空、探针和重启机制，详见[服务运维](operations-upgrade.md)。

## 故障处理

已鉴权的 `/healthz` 中查看 `optimization.githubUpdate`，或在 `/metrics` 中查看 `githubUpdate`。启动器将故障码写入标准错误。HTTP 不回显候选输出、Git 错误或异常正文。

| 状态或原因 | 处理 |
| --- | --- |
| `check_failed` 配合 `fetch_failed`、`snapshot_failed`、`probe_timeout` | 检查网络、临时空间和探针耗时。拉取或候选检查失败时不快进，不请求重启。启动器仅在重新确认原 checkout 干净且未切换后回用旧版。 |
| `dependency_changed`、`dependency_failed` | 在新目录按锁文件建立独立环境，核对 Python 与依赖版本，保留旧环境以便切回。 |
| `entrypoint_failed`、`stdio_failed`、`tools_missing`、`http_failed` | 核对候选升级脚本、stdio 握手和两种入口的工具注册。计划移除或改名工具时安排显式迁移。 |
| `dirty_checkout`、`branch_rejected`、`origin_rejected`、`diverged`、`checkout_changed` | 先保存本地改动并核对来源和版本。远端历史回退不会触发自动降级。 |
| `restart_failed` 和 `manualRestartRequired=true` | 快进完成后系统拒绝 exec。解除重启等待，旧进程继续响应，暂停自动切换。磁盘已经是新版，延迟导入可能读到新版代码，应尽快安排人工恢复。 |

成功替换进程后若新服务启动失败，旧进程已退出，需由部署方监控和恢复。切换前保留旧提交、环境和数据库备份。若合并或重启结果不明，先用 `git status`、`git reflog` 和 `dolphinscheduler_get_mcp_version` 核对磁盘与已加载版本。需要回退时，在独立目录用已知良好提交和匹配的依赖启动，确认健康与工具目录后再切回流量。回退实例避免跟踪故障 main，可用固定提交直接启动 Python 模块。保留原目录供核查，不自动重置、清理或改写用户工作区。
