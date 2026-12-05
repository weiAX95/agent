# T4 草稿编辑与确认保存

更新日期：2026-12-04。前端在独立的 `web/my-app` 项目中编辑 T3 返回的草稿；取消只清除浏览器中的草稿。确认请求到达后，服务端才创建正式路径、主题和任务。

## HTTP 契约

- `POST /api/plan-drafts/confirm`：Bearer 身份，请求体为 `confirmation_id`（客户端生成的 UUID）、`expected_weeks`（1–52）和完整 `draft`。草稿沿用 T3 的字段和数量限制；标题、产出、完成标准不能为空白。首次保存返回 201，带 `data.plan` 和 `data.replayed=false`。
- 使用相同用户、相同确认 ID 和相同内容重试返回 200、原路径和 `replayed=true`；同 ID 不同内容返回 409。路径、主题、任务和确认凭据在一个事务中提交。
- `GET /api/plan-drafts/confirmations/{confirmation_id}` 查询本用户的确认结果；未找到返回 404。网络中断或 503 后，客户端保留原确认 ID 和请求内容，先查询或按原内容重试。
- `GET /api/plan-drafts/saved?limit=20` 返回当前用户最近确认的完整计划，供刷新后查看。其他用户的确认 ID 既不能读取，也不会出现在列表。

任务的 `deliverable`、`done_criteria` 和 `order_index` 单独存储，旧任务可为空。部署顺序：先执行 T3 的 `20261204_gateway_nonchat_runs.sql`，再执行 `migrations/20261204_plan_draft_confirmations.sql`，最后部署此版 API。缺少确认表、唯一约束或任务列时启动检查会拒绝运行。

前端将**已发出但结果未知**的确认请求保存在按用户 ID 隔离的 `sessionStorage` 中；刷新时先读取已保存计划。该存储只用于不确定结果的恢复，不保存登录凭据。尚未点击确认的草稿刷新后消失。真实用户环境中的登录、模型生成、数据库写入和浏览器全链路仍需验收。

独立前端目录没有 Git 仓库。本次前端六个文件的完整可应用补丁保存在 [my-app-t4.patch](../patches/my-app-t4.patch)，并已核对补丁可精确重现本地改动。将补丁复制到前端目录后可用 `git apply --check` 检查旧版文件是否匹配，再应用；当前本地 `web/my-app` 已直接更新。
