# T3 计划草稿接口

更新日期：2026-12-04。`POST /api/plan-drafts` 需要 Bearer 身份，提交 `goal`（最多 500 字）、`weeks`（1–52）、`hours_per_week`（1–80）及可选 `background`（最多 1000 字）。

缺少目标、周期或每周投入时，返回 `status: "needs_clarification"`、问题数组 `questions` 和 `draft: null`，不调用模型。信息齐全时，返回 `status: "draft"` 和包含 `title`、`summary`、`topics[].tasks[]` 的草稿；每个任务具有 `title`、`deliverable`、`done_criteria`。服务端限制主题、任务数量和字段长度。模型生成或校验失败返回 502；网关限流或预算拒绝返回带 `detail.code` 的 429/503；运行终态无法确认返回 503，避免客户端立即重复生成。

完整请求会创建 `agent_runs.run_kind='plan_draft'`，模型发送经 M3 计量；启用 M4 时先申请 Redis 准入和预算预留，结束后结算。部署前须执行 `migrations/20261204_gateway_nonchat_runs.sql`。草稿不写入 `learning_paths`、`topics` 或 `tasks`，刷新页面不会恢复它。前端预览位于独立 `my-app` 项目；编辑与确认保存属于 T4。代码位置：[契约](../api/plan_drafts.py)、[路由](../api/routers/plan_drafts.py)、[运行边界](../api/plan_draft_run.py)、[生成逻辑](../src/agent/plan_draft.py)。离线接口测试已覆盖澄清、生成、拒绝、失败和运行终态；真实模型、PostgreSQL 端到端和浏览器体验仍待验证。
