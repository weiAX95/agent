# 聊天产品 AI 网关：当前实现

本页只描述主聊天产品的入口和模型调用层。`tools/codex_deepseek/` 是独立的 Codex 适配器，不进入 `/api/chat` 链路。

工具授权、出站访问、审批和 MCP 沙箱见 [M6 工具治理](ai_gateway_m6_progress.md)。聊天输入输出保护、事件续传、精确缓存和数据保留见 [M7 聊天保护与续传](ai_gateway_m7_progress.md)。

## 请求链路

客户端从 `GET /api/models` 读取可选档位，发送 `POST /api/chat`（可带 `model_profile`）→ 请求体上限 256 KiB → JWT、会话所有权、账号状态与输入检查 → 同会话执行锁和 `request_id` 幂等 → 所选档位的 Agent → 对应 OpenAI 兼容上游 → SSE 和数据库终态。所有档位共用同一会话 checkpoint；研究子 Agent 与记忆决策使用本轮所选模型。

- 带 `Last-Event-ID` 的请求在授权和输入检查后走只读路径。只补发已经提交的事件，不获取生成锁，不重新执行模型或工具。
- `api/gateway.py` 在解析 JSON 前限制请求体；超过上限返回 HTTP 413。每个聊天响应带 `X-Trace-ID`，包括解析前拒绝的请求，便于定位入口错误。
- `src/agent/model_gateway.py` 校验模型名、服务地址、密钥、超时和重试配置。密钥不写入日志。所有主 Agent、research 子 Agent 和记忆决策共用 `get_llm()` 构造的模型。
- 默认模型调用超时 60 秒、SDK 重试 0 次；可配置超时 5–300 秒、重试 0–2 次。重试只作用于单次上游模型请求，不重新执行整个 Agent 或写入工具。流式请求建议保持 0，避免上游重试语义不清时重复片段。
- 已有 `request_id` 保证相同正文与同一模型档位重放结果；同键更换档位返回 409。同会话执行互斥。生成失败会持久化失败状态，不会把半截回答记为成功。旧消息映射到当前默认档位。
- 上游超时、429、连接错误/5xx 和鉴权失败分别映射为 `MODEL_TIMEOUT`、`MODEL_RATE_LIMITED`、`MODEL_UNAVAILABLE`、`MODEL_AUTH_FAILED`；框架包装的异常会沿因果链检查。SSE `error` 与同一 `request_id` 的重放使用相同的安全提示；聊天失败日志仅保留错误分类和 `request_id`。
- 成功与失败请求日志记录 `request_id`、状态、总耗时和首 token 耗时；现有 `usage` SSE 事件只使用服务商报告的 token 数，不推算缺失用量。

## 环境配置

```dotenv
OPENAI_API_KEY=your_key
OPENAI_BASE_URL=https://your-model-api.example/v1
OPENAI_MODEL=your_model
MODEL_TIMEOUT_SECONDS=60
MODEL_MAX_RETRIES=0
```

多上游时设置服务端 JSON 档位和默认档位；浏览器读取档位 ID、模型名和可选的备用档位 ID，不接收密钥或密钥环境变量名：

```dotenv
MODEL_UPSTREAMS_JSON='{"primary":{"model":"model-a","base_url":"https://provider-a.example/v1","api_key_env":"PROVIDER_A_API_KEY"},"secondary":{"model":"model-b","base_url":"https://provider-b.example/v1","api_key_env":"PROVIDER_B_API_KEY"}}'
MODEL_DEFAULT_PROFILE=primary
PROVIDER_A_API_KEY=your_first_key
PROVIDER_B_API_KEY=your_second_key
```

当前项目可在保留原有 `OPENAI_MODEL`、`OPENAI_BASE_URL`、`OPENAI_API_KEY` 的同时，仅追加 DeepSeek 档位：

```dotenv
MODEL_UPSTREAMS_JSON='{"deepseek":{"model":"deepseek-flash","base_url":"https://api.deepseek.com","api_key_env":"DEEPSEEK_API_KEY"}}'
MODEL_DEFAULT_PROFILE=default
DEEPSEEK_API_KEY=your_deepseek_key
```

