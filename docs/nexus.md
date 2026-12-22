# 通过 Nexus 执行 Agent 模型调用

默认保留原有模型出口。候选 API、worker 及恢复进程应部署同一版配置。开启前检查模型工具调用能力，禁止使用生产写工具做对照。

## 配置与身份

将 NEXUS_BASE_URL 设置为独立网关的完整 /v1 地址，将 NEXUS_BINDINGS 设置为只读 UTF-8 Secret 文件路径。每行使用制表符，依次填写可信租户 ID、项目号、项目密钥和可选模型别名。第四列缺省表示同租户默认项目。示例中的尖括号内容需由部署环境替换。

~~~text
demo	11	<执行项目密钥>	chat-default
demo	12	<规划项目密钥>	chat-reasoning
demo	13	<评审项目密钥>	chat-judge
~~~

规划器和分析规划器使用 chat-reasoning，评审器使用 chat-judge，其他模型使用 GATEWAY_MODEL。用不同项目发布不同模型。租户来自 RunContext，未绑定时拒绝。原 GATEWAY_BASE_URL 仍供独立记忆等未迁移能力使用。禁用备用模型，SDK 及模型层重试关闭。NEXUS_MAX_OUTPUT 默认 1024，上限 4096，须与网关策略一致。网关就绪探针为 /ready，探针通过不代表密钥可用。

## 预算与恢复

DAG 优化开启时将 AGENT_MODEL_MAX_RETRIES、AGENT_PLANNER_MAX_RETRIES 设为 0。共享 Token 预算沿用原预留和结算路径。另可设置 AGENT_DAG_MAX_ESTIMATED_USD、AGENT_DAG_COST_RATES_CONFIGURED=true 及 AGENT_INPUT_COST_USD_PER_MILLION_TOKENS、AGENT_OUTPUT_COST_USD_PER_MILLION_TOKENS。两项费率须覆盖所有候选模型的最高单价。以较高费率向下折算可预留 Token，再与原 AGENT_DAG_MAX_RESERVED_TOKENS 取较小值。该值是任务预留上限，最终推理成本以 Nexus 回执和对账为准。

同一进程采用同一份映射快照。密钥轮换需滚动重载。任务摘要包含地址、输出上限与非敏感的路由映射。相同项目轮换密钥不改变摘要，改绑项目会阻止旧任务直接恢复。变更前排空旧任务。跨度事件 nexus.requested 保存独立幂等键，nexus.inference 保存请求号和版本。超时先由持有原项目凭据的服务查询 /v1/requests/by-key，结果不明确时保留原预留，不重放工具。

## 验证与回退

运行 uv run pytest tests/test_nexus.py 做离线校验。三个仓库同时在本地时从 Ai-Infra 运行 scripts/test-business，脚本限定随机回环端口，用合成订单测试同步、流式及工具调用。真实端点先在隔离项目验证只读任务。回退时停止新任务进入候选实例，处理存量后恢复原配置，移除 NEXUS_BINDINGS 与 NEXUS_BASE_URL，保留账本。

## 固定 GPT 型号

与 Java 的 GPT 联动配置一起使用时设置 NEXUS_PINNED_MODEL=gpt-4.1，并保持 NEXUS_BINDINGS 及 NEXUS_BASE_URL 有效。规划、评审与执行沿用各自的逻辑别名解析项目和密钥，请求体的 model 固定为 gpt-4.1。显式型号必须与网关实际发布一致。不同型号的任务摘要不通用，变更前排空旧任务。留空时保留原有按项目路由行为。

## 推理回执与失联查单

启用 Nexus 后，连接失败、服务端错误或流中断时，客户端用原项目凭据与本次幂等键只读查单一次。网关确认成功且输入输出量完整时，通过原预算预留结算，仍向调用方抛出原错误。回执不能复原丢失的业务回答。取消、账单未知、权限或结算失败均需核对原预留。不要重跑有副作用的工具。

设置 NEXUS_EVENT_DIR 为预建的受限可写目录后，每次请求在出站前落一份事件，随后原子替换。启动实例各自挂载私有持久目录，按 UTC 日和任务范围归档，限制保留期。事件含租户和用户等字段的 SHA-256 指纹、操作号、阶段、请求号和 Token，仍须按敏感数据管理。未配置时不写文件。用 Ai-Infra 的 scripts/business_ledger.py 核对同范围账单，HOLD 时先排查原操作。可通过 uv run pytest tests/test_budget_model.py tests/test_nexus.py 验证。
