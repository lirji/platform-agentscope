# agentscope-platform

[Nexus 模型分流、任务预算和回退](docs/nexus.md)

基于 AgentScope 2.0 的独立 Agent 编排项目，用绞杀者迁移方式逐步替换
`langchain4j-platform/agent-service`。现有 Java 平台继续提供鉴权、知识检索、数据分析、
业务流程、订单、异步任务、互操作和评测能力。

当前状态：**Phase 5 全量默认切换**。除 Phase 1/2 同步能力外，已提供兼容
`/agent/dag/run`、`/agent/dag/plan-run`、`/agent/analyst/run` 契约，具备拓扑分层、
同层有界并行 worker、直接上游结果传播、通用/分析专用规划、synthesis 以及
critic/replan 质量闭环；五类异步提交、任务查询/取消/可恢复 SSE、Reflexion SSE 也已接入
中央 `async-task-service`。Process 默认只读；仅当 `AGENT_REFUND_START_ENABLED=true` 且请求携带
参数绑定的确认 grant 与 `Idempotency-Key` 时可发起 `refund_start`（只发起、不审批）；
异步总开关与中央 orphan reaper 默认关闭，
旧平台 edge 与 interop 的默认目标已切到 `agentscope-orchestrator`，能力发现
`GET /agent/capabilities` 也已兼容。旧 Java 服务仅保留为显式整服务回滚目标；当前只读
工具面不宣称覆盖 Java-only 高风险/写能力，也未执行生产部署。

“Phase 5 全量默认切换”仅指本地/Compose 默认目标。生产发布结论仍为 **NO-GO**：
`docs/operations/production-release-runbook.md` 的外部证据门禁未通过前不得切换生产
`AGENT_URI`。Helm chart 位于 `langchain4j-platform/deploy/helm`，不在本仓库。

## 技术基线

- Python 3.12
- AgentScope 2.0.5
- FastAPI + Uvicorn
- uv
- HTTPX
- Pydantic Settings
- PyJWT

独立的 `agentscope-runtime` 已进入归档路线，新项目直接采用 AgentScope 2.0，并用自有
API/领域边界包装框架。

## 目录

```text
src/agentscope_platform/
├── api/                    # FastAPI 路由、依赖和异常映射
├── application/            # 用例服务与端口
├── domain/                 # 框架无关的 DTO、租户和运行语义
├── evaluation/             # 旧/新 Agent Shadow 对比与迁移门禁
├── infrastructure/
│   ├── agentscope/         # AgentScope 2.0 适配器
│   ├── http/               # 旧 Java 平台工具客户端
│   ├── observability/      # 安全结构化日志与可选 OTel
│   └── security/           # 内部 JWT 兼容实现
└── main.py
```

默认只注册七个只读工具：

- `current_time`
- `rag_search`
- `order_query`
- `schema_explore`
- `analytics_sql`
- `workflow_status`
- `workflow_tasks`

所有 Java 领域服务调用都从已验证的运行上下文传播内部 token 和 `X-Trace-Id`，模型参数不能
覆盖租户身份。入站 token 严格校验 issuer、唯一 audience、kid、token-use、jti、时间窗和最大
TTL。MCP/Browser/Code 外部 provider 不接收 caller token，只接收独立 key 签发且按 audience/action
限权的短时 `X-Agent-Service-Token`。遗留响应中的 `thought` 字段保留为空，不暴露模型隐藏推理。

Phase 4 已加入默认关闭的受治理 `refund_start`。它需要 `agent` scope、`Idempotency-Key`
以及由 `/agent/tool-confirmations` 对精确工具参数签发的一次性短时 grant；旧的仅工具名确认头
会被拒绝。工具只调用 Java workflow 发起流程，绝不自动审批。配置、安全语义、灰度和回滚见
[受治理工具运行手册](docs/governed-tools.md)。

标准 Streamable HTTP MCP 客户端也已迁移，但默认关闭。服务只注册
`AGENT_MCP_TOOLS_JSON` 中逐项声明策略的工具，不支持 stdio、不自动发现并暴露远端工具，
也拒绝 `platform.agent.*` 递归调用。MCP 写工具复用相同的确认和幂等策略。

`browser_*`、`browser_see` 与 `code_exec` 已迁移为默认关闭的远端 sandbox adapter。
orchestrator 不安装 Playwright、不启动 shell/JVM/container，也没有本地 fallback。Browser 同时
要求目标 host allowlist；Code 请求固定禁网、临时 workspace，并携带超时、输出、内存和进程上限。

