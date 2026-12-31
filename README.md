# LLM Agent

[English](README.en.md) · [文档导航](docs/index.md) · [产品进度](tasks/plan.md) · [功能改动时间线](docs/change_history.md)

基于 FastAPI、LangChain / LangGraph 的聊天 Agent 实验项目，探索流式响应、PostgreSQL 会话恢复与 Milvus 长期记忆。

> **状态仍为实验阶段。** 已验证新 Python 环境和 PostgreSQL 空库启动、完整 API 与真实模型交互，以及停写后恢复 PostgreSQL、Milvus Lite 和文档归档。独立 Milvus、新主机部署、真实上游中断恢复与持续自用仍待验证。

## 项目关注的问题

| 问题 | 当前实现 |
| --- | --- |
| 服务重启后的上下文恢复 | PostgreSQL checkpoint |
| 不同用户与会话的历史隔离 | 稳定的复合会话标识 |
| 同一会话的并发请求 | PostgreSQL session advisory lock；同会话冲突返回 409 |
| 流式回复与失败恢复 | SSE 事件与定向离线回归 |
| 长期记忆保存与召回 | Milvus 与本地嵌入模型 |

## 快速开始

```bash
git clone https://github.com/weiAX95/agent.git
cd agent
```

从项目根目录运行。建议使用 Python 3.12；先准备 PostgreSQL、Milvus（默认 `localhost:19530`）以及本地嵌入模型 `~/models/bge-base-zh-v1.5`。记忆模块延迟导入可选依赖，单纯导入不会建立 Milvus 连接或加载嵌入模型；完整 API 在 startup 构建 Agent 时初始化这些资源，依赖不可用仍会阻止启动。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

在项目根目录创建 `.env`，至少配置以下项目。`DATABASE_URL` 是 SQLAlchemy 使用的 asyncpg URL；[checkpoint.py](src/agent/checkpoint.py) 会将它转换为 psycopg 可用的连接串，复用同一个 PostgreSQL 数据库。数据库账号须有首次创建 checkpoint 表的权限。不要将真实密钥提交到 Git。

```dotenv
DATABASE_URL=postgresql+asyncpg://agent:your_password@localhost:5432/agent
OPENAI_API_KEY=your_key
OPENAI_BASE_URL=https://your-model-api.example/v1
OPENAI_MODEL=your_model
MODEL_TIMEOUT_SECONDS=60
MODEL_MAX_RETRIES=0
```

聊天界面的模型档位由服务端配置。需要同时接入多个 OpenAI 兼容上游时，设置 `MODEL_UPSTREAMS_JSON`、`MODEL_DEFAULT_PROFILE` 和各档位的密钥环境变量；格式与切换规则见 [AI 网关当前实现](docs/ai_gateway_current.md)。

认证功能还要求以下配置。它使用 HS256，签名和验证密钥应为同一个高熵随机值；真实密钥仅放在未提交的本地配置中。

```dotenv
JWT_SIGNING_KEY=replace_with_a_random_secret
JWT_VERIFYING_KEY=replace_with_the_same_random_secret
JWT_ISSUER=agent-api
JWT_AUDIENCE=agent-web
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15
```

缺少这些 JWT 配置时 API 无法正常启动。

向量存储二选一。连接独立服务时设置 `MILVUS_URI=http://localhost:19530`。本地单进程试用时只设 `MILVUS_LITE_PATH=./output/agent.db`，先创建父目录。PyMilvus 会在导入时把 `MILVUS_URI` 当成服务器地址，不能用它配置本地路径。Lite 3.2.1 在这里使用整个目录保存数据。

首次安装请先用 PostgreSQL 管理工具从 `template0` 创建项目专用空库，确保应用角色能在 `public` 建表。以下示例中的库名 `agent` 必须和 `DATABASE_URL` 以及实际连接的库一致。第一条 Python 命令只检查，第二条在一个事务内建 4 张基础表并执行 16 份迁移。

```bash
mkdir -p output
python -m tools.bootstrap_database --database agent
python -m tools.bootstrap_database --database agent --apply
```

初始化命令会拒绝已有业务对象的库。已有部署请按版本执行相应的 [SQL 迁移](migrations/)。从备份恢复请直接按[恢复步骤](docs/backup_restore.md)操作，恢复前不运行初始化命令。聊天模型档位列随事件表迁移创建。首次启动 API 会补齐其余 6 张业务表和 checkpoint 表。

