# DolphinScheduler MCP 维护约定

`apps/api/app/mcp/` 提供 stdio、Streamable HTTP 和具名工具，`apps/api/app/ds/` 封装 DS 操作。保留部署脚本、自动更新器和源码修复路径使用的 `platform/apps/api` 目录。

在仓库根目录运行 `uv run --locked --project platform/apps/api pytest platform/apps/api/tests -q` 和 `python3 tests/local_api_smoke.py`。使用本地模拟服务和隔离数据库。不要把生产环境接入测试，明确区分模拟结果和真实环境验收。

文档使用简体中文，Python 使用四空格缩进、类型标注和 Pydantic。凭据不得进入仓库、提示词、日志和普通数据库字段。没有明确的操作及目标授权时，不得写入 DS、运行工作流或变更远端资源。

使用主题分支和 Pull Request，简述变更范围、兼容性及验证结果。
