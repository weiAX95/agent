# T1 完整 API 聊天与记忆验收（2026-12-05）

## 环境与范围

- 后端：`codex/daily-progress-t5`，验收起点 `028c0ca`；停止流式回答的修复见本报告对应提交。实际启动 `api.server.app` 的完整 lifespan，包含 PostgreSQL checkpoint、advisory lock、Milvus 记忆/知识集合与真实 Agent。
- Python 3.12；隔离 PostgreSQL 18 容器；本地 Milvus Lite 文件与 `bge-base-zh-v1.5` 嵌入模型；真实模型使用本地已配置的默认 profile。另设仅用于故障注入的不可达 `offline` profile。测试密钥和数据均在隔离环境。
- 前端：独立的 `web/my-app` 目录无 Git 仓库；本次仅调用真实 HTTP API，没有浏览器验收。当前前端改动由 `patches/my-app-t4.patch` 和 `patches/my-app-t5.patch` 表示，不能据此宣称界面流程通过。
- 隔离库先按 ORM 元数据建表，再应用仓库迁移；本次不验证从空环境按部署文档逐步建库。Milvus Lite 验证本地 Milvus API 行为，不等于独立 Milvus 服务的部署验证。

## 实测结果

| 场景 | 结果 |
| --- | --- |
| 注册、登录、创建会话与流式聊天 | 两个测试账号均可认证；账号 A 的“我叫张三”收到完成事件，助手消息的 `memory_status=saved`。 |
| 跨会话姓名召回与改名 | 新会话问姓名得到“张三”；同账号说“我改名叫李四了”后，再开新会话得到“李四”。Milvus 记录仅保留该账号的 `user_name=用户姓名为李四`。 |
| 饮食偏好 | 说“我不吃香菜”后，新会话询问饮食偏好，回答“不吃香菜”；Milvus 有独立的 `food_preference` 记录。 |
| 双用户隔离 | 账号 B 读取账号 A 的会话消息得到 404；B 创建同名会话询问姓名，未得到 A 的姓名；Milvus 中没有 B 的上述记忆记录。 |
| 进程重启后继续会话 | A 在同一会话先给出 17 和 29，重启完整 API 后询问和，回答 `17 + 29 = 46`；PostgreSQL checkpoint 在进程重启后继续生效。 |
| 停止流式回答 | 客户端收到首个 token 后断开；历史中的助手状态最终为 `stopped`，对应 Run 为 `cancelled`，记忆状态为 `skipped`。 |
| 上游故障与重试 | 不可达 profile 返回 `MODEL_UNAVAILABLE`；相同 request ID 重放相同错误；新 request ID 切回真实 profile 后回答 `2 + 2 = 4`。历史中依次为 `failed`、`completed`。 |

## 发现和修复

首次断开流时，取消中的数据库写入使请求的 SQLAlchemy session 进入需要回滚的状态，后续保存停止事件触发 `PendingRollbackError`，历史错误地成为 `interrupted`。在停止终态写入前回滚该事务，并在写入终态后刷新已过期的助手 ORM 对象。新增回归测试，模拟失败的数据库 flush，再确认停止事件、消息状态与 Run 状态。修复后在完整 API 中重试断开流，得到 `stopped`。

相关回归：`test_chat_persistence.py`、`test_chat_api.py`、`test_stream_recovery.py`、`test_checkpoint_flow.py`、`test_chat_storage.py` 共 60 项通过。隔离环境中的旧失败尝试仍保留一条 `running` Run，属于修复前的中断记录，未作为修复后结果统计。

## 尚需验证

- 在浏览器中操作停止、失败提示与重试、刷新和账号切换；本次浏览器控制连接超时，未完成界面验收。
- 使用独立 Milvus 服务及标准建库/迁移流程重复部署检查；作者连续自用三天仍未完成。
