# AI Gateway M4 进度

## 当前进度：预算领域契约、Redis 准入与请求入口接线

`src/agent/budget_policy.py` 定义同一币种、同一预算周期的 `limit / spent / reserved` 快照及预留、结算规则。金额使用 Decimal，精度与现有账本的 `Numeric(30,12)` 对齐。当前代码包含预算诊断、持续对账和建账命令，部署和试用仍需验收。

### 在哪里查看一次请求

启动 API，在 `/docs` 用 `POST /api/auth/login` 登录，把返回的 `access_token` 填入 **Authorize**，再展开 `gateway-observability`。这些接口只展示当前账号有权读取的记录。

1. 通过 `GET /api/runs/recent` 找到聊天对应的 `session_id`、`request_id` 与 `run_id`，查看执行状态和是否待核对。
2. 通过 `GET /api/sessions/{session_id}/requests/{request_id}/diagnostics` 查看步骤、物理调用、用量回执与预算。预算预留表示暂时占用额度，实际费用要查确认值。
3. 通过 `GET /api/runs/{run_id}/metrics` 查看聊天或计划草稿的计量。草稿用生成接口返回的 Run ID 查询。供应商可能已返回 token 数而价格仍未知。

### 已实现

- 新预留必须计入已有花费和未结预留；超过额度时返回稳定错误码 `GATEWAY_BUDGET_EXCEEDED`。
- 供应商用量未知时保留预留，不把未知费用释放为零。
- 已确认费用即使高于预留也如实计入花费；后续准入自然被阻断。
- 拒绝浮点、负数、超精度金额和不规范币种。

### 已验证

`test_budget_policy.py` 离线测试覆盖上述边界。该测试证明领域运算，不证明共享存储原子性或请求链实际接入。

### Redis 准入切片

