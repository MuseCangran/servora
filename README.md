# Servora（务行）

Servora 是一个电商客服 Agent 工作台。客户可以核验身份、查询本人订单并处理售后，客服可以接看案件，运营可以查看执行轨迹、管理技能和发布知识。Python 3.12、FastAPI、Vue 3、SQLite 和 MCP。

## 业务流程

- **有确认的订单变更。** Agent 先读取订单与规则，服务端生成可审查的方案。用户确认当前版本后，沙箱才执行写入并返回结果。
- **可恢复的执行。** 运行、审批和回执持久化，SSE 推送状态。请求 ID 约束重复提交，结果未知的写入需要核验。
- **分角色工作台。** 客户看方案和回执，客服看待交接案件，运营看审计事件、知识版本和技能版本。

## 运行本地演示

使用 Python 3.12 和 Node.js 22。在仓库根目录安装锁定依赖：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-servora.lock
npm --prefix frontend ci
```

终端一启动 API 和内置 Worker：

```bash
source .venv/bin/activate
SERVORA_PROFILE=demo SERVORA_PROVIDER=scripted SERVORA_DATA_DIR=.runtime/local-demo \
  python -m uvicorn api.servora:create_app --factory --host 127.0.0.1 --port 18081
```

终端二启动 Vue：

```bash
CHOKIDAR_USEPOLLING=true VITE_PYTHON_API_URL=http://127.0.0.1:18081 VITE_SERVORA_DEMO=1 \
  npm --prefix frontend run dev -- --host 127.0.0.1 --port 15174
```

打开 **http://127.0.0.1:15174**，用 Alice 演示账号依次输入 `alice@example.com`、`查询订单 A100`、`取消订单 A100，不再需要`，检查方案后点击确认。也可以查询 `B200` 验证跨账号订单被拒绝。重演取消时，给 API 指定一个新的 `SERVORA_DATA_DIR`。API 文档在 **http://127.0.0.1:18081/docs**。

演示使用合成订单与本地脚本模型，默认在同一台机器运行。配置字段见 [环境变量模板](.env.servora.example)。

## 验证

```bash
source .venv/bin/activate
bash scripts/servora.sh test
bash scripts/servora.sh demo
```

CLI 演示在新沙箱通过 MCP 执行取消、验证结果并检查越权拒绝。可用 `--output .runtime/another-demo` 保存轨迹。额外的 [τ²-bench 适配](evaluation/) 使用独立环境；其许可见 [第三方许可](docs/licenses/tau2-MIT.txt)。脚本模型验证范围覆盖执行流程和业务约束，真实模型效果和生产部署需要独立验收。

## 代码入口

| 路径 | 职责 |
| --- | --- |
| [`servora/`](servora/) | Agent、订单沙箱、任务、状态与观测 |
| [`api/servora.py`](api/servora.py) | Web API 和身份范围 |
| [`frontend/`](frontend/) | 客户、客服与运营工作台 |
| [`data/fixtures/`](data/fixtures/) | 可重放的合成订单和演示旅程 |
| [`tests/`](tests/) | 业务、API、执行与适配测试 |
