# 项目文档导航

更新日期：2026-12-31。以下“当前”表示与仓库现有代码对照后的说明，不表示真实环境已验收。前端位于独立目录 `../web/my-app`，补丁随后端保留在 `patches/`。

## 当前实现

| 主题 | 从这里读起 |
| --- | --- |
| 工具与 MCP | [用户授权、审批、沙箱、审计与部署](ai_gateway_m6_progress.md) |
| 聊天内容与续传 | [输入输出保护、事件续传、精确缓存与清理](ai_gateway_m7_progress.md) |
| 产品版本与下一步 | [产品路线](../tasks/plan.md)、[执行清单](../tasks/todo.md) |
| 目标到计划草稿 | [T3 接口与状态](plan_draft_current.md)、[实施步骤](../tasks/plan_draft_t3.md) |
| 计划草稿结构修正 | [一次修正与取消边界](plan_schema_repair.md)、[第三轮验收](plan_schema_repair_results_20261210.md) |
| 计划依赖实验 | [第四轮结果、反例与候选撤回](plan_prerequisites_results_20261211.md) |
| 新库与恢复 | [首次安装](../README.md#快速开始)、[备份操作](backup_restore.md)、[计划与计量恢复](postgres_restore_drill_20261211.md)、[非空恢复与新库验证](nonempty_restore_drill_20261213.md)、[执行中断与并发租约](backup_restore.md#执行中断与并发租约) |
| 草稿确认保存 | [T4 接口与恢复](plan_confirmation_t4.md) |
| 聊天、主子 Agent、执行过程 | [正式聊天业务图](graph.md) |
| 共享知识库 RAG | [当前实现与接口](knowledge_rag_current.md)、[修改待办](rag/todo.md)、[操作说明](rag/operations.md)、[实测结果](rag/verification.md) |
| `src` 目录与代码入口 | [源码目录说明](source_layout.md) |
| 会话、消息和事件表 | [当前会话数据结构](session_current.md) |
| 长期记忆 | [当前记忆机制](memory_current.md) |
| 身份与授权 | [JWT 与项目身份边界](jwt_auth.md) |
| 反馈与评测 | [20 个学习目标评估](plan_evaluation_t7.md)、[统一组件评测](unified_evaluation.md)、[反馈回归](feedback_regression.md)、[AI 网关当前实现](ai_gateway_current.md)、[网关与评测路线](gateway_evaluation_roadmap.md) |
| 前端聊天与计划 | [网关监控与请求诊断](ai_gateway_observability_progress.md)、[T4](plan_confirmation_t4.md)、[T5](daily_progress_t5.md)、[T6](plan_review_t6.md)、[前端补丁](../patches/) |

## 记录与学习

- [按日期查看改动](change_history.md)、[工程问题台账](TODO.md)、[文档整理计划](documentation_reorganization_plan.md)。
- 实施记录：[聊天 Graph 迁移](history/chat_graph_migration.md)、[会话存储交付](history/session_storage_delivery.md)、[首版会话表设计](chat_session_schema.md)、[执行过程目标](../tasks/execution_timeline_goal.md)、[会话存储目标](../tasks/session_storage_goal.md)。
- 用户负责的验收场景：[跨会话记忆](cross_session_memory_acceptance.md)。
- 学习材料：[当前学习路线](learning_current.md)、[自动召回原理与实验](auto_recall.md)、[2026-09-12 Agent 学习稿](history/agent_learning_roadmap.md)、[旧版详细学习路线](history/learning_progress_roadmap.md)、[JWT 原实施草案](history/jwt_implementation_guide.md)。
- 独立实验文件 `codex_deepseek_fallback.md` 尚未纳入本次文档迁移提交。`test.pdf` 是被 Git 忽略的本地 PDF 解析示例输入，由 `src/parsers/pdf_parser.py` 引用，不作为项目说明入口。

阅读当前代码时，以“当前实现”区的文档为入口。旧实施记录保留当时的约束、步骤和结果；遇到与当前代码不一致的描述，以当前实现和代码为准。
