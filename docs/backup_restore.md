# 备份与恢复操作边界

截至 2026-12-16，三次隔离演练分别覆盖[计划和计量快照](postgres_restore_drill_20261211.md)、[非空会话、知识、记忆与预算](nonempty_restore_drill_20261213.md)及[执行中断与并发租约](#执行中断与并发租约)。首次安装新系统用[空库初始化流程](../README.md#快速开始)，从归档恢复时直接使用未初始化的新库。

## 需要分别保存什么

| 范围 | 内容与状态 |
| --- | --- |
| PostgreSQL | 用户、会话、checkpoint、计划、确认凭据、Run、计量与预算、知识索引元数据。各轮的非空样本范围不同，进展、反馈等表仍需另验 |
| Milvus | 保存长期记忆和知识向量。已验证本机同版本 Lite 在全部写入进程停止后的目录复制，独立 Milvus 仍待演练 |
| 原始资料 | 保存 `KNOWLEDGE_ARCHIVE_DIR`（默认 `output/knowledge/`）下的 `.raw` 原文件和 `.parsed.json` 解析清单，并保留 SQL 中每次索引的配置 |
| 配置与运行版本 | 后端提交、独立前端版本/补丁、迁移清单、模型及嵌入配置；凭据和 JWT 密钥单独保存在受控位置 |
| 在途执行与准入 | 停写后核对 Run、物理调用、预算预留、Redis 租约和索引任务。PostgreSQL 归档不含 Redis 的并发租约和 RPM 窗口 |

正式部署和恢复前，先确认实际环境、业务停写窗口、应用角色和要恢复的版本。跨存储备份需要明确 API/worker 的停写及在途操作核对方式，当前没有一键协调脚本。

## PostgreSQL 逻辑备份

使用与源库兼容的客户端；本次客户端和服务端均为 PostgreSQL 18.6。先设置实际的 `SOURCE_PGHOST`、`SOURCE_PGPORT`、`SOURCE_PGUSER`、`SOURCE_PGDATABASE`，通过私有 `PGPASSFILE` 等现有凭据机制连接，不将密码写进命令或提交。备份账号须能读取完整目标数据。

以下从项目根目录执行，输出留在被忽略的 `output/`：

```bash
set -eu
umask 077
mkdir -p output/backups
BACKUP_DIR=$(mktemp -d "output/backups/pg-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
chmod 700 "$BACKUP_DIR"
pg_dump --host="$SOURCE_PGHOST" --port="$SOURCE_PGPORT" \
  --username="$SOURCE_PGUSER" --dbname="$SOURCE_PGDATABASE" \
  --format=custom --file="$BACKUP_DIR/postgres.dump"
(cd "$BACKUP_DIR" && shasum -a 256 postgres.dump > postgres.dump.sha256)
pg_restore --list "$BACKUP_DIR/postgres.dump" > "$BACKUP_DIR/postgres.contents"
```

同时保存备份时间、源版本、应用提交及业务核对基准。只看文件存在或文件大小不代表备份完整。`pg_dump` 提供 PostgreSQL 内部一致的快照，不能据此认定 Milvus、归档文件和外部调用处在同一时刻。[PostgreSQL SQL Dump 文档](https://www.postgresql.org/docs/18/backup-dump.html)

## 同步保存 Lite 与文档归档

只在已停写、全部 Lite 客户端和持有目录的进程退出后复制。不要在运行时只取名为 `.db` 的单个文件。本次 Lite 3.2.1 的路径是目录。保留整个目录树、文档原文及解析清单，按相对路径记录各文件 SHA-256，检查源和备份一致，再解除停写。配置、角色、密钥及模型版本需要独立保管。独立 Milvus 的备份过程需要按实际部署验证。

在隔离目标上从备份复制到新路径，核对每个文件的摘要，设置 `MILVUS_LITE_PATH` 与 `KNOWLEDGE_ARCHIVE_DIR` 指向这份副本。使用原版本和同一嵌入模型，确认原集合和归档存在后再启动应用。首次打开可能改变存储目录，此后用向量、归属和检索结果做逻辑核对。按 revision 核对 PostgreSQL 生效版本、块 ID、原文摘要和解析配置。详细顺序见[非空恢复记录](nonempty_restore_drill_20261213.md)。

## 先恢复到新的空库

设置独立的 `RESTORE_PGHOST`、`RESTORE_PGPORT`、`RESTORE_PGUSER`、`RESTORE_PGDATABASE`。目标必须是专用新库，不使用源库名称或覆盖已有数据。下例不含 `--clean`；新库创建失败或任一步出错即停止。

```bash
set -eu
(cd "$BACKUP_DIR" && shasum -a 256 -c postgres.dump.sha256)
createdb --host="$RESTORE_PGHOST" --port="$RESTORE_PGPORT" \
  --username="$RESTORE_PGUSER" --template=template0 "$RESTORE_PGDATABASE"
test "$(psql -X --host="$RESTORE_PGHOST" --port="$RESTORE_PGPORT" \
  --username="$RESTORE_PGUSER" --dbname="$RESTORE_PGDATABASE" -At \
  --set=ON_ERROR_STOP=1 -c "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'")" = 0
pg_restore --host="$RESTORE_PGHOST" --port="$RESTORE_PGPORT" \
  --username="$RESTORE_PGUSER" --dbname="$RESTORE_PGDATABASE" \
  --exit-on-error --single-transaction --no-owner --no-privileges \
  "$BACKUP_DIR/postgres.dump"
psql -X --host="$RESTORE_PGHOST" --port="$RESTORE_PGPORT" \
  --username="$RESTORE_PGUSER" --dbname="$RESTORE_PGDATABASE" \
  --set=ON_ERROR_STOP=1 -c 'ANALYZE'
```

本次选择由目标连接角色持有对象，并跳过源 owner/ACL；它不验证生产角色或授权恢复。单事务使该次恢复整体提交或回滚，也不能与并行 jobs 同用。目标权限与升级迁移需另行演练。[pg_restore 参数说明](https://www.postgresql.org/docs/18/app-pgrestore.html)

## 恢复后的验证顺序

1. **先验证数据库，再启动应用。** 不先用 ORM 建表或补跑迁移，以免补建掩盖备份缺失。检查归档身份、表/约束/触发器、业务 ID 与父子归属；对重新导出的表数据比较全部列和行。序列、large object 等若存在，另有明确的比对方法。
2. **核对业务事实。** 计划、任务顺序和状态、确认 ID/digest、Run 终态和逐物理调用用量应与备份基准一致。用量事件数不等于调用数；缺价格的费用继续未知。原计划的内容缺陷也应如实恢复，不能在恢复时改写。
3. **再启用恢复环境的 API。** 将私有配置中的数据库地址明确指向新库，先验证登录和实际业务读取，再验证确认重放、隔离及原有保护。`/health` 的 200 只证明其健康检查通过。
4. **重新核对探针副作用。** 临时账号与测试写入明确记录和清理；确认没有新增模型调用、重复计划或账本变化。保留校验结果与快照指纹，不将原始数据或凭据提交。
5. **核对预算与续聊。** 未知费用保留预留。旧请求重放后先验证没有新增消息或物理调用，再以单独的新请求验证续聊。跨 UTC 日期时使用新日预算账户，保留源日账本。

## 执行中断与并发租约

**切换到空 Redis 前保留停写状态。** 先隔离旧 Worker，确认它们不能继续发送请求。核对未结束的 Run、已发送但缺少回执的调用、对应的预算预留和并发占用。旧会话受 PostgreSQL 保护，其他会话能否进入还取决于 Redis。只有核对完旧执行的影响和新服务的准入条件，才恢复流量。不要自动重放失联调用，也不要因租约消失而把费用记成零。

2026-12-16 在一次性 PostgreSQL 18.6 和 Redis 7.4.11 上，用应用的会话锁、准入、预算和计量代码模拟一次上游未返回的聊天。并发上限为 1，测试账户限额为 10 USD，预留 3 USD。启动测试 Run 前，将其剩余执行时间设为约 5 秒，准入逻辑另加 60 秒宽限。计量客户端向本机模拟上游发送一次 HTTP POST，接收端读到请求后不回复。强制终止该测试子进程时，Redis 租约剩余 64,915 毫秒。

确认源库无其他连接后，用 `pg_dump -Fc` 备份并单事务恢复到新空库。按表对所有行转成 JSONB 文本并排序，29 张表共 18 行一致。恢复前的执行记录为 `running`，消息为 `streaming`，物理调用为 `started`，没有用量回执。随后只在恢复库做以下验证。

| 场景 | 原会话 | 同账号的另一会话 |
| --- | --- | --- |
| 保留原 Redis，租约仍有效 | 首次重试得到 409，消息转为 `interrupted`，Run 标记待核对。同一 ID 再试只返回中断状态，新请求被拒 | 返回 `GATEWAY_CONCURRENCY_EXCEEDED` |
| 切换到同一服务的空 Redis 逻辑库 | 原 ID 只重放中断状态，新请求仍为 409 | 立即获准，随后取消，未调用模型 |
| 回到原 Redis，等待租约自然过期和清理宽限结束 | 原会话仍然受限 | 获准后取消，未调用模型 |

迟到的 Worker 再发起调用被拒。接收端始终只收到一次请求。原 Run 的预留保持 3 USD，确认费用为 NULL，账户已入账金额为 0。失联调用预览按默认 300 秒宽限期当时返回 0 条，测试时设为 0 秒返回 1 条。未执行人工裁决或补记费用。演练结束时复核源库仍与快照一致，两个一次性容器均已清理。

这次覆盖应用存储与计量路径，使用本机模拟上游。真实供应商的迟到回执、部署时的流量切换、Redis 故障转移和自动重建租约仍需验证。当前没有自动备份调度、灾备切换、跨版本升级或完整 RTO/RPO 承诺。
