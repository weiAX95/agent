# LLM Agent

[简体中文](README.md) · [Documentation](docs/index.md) · [Project progress (Chinese)](tasks/plan.md)

An experimental chat agent built with FastAPI and LangChain / LangGraph, exploring streaming responses, PostgreSQL conversation recovery, and long-term memory with Milvus.

> **Experimental.** Isolated checks cover a fresh Python environment and PostgreSQL database, a real model through the complete API, and recovery of PostgreSQL, Milvus Lite and archived documents after stopping writes. Standalone Milvus, deployment to a new host, recovery during a live provider call and sustained personal use remain unverified.

## Problems explored

| Problem | Current approach |
| --- | --- |
| Recover context after a restart | PostgreSQL checkpoints |
| Separate users and conversations | Stable composite conversation identities |
| Concurrent requests in one conversation | PostgreSQL session-level advisory locks; conflicts return 409 |
| Streaming and failure recovery | SSE events and targeted offline regressions |
| Save and retrieve long-term memory | Milvus and a local embedding model |

## Quick start

Use Python 3.12. Prepare PostgreSQL, Milvus (default: `localhost:19530`), and the local embedding model at `~/models/bge-base-zh-v1.5`. Memory modules defer optional imports and resource creation. The complete API initializes these resources while building the agent at startup; missing dependencies still prevent startup.

```bash
git clone https://github.com/weiAX95/agent.git
cd agent
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Create a local `.env` file at the repository root:

```dotenv
DATABASE_URL=postgresql+asyncpg://agent:your_password@localhost:5432/agent
OPENAI_API_KEY=your_key
OPENAI_BASE_URL=https://your-model-api.example/v1
OPENAI_MODEL=your_model
MODEL_TIMEOUT_SECONDS=60
MODEL_MAX_RETRIES=0
```

Authentication also requires these values. The HS256 signing and verification keys should be the same high-entropy random secret.

```dotenv
JWT_SIGNING_KEY=replace_with_a_random_secret
JWT_VERIFYING_KEY=replace_with_the_same_random_secret
JWT_ISSUER=agent-api
JWT_AUDIENCE=agent-web
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15
```

Replace placeholders locally. Do not commit real credentials. The database account needs permission to create checkpoint tables on first startup. [checkpoint.py](src/agent/checkpoint.py) converts the SQLAlchemy asyncpg URL into a psycopg connection string for the same PostgreSQL database.
The API requires JWT settings at startup; keep real secrets out of Git.

Choose one vector backend. For a server, set `MILVUS_URI=http://localhost:19530`. For single-process local use, set only `MILVUS_LITE_PATH=./output/agent.db` and create its parent directory. PyMilvus parses `MILVUS_URI` as a server address at import time. Lite 3.2.1 stores its data in the entire local directory.

For a first installation, create a dedicated empty database from `template0` with permission to create tables in `public`. Replace `agent` below with the database name in `DATABASE_URL`. The first command checks the target. The second creates four base tables and applies 16 migrations in one transaction.

```bash
mkdir -p output
python -m tools.bootstrap_database --database agent
python -m tools.bootstrap_database --database agent --apply
```

The command rejects databases with existing application objects. For upgrades, apply the applicable [versioned SQL](migrations/). For restores, follow the [restore instructions](docs/backup_restore.md) without bootstrapping the destination. The stream migration creates the chat model-profile column. The API adds the six remaining application tables and checkpoint tables at first startup.

Start the API after the schema is ready:

```bash
python -m uvicorn api.server:app --host 127.0.0.1 --port 8000 --reload
```

A PostgreSQL advisory lock serializes the permitted automatic table creation and LangGraph checkpoint initialization. Check the database connection first. A `/health` HTTP 200 does not verify restored business data.

```bash
curl http://127.0.0.1:8000/health
```

Register or log in first, then send the returned access token to `/api/chat`:

