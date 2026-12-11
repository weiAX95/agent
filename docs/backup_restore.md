# 备份与恢复操作边界

更新：2026-12-11。目前已完成一份隔离计划/计量快照的同版本 PostgreSQL 恢复，见[演练记录](postgres_restore_drill_20261211.md)。独立 Milvus、非空聊天/checkpoint/预算/知识数据、跨存储一致性以及从干净环境标准部署仍待验证，T8 不标记完成。

## 需要分别保存什么

| 范围 | 内容与状态 |
| --- | --- |
| PostgreSQL | 用户、会话与 checkpoint、业务计划、确认凭据、Run、计量与预算、知识索引元数据；本次只验证快照实际包含的非空计划/计量数据 |
| Milvus | 长期记忆和知识向量；本次未备份或恢复，不能用一个空 Milvus Lite 替代原数据 |
| 原始资料 | 默认 `output/knowledge/` 中的归档原文件与相应配置；不能只备份向量或 PostgreSQL 元数据 |
| 配置与运行版本 | 后端提交、独立前端版本/补丁、迁移清单、模型及嵌入配置；凭据和 JWT 密钥单独保存在受控位置 |
| 在途执行与准入 | Run、未知调用、预算预留及 Redis 租约需要单独核对；本次未验证恢复策略，不盲目重发调用或清零预留 |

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
5. **保留剩余缺口。** 本次聊天与知识表为空、Milvus 是新建空 Lite、预算/Redis 准入关闭，不能把该结果扩展为这些数据或全栈恢复通过。完整恢复须在用户确认的实际环境另外验证。

本轮没有交付自动备份调度、灾备切换、跨版本升级或完整 RTO/RPO 承诺。下一步以非空数据和独立 Milvus 补齐验证，并明确标准建库、归档原文件与角色/凭据的恢复过程。
