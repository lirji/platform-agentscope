# Codex Progress

## 2026-12-14 退款发起恢复

- Java 端 d741776 引入 workflow V5 和默认关闭的持久调度。AgentScope 仅在明确启用后为已确认的 refund-v1: 键签发短时委托。见 docs/governed-tools.md。接管范围始于意图落库，不开放只读 Worker 的写权限。
- Python 全量 634 项通过，覆盖率 90.52%，1 条警告。Ruff、Mypy、契约快照、依赖审计、离线影子测试及 Compose 配置通过。Java 侧 17 项 Flowable 测试通过。隔离 MySQL 验证并发接管和回环 HTTP 上真实 Python 调用，503 后只查原回执，确认重放被拒。
- 未部署或更改生产开关。先迁移、配置双方独立共享密钥并启用 Java 接收端，再启用 AgentScope。远程 CI 以对应提交为准。

## 2026-12-14 依赖审计和工具业务结果

- AgentScope 从 4ba7ec1 接续。更新锁定的运行依赖后 uv 审计在 107 个包中未报告已知漏洞。Java 仓库 81c170e 修复了带键和无键契约模拟，4 个模块的 6 项契约测试通过。
- 写工具强制确认及幂等，旧配置升级前核对白名单。步骤增加可选 businessOutcome，覆盖 SQL 拦截、无数据、MCP 写入未确认、退款审批等情况。结果取自框架事件，会话恢复保留。见 docs/governed-tools.md。
- Ruff、Mypy、pytest 631 项通过（覆盖率 90.47%，1 条警告）。契约快照、离线影子评测 8 例、Compose 配置和本地构建已验证。CI 和镜像扫描以对应提交的远程记录为准。本次没有生产部署或真实写工具调用。

## 2026-12-14 退款跨后端重试

- Java 基线为 langchain4j-platform 的 e69eb30。AgentScope 以 `refund-v1:` 前缀选择 Java 的账本身份。发起和查回执共用映射，其他键保持旧规则。一次性确认仍绑定原始键，重复或空白请求头返回 400。
- Ruff、格式检查、Mypy、契约快照、供应链配置、上线手册和数据集校验通过。pytest 620 项通过，覆盖率 90.38%，1 条警告。离线影子测试 8 例通过。Java 编译产物与 Python 适配器分别以 HTTP 替身核对了 eval/baseline/refund-java-v1.json 中的发起和回执参数。
- 未切生产流量，未调用真实退款服务。启用前须排除历史前缀冲突和旧副本混用，回滚见 docs/governed-tools.md。Git 交付以远程 main 包含本次提交为准，远程 CI 另查。

---

以下为上一项评估文档任务记录。

## 任务目标

将 AgentScope 项目优势、不足与业务接入评估写入文档，更新入口并完成 Git 交付。

## 已完成

- 已基于 ead0013 完成源码、配置、测试与历史运行证据评估；139 项聚焦测试通过。
- 已用本地替身复现 MCP 高风险写工具可配置为无确认/无幂等，以及 SQL 被拦截时返回普通工具文本；未调用外部服务或操作真实业务数据。
- 报告记录优势、R01–R06 风险、五类业务方向、演进顺序、源码链接和复现命令；README 已增加入口。
- 文档及 README 共 62 个本地链接通过；直接执行文档中的两项复现，与记录输出一致。
- 本次提交前 Ruff 通过、Mypy 107 个文件通过、全量 pytest 616 项通过（1 条既有依赖弃用警告）、差异格式检查通过。产品源码未改动。
- 原 DAG 诊断开发与本机部署已完成：Python 镜像 3cb39f6、中央镜像 5cdb6f3；原进度保留于 Git ead0013。部署、验证与回滚以 docs/delivery/docker-dag-diagnostics-20261014/DEPLOYMENT_RESULT.md 和 RUNTIME_EVIDENCE.json 为准。

## 已修改文件

- docs/assessments/project-business-assessment-20261014.md
- README.md
- CODEX_PROGRESS.md

## 未完成

- 文档内容与验证已完成，无待补正文。本文在 Git 提交前写入；Git 交付以远程 main 是否包含本记录所属提交为准，远程 CI 单独查询，不将本地通过视为远程通过。
- 评估中的修复与业务建设是后续候选事项，本任务不实施产品代码变更。

## 当前问题

- 暂无文档任务阻塞；生产发布、真实模型质量及提供商账单不在本次验证范围。
- 历史本机部署成功不代表当前生产验收通过；源码恢复能力与部署开关分别记录。
- 前序 Java 依赖 SBOM 检查失败仍属于独立后续任务，不随本文档宣称已解决。

## 下一步建议

1. 验证已完成；交付分支为 docs/business-assessment-20261014，基线 ead0013，范围仅上述三份文档。
2. 核查 Git：若远程 main 尚未包含本记录所属提交，继续正常合并和推送；已经包含则文档任务交付完成，不重复提交。
3. 后续若要求整改，先读取报告 R01–R06 和候选优先级，再明确实施范围，不自动开展全部建议。

## 恢复 Prompt

请读取 CODEX_PROGRESS.md 和 docs/assessments/project-business-assessment-20261014.md，先检查 Git 状态，从未完成的文档验证或 Git 交付继续。此次只记录评估，不修改产品代码、不重新部署。既有私有配置、部署状态和历史工作树保留。