在 schema 已准备好的环境中启动 API：

```bash
python -m uvicorn api.server:app --host 127.0.0.1 --port 8000 --reload
```

启动期间允许自动建表的部分和 LangGraph checkpoint 初始化由 PostgreSQL advisory lock 串行化。先检查数据库连接，再发送聊天请求；`/health` 的 HTTP 200 不能代替恢复后业务数据的验证：

```bash
curl http://127.0.0.1:8000/health
```

`/api/chat` 需要先注册或登录，再用返回的 access token 请求：

```bash
curl -X POST http://127.0.0.1:8000/api/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"replace_with_a_strong_password"}'

# 从注册响应的 access_token 复制令牌；已有账号可调用 /api/auth/login。
ACCESS_TOKEN='paste_access_token_here'
# 先创建会话，复制响应 data.id；标题可省略。
curl -X POST http://127.0.0.1:8000/api/sessions \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -d '{"title":"首次对话"}'
SESSION_ID='paste_session_uuid_here'
# 每条新消息使用新 request_id；同一请求网络重发时复用它。
REQUEST_ID=$(python -c 'import uuid; print(uuid.uuid4())')
curl -N -X POST http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -d "{\"session_id\":\"${SESSION_ID}\",\"request_id\":\"${REQUEST_ID}\",\"message\":\"你好\"}"
```

## 工具与 MCP

已有库升级前先备份，按顺序补齐尚未执行的 [准入迁移](migrations/20261224_gateway_run_admissions.sql)、[工具治理迁移](migrations/20261226_gateway_tool_safety.sql) 和 [聊天事件迁移](migrations/20261231_gateway_stream_events.sql)。工具审计和提案保护触发器缺失时 API 拒绝启动。网页正文抓取默认关闭，需通过服务端设置允许的 HTTPS 域名。聊天中提议记录任务进度后，须在当前会话核对并确认。工具授权、MCP 系统依赖、前端更新及回滚见 [M6 操作说明](docs/ai_gateway_m6_progress.md)。

聊天支持按事件续传。默认检查输入和流式输出，精确缓存默认关闭。事件可续传 24 小时，过期后还需安排清理任务。配置、前端补丁顺序和清理命令见 [M7 操作说明](docs/ai_gateway_m7_progress.md)。

## 工程细节

`/api/chat` 使用 SSE 返回 `token`、`agent_step`、`usage`、`done`、`stopped` 或 `error` 事件。`agent_step` 是提交到数据库后发送的执行摘要，历史重放不会重新执行工具。`usage` 是模型供应商经 LangChain 返回的真实 token 统计；供应商未返回时标记不可用，不按字符数伪造估算。前端以 `fetch` 发送 POST JSON 并读取响应流；浏览器原生 `EventSource` 不支持这里使用的 POST 请求体。收到 `done` 时，`data.answer` 是完整回复。[main.py](src/agent/main.py) 用 `make_thread_id(user_id, session_id)` 生成稳定且无歧义的 checkpoint 线程 ID；同一用户、同一会话会继续之前的短期历史，不同用户复用相同 `session_id` 也不会意外共用线程。API 启动时创建 PostgreSQL 连接池和 Agent，关闭时释放连接。每轮只提交当前用户消息；召回内容通过动态系统提示传入，不累积到持久化消息历史中。Agent 回复和工具消息仍由 checkpoint 保存。`ChatLog` 只记录问答，不承担 checkpoint 恢复状态的工作。

`/api/chat` 先验证会话归属，再通过独立连接池持有 session advisory lock，覆盖消息占位提交、模型执行和最终结果写入。同一会话并发请求返回 409，不排队盲跑；不同会话使用不同锁键。每轮先提交用户消息和生成中的助手消息，结束后更新状态并兼容写入 `ChatLog`，提交成功后才发终态。请求幂等依靠 `request_id`：相同正文重放终态，同键不同正文返回 409。详情与修改地图见 [新会话存储交付](docs/session_storage_delivery.md)。

正式聊天流程由 [请求级业务图](src/agent/chat_workflow.py) 编排召回、回答和长期记忆维护；图本身不另存 checkpoint。同步调用与 POST SSE 接口共享这些阶段，流式 token、断线停止和失败清理仍由原有 Agent 流处理。回答后的记忆维护失败会记录服务端异常并保留回答；节点与验证范围见 [迁移记录](docs/chat_graph_migration.md)。