```bash
curl -X POST http://127.0.0.1:8000/api/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"replace_with_a_strong_password"}'

# Copy access_token from the response. Existing users can call /api/auth/login.
ACCESS_TOKEN='paste_access_token_here'
# Create a session and copy data.id from the response.
curl -X POST http://127.0.0.1:8000/api/sessions \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -d '{"title":"First conversation"}'
SESSION_ID='paste_session_uuid_here'
# Reuse request_id only when retransmitting exactly the same request.
REQUEST_ID=$(python -c 'import uuid; print(uuid.uuid4())')
curl -N -X POST http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -d "{\"session_id\":\"${SESSION_ID}\",\"request_id\":\"${REQUEST_ID}\",\"message\":\"Hello\"}"
```

**Current API contract:** create a session before calling `/api/chat`, and supply `request_id`. The separate React frontend supports this contract, conversation history, and execution summaries. Isolated browser checks for plan confirmation, task progress, and review are documented in [T4](docs/plan_confirmation_t4.md), [T5](docs/daily_progress_t5.md), and [T6](docs/plan_review_t6.md). Frontend source is in a separate project; this repository keeps delivery patches in [patches](patches/). Sustained user experience remains unverified.

## Tool access and MCP

Existing databases must apply pending migrations through [the chat stream migration](migrations/20261231_gateway_stream_events.sql) before starting the API. The chat UI requires explicit confirmation to record task progress. Web page retrieval requires a configured HTTPS host allowlist. See [M6 configuration, deployment and rollback](docs/ai_gateway_m6_progress.md) for the policy and the built-in MCP server.

Chat supports event-level resume for 24 hours. Input and streaming output checks are enabled by default. The exact cache is opt-in. Schedule a separate job to remove expired events. See [M7 deployment and retention](docs/ai_gateway_m7_progress.md) for settings and frontend patch order.

## Engineering details

- `/api/chat` streams SSE events such as `token`, `agent_step`, `usage`, `done`, `stopped`, and `error`. Execution summaries are committed before `agent_step` is sent; replay does not rerun tools. A `done` event contains the complete answer in `data.answer`.
- Token usage comes from the model provider through LangChain. Missing usage is marked unavailable rather than estimated from character counts.
- The client sends POST JSON with `fetch` and reads the response stream; native browser `EventSource` cannot send this POST body.
- [main.py](src/agent/main.py) uses `make_thread_id(user_id, session_id)` to produce stable, unambiguous checkpoint identities. Reusing a session ID across different users does not accidentally share short-term history.
- Startup creates the PostgreSQL pool and agent; shutdown releases the pool. Each turn submits only the current user message. Recalled content is injected into a dynamic system prompt rather than accumulated in persisted message history. Agent replies and tool messages are persisted by checkpoints. `ChatLog` records question/answer pairs and does not restore checkpoint state.
- `/api/chat` validates session ownership and acquires a session-level advisory lock from a dedicated pool for the full response lifetime. Overlapping requests for the same session return 409. User/assistant placeholders are committed before generation; terminal status and compatible `ChatLog` are committed before `done`/`stopped`. The request ID prevents duplicate generation on retransmission.
- The [request-scoped chat graph](src/agent/chat_workflow.py) coordinates recall, answering, and memory updates for both synchronous and POST SSE calls. The inner agent retains PostgreSQL checkpoints. Post-answer memory failures are logged while the completed answer is returned; see the [migration record](docs/chat_graph_migration.md).
- `done` and `stopped` events include `chat_log_id`. The separate React frontend can submit answer or memory feedback to `POST /api/feedback`; see the [review and regression workflow](docs/feedback_regression.md).

## Verification

With temporary conversation content:

1. Send two related messages as user A in session S and check context continuity.
2. Restart the API and continue A/S; check persisted checkpoint tables and recovered context.
3. B/S must return 404; create a separate session T for A and confirm it does not read A/S short-term history.

Avoid long-term memory save/recall confounding checkpoint isolation tests. These are examples of targeted offline regressions; the [workflow](.github/workflows/offline-regression.yml) is authoritative for the complete command list and test environment variables:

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

`test_stream_recovery.py` uses fake models to cover SSE generation failure, checkpoint cleanup, same-conversation retries, and memory-update failures after a complete answer. Other scripts, including `test_gemini.py` and `test_search.py`, may access external services during import. Use targeted commands instead of unfiltered test discovery.

