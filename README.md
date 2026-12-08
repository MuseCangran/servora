# Servora（务行）· 可控电商售后 Agent 执行框架与多角色工作台

**Servora（务行）** 是一个面向电商售后交易场景的**可控多 Agent 执行框架（Agent Harness）与多角色服务工作台**，基于 EchoMind 的 Python 后端与 Vue 前端演进，零售业务规则对齐 [`τ²-bench`](evaluation/) 沙箱约束。针对真实订单售后中“复合意图易误触、读写权限混杂、超时重发导致重复改单”等难题，系统以「**原文锚定意图理解 → 受限只读专家并发查证 → 按需加载 Skills → 服务端版本化方案确认 → 幂等 MCP 沙箱执行与回执核验**」为核心闭环，确保每一次订单与账户变更都可审查、可恢复、可追溯。

> `Python 3.12` · `FastAPI` · `Vue 3` · `SQLite` · `MCP` · `SSE` · `τ²-bench Adapter`

[为什么做 Servora](#为什么做-servora) · [系统架构与执行闭环](#系统架构与受控执行闭环) · [五大核心工程机制](#五大核心工程机制) · [业务范围与工作台](#支持的零售业务与三角色工作台) · [代码导航](#代码结构与核心模块导航) · [快速开始](#快速体验与开发运行)

| 客户工作台：目标追踪与带版本方案确认卡 | 运营工作台：案件审计、脱敏轨迹与只读回放 |
| :---: | :---: |
| ![客户工作台方案确认界面](docs/screenshots/customer-proposal-workbench.png) | ![运营工作台审计与时间线界面](docs/screenshots/operator-trace-workbench.png) |

*上图来自基于脚本模型与真实 MCP 零售沙箱的浏览器端到端验收记录：左侧客户完成身份核验与方案确认，右侧运营可查看目标状态、时间线、工具 Span、费用账本与脱敏执行轨迹（脚本模型用于验证流程与安全约束，不代表真实大模型评测分数）。*

---

## 为什么做 Servora

常规“大模型 + FAQ 知识库”客服一旦接入真实的订单修改、退换货与退款链路，会立即暴露出三类高风险工程问题：

1. **复合诉求与局部否定极易误操作**：客户常在一句话中同时混合商品咨询、多笔订单查询与条件性操作（例如“查一下 shirt L 码库存和订单 A102 实付，先别取消 A100”）。若直接将整段话交给单步大模型调用工具，极易在未区分主体与否定词的情况下误触发写操作。
2. **读写权限混杂与业务规则漂移**：取消订单、修改待履约商品/地址/支付方式、退货、换货与修改默认地址共 7 类写操作涉及资金、库存与订单状态前提，不能把所有写规则一次性塞进系统提示词，也不能让推理模型直接跳过业务约束改库。
3. **网络超时、重复点击与结果未知写入（Unknown Write）**：用户刷新页面或重复发送确认请求时，若没有幂等控制和状态版本绑定，就会造成重复退款或基于过期订单状态执行；若写入请求发出后在网关/子进程处超时丢响应（`unknown`），盲目自动重试同样危险，而直接忽略又会导致账实不一致。

Servora 将“理解、查证、规则加载、方案计算、人工确认、沙箱写入、异常恢复”拆解为边界清晰的受控阶段，解决上述可靠性与安全性难题。

---

## 系统架构与受控执行闭环

```mermaid
flowchart TD
    UI["Vue 3 三角色工作台<br/>(客户 / 客服 / 运营)"] <-->|REST + SSE Last-Event-ID| API["FastAPI 服务层<br/>身份作用域 · client_request_id 幂等"]
    API <--> Store[("SQLite StateStore<br/>持久任务信封 · 原子 CAS · 操作回执")]
    Store --> Worker["独立 Worker & Harness.advance<br/>可控 Agent 执行循环"]
    Worker -->|多目标增量拆解| Understand["原文锚定意图理解<br/>主体绑定 · 局部否定 · 歧义追问"]
    Worker -->|单层并发 ≤2 专家| Experts["受限只读专家<br/>商品 / 账单 / 订单接待 / 升级调查"]
    Worker -->|按需激活正文| Skills["7 类零售 Skills & 核验知识库<br/>规则加载与授权分离"]
    Worker --> Proposal["服务端生成带版本 Proposal<br/>状态 Diff · 金额 · 有效期"]
    Proposal -->|展示差异卡| UI
    UI -->|客户携带 expected_version 确认| Approval["校验版本并消费批准"]
    Approval --> MCP["MCP 零售工具服务端"]
    MCP --> Retail[("零售沙箱订单状态<br/>& 稳定 operation_id 回执")]
    Retail -->|核实结果 / 未知写对账| Worker
```

---

## 五大核心工程机制

### 1. 原文锚定的多目标理解与指代消歧

- **复合语句分句与目标状态追踪**（[`servora/agents/understanding.py`](servora/agents/understanding.py)）：将包含多个订单与动作的长句拆分为独立的 `GoalState` 子目标并关联源事件，分别记录每个目标的进度（待补信息、待确认、已完成、已撤回或已转人工）。
- **局部否定隔离与歧义拒猜**：子句级的否定与撤回（如“先别取消”、“撤回这笔”）仅抑制对应目标，不干扰同轮其他查询或办理；当对话中仅存在单一活跃订单时可自动承接指代，若同时出现多个候选订单且语义指代不明（`ambiguous_order_reference`），则暂停写流程并显式向用户澄清，绝不按最近时间替用户猜测高风险资金操作。

### 2. 单主控 Harness 与受限只读专家协同

- **协议校验与有界执行循环**（[`servora/runtime/loop.py`](servora/runtime/loop.py)、[`servora/runtime/budget.py`](servora/runtime/budget.py)）：核心入口 `Harness.advance` 负责推进状态机、校验模型输出的 `ToolCall` 参数契约，并通过统一预算网关约束调用轮次与用量开销；写操作存在未核实状态（`dispatching` / `unknown` / `verifying`）时禁止盲目发起新的并发委派。
- **单层只读专家并发查证**（[`servora/agents/coordinator.py`](servora/agents/coordinator.py)）：主控可通过 `Coordinator` 最多并发调度单层 2 个只读专家角色（`reception_order`、`product_support`、`aftersales_billing`、`escalation`），且仅开放作用域内的只读工具（`get_product`、`get_order`、`get_user`、`list_orders`、`lookup_operation`）。专家必须返回带 `evidence_refs` 的结构化事实 `RoleResult`，**没有任何身份绑定、审批或写入权限**，由主控统一核验后向客户作答。

### 3. 按需加载的 7 类售后 Skills 与版本化方案确认

- **Skills 按需激活与上下文编译**（[`servora/skills/registry.py`](servora/skills/registry.py)、[`servora/context/compiler.py`](servora/context/compiler.py)、[`skills/`](skills/)）：将 7 类零售改单与售后流程规范沉淀为独立的 `SKILL.md`；未激活的 Skill 正文不进入初始上下文，从而降低无关规则干扰与上下文开销；同时支持事件上下文压缩与大型产物外置（[`servora/context/artifacts.py`](servora/context/artifacts.py)）。
- **规则加载与执行授权严格分离**：加载 Skill 仅代表 Agent 获知办理前提；所有变更必须由服务端根据当前订单状态、商品差价与支付渠道生成带 `version`、变更前后 Diff、金额影响与有效期的 **Proposal**。客户必须携带匹配当前版本的 `expected_version` 显式确认（点击确认卡或输入文字确认），若中途改口或撤回则旧方案立即失效。

### 4. 幂等 MCP 沙箱写入、未知结果对账与持久化恢复

- **标准 MCP 工具执行与领域校验**（[`servora/tools/mcp_backend.py`](servora/tools/mcp_backend.py)、[`servora/domains/retail/`](servora/domains/retail/)）：通过标准 MCP 协议调用隔离的零售领域服务端执行业务写入，服务端对身份作用域、订单状态、版本与金额执行最终强校验。
- **幂等请求与未知写核实**（[`servora/runtime/operations.py`](servora/runtime/operations.py)、[`servora/state/store.py`](servora/state/store.py)）：写入接口要求携带 `client_request_id`，重复提交同一 ID 与载荷直接返回原回执，同 ID 异载荷返回 `409` 冲突；底层 SQLite 通过原子 CAS 与稳定 `operation_id` 保证不产生重复业务效果。当写入因超时进入 `unknown` 状态时，系统**绝不自动重试写操作**，而是保留待核实状态并引导或调度凭原 `operation_id` 查询业务回执对账。
- **独立持久 Worker 与 SSE 有序恢复**（[`servora/worker.py`](servora/worker.py)、[`api/routes_runs.py`](api/routes_runs.py)）：长任务由 `StateStore` 中的持久任务信封驱动并交由独立 Worker 执行，与前端 HTTP 连接解耦；前端通过带 `Last-Event-ID` 的 SSE 流订阅状态，刷新页面或断线重连后不丢失当前方案，也不会重复渲染历史消息。

### 5. 闭环核验知识库、可治理客户偏好与评测适配

- **Fail-Closed 抽取式知识核验**（[`servora/knowledge/`](servora/knowledge/)、[`servora/verification/publish.py`](servora/verification/publish.py)）：运营人员可导入、发布与退役政策文档；客户提问检索并回读在架有效文档后，发布前校验器强制要求每条公开结论精确匹配当轮实际读取的原文片段（`evidence_refs`），自动检测跨文档事实冲突，并硬性拦截用静态知识库回答实时价格、库存或订单状态的行为。
- **可治理长期偏好记忆**（[`servora/memory/`](servora/memory/)）：客户通过身份核验后可显式记录、更正、查看与遗忘个人偏好（如尺码偏好），高敏订单或地址变更仍坚持每单显式确认。
- **官方评测协议适配**（[`evaluation/`](evaluation/)）：内置 `τ²-bench` 适配层与可重放的合成零售旅程（[`data/fixtures/`](data/fixtures/)），支持在不依赖外部付费模型的情况下通过固定脚本模型验证工具契约、状态流转与参考数据库一致性。

---

## 支持的零售业务与三角色工作台

### 业务能力覆盖

| 业务对象 | 支持的操作与能力 |
| --- | --- |
| **待履约订单（Pending）** | 取消订单（`cancel_order`）、替换商品（`modify_pending_order_items`）、修改收货地址（`modify_pending_order_address`）、修改支付方式（`modify_pending_order_payment`） |
| **已送达订单（Delivered）** | 申请退货（`return_delivered_order_items`）、申请换货（`exchange_delivered_order_items`） |
| **客户账户与偏好** | 修改默认收货地址（`modify_user_address`）、身份核验、显式偏好记录/查看/遗忘 |
| **咨询、检索与升级** | 商品与库存查询、历史订单与交易回执核对、版本化政策问答（带 `evidence_refs`）、人工客服交接（`escalation`） |

### 三角色服务工作台（后端强制鉴权）

- **客户（`customer`）**：核验身份、管理多目标诉求进度、审查服务端变更 Diff 方案并确认/撤回、核实 `unknown` 写入回执、查看来源引用或申请人工转接。
- **客服（`support`）**：接入待人工处理案件队列，查看同租户客户诉求上下文与交接原因。
- **运营（`operator`）**：总览服务运行监控、Token/费用账本与基础设施状态；查看案件时间线、工具 Span 与固定版本快照；执行**零模型调用的纯只读回放**、导出隐藏个人敏感文本的**脱敏执行轨迹**、新建独立沙箱分支重跑，以及管理知识文档发布/退役与技能版本。

---

## 代码结构与核心模块导航

| 路径 | 职责说明 |
| --- | --- |
| [`servora/`](servora/) | 核心后端框架：`agents/`（多目标理解与只读专家协调）、`runtime/`（`Harness` 主循环、预算网关、操作与交接）、`context/`（上下文编译与产物外置）、`skills/`（Skill 按需注册）、`domains/retail/`（零售动作规则、状态与 MCP 服务端）、`knowledge/` & `memory/`（版本知识检索与可治理记忆）、`verification/`（业务与知识发布前核验）、`state/`（SQLite 持久化、锁与 CAS）、`tools/`（MCP 客户端与工具目录）、`application/`（服务编排与分支沙箱） |
| [`api/servora.py`](api/servora.py) | FastAPI 应用工厂及 `routes_chat` / `routes_runs` / `routes_knowledge` / `routes_operations` 权限路由 |
| [`frontend/`](frontend/) | Vue 3 客户、客服与运营三角色工作台前端源码 |
| [`skills/`](skills/) | 7 类零售售后操作与技术/账单/常规客服 `SKILL.md` 定义及恢复指引 |
| [`data/fixtures/`](data/fixtures/) | 可重放的合成商品、客户、订单与演示旅程数据 |
| [`evaluation/`](evaluation/) | `τ²-bench` 零售评测适配器与脚本回归入口 |
| [`tests/`](tests/) | 单元测试、集成测试、故障注入恢复测试（`tests/faults/`）及 `τ²` 一致性测试（`tests/tau/`） |

---

## 快速体验与开发运行

### 1. Docker 一键本地演示（内置脚本模型与合成沙箱）

需要 Docker Compose v2.24+（Windows 可使用 Docker Desktop WSL 2 集成，建议在 WSL Linux 目录中克隆仓库）：

```bash
git clone https://github.com/MuseCangran/servora.git
cd servora
docker compose up --build -d --wait
```

启动后访问 **http://127.0.0.1:15174**（API 文档 **http://127.0.0.1:18081/docs**，健康检查 `/health`）：
1. 点击 `演示 alice`，输入 `alice@example.com` 完成核验，随后输入 `查询订单 A100`（输入 `查询订单 B200` 可验证跨账号越权拒绝）；
2. 输入 `取消订单 A100，不再需要`，核对右侧服务端方案 Diff 后点击 `确认此方案`，查看状态变更与取消回执；
3. 输入 `转人工` 创建交接，再通过左下角 `切换账号` 切至 `演示 support` 查看待接管案件；
4. 切换至 `演示 operator` 打开同一案件，可查看运行时间线、脱敏导出轨迹、纯只读回放与知识/技能版本。

停止服务：`docker compose down`（会保留 SQLite 数据卷；若需重演 A100 取消流程，可用 `docker compose -p servora-fresh up --build -d --wait` 启动干净沙箱）。

### 2. Docker 开发测试与真实模型配置

```bash
# 停止演示栈后启动热更新开发栈（Vite + Uvicorn 自动重载）
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml up --build -d --wait
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml exec api \
  env -u SERVORA_ENABLED -u SERVORA_ALLOW_MODEL SERVORA_PROVIDER=scripted \
  ANTHROPIC_API_KEY=offline-test ANTHROPIC_BASE_URL=http://127.0.0.1:9 \
  python -m pytest tests -q
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml exec frontend npm test
docker compose -p servora-local-dev -f compose.yaml -f compose.dev.yaml down
```

如需连接真实大模型或自定义令牌，复制 [`.env.servora.example`](.env.servora.example) 到 `.env.servora.local` 并配置 `SERVORA_PROVIDER=anthropic`、`SERVORA_ALLOW_MODEL=1`、模型名与密钥后以独立项目启动：

```bash
cp .env.servora.example .env.servora.local
SERVORA_ENV_FILE=.env.servora.local SERVORA_WEB_PORT=15175 SERVORA_API_PORT=18082 \
  docker compose -p servora-private up --build -d --wait
```

### 3. 本机 Python 3.12 + Node.js 22 运行

```bash
python3.12 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements-servora.lock
npm --prefix frontend ci

# 终端一：API 与内置 Worker
SERVORA_PROFILE=demo SERVORA_PROVIDER=scripted SERVORA_DATA_DIR=.runtime/local-demo \
  python -m uvicorn api.servora:create_app --factory --host 127.0.0.1 --port 18081

# 终端二：Vue 3 前端
CHOKIDAR_USEPOLLING=true VITE_PYTHON_API_URL=http://127.0.0.1:18081 VITE_SERVORA_DEMO=1 \
  npm --prefix frontend run dev -- --host 127.0.0.1 --port 15174

# 运行完整测试与 CLI MCP 沙箱演示
bash scripts/servora.sh test
bash scripts/servora.sh demo
```

---

## 第三方归属与许可

本项目基于 EchoMind 演进并参考 OrderWeave 零售流程设计，接入固定版本 `τ²-bench` 零售评测接口。详细来源与第三方许可见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 与 [`docs/licenses/tau2-MIT.txt`](docs/licenses/tau2-MIT.txt)。
