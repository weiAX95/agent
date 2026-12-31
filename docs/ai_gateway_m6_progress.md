# M6 工具与 MCP 安全治理

分支 `codex/gateway-tool-safety` 已对齐 `main@aadbeb0`，包含 #25 的网关面板补丁和 #26 的限流切换修复。范围为正式异步聊天入口、检索子图、共享知识库直接检索、内置学习时间 MCP 服务和任务进展审批。个人账号 UUID 是当前项目的隔离单位。知识库仍按项目的共享策略管理。组织租户、任意第三方插件及远程 MCP 服务器均未开放。

## 使用方式

1. 登录后打开有学习计划的账号。问“每周 5 小时，连续 4 周，10 项任务，平均每项可用多少分钟”。内置 `mcp_study_budget` 的结果为总计 1200 分钟、每项 120 分钟、余 0 分钟。是否选用工具由模型决定。
2. 在当前对话中要求记录某项已保存任务的实际进展。模型可读取任务并调用 `propose_task_progress`。只有聊天成功结束后，当前会话才会出现待确认卡片。查阅任务、类型、原文和到期时间，点击“拒绝”或“确认写入”。聊天中回复“同意”没有审批权限。
3. 在顶部“网关”打开该请求的“工具审计”。每条调用展示来源、结果、耗时、返回字节数和调用标识。“已提交审批”仅表示生成提案。最终是否写入以裁决回执和任务记录为准。只有开始记录时，需核实执行结果，不能据此自动重试。

## 运行边界

服务端从 JWT 归属的会话和已启动的 Run 创建 [工具上下文](../src/agent/tool_guard.py)，仅在本次请求中有效。模型不能选择用户、工作目录、命令、凭据、超时或允许列表。每次执行先在独立事务核对用户启用状态、会话、请求和运行状态，提交开始审计。认证上下文不匹配、参数不符或审计不可用时禁止执行。工具异常返回固定分类，不向模型回显底层异常。

| 来源 | 允许的工具 | 单次超时 | 返回上限 | 单轮次数 |
| --- | --- | ---: | ---: | ---: |
| 主会话 | `report_progress` | 2 秒 | 1 KiB | 6 |
| 主会话 | `read_today_tasks` | 5 秒 | 16 KiB | 2 |
| 主会话 | `read_plan_review` | 5 秒 | 32 KiB | 2 |
| 主会话 | `research` | 45 秒 | 48 KiB | 2 |
| 主会话 | `mcp_study_budget` | 5 秒 | 1 KiB | 2 |
| 主会话 | `propose_task_progress` | 5 秒 | 1 KiB | 2 |
| 检索子图 | `search_web`、`fetch_webpage` | 各 12 秒 | 各 16 KiB | 各 4 |
| 检索子图或直接知识库查询 | `search_knowledge_base` | 12 秒 | 48 KiB | 4 |

执行还受 Run 总时限、步数、子图原有调用上限和单轮 32 次派发上限约束。网页按 UTF-8 字节安全截断，超限的结构化结果整体拒绝。超时或取消不保证已经发出的请求立刻在对端停止。同步读操作还有底层 I/O 的生命周期。MCP 子进程超时或取消后强制回收。

### 配置

默认开放[服务端内置目录](../src/agent/tool_policy.py)，网页读取还需要配置域名。设置 `GATEWAY_TOOL_PERMISSIONS_JSON` 后，用户专属列表完整替换星号列表，没有匹配规则就拒绝全部工具。空对象可关闭所有工具。未知工具名、重复键或非标准用户 UUID 会阻止启动。所有 Worker 应用相同环境并重启。以下仅是示例，替换账号和域名后使用。