- `api/redis_admission.py` 用单个 Lua 脚本原子检查滑动 60 秒 RPM 和未过期的并发租约。两个键使用同一用户 hash tag，避免 Redis Cluster 多键脚本跨 slot；Redis 服务端时间决定窗口与租约过期。脚本依据 Redis 官方[原子执行语义](https://redis.io/docs/latest/interact/programmability/eval-intro/)设计。
- 同一 Run 在租约仍有效时重复申请不增加 RPM；租约释放后、RPM 窗口内再次申请被拒绝。终态释放只删除租约，RPM 留到窗口结束。Redis 错误统一拒绝新准入，租约释放故障由 TTL 回收。
- 同一用户的租约集合按最晚到期时间加一秒回收，短请求不会提前清掉尚在执行的长请求。2026-12-16 用 Redis 7 的两个客户端先申请 30 秒和 1 秒租约。等待 2.15 秒再补一个名额，修复前只计到 1 个活跃任务，修复后计到 2 个，再申请会被拒绝。该用例直接测试租约接口，实际请求由 `RunAdmission` 根据超时另加宽限期。使用命令白名单时需要允许脚本调用 `ZRANGE` 和 `PEXPIREAT`。
- [网关集成工作流](../.github/workflows/gateway-integration.yml) 每次创建独立的 PostgreSQL 18 和 Redis 7 服务。执行记录、计量和预算分别使用新库，Redis 的组合准入与双客户端测试分库运行。工作流遇到测试跳过、整组缺失或组合准入未配置时会失败。离线回归保留不依赖服务的参数与故障测试。

### PostgreSQL 预算预留切片

- 迁移 `20261124_gateway_budget_reservations.sql` 新增按用户、UTC 日期、币种唯一的预算账户，以及每个 Run 唯一的预留记录。服务器启动时不使用 `create_all` 隐式创建这两张正式迁移表。
- `reserve_run_budget` 在同一事务中先锁 Run、再锁账户；重复的相同 Run 返回原预留，参数变化则拒绝。账户缺失、跨用户和额度不足均拒绝。现阶段账户需预先配置，尚无控制面写入接口。
- SQLite 离线测试覆盖归属、幂等、账户缺失和超额；一次性 PostgreSQL 18 测试覆盖迁移重放、两条 Run 并发争抢额度、同一 Run 并发重试。本地测试库名固定为 `gateway_m4_test`，未触碰目标数据库。目标环境正式迁移尚未验证。

### PostgreSQL 结算与迟到修正切片

- `settle_run_budget_from_usage` 以 Run 和预算账户行锁串行化结算，从 M3 不可变用量事件中选每次物理调用最新的已确认回执。Run 未到终态或任一调用费用未知时保留整笔预留；币种不匹配拒绝结算。
- 全部费用已确认时，将预留释放并按真实费用累计花费。相同 Run 重试不重复扣费；迟到回执更正仅调整差额，每次变动追加 `gateway_budget_adjustments` 审计记录。异步 Agent 与同步 Memory 两条物理调用路径均拒绝终态 Run 再发送；两条回执路径与结算使用 Run 行锁串行化。
- SQLite 离线测试覆盖未知费用保留、取消后的迟到回执、重复结算及费用增减修正。一次性 PostgreSQL 18 测试覆盖同一 Run 两个事务并发结算且只追加一条变动记录；M3 物理调用与同步 Memory 路径的 PostgreSQL 回归也通过。现有聊天与用量测试一并通过。目标环境正式迁移仍待验证。

### `/api/chat` 入口接线切片

- 仅当 `GATEWAY_ADMISSION_ENABLED=true` 时启用 M4。启动前需配置 `GATEWAY_REDIS_URL`、`GATEWAY_RPM_LIMIT`、`GATEWAY_CONCURRENT_LIMIT`、`GATEWAY_BUDGET_CURRENCY`、`GATEWAY_RESERVATION_AMOUNT`，执行 M4 迁移并预建相应用户当日预算账户；缺少配置、迁移或 Redis 连接时启动失败。
- 新 Run 在模型发送前依次申请 Redis 租约和 PostgreSQL 预算预留；预算失败会回滚并释放租约。已确认终态在 SSE 终止事件发送前尝试结算并释放并发租约，未知费用保留预算预留，异常中断依赖租约 TTL。SSE 请求重放保留稳定的网关拒绝错误码和中文消息。
- HTTP 离线测试覆盖准入先于模型、拒绝后不调用模型及错误重放；预算存储测试覆盖成功结算和预留失败释放。一次性 PostgreSQL 18 + Redis 7 组合测试通过申请、预留、终态结算和释放；Redis 独立测试覆盖双客户端共享并发、RPM 与过期。
- 当前配置为所有用户使用同一组限额参数，正式账户额度需外部预建。已在[隔离完整 API 和真实模型](nonempty_restore_drill_20261213.md)验证预留、终态重放和续聊。生产多 Worker 压测仍待进行。

### 预算诊断与持续对账切片

- 已有的认证请求诊断接口新增 `budget` 字段，展示本次 Run 的预留状态、确认费用、当日账户余额和不可变费用调整记录。金额以字符串返回；旧部署尚未执行 M4 迁移时仍可使用原诊断接口。
- `tools/reconcile_gateway_budgets.py` 默认只预览；`--apply` 按稳定游标逐条事务重算终态 Run，`--apply --watch` 持续巡检。它同时覆盖漏结算预留和已结算 Run 的迟到回执修正，重复运行不会重复扣费；单条坏账会报告 Run ID 并继续处理其他记录。
- SQLite 离线测试覆盖身份隔离、预算诊断、未知费用保留、迟到回执和修正的重复对账。巡检工作进程仍需由部署系统运行与监控；目前没有人工裁定未知费用的入口。
- `tools/provision_gateway_budget.py` 默认预览，`--apply` 显式创建指定用户、UTC 日期和币种的账户；同参数重复执行返回原账户，不会重置余额或静默改动已有额度。SQLite 测试覆盖幂等和冲突；一次性 PostgreSQL 18 测试覆盖两个会话并发建账。2026-11-30 本地相关离线测试 28 项通过，PostgreSQL 18 + Redis 7 组合测试 1 项通过。

### 尚待实现及验收

1. 在部署系统启动并监控预算巡检进程，添加人工裁定未知费用入口与回滚演练；账户建账命令尚未替代控制面。
2. 多 Worker 压测、崩溃恢复和租约续期策略；验证长时 Run 与 TTL 的边界。
3. 补验同步 Memory 实际写入与异步 Agent 共用同一预算时的完整计量，核对有价格版本的真实回执、SSE 和 RAG。
4. 目标环境执行正式迁移、配置账户和 Redis，再验证故障拒绝及费用账本与预算账户对齐。

本切片是 M4 的起点，M4 阶段未完成。
