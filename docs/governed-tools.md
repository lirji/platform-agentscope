# 受治理工具运行手册

## 当前范围

Phase 4 当前包含 `refund_start`、allowlist-only MCP、远端 Browser 和远端 Code Sandbox。
退款工具只负责调用 Java `workflow-service` 发起退款流程，不会认领、批准、驳回、完成或
删除工作流。Java 继续拥有 Flowable、事务、人工审批和 outbox。

所有受治理工具默认关闭。`refund_start` 的启用开关是：

```bash
AGENT_REFUND_START_ENABLED=true
```

仅打开开关不会授权执行。每次请求还必须同时满足：

1. 已验证内部 JWT 包含 `agent` scope；
2. `Idempotency-Key` 是 1～128 字符的安全业务键；
3. 客户端先调用 `/agent/tool-confirmations`，对精确工具名和规范化 JSON 参数申请短时签名 grant；
4. 执行请求通过 `X-Agent-Confirmation-Grants` 携带该 grant。

grant 同时绑定 tenant、user、tool、参数 SHA-256、幂等键、`iat/exp` 和 `jti`，默认 120 秒过期。
真正调用 provider 前原子消费 `jti`；参数变化、跨租户、跨用户、错误幂等键、过期、篡改或重放
都会 fail-closed。旧 `X-Agent-Confirmed-Tools` 只绑定工具名，现已明确返回 400，不再兼容。

任何写工具启用时必须设置与内部 JWT 分离的 `AGENT_CONFIRMATION_SECRET`（至少 32 bytes）。
本地测试可使用 `AGENT_CONFIRMATION_REPLAY_STORE=memory`；生产开启写工具时配置校验强制使用：

```bash
AGENT_CONFIRMATION_REPLAY_STORE=redis
AGENT_CONFIRMATION_REDIS_URL=rediss://redis.example.test:6379/0
```

MCP、Browser 或 Code 任一外部 provider 开启时，还必须配置第三把独立密钥：

```bash
AGENT_DOWNSTREAM_JWT_SECRET=<at-least-32-bytes-and-not-reused>
```

orchestrator 不转发入口 `X-Internal-Token`。它为每次 provider 调用签发最长 60 秒的
`X-Agent-Service-Token`，只带受限 `agent.tool.invoke` scope，并绑定 provider audience、tenant、
actor、具体 action、`token_use=agent_downstream` 和 `jti/iat/exp`。MCP、Browser、Code provider
必须分别校验 `mcp-provider`、`browser-sandbox`、`code-sandbox` audience 及 JOSE `kid`；错 audience
或把该 token 送回平台业务 API 都必须拒绝。完整语言中立 claims 契约见
`contracts/boundaries/downstream-service-token-claims.schema.json`。

示例仅适用于本地或明确命名的测试环境：

```bash
curl -X POST http://localhost:8085/agent/tool-confirmations \
  -H "X-Internal-Token: ${INTERNAL_TOKEN}" \
  -H 'Idempotency-Key: refund-order-101-request-1' \
  -H 'Content-Type: application/json' \
  -d '{"toolName":"refund_start","arguments":{"message":"为订单 101 发起退款审批流程"}}'

# 从上一步 201 响应读取 grant；展示并确认的参数必须与执行时工具参数完全一致。
curl -X POST http://localhost:8085/agent/process/run \
  -H "X-Internal-Token: ${INTERNAL_TOKEN}" \
  -H "X-Agent-Confirmation-Grants: ${CONFIRMATION_GRANT}" \
  -H 'Idempotency-Key: refund-order-101-request-1' \
  -H 'Content-Type: application/json' \
  -d '{"goal":"为订单 101 发起退款审批流程"}'
```

签名 grant 和幂等键来自 HTTP 请求上下文，不是 Agent 工具参数；模型不能自行设置或覆盖。
Python 调 Java 时只发送 `message/chatId/dedupeId`，租户、用户和 trace 继续通过已验证内部
token 与 trace header 传播。

## 退款跨后端重试与回滚

新业务若需要在 Java Agent 与 AgentScope 之间重试，从首次签发确认开始就用同一个带前缀的键，例如 `Idempotency-Key: refund-v1:order-101-42`。每笔独立退款分配一个租户内唯一的新键。整个键（含前缀）最长 128 个字符。授权仍绑定原始键、用户和精确参数。再次发起写入需要新的确认，已消费的授权不能重放。

