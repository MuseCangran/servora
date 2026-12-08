# Servora 前端

Vue 3 工作台包含客户、客服和运营视图。完整的本地启动步骤见[仓库 README](../README.md)。

在本目录运行 `npm ci` 安装依赖，运行 `npm test` 检查前端逻辑，运行 `npm run build` 生成 `dist/`。开发服务通过 `/api/python` 代理访问 `VITE_PYTHON_API_URL` 指定的 FastAPI 服务。