已有 OpenAI 配置会自动成为 `default` 档位；未设置 `MODEL_UPSTREAMS_JSON` 时仍只使用这个档位。当前 DeepSeek 模型名和地址以[官方接入文档](https://api-docs.deepseek.com/guides/codex)为准。所有档位在服务启动时校验和创建；任一档位配置无效会阻止启动。切换档位只影响新一轮请求，不自动重跑先前的工具或回答。

`OPENAI_BASE_URL` 接受 HTTP(S) 服务地址，不接受内嵌用户名、密码、查询串或片段。HTTP 仅用于可信的本地模型服务；生产环境应使用 HTTPS。切换模型前需核对工具调用与结构化输出兼容性。

## 可选的模型故障切换

默认保留手动选择。服务端可为同一兼容组的两个 HTTPS 档位声明单向备用关系。下例只示范配置结构，生产启用前需要验证两端的上下文窗口、工具调用、结构化输出、流式用量、价格和数据处理范围。

```dotenv
MODEL_UPSTREAMS_JSON='{"primary":{"model":"study-small","base_url":"https://primary.example/v1","api_key_env":"PRIMARY_KEY","compatibility_group":"study","fallback_profile":"backup"},"backup":{"model":"study-large","base_url":"https://backup.example/v1","api_key_env":"BACKUP_KEY","compatibility_group":"study"}}'
MODEL_DEFAULT_PROFILE=primary
MODEL_MAX_RETRIES=0
```

- 分别设置两个密钥变量，禁止全局 `OPENAI_CUSTOM_HEADERS`。参与路由的档位不转发全局组织或项目标识，要求两端使用不同模型名，并支持 Chat Completions 的 `stream_options.include_usage`。只允许单跳，模型请求除模型名外须等价。托管工具、存储型请求、Responses 及不兼容的请求不能自动切换。
- 每轮聊天只允许第一次独占模型调用在连接超时或收到明确的 429、503 JSON 拒绝时尝试一次备用。带部分结果、用量或禁止重试的响应不触发切换。读写超时、身份错误、账本失败、断流、并发调用和输出后禁止切换。后续记忆、检索与主图固定在所选上游，不重跑整轮或工具。非聊天业务不参与自动切换。
- 每个 Worker 按档位独立熔断。连续 3 次上游故障后冷却 30 秒，下一次真实请求作为唯一半开探测。新一轮可以跳过已熔断的主档位。如果没有兼容可用的候选，返回 `MODEL_ROUTE_UNAVAILABLE`。不主动发起付费探测。
- 登录后通过 `GET /api/models` 查看可选 `fallback_profile`，通过 `GET /api/models/health` 查看响应进程的状态、失败次数和剩余冷却秒数。可在独立前端安装[路由监控补丁](../patches/my-app-model-routing.patch)，基础版本需包含[网关面板](../patches/my-app-gateway-monitor.patch)。在前端根目录先执行 `git apply --check <补丁路径>`，再执行 `git apply <补丁路径>`。已显示备用关系的版本无需重复应用。
- 请求诊断保留用户原选档位，每次实际发送各有独立调用 ID 和实际模型名。日志中的 `model_route` 按 Run 关联选路原因。无供应商用量的失败调用继续按未知费用处理，可能需要人工对账。SDK 读到完整 `[DONE]` 后关闭流按传输完成处理。
- 无新增数据库迁移。回滚时移除 `fallback_profile` 并重启所有 Worker。前端可对同一补丁执行 `git apply --reverse`。本地使用真实 SDK 和模拟上游，覆盖首轮切换、取消、重放和写工具不重复执行。外部供应商兼容性、真实费用和跨进程表现仍需上线前验证。

## 查看一次请求

登录聊天页，点顶部 **网关**，在最近 20 次聊天请求中选择一条。可查看执行状态、耗时、模型调用、用量回执和预算预留。独立前端的安装方法、界面操作和 API 见[网关监控与请求诊断](ai_gateway_observability_progress.md)。

## 准入与部署边界

默认关闭共享准入。启用 `GATEWAY_ADMISSION_ENABLED=true` 并按 [M4 配置说明](ai_gateway_m4_progress.md)准备好 Redis、迁移和预算账户后，共享同一个 Redis 逻辑库的 Worker 按用户限制每分钟请求数和并发数，PostgreSQL 记录预留与结算。缺少价格或回执时费用可能未知，预留仍可能占用额度。

**切换 Redis 前先停止新请求，隔离旧 Worker。** 核对未结束的 Run、已发出的模型调用、预算预留和仍有效的租约。检查所有 Worker 实际使用的 Redis 服务、逻辑库编号和限额配置是否一致，核对旧请求的并发占用和最近一分钟的请求数后再恢复流量。切换到空库会丢失原有的限流窗口。费用预留仍在 PostgreSQL 中，不能据此推断并发计数完整。

### 四进程准入验证

2026-12-24 在提交 `6cfa61d` 上使用一次性 PostgreSQL 18.6 和 Redis 7.4.11。四个独立 Python 进程每轮为同一测试用户创建四个不同会话，持有各自的会话锁，同步调用 `RunAdmission.admit`。每次申请预留 3 USD，等四个结果都返回后再取消获准的请求，检查结算和租约释放。以下各组用独立账户，同组连续轮次共享一分钟的请求窗口。

| 条件 | 观测结果 |
| --- | --- |
| 并发 2，每分钟 10 次，连续 6 轮 | 前 5 轮各放行 2 次，每轮同时预留 6 USD。第 5 轮两个上限同时触发，另 2 次报 RPM 拒绝。第 6 轮全部报 RPM 拒绝。 |
| 并发 4，每分钟 4 次，当日额度 5 USD，连续 2 轮 | 首轮放行 1 次，3 次因预算不足被拒。预算拒绝释放并发租约，已占用的 RPM 仍保留，第二轮全部报 RPM 拒绝。 |
| 并发 1，首轮共用一个逻辑库，下一轮每两个进程使用一个逻辑库 | 共用时放行 1 次。分开后各库放行 1 次，同一用户合计放行 2 次，超出预期的全局上限。 |

共 40 次申请，26 次被拒，14 次获准后取消。每轮结束无残留并发租约或预留，物理调用总数为 0。测试直接使用会话存储、准入和结算代码，未经过 HTTP 入口。目标环境仍需验证持续负载下的多 Worker 并发、租约过期、故障切换和真实费用对账。用户面板只展示本人请求，按供应商和模型聚合的系统指标及告警仍待实现。