| 调用方提供的键 | 工作流 chatId | 工作流 dedupeId |
| --- | --- | --- |
| 以 `refund-v1:` 开头 | `default`，与 Java Agent 缺省值相同 | `agent-refund-` 加完整键的 UTF-8 SHA-256 小写十六进制摘要 |
| 其他已有键 | `agent:<userId>` | 原始键，仅限原 AgentScope 路径重试 |

发起、超时后自动查回执和显式调用 `refund_receipt` 使用同一映射。保持租户、用户和退款原文一致。回执未找到时先人工核对，禁止换键或切到另一种映射补发。幂等范围只覆盖审批实例创建，异步提交和模型推理仍可能多次执行。

上线前确认历史业务未使用该前缀，并等所有承接该流量的副本都支持新协议再启用。历史业务不要补前缀。若旧系统已使用该前缀，先隔离历史请求并核对账本。回滚时先停止新键发起，将在途新键保留在支持该协议的版本上查回执，核对完再回滚。不要把新键交给旧 AgentScope 写入。离线对照样例见 [Java 退款请求](../eval/baseline/refund-java-v1.json)。

## 已确认退款的持久调度

默认关闭。Java workflow-service 完成 V5 迁移后，在双方配置至少 32 字节的独立 `REFUND_DISPATCH_SECRET`。先设 Java `WORKFLOW_REFUND_DISPATCH_ENABLED=true`，再设本服务 `AGENT_REFUND_DISPATCH_ENABLED=true`。仍需开启 `AGENT_REFUND_START_ENABLED` 和原有一次性确认，生产继续使用共享的确认消费存储。仅 `refund-v1:` 键改走持久入口。旧业务保留原路径。

写请求只发一次。Java 已提交意图后，即使 AgentScope 退出，Java 调度器也能在有效期内接管。审批实例、完成标记与幂等账本同事务提交。接管校验原始主体、部门、短期授权和诉求，不实时回查外部 IAM。超时或 5xx 只查一次回执，禁止回落到另一写入口。未确认时保留原键和原文，使用 `refund_receipt` 核对，必要时检查 Java 调度表。提交意图前中断、授权过期或三次执行失败需要人工核对。没有开放对 MCP、支付或整个 DAG 的自动写重放。

回滚或轮换密钥前，先暂停新发起并核对 Java 的 PENDING 和 REVIEW 记录。排空在途请求后先关闭 AgentScope 调度开关，再停 Java 调度。保留原键和账本，禁止混用不支持新协议的旧副本。

## 状态语义

- `COMPLETED`：Java 工作流判定低风险并自动受理。
- `WAITING_APPROVAL`：只表示已经创建人工审批任务，不表示退款已批准。
- `deduplicated=true`：Java 返回同一业务键对应的既有流程，没有再次发起。

AgentScope 客户端不自动重试 `refund_start`。Java 将 `dedupeId` 写入 `WF_IDEMPOTENCY` 权威账本，
由数据库唯一约束串行化并发请求，并让 claim、Flowable 实例创建和实例绑定参加同一事务：同键同参数
返回原实例，同键改参数返回 409，创建失败不占用键，跨租户键空间独立。这里保证的是 workflow-service
接收边界的强幂等；不把后续外部支付系统描述成 exactly-once，真正退款执行仍需支付方自己的幂等键。

## 工具业务结果

`/agent/run` 返回的步骤、DAG 内的 Agent 步骤和会话检查点可包含 `businessOutcome`。例如 SQL 被拦截时，模型仍可能正常结束本轮对话。调用方可按步骤判断查询是否执行。

```json
{"stopReason":"DONE","steps":[{"n":1,"action":"analytics_sql","businessOutcome":"BLOCKED","observation":"查询被安全护栏拦截，未执行。请换一个只读、限定本租户数据的问法。"}]}
```

