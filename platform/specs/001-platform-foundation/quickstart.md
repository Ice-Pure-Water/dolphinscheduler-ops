# 本地开发快速开始

## Web

```sh
pnpm --dir apps/web install
pnpm --dir apps/web dev
```

默认 Vite 开发端口由命令输出。前端仅请求本地 API；API 不可达时需显示状态说明。

## API

```sh
uv run --project apps/api uvicorn app.main:app --reload --port 8765
```

健康端点：`http://127.0.0.1:8765/api/v1/health`。Vite 默认将 `/api` 转发至 `8765`。首版数据为演示 fixture，不连接数据库或 DolphinScheduler。
