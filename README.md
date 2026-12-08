# Servora（务行）

Servora 是一个电商客服 Agent 工作台。客户可以核验身份、查询本人订单并处理售后，客服可以接看案件，运营可以查看执行轨迹、管理技能和发布知识。Python 3.12、FastAPI、Vue 3、SQLite 和 MCP。

## 业务流程

- **有确认的订单变更。** Agent 先读取订单与规则，服务端生成可审查的方案。用户确认当前版本后，沙箱才执行写入并返回结果。
- **可恢复的执行。** 运行、审批和回执持久化，SSE 推送状态。请求 ID 约束重复提交，结果未知的写入需要核验。
- **分角色工作台。** 客户看方案和回执，客服看待交接案件，运营看审计事件、知识版本和技能版本。

## Docker 本地演示

使用 Docker Compose v2.24 或更新版本。在 Windows 上可使用 Docker Desktop 的 WSL 2 集成和 Linux 容器，在 WSL 的 Linux 文件系统中克隆仓库以便开发时监听文件。在仓库根目录运行下面的命令。

```bash
docker compose up --build -d --wait
```

打开 **http://127.0.0.1:15174**。API 文档在 **http://127.0.0.1:18081/docs**，健康检查在 **http://127.0.0.1:18081/health**。首次构建从镜像仓库和软件包仓库下载依赖。演示使用脚本模型和合成订单，开箱即可运行，无需模型密钥。

1. 点击 `演示 alice`，输入 `alice@example.com` 完成核验，再输入 `查询订单 A100` 查看订单。
2. 输入 `取消订单 A100，不再需要`，检查方案后点击 `确认此方案`，查看取消回执。输入 `查询订单 B200` 可验证跨账号拒绝。
3. 输入 `转人工` 可创建交接。点击 `切换账号`，再点击 `演示 support`，在客服工作台的案件队列中查看交接。
4. 切换到 `演示 operator`，打开同一个案件查看执行轨迹。可以只读回放、导出脱敏轨迹，并查看技能和知识版本。

```bash
docker compose logs -f api frontend
docker compose down
```

`down` 会保留 SQLite 数据卷。重演订单取消时，可用 `docker compose -p servora-fresh up --build -d --wait` 启动新沙箱。先停止占用同一端口的演示栈，或通过 `SERVORA_WEB_PORT` 和 `SERVORA_API_PORT` 指定不同的本机端口。

## Docker 开发与测试

停止占用默认端口的演示栈后，启动独立的开发项目。开发模式启用 Vite 热更新和 Uvicorn 自动重启，并在镜像中安装 `package-lock.json` 和 `requirements-servora.lock` 中锁定的依赖。

```bash
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml up --build -d --wait
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml exec api env -u SERVORA_ENABLED -u SERVORA_ALLOW_MODEL SERVORA_PROVIDER=scripted ANTHROPIC_API_KEY=offline-test ANTHROPIC_BASE_URL=http://127.0.0.1:9 python -m pytest tests -q
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml exec frontend npm test
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml exec frontend npm run build
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml down
```

修改锁文件后再次运行带 `--build` 的启动命令。若要单独运行 CLI 演示，可在默认 Docker 栈执行 `docker compose run --rm --no-deps api python -m scripts.servora_demo`。CLI 每次创建临时沙箱，经 MCP 取消订单、核验结果并检查越权拒绝。

## 私有配置

需要自定义运行参数时，可复制 [环境变量模板](.env.servora.example) 到 `.env.servora.local`，填入自己的配置，再在 Bash 或 WSL 中启动独立项目。下面的命令为该项目分配单独的数据卷和本机端口。

```bash
cp .env.servora.example .env.servora.local
# 编辑 .env.servora.local 后启动
SERVORA_ENV_FILE=.env.servora.local SERVORA_WEB_PORT=15175 SERVORA_API_PORT=18082 \
  docker compose -p servora-private up --build -d --wait
```

Git 和 Docker 构建会忽略 `.env.servora.local`。使用自定义令牌时，在工作台的 `访问令牌` 输入框登录。启用真实模型需同时设置 `SERVORA_PROVIDER=anthropic`、`SERVORA_ALLOW_MODEL=1`、模型名和私有密钥，计费由所选服务商决定。

仓库保留的旧部署入口使用 `.env.example` 对应的 `.env`，通过 `docker compose -f docker-compose.yml` 选择。

## 本机 Python 和 Node.js 运行方式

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

用相同的浏览器演示步骤操作。重演取消时，给 API 指定一个新的 `SERVORA_DATA_DIR`。运行本机测试和 CLI 演示。

```bash
source .venv/bin/activate
bash scripts/servora.sh test
bash scripts/servora.sh demo
```

CLI 演示可用 `--output .runtime/another-demo` 保存轨迹。[τ²-bench 适配](evaluation/) 使用独立环境，许可见 [第三方许可](docs/licenses/tau2-MIT.txt)。脚本模型验证覆盖执行流程和业务约束。真实模型效果和生产部署需要独立验收。

## 代码入口

| 路径 | 职责 |
| --- | --- |
| [`servora/`](servora/) | Agent、订单沙箱、任务、状态与观测 |
| [`api/servora.py`](api/servora.py) | Web API 和身份范围 |
| [`frontend/`](frontend/) | 客户、客服与运营工作台 |
| [`data/fixtures/`](data/fixtures/) | 可重放的合成订单和演示旅程 |
| [`tests/`](tests/) | 业务、API、执行与适配测试 |