[Offline GitHub Actions](.github/workflows/offline-regression.yml) runs on pushes and pull requests and currently contains 35 targeted `unittest discover` commands, including a knowledge-test wildcard. The [unified evaluation workflow](.github/workflows/unified-evaluation.yml) also runs memory-dependency and evaluation tests and generates a report; command failures are no longer ignored. These workflows use fake models and isolated SQLite rather than real models or Milvus. Optional PostgreSQL tests are skipped when no test database is configured. A separate [bootstrap workflow](.github/workflows/postgres-bootstrap.yml) runs on PostgreSQL 18 and checks initialization, rejection of existing databases and rollback.

The [T1 complete API report](docs/t1_full_api_acceptance_20261205.md) records real models, isolated PostgreSQL 18, and Milvus Lite covering login, streaming chat, memory save/rename/recall across conversations, two-user isolation, and conversation continuity after a process restart. T4–T6 provide additional real-model and browser records. These environments prepared the ORM schema before migrations; they do not verify standalone Milvus or standard deployment.

The [20-goal plan evaluation](docs/plan_evaluation_t7.md) records real flows, usage, and rejected candidates; human quality review remains incomplete. The unified component report's 56 passed and 24 not run refer only to the 80 new synthetic cases. The original 24 RAG retrieval cases run separately; this is not evidence that all 104 cases passed.

The [2026-12-11 PostgreSQL drill](docs/postgres_restore_drill_20261211.md) restored the archive into a new database on the same PostgreSQL 18.6 version. All 29 tables matched the source data before app startup. The complete API passed original-account login, 16 plan/confirmation replays, 20 metrics reads, and two-user isolation checks without new model calls. All-table comparison matched again after cleanup. The report records detailed fields, usage, and scope; the isolated services have been stopped.

That snapshot had no populated chat, checkpoint, budget or knowledge data. The [December 13 drill](docs/nonempty_restore_drill_20261213.md) separately verified 102 rows across 29 tables, two memories, one knowledge chunk, document archives, user isolation, replay and a new follow-up on the restored thread.

The [December 16 drill](docs/backup_restore.md#执行中断与并发租约) killed a worker while it waited for a local provider stub. The original request was sent once and its budget reservation remained in place. Switching to an empty Redis database immediately admitted a different session. See [gateway diagnostics](docs/ai_gateway_m4_progress.md#在哪里查看一次请求) for per-request steps, usage and reservations.

## Known limitations

- `/api/chat` derives identity from the JWT `sub` claim, and path, topic, and task APIs check ownership. T1 verified two-user isolation in the isolated environment. The standalone graph example still needs trusted identity binding for memory tools; this evidence does not establish project-wide access control.
- Old `InMemorySaver` history is not migrated; new deployments start with new checkpoints.
- Lock wait timeouts, high-concurrency latency, and multi-process behavior need load testing. Checkpoint writes and `ChatLog` commits use separate connections and transactions: checkpoint state may advance even when log persistence fails. Compensation or retry behavior remains to be defined.
- [graph.py](examples/agent/graph.py) is a separate learning entry point and is not unified with the API persistence flow. Its examples are not acceptance evidence for `/api/chat`.
- The new Python environment and database used existing Docker infrastructure and local BGE weights. Standalone Milvus, production roles and credentials, late receipts from live providers, load and sustained personal use remain unverified.

## Further reading

The following documents are in Chinese:

- [Issues and improvements](docs/TODO.md)
- [Automatic recall notes](docs/auto_recall.md)
- [Learning progress roadmap](docs/learning_progress_roadmap.md)
- [Agent learning roadmap](docs/agent_learning_roadmap.md)
- [20-goal plan evaluation](docs/plan_evaluation_t7.md)
- [Backup/restore notes](docs/backup_restore.md) and [PostgreSQL drill](docs/postgres_restore_drill_20261211.md)

Code entry points: [API](api/server.py), [agent](src/agent/main.py), [memory tools](src/agent/tools.py), and [standalone graph example](examples/agent/graph.py).