| 业务码 | 含义 |
| --- | --- |
| `SUCCESS` | 工具正常返回。远端工具返回的文本不作为业务事实证明 |
| `NO_DATA` | 查询正常结束且没有匹配记录 |
| `BLOCKED` | 安全护栏拦截，未取得可用结果 |
| `REJECTED` | 参数、权限、确认或业务请求被拒绝 |
| `FAILED` | 工具执行或依赖调用出错 |
| `UNCONFIRMED` | 无法确认写入或工作流结果。保留原键核对，避免自动重发 |
| `WAITING_APPROVAL` | 等待人工审批 |
| `COMPLETED` | 工作流已结束。批准、拒绝或支付结果须核对权威记录 |

结果来自工具事件，调用方不要解析自然语言推断状态。旧步骤或没有可识别业务码的成功事件省略该字段。遇到缺失字段按未知处理。会话恢复保留已有业务码。工具失败不会直接把整轮 `stopReason` 改为失败。

## MCP 配置与边界

MCP 只支持远端 Streamable HTTP，禁止 stdio、本地子进程和未经配置的动态工具。启用时 URL
和非空工具 allowlist 缺一不可：

```bash
AGENT_MCP_ENABLED=true
AGENT_MCP_URL=https://mcp.test.example/mcp
AGENT_MCP_TOOLS_JSON='[{"serverId":"weather","remoteName":"get_weather","description":"读取天气","metadata":{"name":"mcp_weather_get_weather","readOnly":true,"sideEffect":"none","idempotency":"none","requiresConfirmation":"never","requiredScopes":["agent"],"timeoutSeconds":5,"retryPolicy":"none"}}]'
```

本地工具名必须以 `mcp_<serverId>_` 开头。远端名、描述和完整 Tool Policy 都由运维配置固定；
不会把远端 discovery 结果自动交给模型。`platform.agent.*` 会在配置加载时拒绝，避免经 Java
interop 再调用 AgentScope 形成递归。

只读 MCP 工具可按 scope 自动执行。所有写工具（含 low、medium、high）必须配置
`requiresConfirmation=always` 和 `idempotency=request_key` 或 `business_key`。任一缺失或关闭会在配置加载时失败。
两种策略均要求调用方提供 `Idempotency-Key`。远端须按 `platform/idempotencyKey` 自行保证去重。
通过签名 grant 确认本地工具名及完整 FunctionTool 参数（MCP 形态为
`{"arguments": {...}}`）。调用只发送配置中的远端
工具名和模型参数，可信身份、trace、确认和幂等键由请求上下文控制；模型参数若包含
tenant/user/token/trace/confirmation/idempotency 覆盖字段会在本地拒绝。

出站时专用服务令牌与 trace 使用 HTTP header；幂等键仅放入实际 `tools/call` 的 MCP `_meta`，
不会附着到 `initialize` 握手。确认只在本地策略中消费，不会作为可伪造参数发送给 provider。

默认参数上限 65536 bytes、文本结果上限 32768 字符；每项工具独立声明最长 300 秒超时。
当前实现每次只执行一次 `tools/call`，不会自动重试写工具。服务端错误统一脱敏为稳定错误。

## 远端 Browser 与 Code Sandbox

两类能力都默认关闭，且 URL 为空时即使误开开关也会启动失败：

```bash
AGENT_BROWSER_ENABLED=true
AGENT_BROWSER_SANDBOX_URL=https://browser-sandbox.test.example
AGENT_BROWSER_ALLOWED_HOSTS_JSON='["docs.example.com"]'

AGENT_CODE_EXEC_ENABLED=true
AGENT_CODE_SANDBOX_URL=https://code-sandbox.test.example
```

Browser 暴露 `browser_open/click/click_xy/type/screenshot/see`。open/click/type 等可能触发网络
或页面副作用的工具都要求显式确认与幂等键；screenshot/see 只读。URL 只允许 HTTP(S)、禁止
内嵌凭据并必须精确命中 host allowlist。allowlist 会随每个动作传给 sandbox，provider 必须对
导航、重定向和子资源继续执行 DNS/egress 策略；返回 URL 越界会被 orchestrator 拒绝。

每次 Agent run 使用由 tenant/user/幂等键哈希得到的不透明 session ID，不把原始身份放进
JSON；只读请求没有幂等键时才使用 trace。每个动作使用跨重试稳定的不透明 operation ID；run
结束后调用远端 session DELETE，清理失败只记录低敏错误，不改变 Agent 主结果。provider 还必须
配置 TTL，处理客户端异常退出。