```dotenv
GATEWAY_TOOL_PERMISSIONS_JSON='{"*":["report_progress","read_today_tasks","read_plan_review","mcp_study_budget"],"97d23aba-588e-4fc7-ac7a-580ff3aa4959":["report_progress","read_today_tasks","read_plan_review","research","search_knowledge_base","search_web","fetch_webpage","propose_task_progress","mcp_study_budget"]}'
GATEWAY_WEB_ALLOWED_HOSTS=docs.example.org,guide.example.org
```

- [网络出站](../src/agent/tool_egress.py)只允许配置中完整匹配的 HTTPS 主机名和 443 端口。校验全部 DNS 结果后连接选定数字 IP，以原域名进行 TLS 验证。禁止 IP 字面量、内网和混合解析、凭据、重定向、压缩正文、未许可的 MIME 和超大响应。网页原始响应最多 256000 字节。搜索只连接固定的本机 SearXNG 端点 `127.0.0.1:8080/search`，不能由模型修改。环境代理和 netrc 不会透传。
- 网页、搜索结果和知识片段只可用作资料。直接知识库模式禁止切到其他业务工具或外网。主图和检索子图共享本轮访问状态，开始读取任务、内部资料或提出写入后，不再启动外部检索。取得网页资料后，后续网页读取只允许搜索已返回且仍满足策略的完整地址。不需要联网时，从权限列表移除两项外部工具。该策略作用于本轮，不能替代跨轮数据防泄漏和部署层网络隔离。
- [内置 MCP](../src/agent/mcp_sandbox.py) 使用 stdio 协议 `2025-06-18`。白名单中只有一个固定的[服务程序](../src/agent/mcp_study_server.py)。独立临时目录、空环境、关闭继承的文件描述符，Python 隔离模式启动。macOS 依赖系统沙箱，Linux 依赖 `libseccomp.so.2`。缺少隔离能力即拒绝。进程在读报文前限制访问文件、网络、创建进程和资源用量。握手、目录、工具名、参数、响应字段和计算结果均核对。协议帧最大 4096 字节，交互限时 3 秒。不能在配置里动态安装或启动其他程序。
- 只读工具和写入提案分开。旧同步演示入口没有持久化运行身份，工具中间件拒绝执行。业务 API 自身的手工确认、系统内部记忆持久化以及独立示例均不由模型自由调用。

## 审批与审计

[审批接口](../api/tool_approvals.py)沿用现有 Bearer 认证。提案拥有独立的 `waiting_approval` 状态和自创建起 10 分钟的有效期。聊天 Run 正常结束后释放执行锁，审批不挂起会话。一个 Run 对同一任务只能提出一条记录。同内容重放复用提案，不覆盖原文或延长时限。

| 操作 | 规则 |
| --- | --- |
| `GET /api/tool-approvals?session_id=<UUID>` | 只列本账号在该会话下可审批的有效项。失败、取消、挂起待核对、过期或已删除会话中的提案不可获批 |
| `POST /api/tool-approvals/<UUID>/decision` | 请求体仅可为 `{"decision":"approve"}` 或 `{"decision":"reject"}`。复核账号权限、Run、会话、计划、任务与时限。批准和写入进展在同一事务内完成 |
| 相同裁决重试 | 已执行时返回 `replayed=true`。提案 ID 同时是任务进展记录主键，响应丢失时不会重复写入 |
| 拒绝、冲突或过期 | 拒绝不会写入进展。相反裁决返回 409。过期提案在列表中隐藏，尝试裁决返回 410 并登记过期。不可访问资源返回 404 |
| `GET /api/sessions/<session_id>/requests/<request_id>/diagnostics` | 原诊断接口新增 `tool_events`。按账号、可见会话和 Run 过滤，只显示审核元数据 |

`tool_audit_events` 保存服务端生成的调用 ID、归属、来源、工具名、阶段、结果、耗时、返回字节数及时间。数据库触发器阻止就地修改和删除。提案表单独保存待核对的摘要及最终裁决，触发器禁止替换内容或二次改判。摘要属于用户数据，不能把数据库备份、请求正文、原始网页、异常或密钥附到公开问题中。审计表不保存这些原文。聊天历史与 checkpoint 有各自的存储范围。

