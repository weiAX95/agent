# T3 计划草稿接口

更新日期：2026-10-31。`POST /api/plan-drafts` 需要 Bearer 身份，提交 `goal`（最多 500 字）、`weeks`（1–52）、`hours_per_week`（1–80）及可选 `background`（最多 1000 字）。

缺少目标、周期或每周投入时，返回 `status: "needs_clarification"`、问题数组 `questions` 和 `draft: null`，不调用模型。信息齐全时，返回 `status: "draft"` 和包含 `title`、`summary`、`topics[].tasks[]` 的草稿；每个任务具有 `title`、`deliverable`、`done_criteria`。服务端限制主题、任务数量和字段长度；生成或校验失败返回 502，客户端可重新请求。

草稿不写入 `learning_paths`、`topics` 或 `tasks`，刷新页面不会恢复它。前端预览位于独立 `my-app` 项目；编辑与确认保存属于 T4。代码位置：[契约](../api/plan_drafts.py)、[路由](../api/routers/plan_drafts.py)、[生成逻辑](../src/agent/plan_draft.py)。真实模型和浏览器行为尚由用户按需验证。
