# 校园网络数字孪生运维平台（Campus Twin）

面向校园网络运维场景的数字孪生监控与智能排障系统。以 **Cisco Packet Tracer 9 的 Network Controller
北向 REST API 为真实数据源**，实现「采集 → 检测 → 归因 → 建议 → 验证」的运维闭环，
配 Three.js 三维可视化与**可切换大模型**的 AI 运维 Agent。

> 一句话：**一个接真实网络数据、能检测故障、能 AI 定位根因的校园网络运维平台。3D 只是它的仪表盘。**

> 📦 **作品集仓库（截图 / PDF 作品集 / 面试手册）**：https://github.com/zz-147/campus-twin-portfolio

[![CI](https://github.com/zz-147/campus-twin/actions/workflows/ci.yml/badge.svg)](https://github.com/zz-147/campus-twin/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.14-3776AB)
![Node](https://img.shields.io/badge/Node-24-339933)

---

<p align="center">
  <img src="docs/作品集截图/15-系统架构图.png" alt="校园网络数字孪生运维平台 · 系统架构" width="920">
</p>

> 上图：真实系统架构（4 个服务 + PT Network Controller 数据源）。下方为 Mermaid 可交互版本与文字说明。

## 系统架构（4 个服务 + 1 个仿真源）

```
┌──────────────── 数据源：Packet Tracer 9 ────────────────┐
│  校园网络仿真（双核心/汇聚/接入/出口/分校区 共 14 台）    │
│  Network Controller  →  Real World Access  →  :58000     │
│  REST API：/network-device /topology /host               │
│           /assurance/health-issues /flow-analysis         │
└──────────────────────────┬───────────────────────────────┘
                           │ HTTP + x-auth-token
┌──────────────────────────▼───────────────────────────────┐
│ 采集与检测后端  :8000（Python / FastAPI / httpx / SQLite）│
│  · 5s 周期采集，驱动可插拔（netcon / simulator / replay）  │
│  · 9 类检测 + 5 类安全事件 + 依赖/隔离聚合 + 降噪 + TTL │
│  · observed_at / source_ts 双时间基准                     │
│  · REST + WebSocket 实时推送                              │
└─────────────┬────────────────────────────┬───────────────┘
              │ REST/WS                     │ REST（只读工具）
┌─────────────▼───────────────┐  ┌──────────▼────────────────┐
│ 3D 可视化大屏 :5173          │  │ AI 运维 Agent :8100        │
│ Three.js 八视图/7 栋楼       │  │ 27 个工具（23 只读+4 运维） │
│ 告警脉冲/详情/实时状态       │  │ function calling 根因分析   │
│ AI 对话面板（接入 8100）     │  │ provider 可切换（DeepSeek…）│
└─────────────────────────────┘  └───────────────────────────┘
```

### 运行架构（Mermaid，含端口与数据流）

```mermaid
flowchart LR
    subgraph PT["Packet Tracer 9（宿主机，不容器化）"]
        NC["Network Controller<br/>127.0.0.1:58000<br/>DNA Center 风格 REST"]
    end

    subgraph SERVICES["campus-twin 服务（可选 Docker Compose）"]
        BE["backend :8000<br/>采集 / 检测 / 告警 / 巡检 / 变更闭环 / 故障单 / 维护窗口"]
        AG["agent :8100<br/>LangGraph + RAG + 根因分析 + 运维变更角色"]
        FE["frontend :5173<br/>Three.js 3D 大屏"]
        BR["mcp_bridge :8200<br/>MCP stdio ↔ HTTP 桥"]
        MCPS["mcp_server（stdio）<br/>10 tools / 4 resources / 3 prompts"]
        FB["feishu-bot<br/>飞书长连接"]
    end

    NC -->|"HTTP + x-auth-token（真实数据）"| BE
    BE -->|"REST + WebSocket 实时快照"| FE
    BE -->|"REST 只读工具"| AG
    FE <-->|"POST /api/chat（含 SSE 流式）"| AG
    AG -->|"HTTP JSON"| BR
    BR -->|"MCP stdio"| EXT["外部 MCP servers<br/>filesystem / memory"]
    MCPS -->|"httpx 只读"| BE
    FB <-->|"飞书 SDK 长连接"| LARK["飞书"]
    FB -->|"HTTP 问答"| AG
```

> 真实数据链路是 **PT Network Controller → backend**；其余服务围绕它做可视化、AI 排障、
> MCP 工具与机器人接入。Docker Compose 见「快速启动 · 方式 B」，PT NC 不在容器内（原因见
> [部署与 CI](docs/部署与CI.md)）。

## 快速启动（方式 A：本机直跑，4 步）

```powershell
# 0) Packet Tracer 9 打开实际工作拓扑，NC 设备开启 Real World Access（端口 58000）：
#    C:\Users\aa156\Cisco Packet Tracer 9.0.0\saves\campus-v2.pkt（14 台设备，日常在此文件上继续保存）
#    当前拓扑也已在仓库归档：pt/campus-v2.pkt（2026-12-05 保存，14 台设备）

# 1) 后端（采集+检测）
cd D:\zdsh\campus-twin\backend
D:\毕设\work\venv-py314\Scripts\python.exe -m uvicorn app.main:app --port 8000

# 2) AI Agent（读取 agent\.env 的模型配置）
cd D:\zdsh\campus-twin\agent
D:\毕设\work\venv-py314\Scripts\python.exe -m uvicorn app.api:app --port 8100

# 3) 前端大屏
cd D:\zdsh\campus-twin\frontend
npm run dev -- --port 5173

# 4) 打开 http://127.0.0.1:5173/
#    首次登录：admin / admin123（右上角用户区 → 登录；登录后请立即修改密码）
#    不登录也能看大屏（只读）；写操作（告警处置 / 故障单 / 变更 / 巡检…）需要登录
```

> 模型切换：编辑 `agent\.env` 的 `LLM_PROVIDER / LLM_BASE_URL / LLM_MODEL / LLM_API_KEY`
> 即可在 DeepSeek / OpenAI / Ollama / mock（离线规则）之间切换，无需改代码。
>
> 浏览器里使用 AI 不需要额外令牌：确认执行 AI 提案时，Agent 会把当前登录用户的
> `Authorization: Bearer` 会话透传给后端，后端按该用户的角色校验（只读账号会被 403 拒绝），
> 审计也记在这个用户名下。只有**无登录态的服务调用**（MCP / CLI / 定时任务）才需要
> `API_TOKEN`（后端）与 `BACKEND_API_TOKEN`（Agent，同值）。已有自动化脚本暂不需要登录时，
> 设 `$env:AUTH_REQUIRED='false'` 可恢复旧的匿名写行为（操作人取 `X-Operator`）。

### 方式 B：Docker Compose（一键启动，2026-12-01 本机实测通过）

已提供根目录 `docker-compose.yml` + 4 个 Dockerfile（backend / agent / frontend / mcp_bridge），
2026-12-01 本机 Docker Desktop 实测：build 四镜像成功、up 后 4 容器 healthy、四端点 HTTP 200；
细节、环境变量与实测记录见 [部署与 CI](docs/部署与CI.md)。

```powershell
cd D:\zdsh\campus-twin
docker compose up -d --build
# 打开 http://127.0.0.1:5173/
# 端口：8000 backend / 8100 agent / 5173 frontend / 8200 mcp_bridge
docker compose down
```

> 容器内默认 `DRIVER=simulator`：PT Network Controller 只监听宿主机 `127.0.0.1:58000`，
> 容器无法直接访问；**真实 NC 数据请用上面的本机直跑方式**。
> compose 不写任何真实密钥，`LLM_API_KEY` 等通过环境变量或根目录 `.env` 注入，默认
> `LLM_PROVIDER=mock` 可离线演示。

## 安全与密钥（重要）

- **本仓库不包含任何 API Key**：`agent/.env`（真实密钥）已被 `.gitignore` 排除，仅本地存在；仓库里只有 `agent/.env.example` 占位模板。
- 复现时自行创建 `agent/.env`（参考 `.env.example`），填入自己的 `LLM_API_KEY`；代码只从环境变量/`.env` 读取密钥，绝不硬编码。
- 仓库同样排除：运行数据库（`backend/data`、`agent/data`、`mcp_bridge/data`）、日志、本地虚拟环境（`.venv*`）、`node_modules`、自动生成的临时截图。
- PT 实验环境口令（`admin/cisco`、设备 enable 口令等）仅为本地 Packet Tracer 模拟器实验配置，与真实生产凭据无关。
- 若发现密钥误提交，请立刻在 DeepSeek/OpenAI 控制台吊销并轮换。

### 写接口门禁（安全加固）

后端与 Agent 对所有**状态变更请求**（POST / DELETE / PUT / PATCH）统一实施多层防护：

| 防护 | 行为 | 配置 |
|---|---|---|
| Origin 白名单 | 浏览器跨站伪造请求（Origin 不在白名单）→ `403`，防 CSRF：恶意网页借用户浏览器发起 AI 对话（消耗 LLM token）或确认设备级 action | 默认白名单：`5173`（大屏 dev）/ `5199`（构建产物预览）/ `8100`（同源部署）；用 `CORS_ORIGINS` / `AGENT_CORS_ORIGINS`（逗号分隔）覆盖 |
| 登录会话（后端，默认开启） | 写请求要求身份：浏览器登录换 HMAC 会话令牌（`Authorization: Bearer`），按角色放行；未登录 → `401`，只读账号 → `403` | `AUTH_REQUIRED`（默认 `true`）、`SESSION_TTL_HOURS`（默认 12）、`ADMIN_INITIAL_USERNAME/PASSWORD`；登录页在右上角用户区 |
| 可选 API_TOKEN | 配置后服务调用（Agent / MCP / CLI）的写请求必须携带 `X-API-Token`，否则 `401`（局域网/公网部署时启用） | 后端 `API_TOKEN`；Agent 调后端用 `BACKEND_API_TOKEN`（与后端同值）；Agent 自身入站门禁用 `AGENT_API_TOKEN`（可选，开启后前端聊天也要带令牌） |

不带 `Origin` 头的请求（同机 CLI、服务间调用、测试脚本）不再仅凭“本机”就放行写操作：
默认要求登录会话或服务令牌（可用 `AUTH_REQUIRED=false` 显式关掉）；GET 只读请求不设门禁
（跨站读由 CORS 白名单限制浏览器可达性）。门禁与认证测试见
`backend/tests/test_security_guard.py`、`backend/tests/test_auth.py`、
`agent/tests/test_security_guard.py`。

**AI 身份委托**：浏览器里的 AI 写操作不持有独立服务身份。前端调 Agent 时已经带了
`Authorization: Bearer <会话令牌>`，Agent 在 `/api/actions/{id}/confirm` 执行确认动作时把它
原样转发给后端（只在请求上下文里，不落库、不写日志）；后端按该用户的角色放行/拒绝，
审计记的是登录用户名。这样 AI 能做什么，始终等于“当前操作人自己能做什么”。

**其他安全设计**：AI action 确认协议（设备级操作需人工确认，600 秒 TTL）、
审计日志（operator/action/target/result，含通知配置变更）、告警静默生效
（同源复发 1 小时内不再通知，防止"静默后仍刷屏"）、密钥只存环境变量
（`repr`/日志/异常消息均不落盘）、Webhook URL 响应只回 masked 值。

### 登录与角色（账号权限）

- **首次启动**自动建管理员（`ADMIN_INITIAL_USERNAME` / `ADMIN_INITIAL_PASSWORD`，默认
  `admin` / `admin123`）；登录后立刻在右上角「用户区 → 修改密码」改掉，README 与启动日志
  都会提醒。
- **角色**：`admin` 管理员（全部写操作 + 账号管理）/ `operator` 值班员（运维写操作）/
  `viewer` 只读（仅 GET；未登录的匿名访问同样只读）。大屏、拓扑、报表等查看不需要登录。
- **会话**：HMAC-SHA256 签名，服务端不存会话状态；改密码 / 停用账号 / 改角色会把
  `token_version` +1，使该账号已签发的令牌立即全部失效。登录失败按用户名限速（60 秒内
  5 次失败 → `429`），口令 PBKDF2 存储、不落明文。
- **账号管理页**（右上角 → 账号管理，仅管理员）：新建账号、改显示名 / 角色、停用 / 启用、
  重置口令；用户名限 ASCII（要进 HTTP 头与审计），口令至少 6 位。
- **审计**：登录成功 / 失败、改密、建号、改角色、停用、重置口令全部写入审计日志
  （筛选族「登录与用户」）；被门禁拒绝的写请求也会留痕（operator=anonymous / result=rejected）。
  AI 确认执行的写操作记在当前登录用户名下，和人工点击按钮的操作同一套审计。
- **接口**：`POST /api/auth/login`、`GET /api/auth/me`、`POST /api/auth/change-password`、
  `GET/POST /api/users`、`PUT /api/users/{username}`、`POST /api/users/{username}/password`。
- **兼容**：设 `AUTH_REQUIRED=false` 回到旧行为（匿名写，操作人取 `X-Operator`）；
  浏览器里的 AI 用当前登录用户的会话（身份委托，不需要服务令牌）；MCP / CLI / 定时任务等
  无登录态服务调用用 `X-API-Token`，服务令牌不能管理账号。

## 拓扑搭建助手（设计 → 搭建 → 运维闭环）

平台不只运维"已建好的网"——它反哺建网：学生在「拓扑管理 → 拓扑规划」画布上拖放设备、连线，
或直接对 AI 说"帮我设计一个两栋楼、双核心、带分校区的校园网拓扑"，然后：

1. **保存草案**（手动画布直接存；AI 方案经确认卡片落库，落库前不改任何现有数据）；
2. **生成配置**：后端把设计文档参数化成本项目已验证的配置模板（VLAN/HSRP/OSPF/NAT/
   分校区静态路由/管理面限源/空闲口关闭），每台设备一份可复制/可下载的 PT 粘贴 CLI，
   并附设计校验提示（单核心单点、未连出口、分校区未接 ISP 等）；
3. **照配置在 PT 里搭建**；
4. **应用到 3D 场景**：设计的楼栋/设备以 pending 状态进入数字孪生场景；
5. **NC 自动发现 → 确认纳管**：真实设备上线后走既有"新设备确认"横幅进入正式运维。

能力边界（生成器只做有把握的配置）：核心 ≤2（两台自动 HSRP 互备）、出口/ISP/分校区
各 ≤1、接入 N 台；IP 自动规划（管理 VLAN 10、业务 VLAN 按接入交换机分配、三层互联
10.0.0.0/24 段、出口↔ISP 10.0.1.0/30、分校区 203.0.114.0/30）；终端不生成 CLI（给
地址规划提示）。设计文档存 `topology_design` 表（版本化 + 审计），AI 走确认协议
（`save_topology_draft`），所有写接口被 Origin 门禁覆盖。

**论文叙事**：数字孪生平台的完整生命周期——设计（AI/人工）→ 配置生成 → 搭建 →
自动发现纳管 → 运维监控 → （告警反馈设计）。

## 数据真实性说明

| 数据 | 来源 | 真实性 |
|---|---|---|
| 设备清单 / 型号 / IOS 版本 | NC `GET /network-device` | ✅ 真实 |
| 物理拓扑（节点+链路+端口） | NC `GET /topology/physical-topology` | ✅ 真实 |
| 主机/终端清单与 ping 状态 | NC `GET /host` | ✅ 真实 |
| 健康问题/告警 | NC `GET /assurance/health-issues` + 自建规则 | ✅ 真实 |
| 接口流量/CPU/温湿度时序 | 行为仿真引擎（PT 不暴露计数器） | ⚠️ 仿真，显式标注 `source=simulator` |

**面试标准回答**：PT 的 Network Controller 提供 Cisco DNA Center 风格北向 REST API，
拓扑/设备/主机/健康问题是仿真网络真实运行状态；只有 PT 不暴露的接口计数器等指标由行为仿真引擎生成，
代码与前端均显式标注来源。

## W15 评测、可靠性与可观测性

| 项 | 真实数据 |
|---|---|
| RAG 语料 | 当前 **363 chunk / 89 篇文档**（仓库运维文档启动时动态索引 + 12 篇 runbook + 7 篇官方文档出处；求职 / 演示 / 需求类文档已移出索引；W15 评测时为 56 篇文档 → 107 chunk） |
| RAG 评测 | 87 query（8 类）。线上配置（hybrid+rerank + 无命中门槛）：recall@5 **1.000**、MRR **0.930**、引用可溯源率 1.000；20 条无关问题误命中 0/20 |
| Agent 可靠性 | 481 tests；重试 2 次（1s/3s）、熔断 5 次/60s、幂等缓存、脏数据归一化；写操作自动执行违规 0 |
| 断点恢复 | 图在 interrupt 暂停 → 进程退出 → 同 conversation_id 恢复 → 确认执行（不同 PID，总 4308ms） |
| 可观测性 | `trace_events` 表 + `/api/traces`、`/api/traces/{id}`、`/api/metrics/agent`、`/api/rag/report`；前端「可观测性」页签 |
| 部署/CI | Docker Compose 4 服务 2026-12-01 本机实测通过（build / up healthy / 四端点 HTTP 200）；**GitHub Actions 6 job 全绿**（Python 3.14 / Node 24） |

详见 [agent/README.md §7.10/§7.11](agent/README.md)、[docs/部署与CI.md](docs/部署与CI.md)、[RAG 评测报告](agent/app/agent/eval/rag_report.json)、[断点恢复报告](agent/app/agent/eval/recovery_report.json)。

## W16 交互完善与飞书通知增强

| 项 | 实现 |
|---|---|
| 设备命名规范 | 类型→前缀（pc→`PC-*`、switch→`SW-*`、ap→`AP-*`、server→`SRV-*`、router→`RTR-*`、controller→`NC`）；新设备名与类型不符时自动纠正并记录 `name_corrected`；新增 `PATCH /api/scene/devices/{name}` 重命名接口（审计 + version++） |
| 场景设备删除 | Agent 新增 `scene_delete` 意图（删除/移除/撤销 + 设备/场景/刚加）：查场景 → 用最近一次 `apply_scene_device` 动作记录解析「刚加的设备」→ 生成 `remove_scene_device` 危险确认卡片（确认后执行）；解析不到时列候选、不瞎删 |
| AI 对话框放大 | 侧栏「⛶ 放大」→ 404px → 1080px 浮层、消息字号 +1、行高 1.65；Esc/再点还原；localStorage 记忆；移动端 94vw |
| 飞书通知升级 | 富卡片（critical 红 / warning 橙 / info 蓝 / 恢复绿，含字段区/备注/可选「打开 3D 大屏」按钮）；恢复通知（`NOTIFY_ON_RECOVERY`，含 clear_reason，批量合并防刷屏）；`POST /api/notify/config` 运行时配置 + 持久化（`backend/data/notify_config.json`，不入库）；前端「告警通知」齿轮设置对话框（回填/保存并测试/仅测试/404 降级） |
| 设备配置文档（W17） | 加设备时自动生成 Markdown 配置文档（设备信息/端口连线表/完整 Cisco IOS CLI/验证命令/撤销命令；PC 给 PT GUI 步骤）；`GET /api/artifacts/{id}` 下载 .md/.txt（RFC5987 文件名、404 处理）；前端「📄 下载配置文档」按钮 + CLI 代码块「复制」；历史会话可恢复 |
| 告警 AI 根因摘要 | critical 告警卡片附带「🤖 AI 分析」：通知 worker 在发送前调 Agent `POST /api/summarize`（大模型 + 知识库命中 → 按告警类型的模板兜底，mock/离线环境也有产出）；只对“告警”卡片生成，恢复/巡检/测试卡片不调；`NOTIFY_AI_SUMMARY=0` 关闭，`NOTIFY_SUMMARY_TIMEOUT`（默认 8 秒）超时即发不带 AI 段的卡片；Agent 配了令牌时后端用 `AGENT_API_TOKEN`（回退 `API_TOKEN`）携带 |
| 智能巡检 + AI 解读 | 定时（`INSPECTION_INTERVAL_SECONDS`，默认 3600）或手动（`POST /api/inspection/run`）聚合设备 / 主机 / 告警 / 采集状态生成巡检报告并推送卡片；报告附「AI 解读」（总体结论 + 风险 + 建议动作）：后端调 Agent `POST /api/summarize`（kind=inspection，大模型回 JSON → 解析不了用规则模板兜底），写进报告的 `ai_summary` 并随报告落盘，飞书 / 钉钉 / 企微巡检卡片和大屏「巡检报告」页都会显示；`INSPECTION_AI_SUMMARY=0` 关闭，Agent 不可用时报告照常生成 |
| 知识库优化（2026-12-05） | **补官方文档出处**：Cisco 的 NTP / Syslog / NetFlow / DNS / AAA 配置与验证、Packet Tracer Network Controller 北向 API、ITIL 与 Google SRE 对故障单 / SLA / MTTA / MTTR / 维护窗口的定义、MCP 与 SSE 规范、LangGraph interrupt / checkpointer 语义、RAG / BM25 / RRF / RAGAS / MRR 的原始论文——43 个知识块，引用里显示「来源：官方文档」，每块带核对过的出处链接。**修检索**：查询分词剔跨词碎片、折叠正反问句、斜杠清单逐项索引、章节标题进索引、带符号哈希、同主题合并、库外标识符守卫。**评测改口径**：相关判定统一按知识主题（原来 section 策略要求块 id 精确相等，引用准确率被结构性压到 0.2 以下）、新增 20 条无关问题负例和线上配置一行。同一判定规则下改前后（原 50 题、线上配置）：recall@5 0.880 → **1.000**、MRR 0.795 → **0.878**，被门槛误杀或挤出前 5 的题从 6 条降到 0；87 题整体 recall@5 1.000 / MRR 0.930。（旧版本 README 里的 0.94 / 0.704 是按“块 id 精确相等”判定的，口径不同，不能直接比。）评测题里有 39 条是本轮新写的、其中一部分被用来补知识块措辞，详见 [agent/README.md §7.10](agent/README.md) |
| 测试 | 后端 **517 tests**、Agent **481 tests**、MCP 48（server 30 + bridge 18）、前端构建 40 modules（gzip JS 245.87 kB）；42 场景评测根因 / 设备定位 100%、动作 19/19、自动执行违规 0 |
| 实测 | 真实飞书群收到红/绿卡片（status 返回 masked URL、sent/failed 计数）；PT 故障注入后约 15 秒出告警（3 轮防抖确认）；设备添加 → PC-JX4 → 说「删掉刚加的」→ 确认卡片 → 删除成功 |

飞书接入步骤见 [docs/飞书接入说明.md](docs/飞书接入说明.md)。

## 运维工作台：变更闭环 / 故障单 / 维护窗口

平台从「监控 + 排障建议」延伸到「有人负责的处置流程」和「可回滚的真实变更」。接口语义于 2026-12-05 在 PT 9.0.0 + campus-v2（14 台设备）上实测。

端到端实测（2026-12-05，14 台设备全部纳管可达）：AI 助手发起的下发被后端 403 拒绝且 NC 设置未变 → 人工下发 NTP → 回读一致 → 回滚 → NC 整份设置与变更前逐字节一致（sha256 相同）；重复回滚 409、非法地址 422。

| 能力 | 实现 | 入口 |
|---|---|---|
| 变更闭环 | 预检 → 经 NC 北向 API 下发 → 回读 NC 保存值逐字段核对 → 不一致自动回滚（回滚同样回读验证）；每次变更落 `change_records`（含变更前值）并写审计，可按记录一键回滚 | 左侧导航「变更管理」；`/api/changes` |
| 设备纳管 | 带凭据把设备加入 NC 管理，同样留痕 | 「变更管理」页；`POST /api/changes/onboard` |
| 故障单 | critical 告警自动建单（`INCIDENT_SEVERITIES`），认领 / 分派 / 备注 / 解决 / 关闭；关联告警恢复后自动置为已解决；SLA（`INCIDENT_SLA_MINUTES`，默认 60 分钟）与超时升级（`ESCALATION_MINUTES`，默认 30 / 60 / 120 分钟）从建单时刻起算、平台采不到数据的时段不计时，只推送「升级」「违约」两类通知；统计 MTTA / MTTR 与超时单数 | 左侧导航「故障单」；`/api/incidents`、`/api/incidents/metrics` |
| 维护窗口 | 计划内维护期间，命中范围的告警不通知、不自动建单，告警列表标注维护中；支持每天 / 每周重复；窗口不改告警数据，结束后仍活跃的告警由下一轮对账自然建单 | 「故障单」页；`/api/maintenance-windows` |
| 巡检检查表 | 巡检报告按固定口径逐项判定（设备 / 主机 / 告警 / 采集 / 变更 / 维护窗口）并折算 0–100 健康得分，结论不依赖大模型；历史报告保留最近 10 份可回看 | 「巡检报告」页；`/api/inspection/history` |
| AI 运维变更角色 | Agent 新增运维变更子 Agent（规则提取参数，不依赖大模型）：下发网络级设置、回滚、纳管、故障单处置都只生成确认卡片，不直接执行 | 「AI 运维」页 |

**能力边界（如实说明）**

- 可下发的只有两类：网络级设置（NTP / Syslog / NetFlow / DNS / AAA）和设备纳管。PT 9.0.0 的 NC 上 QoS 策略接口返回畸形响应，平台不提供；NC 也不提供读取 running-config 或任意 CLI 下发。
- 回读验证核对的是 NC 侧保存值；设备 running-config 是否生效需在设备 CLI 上人工确认（2026-12-05 实测时人工在设备 CLI 上核对过：下发后 3650、ISR4331、2960 的 running-config 随之变化）。
- 开关：`NC_WRITE_ENABLED`（默认 true，设为 false 则所有变更接口返回 403，平台只读）；`AGENT_NETWORK_CHANGES`（默认 false，AI 助手发起的网络变更被后端拒绝，卡片如实显示拒绝原因并引导到「变更管理」页由人执行）。
- 变更类接口同样经过写接口门禁（Origin 白名单 / 可选 `API_TOKEN` / 登录会话），`X-Operator` 头记入审计与变更记录。

## 目录结构

```
campus-twin/
├─ .github/workflows/ci.yml  GitHub Actions 6 job 离线 CI（backend/agent/mcp/feishu/frontend）
├─ docker-compose.yml  Docker Compose 一键启动（4 服务，2026-12-01 实测通过）
├─ backend/          采集+检测+运维工作台（FastAPI :8000，517 tests）
├─ agent/            AI 运维 Agent（FastAPI :8100，481 tests，42 场景评测）
├─ mcp_server/       对外 MCP Server（stdio，10 tools/4 resources/3 prompts）
├─ mcp_bridge/       MCP Client 桥（filesystem/memory → Agent，:8200）
├─ feishu-bot/      飞书机器人（长连接双向接入，Node.js，无需公网）
├─ frontend/         Three.js 3D 大屏（Vite :5173）
├─ configs/          各网络设备配置（Core-3650 / SW-* / Router-4331）
├─ docs/             设计/实验/演示/总结文档
├─ tools/            NC 探针、一键初始化、故障监控脚本
├─ data/raw/         NC API 真实响应样本
├─ pt/               Packet Tracer 工程归档（campus-v2.pkt = 当前 14 台拓扑；campus-final.pkt 等为历史基线）
└─ logs/             运行日志
```

## 文档索引

| 文档 | 内容 |
|---|---|
| [校园网络拓扑设计](docs/校园网络拓扑设计.md) | 拓扑/布线/IP 规划 + 实际落地记录 |
| [PT 环境配置清单](docs/PT环境配置清单.md) | PT 侧配置步骤 |
| [故障注入实验记录](docs/故障注入实验记录.md) | 真实故障闭环实验与暴露的问题 |
| [演示脚本](docs/演示脚本.md) | 3 分钟 / 5 分钟演示流程 + 翻车预案 |
| [录屏演示脚本](docs/录屏演示脚本.md) | 录屏分镜/台词/工具/翻车预案 + 一键启动命令 |
| [面试问答手册](docs/面试问答手册.md) | 436 行 / 55 题：自我介绍、项目讲解模板、8 类高频题、压力应对、反问清单 |
| [W9 Agent 扩展设计](docs/W9-Agent扩展设计.md) | 多 Agent / 场景自动化 / 数据管理契约 |
| [W10 路径追踪告警聚合设计](docs/W10-路径追踪告警聚合设计.md) | 路径追踪 / 告警根因分组 / Webhook / SNMP 驱动契约 |
| [MCP 接入说明](docs/MCP接入说明.md) | MCP Server（对外）+ MCP Client 桥接（对内）架构、配置、安全、验证 |
| [部署与 CI](docs/部署与CI.md) | 本机/Docker Compose/Actions CI、PT NC 容器边界、静态校验与实测记录 |
| [飞书机器人接入](docs/飞书机器人接入.md) | 长连接双向接入：飞书里问 AI/查网络；白名单+限流+去重；写操作不执行 |
| [飞书通知接入](docs/飞书接入说明.md) | 群自定义机器人 3 步接入、富卡片/恢复卡片示例、运行时配置 API、错误码排查 |
| [作品集截图](docs/作品集.md) | 18 张真实运行截图（PT 拓扑/大屏/AI/路径追踪/MCP/架构图/评测数据）+ 使用建议 |
| [作品集 PDF](docs/校园网络数字孪生运维平台-作品集.pdf) | 15 页深色主题作品集（PPTX 源文件同目录），面试投屏/附件可直接用 |
| [进度交接与明日计划](docs/进度交接与明日计划.md) | 阶段进度与待办 |

## 里程碑

| 阶段 | 状态 |
|---|---|
| W1 环境+拓扑+后端 MVP | ✅ 5 台网络设备全 Managed，拓扑 5 节点/4 链路 |
| W2 前端 3D 大屏 | ✅ 4 楼栋/12 标记/实时数据/告警脉冲 |
| W3 检测引擎 | ✅ 7 规则 + 恢复判定 + 降噪 + 时间基准（96 tests） |
| W3 故障注入实测 | ✅ shutdown → critical 告警 → 恢复（见实验记录） |
| W5-6 AI Agent | ✅ 8 工具 + provider 可切换 + 20 场景评测：**真实 DeepSeek 根因 100% / 设备定位 100%**（67 tests） |
| W7 AI 对话面板 | ✅ 三页签信息坞 + AI 助手（真实问答/离线降级）+ 数据新鲜度 + 告警生命周期（冒烟 PASS） |
| W9 演示录屏/文档 | ✅ 演示脚本 / 录屏 / 项目文档已完成（录屏为 2026-11-03 版，UI 改版后可重录） |
| **W9 多 Agent + 场景自动化 + 数据管理** | ✅ 1 主 + 4 子 Agent、自动发现新设备并加入 3D 场景、告警/对话删除（按钮 + Agent action 确认）、审计（后端 129 tests / Agent 147 tests / 30 场景评测 100%） |
| **W10 路径追踪 / 告警根因分组 / Webhook / SNMP 驱动** | ✅ NC flow-analysis 真实路径 4 跳 + 3D 发光路径/断点、告警根因分组与抑制、Webhook 通知（本地接收器实测）、SNMP 可插拔驱动（后端 171 tests / Agent 174 tests / 35 场景评测 100%） |
| **W11 LangGraph 编排引擎** | ✅ StateGraph 节点+条件边、SqliteSaver checkpointer（多轮续聊/重启可恢复）、`interrupt()` 人机中断（写操作暂停图→确认后 resume）；classic 引擎可一键回退（Agent 192 tests，两引擎评测均 100%） |
| **W12 SSE 流式 + 轻量 RAG** | ✅ `/api/chat/stream` 逐 token SSE（真实 LLM 2600+ token 事件）+ 前端逐字渲染/停止生成；18 知识块 BM25-lite 检索 + `[K1]` 引用 + 无命中不编造（Agent 207 tests，38 场景 100%） |
| **W13 MCP 双向集成** | ✅ 自建 **MCP Server**（10 tools / 4 resources / 3 prompts，Claude Desktop/Cursor 可接入）+ **MCP Client 桥接**（filesystem/memory 23 工具 → Agent）；285 Agent tests，只读白名单 + 审计 |
| **W14 飞书机器人** | ✅ 长连接双向接入：飞书群里「状态 / 告警 / 路径 / 读配置 / 任意问答」；白名单 + 限流 + 去重 + 写操作只提示不执行；19 项离线自测通过 |
| **W15 评测/可靠性/可观测性/部署** | ✅ RAG 评测闭环（107 chunks / 48 query / 4 配置：recall@5 1.0、MRR 0.877、引用准确率 0.333、faithfulness 0.660）；Agent 291 tests + 故障注入（重试/熔断/幂等/脏数据）+ 断点恢复；trace_events + 4 个 API；Docker Compose 真实校验 + GitHub Actions 6 job 全绿 |
| **W15 P2 可部署性 / CI / 架构图** | ✅ 4 个 Dockerfile + `docker-compose.yml`（8000/8100/5173/8200，healthcheck + depends_on）+ 6 job 离线 Actions CI + README Mermaid 架构图；Compose 2026-12-01 本机 Docker Desktop 实测通过（部署说明见 docs/部署与CI.md） |
| **W17 设备配置文档** | ✅ 加设备自动生成配置文档（Markdown/TXT）+ `GET /api/artifacts/{id}` 下载 + 前端下载按钮/CLI 一键复制（Agent 291 tests，live 联调通过） |