**当前调用合约**：`/api/chat` 要求先创建会话并提供 `request_id`。独立 React 前端已经接入该流程、历史会话和执行摘要；草稿确认、任务进度与复盘界面的隔离浏览器验证见 [T4](docs/plan_confirmation_t4.md)、[T5](docs/daily_progress_t5.md)、[T6](docs/plan_review_t6.md)。前端源码在独立项目中，本仓库的 [patches](patches/) 保存交付补丁；持续使用体验仍待验收。

`done` / `stopped` 事件附带 `chat_log_id`；页面可将回答问题或记忆问题提交到 `POST /api/feedback`，由服务端按当前用户验证记录归属。人工脱敏、回归样本提升及基线对比命令见 [反馈回归流程](docs/feedback_regression.md)。

## 验证会话恢复与隔离

1. 用用户 A、会话 S 连续发送两条相关消息，确认第二条能利用第一条的上下文。
2. 重启 API，再用用户 A、会话 S 追问，确认仍能接续；在 PostgreSQL 中确认已建立 checkpoint 表。
3. 用户 B 使用 A 的会话 S 必须返回 404；为 A 另外创建会话 T，确认不会读到 A/S 的短期会话内容。

测试时选择临时对话内容，避免长期记忆自动保存或召回影响对 checkpoint 隔离的判断。以下是部分离线回归示例；完整命令及测试环境变量以 [工作流](.github/workflows/offline-regression.yml) 为准：

```bash
python -m unittest discover -s tests -p 'test_checkpoint_flow.py'
python -m unittest discover -s tests -p 'test_memory_update.py'
python -m unittest discover -s tests -p 'test_recall_routing.py'
python -m unittest discover -s tests -p 'test_stream_recovery.py'
python -m unittest discover -s tests -p 'test_chat_workflow.py'
python -m unittest discover -s tests -p 'test_feedback_api.py'
python -m unittest discover -s tests -p 'test_feedback_loop.py'
python -m unittest discover -s tests -p 'test_chat_storage.py'
python -m unittest discover -s tests -p 'test_chat_persistence.py'
python -m unittest discover -s tests -p 'test_chat_api.py'
```

`test_stream_recovery.py` 使用假模型验证 SSE 生成失败、checkpoint 清理、同会话重试，以及完整回答后记忆更新失败的边界。现有 `test_gemini.py`、`test_search.py` 等脚本可能在导入时访问外部服务，请使用上面的定向命令，避免直接执行全量 `unittest discover` 或 pytest 默认收集。

GitHub Actions 在每次 push 和 pull request 时运行 [离线回归工作流](.github/workflows/offline-regression.yml)，当前包含 35 条定向 `unittest discover` 命令，其中知识库测试按通配符收集。[统一评估工作流](.github/workflows/unified-evaluation.yml) 另运行记忆依赖边界和统一评估测试，并生成报告；命令失败不再被忽略。这些 CI 使用假模型和隔离 SQLite，不连接真实模型或 Milvus；需要 PostgreSQL 的可选测试没有配置测试库时跳过。 [PostgreSQL 初始化工作流](.github/workflows/postgres-bootstrap.yml) 会单独启动 PostgreSQL 18，验证空库初始化、拒绝重复执行和失败回滚。

[T1 完整 API 报告](docs/t1_full_api_acceptance_20261205.md) 已记录真实模型、隔离 PostgreSQL 18 与 Milvus Lite 下的登录、流式聊天、记忆保存/改名/跨会话召回、双用户隔离和进程重启后续聊；T4～T6 另有真实模型与浏览器流程记录。这些环境先准备 ORM schema 再应用迁移，不代表独立 Milvus 服务或标准部署通过。

[20 个学习目标评估](docs/plan_evaluation_t7.md) 保留了真实流程、用量和候选回归记录，人工质量评审仍未完成。统一组件报告中的 56 通过、24 未运行只对应新增的 80 条合成样本；原 24 条 RAG 检索样本独立运行，不能合并声称 104 条均通过。