## 部署与回滚

1. 新库按 [README](../README.md) 的初始化命令执行当前完整迁移清单。已有库先备份，核对已应用的迁移。若基线早于本分支，先按顺序补齐 [M4 准入迁移](../migrations/20261224_gateway_run_admissions.sql)，遵守其中的旧进程隔离和停写窗口。
2. 在正确的 PostgreSQL 数据库上用单一事务应用 [M6 迁移](../migrations/20261226_gateway_tool_safety.sql)。例如使用已安全配置连接的 `psql -X --set ON_ERROR_STOP=on --single-transaction -f migrations/20261226_gateway_tool_safety.sql`。两张新表和两个触发器缺失会阻断新版启动。不要对已有库执行首次初始化。
3. 先部署后端，再部署独立前端。前端以已安装 [网关面板补丁](../patches/my-app-gateway-monitor.patch)的版本为基础。从前端根目录对 [M6 补丁](../patches/my-app-tool-safety.patch) 执行 `git apply --check`，通过后再执行 `git apply`。已包含“确认任务记录”的前端无需重复应用。运行 `npm test` 和 `npm run build`，检验登录、提案、刷新和裁决。
4. 回滚时先停止产生新提案，清点已提交的写入，处理未决提案或等待过期。撤回前端补丁后切回上一版 API。保留新增表和审计记录。回滚代码不会撤销已确认的进展。

## 验证记录与剩余边界

- 真实浏览器、临时 PostgreSQL 18.6、真实登录和聊天路由，使用固定模型输出触发任务读取、MCP 和两次写入提案。首次审批前进展为零，刷新后提案可见。桌面批准后为一条，手机宽度拒绝第二条后仍为一条。共四次工具调用、八条起止审计。临时数据库已清理。
- [工具测试](../tests/test_tool_guard.py)覆盖越权参数、身份与 Run 不匹配、子图隔离、提示注入、超时、取消、输出上限和审计故障。[出站测试](../tests/test_tool_egress.py)使用受控的 DNS、TLS 和 HTTP 替身，不对真实外部网站发请求。
- [审批测试](../tests/test_tool_approvals.py)覆盖跨账号、权限撤销、重复与相反裁决、到期、取消、数据库冲突回滚。双连接 PostgreSQL 实测仅一笔进展，另一个响应为幂等重放。验证重复迁移和数据库触发器。
- [MCP 测试](../tests/test_mcp_sandbox.py)在 macOS Python 3.12 和 Linux ARM64 Python 3.11 的容器中各通过 8 项。两端均覆盖客户端和子进程真实通信、超时回收、重复取消、非法帧以及文件、套接字和进程执行隔离。Linux 测试以非特权用户运行，关闭外网并只读挂载测试文件。
- 本机按离线 CI 运行 37 组，共 355 项，其中 349 项通过、6 项需要外部存储。另在临时 PostgreSQL 18.6 和 Redis 7.4.11 上通过 32 项，逐项覆盖上述 6 项。前端 56 项测试与生产构建通过。统一评测的 56 条组件样本通过，24 条未运行，检索样本单独评估。各测试集有重叠，不合并计数。
- 离线运行 `python -m unittest discover -s tests -p 'test_tool_*.py' -v` 和 `python -m unittest discover -s tests -p 'test_mcp_sandbox.py' -v`，使用 [离线 CI](../.github/workflows/offline-regression.yml) 的测试环境变量。双连接场景仅接受显式指定的空测试库 `gateway_tool_test`，参见 [PostgreSQL 工作流](../.github/workflows/postgres-bootstrap.yml)。
- 正式发布前仍需在目标环境核对操作系统隔离、网络策略、用户权限清单、数据保留规则和真实上游模型选用工具的表现。上述记录不覆盖生产环境、任意第三方 MCP 或长期负载。