`code_exec` 保持旧能力的 Java 片段语义，但只调用 `/v1/code/execute`。请求强制
`networkEnabled=false`、`workspace=ephemeral`，并传入 wall-clock timeout、源码/输出、内存和
进程上限。sandbox provider 必须拒绝不能满足这些约束的请求。orchestrator 不包含 subprocess、
JShell、Docker、Playwright 或 Selenium 执行路径，也不会在远端失败时本地重试。

Browser/Code provider 的语言中立契约位于 `contracts/boundaries/browser-*.schema.json` 和
`code-execution-*.schema.json`。当前仓库只交付 client contract 与离线 stub；在一个明确命名、
可弃的 sandbox 环境通过逃逸、DNS rebinding、重定向、资源耗尽和 TTL 测试前，不得生产启用。

## 灰度与监控

1. 先保持开关关闭发布策略代码，确认只读回归无变化。
2. 在本地 stub 验证缺 scope、缺确认、缺幂等键、provider 4xx/5xx、超时和重复键。
3. MCP 先只配置一个只读工具，核对远端审计中的 tenant、trace、工具名和参数上限。
4. 仅为测试租户开启，执行旧/新评测用例并检查 workflow 实例数或 MCP provider 调用数。
5. 观察工具调用、policy denied、provider 失败、P95 延迟、重复实例率和 MCP 超时率。
6. Browser/Code 先做 provider 隔离与逃逸测试，再为单一测试租户、单一 host/language 开 canary。
7. 生产启用仍需要独立 canary、监控阈值、值班人与变更批准。

低基数计数器为 `agent_tool_policy_denials_total{tool,reason}` 与
`agent_tool_provider_failures_total{tool,provider}`。标签中不放 tenant、user、URL、参数、源码或
token；具体租户排障通过已有 trace 和结构化 run 日志关联。

## 回滚

能力级回滚：设置 `AGENT_REFUND_START_ENABLED=false` 并滚动重启 orchestrator。已创建的 Java
流程继续由 workflow-service 正常处理，不能通过关闭 Agent 工具撤销。

MCP 能力级回滚：设置 `AGENT_MCP_ENABLED=false` 并滚动重启；也可从
`AGENT_MCP_TOOLS_JSON` 移除单个工具后重启。已完成的远端副作用不会因移除工具而撤销，
不得在回滚时重放请求。

Browser/Code 分别通过 `AGENT_BROWSER_ENABLED=false`、`AGENT_CODE_EXEC_ENABLED=false`
回滚并滚动重启。Browser provider 中残留 session 由 DELETE/TTL 清理；已发生的页面外部副作用
不能撤销。Code job 关闭入口后不得自动转到本地执行。

如果 Agent 主链出现广泛回归，按整服务回滚手册把路由切回保留的 Java `agent-service`。
已经成功发起的流程不得通过静默重试或路由回切再次执行。

### 写工具配置升级与回滚

升级前检查所有 MCP 白名单。缺少确认或幂等能力的写工具先从白名单移除，不能将其改标为只读。
如需回滚，先停用不满足约束的绑定，保留原始业务键、确认消费记录和在途回执。旧版本不输出
`businessOutcome`，依赖该字段的下游先切换到兼容读取模式。保留已修复依赖版本和审计门禁。

### 检查点恢复与动作上限

恢复前仍由原有会话校验租户、用户、任务和版本。循环窗口只从该检查点末尾的工具名与规范化输入恢复，观察文本和其他会话不参与。恢复后命中重复次数上限时沿用 LOOP 停止原因，无新增请求字段或持久化字段。回退使用前一镜像，保留检查点和幂等记录。回退后重复计数在恢复处重新开始，继续保留副作用确认和令牌限额。

### DAG 结果仲裁

同一任务发现同一订单的 SUCCESS 与 NO_DATA 不一致、成功观察不同、任一工具未确认或等待审批时，将 acceptedByThreshold 置为 false。开启评审时写入固定人工复核原因并停止自动重规划，避免重放副作用。业务端仍要检查步骤的 businessOutcome，不得将合成答案当作执行凭证。冲突仅在同一次请求中比较。个人记忆仅对当前时区和默认币种提出冲突建议，历史表达不自动合并。无需迁移数据库，回退到上一版本镜像后必须在调用方保留人工确认。
