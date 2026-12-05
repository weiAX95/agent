# T4 草稿编辑与确认保存

更新日期：2026-12-05。前端在独立的 `web/my-app` 项目中编辑 T3 返回的草稿；取消只清除浏览器中的草稿。确认请求到达后，服务端才创建正式路径、主题和任务。

## HTTP 契约

- `POST /api/plan-drafts/confirm`：Bearer 身份，请求体为 `confirmation_id`（客户端生成的 UUID）、`expected_weeks`（1–52）和完整 `draft`。草稿沿用 T3 的字段和数量限制；标题、产出、完成标准不能为空白。首次保存返回 201，带 `data.plan` 和 `data.replayed=false`。
- 使用相同用户、相同确认 ID 和相同内容重试返回 200、原路径和 `replayed=true`；同 ID 不同内容返回 409。路径、主题、任务和确认凭据在一个事务中提交。
- `GET /api/plan-drafts/confirmations/{confirmation_id}` 查询本用户的确认结果；未找到返回 404。网络中断或 503 后，客户端保留原确认 ID 和请求内容，先查询或按原内容重试。
- `GET /api/plan-drafts/saved?limit=20` 返回当前用户最近确认的完整计划，供刷新后查看。其他用户的确认 ID 既不能读取，也不会出现在列表。

任务的 `deliverable`、`done_criteria` 和 `order_index` 单独存储，旧任务可为空。部署顺序：先执行 T3 的 `20261204_gateway_nonchat_runs.sql`，再执行 `migrations/20261204_plan_draft_confirmations.sql`，最后部署此版 API。缺少确认表、唯一约束或任务列时启动检查会拒绝运行。

前端将**已发出但结果未知**的确认请求保存在按用户 ID 隔离的 `sessionStorage` 中；刷新时先读取已保存计划。该存储只用于不确定结果的恢复，不保存登录凭据。尚未点击确认的草稿刷新后消失。

## 隔离验收

- 真实模型、项目认证与计划路由、隔离 PostgreSQL 和浏览器已完成一个目标的澄清、生成、编辑、确认、刷新；确认前无正式路径，确认后两处草稿修改在保存结果中保留。使用的是聚焦应用，未覆盖完整应用的 Milvus 与 checkpoint 启动依赖。
- 另一次聚焦应用通过测试中间件注入两种 HTTP 故障，草稿由测试响应提供。确认前返回 503 时，按确认 ID 查询得到 404，路径/主题/任务/回执均为 0；用原请求重试返回 201，创建一份计划。数据库提交成功但响应改为 503 时，查询原确认 ID 返回 200，再用原请求重试返回 `replayed=true` 的 200；改动内容后沿用该 ID 返回 409，记录数不变。这验证了实际 PostgreSQL 写入与 HTTP 恢复契约。
- 浏览器取消草稿、重复点击及网络失败后的界面恢复尚未完成操作验收。

独立前端目录没有 Git 仓库。本次前端六个文件的完整可应用补丁保存在 [my-app-t4.patch](../patches/my-app-t4.patch)，并已核对补丁可精确重现本地改动。将补丁复制到前端目录后可用 `git apply --check` 检查旧版文件是否匹配，再应用；当前本地 `web/my-app` 已直接更新。