2026-12-11 的 [PostgreSQL 恢复演练](docs/postgres_restore_drill_20261211.md) 将快照恢复到同版本 PostgreSQL 18.6 的新空库；启动应用前，全部 29 张表的数据与源归档一致。正式 API 的原账号登录、16 份计划/确认重放、20 份计量和双用户隔离均通过，没有新增模型调用；清理探针后再次全表比较一致。详细字段、用量和证据范围见演练记录，隔离服务已停止。

12 月 11 日的快照中，聊天、checkpoint、预算和知识数据为空。[12 月 13 日非空恢复记录](docs/nonempty_restore_drill_20261213.md) 另行验证了 29 张表的 102 行数据、两条记忆、一个知识块、文档归档、跨用户隔离与原请求重放，并用新请求验证了恢复后续聊。

[12 月 16 日在途恢复演练](docs/backup_restore.md#执行中断与并发租约)用本机模拟上游验证了进程中断后原请求没有重发，未知费用继续预留。切换到空 Redis 后，其他会话可以立即获得并发名额。查看单次请求的步骤、计量和预算，见[网关诊断入口](docs/ai_gateway_m4_progress.md#在哪里查看一次请求)。

## 当前边界

- `/api/chat` 从 JWT `sub` 获取 `user_id`，路径、主题和任务接口有所有权检查；双用户隔离已在 T1 隔离环境验证。独立 Graph 示例的记忆工具仍需可信身份绑定；不能据此断言整个项目已完成访问控制。
- 旧版 `InMemorySaver` 中的历史不会自动迁移到 PostgreSQL；新部署从新的 checkpoint 开始。
- 当前 `/api/chat` 用独立连接池的 PostgreSQL session advisory lock 互斥同一会话；高并发延迟、多进程与进程退出边界仍需在真实负载下验证。checkpoint 写入与 `ChatLog` 提交使用不同连接和事务，因此日志提交失败时，checkpoint 可能已经更新；需要按业务要求补偿或重试。
- `examples/agent/graph.py` 是独立的 Graph 学习入口，不使用 API 的会话持久化流程；不要把它的示例行为当作 `/api/chat` 的验收结果。
- 新 Python 环境和空库启动使用了已有的 Docker 与 BGE 模型。独立 Milvus、生产角色和密钥、真实供应商迟到回执、负载与持续自用仍待验证。

## 项目文档

- [文档导航](docs/index.md)：当前规范、历史记录与学习材料的入口。
- [源码目录说明](docs/source_layout.md)：正式 Agent、长期记忆、检索工具和独立示例的位置。
- [问题与改进 TODO](docs/TODO.md)：问题状态、验收条件和后续工作。
- [自动召回学习文档](docs/auto_recall.md)：长期记忆读取、向量检索与 Graph 改造。
- [聊天业务图](docs/graph.md) 与 [迁移记录](docs/chat_graph_migration.md)：正式流程的节点、失败边界和验证。
- [JWT 学习与集成指南](docs/jwt_auth.md)：JWT 基础、项目身份边界和分阶段集成方案。
- [学习进度路线](docs/learning_progress_roadmap.md) 与 [Agent 学习路线](docs/agent_learning_roadmap.md)：分阶段学习计划。
- [网关基建与评测路线](docs/gateway_evaluation_roadmap.md)：API、模型与工具边界，以及运行和质量指标。
- [反馈回归流程](docs/feedback_regression.md)：用户负反馈的审核、脱敏和版本对比。
- [统一评测集](docs/unified_evaluation.md)：104 条样本的覆盖矩阵、离线命令、分域报告和复核边界。
- [计划效果评估](docs/plan_evaluation_t7.md)：20 个学习目标的真实流程、计量与未完成人评。
- [备份恢复操作](docs/backup_restore.md) 与 [PostgreSQL 演练记录](docs/postgres_restore_drill_20261211.md)：恢复范围、前提与当前验收状态。
- [文档整理规划](docs/documentation_reorganization_plan.md)：当前文档的合并、拆分、归档及迁移顺序。

主要代码入口为 [API](api/server.py)、[主 Agent 与聊天](src/agent/main.py)、[记忆决策](src/agent/memory/decisions.py)、[记忆存储](src/agent/memory/store.py)、[检索工具](src/agent/web_tools.py) 和 [独立 Graph 示例](examples/agent/graph.py)。旧的 `src.agent.tools` 导入路径仍可使用，它仅转发到新模块。