## 本地启动

```bash
cp .env.example .env
uv sync --dev
./scripts/dev.sh
```

健康检查：

```bash
curl http://localhost:8085/health
curl http://localhost:8085/readiness
curl http://localhost:8085/metrics
```

`/agent/run` 默认要求来自旧平台 edge-gateway 的 `X-Internal-Token`。本地只验证路由时，
可以在 `.env` 中临时设置 `INTERNAL_AUTH_REQUIRED=false`；该设置不得用于共享环境，
`APP_ENV=prod/production` 时会拒绝启动。`/metrics` 与健康探针一样不要求内部 token，
仅导出低基数且不含租户/用户/正文的指标；部署时通过内部网络限制抓取入口。
`/readiness` 会并发探测模型网关，以及所有已启用的 async-task、MCP、Browser、Code
和 Redis confirmation replay 依赖；任一必要依赖不可用时返回 503。Knowledge、Analytics、
Workflow、Order 会显示状态，但降级不阻止只依赖模型的请求进入。响应只包含稳定的
`UP`/`DOWN`/`DISABLED`，不会泄露地址或上游错误正文。

Java 服务分离管理端口时，为 `ASYNC_TASK`、`KNOWLEDGE`、`ANALYTICS`、`WORKFLOW`、`ORDER` 设置对应的 `<名称>_MANAGEMENT_BASE_URL`。探针在该地址追加 `/actuator/health/readiness`，不改变业务请求地址；留空沿用业务地址，兼容旧部署。独立 Compose 使用 `DOCKER_<名称>_MANAGEMENT_BASE_URL`，须确保管理端口从容器可达。Java 整栈 Compose 已配置内部的 9086/9084/9083/9082/9093 端口。已配置管理地址返回失败时保持 DOWN，不自动回退业务地址。

运行指标包含 Agent 延迟直方图、inflight、token、估算成本和终止原因。生产环境应按模型价格配置
`AGENT_INPUT_COST_USD_PER_MILLION_TOKENS` 与
`AGENT_OUTPUT_COST_USD_PER_MILLION_TOKENS`；默认 0 只保留 token 事实，不产生非零成本估算。

`/agent/v2/run` 默认不注册。只有显式设置 `AGENT_V2_ENABLED=true` 并重启后才可访问，
操作与回滚顺序见[候选路由指南](docs/candidate-route.md)。

同步 DAG 入口为 `/agent/dag/run`，与 `/agent/run` 一样强制校验内部 JWT。请求格式、
兼容行为与限制见 [DAG 编排指南](docs/dag-orchestration.md)。
Compose 默认通过 `AGENT_DAG_OPTIMIZATION_ENABLED=true` 启用失败依赖跳过、就绪调度、无工具汇总、
整体预算和有条件结果复用。直接启动时 inline 默认关闭，API/worker 默认开启并启用[节点持久恢复](docs/dag-recovery.md)。

多副本可通过 `AGENT_DAG_CAPACITY_REDIS_URL` 共享 DAG worker 槽位。
租户日预算沿用 Java 计量服务，可选在额度不足时缩短模型输出。
两项默认关闭，配置与回滚见[跨副本容量和模型费用](docs/dag-orchestration.md#跨副本容量和模型费用)。

`/agent/dag/plan-run` 会先生成通用 DAG；`/agent/analyst/run` 使用“先探表后取数”的
只读数据分析 Planner。两者都复用相同 DAG 引擎。

同步 sibling 入口为 `/agent/chain`、`/agent/vote` 和 `/agent/reflexive`。服务端步骤、
并发/阈值配置、安全边界与未迁范围见
[Sibling Orchestrators 指南](docs/sibling-orchestrators.md)。

`/agent/process/run` 默认查询实例状态和待审批任务；启用 `refund_start` 且携带参数绑定的
确认 grant 与幂等键后可发起退款流程，始终不自动审批。早期范围见
[Process 只读切片](docs/delivery/phase-2-process-readonly-slice.md)，当前写能力约束见
[受治理工具运行手册](docs/governed-tools.md)。

异步入口、中央依赖、token 截止、SSE 恢复、灰度和回滚见
[异步编排运行手册](docs/async-orchestration.md)。本地需先启动中央服务，再显式设置
`ASYNC_TASK_ENABLED=true`；默认关闭不会改变既有同步路径。

所有 Java、MCP、Browser、Code 与 async-task 出站调用按进程复用同一个异步连接池，并传播
绝对 `X-Request-Deadline-Ms`。每个依赖有独立的非阻塞 bulkhead 与 circuit breaker；超过并发、
父请求剩余时限或熔断窗口时立即返回稳定的 unavailable 错误。写操作不会在这一层自动重试，
也不会把下游失败降级成伪成功。池大小、keep-alive、并发和熔断阈值见 `.env.example`。

CI、CycloneDX SBOM、镜像扫描、OIDC 签名、发布后验证与 digest 回滚见
[软件供应链与可信发布](docs/software-supply-chain.md)。

语言中立的可恢复执行入口为 `POST /agent/sessions/{sessionId}/run` 与对应 GET；生产以 Redis
revision CAS/租约持久化，每个完整工具边界 checkpoint，且不保存 caller token、原始 goal 或
AgentScope state。版本化能力发现使用 `GET /agent/capabilities/registry`；旧四项 discovery
响应保持不变。契约、安全恢复与回滚见
[Agent 会话检查点与能力注册](docs/agent-sessions-and-capabilities.md)。

### 多轮对话和长期偏好

Compose 默认开启多轮记忆、自动提取、语义重排和优化 DAG。独立 Compose 默认连接宿主机 Redis、Java 和 Qdrant，已有 .env 若指定 memory 存储需改成 redis 并设置有效连接地址。直接启动时根据 Redis 和画像地址自动启用相应功能。各副本使用 `MEMORY_CHAT_ENABLED=true`、`AGENT_SESSION_STORE=redis`，
通过密钥注入 `AGENT_SESSION_REDIS_URL`，使用相同的 `AGENT_SESSION_REDIS_NAMESPACE`。
只需短期对话时设置 `MEMORY_AUTO_EXTRACT_ENABLED=false` 并清空 `MEMORY_QDRANT_URL` 和 `MEMORY_PROFILE_URL`。需要跨会话偏好时，将它设为 Java
`conversation-service` 的内部基地址，例如 `http://conversation-service:8081`。
先升级 Java 到含 `1970be8` 的版本，启用 JDBC 画像和内部 JWT 校验。
两个服务必须信任相同的签发方。客户端通过网关调用，需同时拥有 `chat` 和 `agent` 权限。

| 用途 | 请求 | 示例请求体 |
| --- | --- | --- |
| 开始或继续无工具对话 | `POST /agent/chat` | `{"chatId":"demo","message":"帮我比较两种缓存方案","preference":"偏好 Java 示例"}` |
| 在同一对话中询问只读 Agent | `POST /agent/run?chatId=demo` | `{"goal":"查一下知识库对第二种方案的建议"}` |
| 多个只读 worker 共用同一快照 | `POST /agent/dag/run?chatId=demo` | `{"goal":"比较方案","tasks":[{"id":"a","description":"列出适用条件"},{"id":"b","description":"比较成本"}]}` |
| 清除短期历史 | `DELETE /agent/chat/demo` | 无，成功返回 204 |

- `chatId` 为 1 到 96 位字母、数字、下划线或连字符。相同租户、用户和会话共享历史。部门或权限集合改变后不复用上一轮历史。Agent 带 chatId 时仅允许只读工具，去掉确认授权，不发送副作用命令。省略 chatId 的原有 `/agent/run` 不读写历史。异步任务、规划入口、执行检查点及独立会话候选不接入该短期历史。
- `/agent/chat` 返回 `{"reply":"…","preferenceStatus":"pending"}`。可选字段 `preference` 只将用户显式提交的文字送审。none 表示未提交，pending 表示待确认，declined 表示未新增，unknown 表示对话已保存但提交结果未知，应查询治理列表，避免重放本轮。
- 通过 `GET /memory/governance` 查看候选，向 `POST /memory/governance/{recordId}/decision` 提交例如 `{"expectedVersion":1,"action":"APPROVE"}`，版本取自列表。此后换 chatId 仍可召回。每轮从 Java 读取已确认、未过期的偏好，最多使用最近 4096 字节的完整条目。停用或遗忘会影响后续画像读取。历史回复中已经出现的信息需另行清除。
- 历史保留最近 10 轮和最多 4 条较早问答摘录，按序列化 UTF-8 大小再限制到 12 KiB。超长单轮也可能被截为摘录。只保存成功问答，遮盖常见邮箱、手机号和身份证号。Redis 中仍有业务正文，需限制访问并设置保留期。成功写入按 `AGENT_SESSION_TTL_SECONDS` 刷新，默认 24 小时。不要输入密码、令牌等敏感信息。
- 同一会话并发或生成期间被清除时返回 409。Redis 或已配置的画像读取失败返回 503，不带空背景继续生成。清除历史不会删除长期偏好。回滚时先让客户端停止传 chatId，按需清除会话，再关闭 `MEMORY_CHAT_ENABLED` 并重启。无需删除共享 Redis 或回滚 Java 数据库。

运行 `uv run pytest tests/test_chat_memory.py` 验证契约及 SDK 请求。设置本地 dev_infra 的 `DAG_REDIS_TEST_PASSWORD` 后还会验证 Redis 跨实例续聊、并发和清除。

#### 自动提取、语义排序与多 Agent 记忆

控制台「长期记忆」使用本服务的 `POST /agent/chat`。发送 `{"chatId":"demo","message":"现在有什么记忆吗？"}` 可查看本轮可用的已确认记忆。此类明确的清单请求直接读取授权快照，不调用生成模型、不提取候选，也不将清单写回会话。完整记录在「管理记忆」中查看。

以下能力均依赖多轮对话。先部署含 `068f726` 的 Java 服务。管理入口在展示控制台的聊天工具中，展开「长期用户画像」并点击「管理记忆」。可按内容、会话、待确认及固定等状态查找，偏好冲突时选择「替换旧记忆」，核对原文后确认。替换会检查两条记录的版本，模型无权批准或替换。

- `MEMORY_AUTO_EXTRACT_ENABLED=true` 后，未显式传 preference 的 `POST /agent/chat` 在成功保存问答后额外调用一次确定性模型。只发送当前用户消息，跳过超长和命中常见敏感模式的输入。单条模式最多接受一个 2 到 200 字的原文连续片段，仍需本人确认。明确提交的 preference 优先。抽取失败时保留回答，none 表示没有提交候选。生产使用前应评估额外费用、敏感信息与最多 6 秒的抽取等待时间。
- 同步 `POST /agent/dag/run?chatId=demo` 还要求 `AGENT_DAG_OPTIMIZATION_ENABLED=true`。节点共享同一轮的只读历史和偏好，工具范围与只读白名单取交集，不能继承写入授权。最终汇总成功且达到评审门槛后只保存目标和汇总，不分别提交各节点历史。总时限同时受会话执行超时和 DAG 超时约束。
- 默认固定优先，其他按语义排序，失败时按新近顺序回退。整栈 LiteLLM 默认使用 `memory-embedding` 别名。首次写入遇到集合缺失时按实际维度创建，无建集合权限时需预建 `agent_memory_v1` 集合，使用无名称的 Cosine 向量，维度与嵌入模型一致。将 `MEMORY_QDRANT_URL` 设为内部 REST 基地址（通常使用 6333 端口），通过密钥注入 `MEMORY_QDRANT_API_KEY`，`MEMORY_EMBEDDING_MODEL` 设为现有 LiteLLM 的嵌入别名。仅在批准处理画像的网关上启用。
- 从 Java 的 `GET /internal/agent-memory/pool` 获取本人的有效集合，最多 50 条。固定项先占召回名额。其余条目与当前问题按每批最多 10 条请求嵌入，开启 Token 预算时逐批预留并按返回用量结算。每轮重新嵌入会产生费用。向量库只收到随机 UUID 与临时向量，查询限定本轮 ID，原文取自 Java。重排后复查画像，期间已失效的内容不注入。嵌入超预算、拥塞、查询失败时按原优先级回退。Java 权威读取失败仍返回 503。
- 监控 `agent_memory_ranking` 的 ranked、busy、fallback 和 cleanup_failed。查询结束后按 ID 删除本轮向量。进程崩溃、网络中断或删除失败时可能残留不可被后续请求选中的向量。需限制集合访问、监控残留并按组织保留策略清理。该集合不存业务正文，也不与知识库共用。
- 回退时先停传 DAG 的 chatId，关闭自动提取，清空 Qdrant 地址、密钥和嵌入别名并重启。短期历史与已确认偏好仍可使用。离线验收运行 `uv run pytest tests/test_memory_extensions.py tests/test_chat_memory.py`。本地实际向量测试需要设置 `MEMORY_TEST_QDRANT_PORT` 指向回环隔离实例，可用空实例或同名二维 Cosine 空集合。测试不依赖真实模型。

### 持久记忆索引 V2（默认关闭）

先升级 Java conversation V4 迁移与兼容接口。两端开启 `MEMORY_INDEX_WRITE=true` 后，Java 后台仅用签名的 `memory:index` 身份提交内部快照。AgentScope 通过 `POST /internal/memory-index` 同步增量，返回 202 续批或 204 完成。向量库仅保存向量、摘要和不透明 ID。每批最多新增 10 条。集合名为 `agent_memory_v2_` 加模型别名 SHA-256 前 20 位十六进制，换模型必须换别名并安排旧集合清理。

回填后开启 `MEMORY_INDEX_READ=true`。查询从 Java 的 `/internal/agent-memory/index-pool` 获取最多 1000 条已授权事实，按当前记录号与正文生成允许命中的点 ID，仅嵌入问题。快照变化时放弃旧结果。索引不完整或故障时保留 Java 排序。回退先关读取，保留同步以传播清除。监控 `agent_memory_ranking` 的 synced、sync_failed、indexed、fallback。

离线测试运行 `uv run pytest tests/test_memory_index.py tests/test_memory_extensions.py`。真实依赖测试使用独立的回环 Qdrant 端口 MEMORY_TEST_QDRANT_PORT 和 Redis 端口 DAG_REDIS_TEST_PORT（默认 46379）及 DAG_REDIS_TEST_PASSWORD。嵌入使用测试替身。

### M2 混合记忆排序

仅在持久索引读取开启时使用 `MEMORY_INDEX_RANKING=hybrid`。默认 `semantic` 也是单独回退排序的配置，不影响同步或删除。旧临时重排与无查询的记忆清单保持原逻辑。启动时拒绝未知模式。

Java 先保留置顶项，其余按新近顺序提供。模型只嵌入问题，Qdrant 返回当前授权记录对应的余弦值。分数为 `40 × cosine + 10 × coverage + 15 / (20 + i)`，i 从 0 开始。新近加分最高 0.75。查询中文双字和完整技术词分别保留首尾各 12 与 8 个去重词。coverage 为候选命中的词权重之和除以整个快照可命中的查询词权重之和，单词权重为 `ln((N + 1) / df)`，没有匹配时为 0。正文不跨请求缓存。缺失、重复、越界命中或无效混合分数触发原顺序降级。排序后仍复核授权快照。

按 mode 观察 `agent_memory_rank_duration_ms` 与 `agent_memory_ranking`。运行 `uv run pytest tests/test_memory_hybrid.py` 可离线重放 20 个合成问题。eval/baseline/memory-hybrid.json 的标注使用从 1 开始的记忆序号，memory-cosine.json 按问题行、记忆列保存同一批 text-embedding-v4 的余弦值，保留六位小数。该数据用于开发回归，不能替代独立盲测。

### M3 多事实候选

先完成 Java conversation V5 迁移并部署兼容的会话服务。单独启动默认保留单条协议，Java 整栈 Compose 默认设置 `MEMORY_MULTI_EXTRACT_ENABLED=true`。需同时启用 MEMORY_AUTO_EXTRACT_ENABLED。显式 preference 仍独占单条入口。关闭多条开关并重启 AgentScope 即可回退，既有候选仍可审核。

每轮最多调用一次抽取模型。只接受 1–5 条、每条 2–200 字的完整原文短句，校验八类稳定 code 和 0–100 的整数自评。过长、敏感、假设、临时请求、问题或模型改写会被过滤。规则偏保守，分句不匹配时可能漏提。模型自评未经校准，不授权写入已确认画像。候选原文即证据，不额外持久化整轮消息。

内部 JWT 传递至 `POST /internal/agent-memory/batch`，仅提交 chatId、generation 和 facts 数组。返回 pending 布尔值。失败或超时不重放写入，保留主回答并以 preferenceStatus=unknown 提示用户核对。离线对照运行 `uv run pytest tests/test_memory_extraction.py tests/test_memory_extensions.py`。

### 模型网关熔断与降级

默认关闭。LiteLLM 管理供应商路由及单次请求内的故障切换。可在同一网关配置备用别名，
让 AgentScope 在主别名连续失败后把**新调用**交给备用别名。普通 Agent、DAG 模型角色
和独立会话候选都走统一模型工厂。每个进程独立维护健康状态，重启后从主别名开始。
同一进程的租户共用网关健康状态，身份、模型输入和预算仍按调用隔离。

| 配置 | 默认值 | 作用 |
| --- | --- | --- |
| `GATEWAY_CIRCUIT_THRESHOLD` | 0 | 0 关闭，正数为连续故障次数，可先在测试环境设为 3 |
| `GATEWAY_CIRCUIT_TIMEOUT_SECONDS` | 20 | 启用时的 SDK 网络超时上限，同时受原有调用时限约束 |
| `GATEWAY_CIRCUIT_RECOVERY_SECONDS` | 30 | 熔断后等待下次探测的秒数 |
| `GATEWAY_STANDBY_MODEL` | 空 | 同一 LiteLLM 的独立别名，留空时仅熔断 |

1. 切换前确认备用别名已在网关授权，支持相同的工具、流式协议、上下文窗口及数据处理要求。
   将模型和规划器重试次数设为 0。启用后 SDK 自动重试关闭。网关本身不可达时，两个别名都可能失败。
2. 网关 5xx、连接及传输超时计入故障。4xx（含 429）、预算拒绝和取消均不触发跨租户熔断。
   已发送的模型请求、工具和部分流不会重放。当前调用沿用原有失败契约。所有别名不可用时，
   在预留预算前快速失败。冷却后仅一个新调用探测主别名，成功后恢复，失败再次冷却。
3. 观察 `agent_model_circuit_events` 的 route 和 decision。出现 opened 时检查 LiteLLM 及上游，
   持续 rejected 时检查两条路由和网络，recovered 表示探测成功。备用调用在调用级费用中标记
   unpriced，运行级旧指标仍按主配置估算，实际费用以网关记录为准。
4. API 和 worker 使用一致配置。启用或修改熔断策略会改变任务配置摘要和会话执行版本，
   切换前先排空旧任务。回退时清空备用别名、将阈值设为 0 并重启相关进程。默认关闭时保留原摘要。

本地运行 `uv run pytest tests/test_model_failover.py` 可离线复验主备切换、并发探测、
租户预算和 SSE 失败终态。测试使用模拟 HTTP 传输，不访问真实网关。

## Docker 启动

```bash
cp .env.example .env
docker compose up --build
docker compose logs -f orchestrator
docker compose down
```

容器内默认通过 `host.docker.internal` 访问宿主机上的 LiteLLM 和旧 Java 服务，相关地址可在
`.env` 中覆盖。Compose 不创建或清理旧平台的数据卷。

## 验证

```bash
uv run python scripts/export_contracts.py --check
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest --cov=agentscope_platform --cov-report=term-missing --cov-fail-under=80
uv run python scripts/shadow-smoke.py
uv run python scripts/test_supply_chain_config.py
uv build
docker compose -f compose.yml config
```

真实旧/新服务双跑使用 `agentscope-shadow-eval`。它默认只允许 localhost，凭据只能通过
环境变量注入，报告不保存回答、工具 observation 或 token。具体命令和门禁口径见
[Shadow 双跑指南](docs/shadow-evaluation.md)。`agentscope-shadow-cost` 可将报告 trace
与脱敏 LiteLLM/OTel 账本关联，执行 token/估算成本门禁。

DAG 结构兼容双跑使用 `agentscope-dag-shadow-eval`，只在报告中保存 case、目标标签、
状态码、延迟和稳定错误码，不保存任务结果或综合答案。

## 文档入口

- [项目优势、不足与业务接入评估（2026-10-14）](docs/assessments/project-business-assessment-20261014.md)
- [目标架构](docs/architecture.md)
- [现状与迁移边界](docs/current-system-map.md)
- [重构路线图](docs/migration-plan.md)
- [兼容契约](docs/contracts.md)
- [测试与发布门禁](docs/testing-and-gates.md)
- [Shadow 双跑指南](docs/shadow-evaluation.md)
- [候选路由与回滚](docs/candidate-route.md)
- [DAG 编排指南](docs/dag-orchestration.md)
- [只读 DAG 节点持久恢复](docs/dag-recovery.md)
- [多步骤编排优化问答记录](docs/delivery/dag-optimization/QA_RECORD.md)
- [Sibling Orchestrators 指南](docs/sibling-orchestrators.md)
- [异步编排运行手册](docs/async-orchestration.md)
- [开发指南](docs/development.md)
- [受治理工具运行手册](docs/governed-tools.md)
- [Agent 会话检查点与能力注册](docs/agent-sessions-and-capabilities.md)
- [运行版本与评测数据闭环](docs/evaluation-versioning.md)
- [生产发布、RPO/RTO 与恢复手册](docs/operations/production-release-runbook.md)
- [ADR-0001：采用绞杀者迁移](docs/adr/0001-strangler-agent-orchestrator.md)
