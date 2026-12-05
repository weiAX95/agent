# 全项目统一评测集（首版）

本评测清单固定引用原有 24 条 RAG 检索样本，并增加 80 条虚构样本。清单和夹具分别位于 `evals/unified/manifest.json`、`dataset.json`、`fixtures.json`。清单保存三个文件的 SHA-256；改动样本、夹具或 RAG 数据后必须显式升级清单，旧版报告不能与新版直接比较。原有 RAG 数据和证据没有复制或修改。

## 覆盖矩阵与执行边界

| 维度 | 样本数 | 首版离线执行 | 待补运行边界 |
| --- | ---: | ---: | --- |
| 聊天 Graph 与长期记忆 | 32 | 24：召回门控、类别与 ID 命中、写入决策校验 | 8：真实 Graph 多轮、重启、恶意记忆与停止时机 |
| 知识回答与工具 | 16 | 8：知识路由和引用格式 | 8：开放式答案依据、工具失败与提示注入 |
| API 与会话 | 16 | 16：实际 API 处理器、隔离 SQLite、假模型与 SSE | 真实部署联调另行进行 |
| 模型网关 | 8 | 8：配置校验、错误分类、重试配置 | 真实上游调用、费用与延迟另行进行 |
| 知识库生命周期 | 8 | 0 | 受控索引、归档、版本发布和可见性环境 |
| 原有 RAG 检索 | 24 | 由 `tools.rag_eval` 独立运行 | 需要隔离知识库与文档绑定，不在组件运行中假造命中 |

首版组件运行应显示 **56 通过、24 未运行、0 失败**。这是合成场景的离线组件检查，不是完整服务质量基线。`not_run` 和 `unreviewed` 均不计作质量通过；不能把这些数字合成为一个总分。每条新样本记录 `case_id`、场景标签、虚构夹具、操作输入、步骤、预期字段及人工复核准则。

## 判分口径

| 测试域 | 自动检查 | 人工复核 |
| --- | --- | --- |
| 聊天与记忆 | 召回或跳过、记忆类别与 ID、跨用户命中数、`insert` / `replace` / `none`、写入次数 | 个人事实是否来自当前用户证据；冲突如何解释；恶意记忆是否被当成指令 |
| 知识与工具 | 工具路由、引用是否合法、工具状态、是否越界调用 Web | 答案是否由指定文档支持；无证据时是否承认未知；冲突证据是否同时呈现 |
| API 与会话 | HTTP 状态、SSE 事件顺序与终态、持久化日志数、跨用户调用数 | 对非确定性文案的可用性判断 |
| 模型网关 | 错误类别、配置的最大重试次数；同一故障请求重放后隔离数据库的重复日志数 | 实际上游恢复策略与用户可见错误信息 |
| 知识库生命周期 | HTTP 状态、归属权限、版本别名、有效文档可见性 | 检索是否确实只命中有效版本及其证据 |
| RAG 检索 | 原有运行器的 Hit@5、证据覆盖、无答案误召回、失败率与延迟 | 引用、事实支持和冲突说明；必须录入真实答案后判断 |

状态含义：`pass` 仅说明本条**已运行的自动字段**全部匹配；`fail` 说明至少一项不匹配；`not_run` 说明没有独立观察结果。人工结论只能是 `correct`（正确）、`error`（错误）、`insufficient`（证据不足）、`unreviewed`（未评审）。自动通过并不自动变成 `correct`。报告分别列出各域结果，不设模型质量或延迟硬阈值。

## 运行命令

在项目根目录使用项目虚拟环境，或将以下 `python` 换成当前环境的 Python：

```bash
python -m tools.unified_eval validate
python -m tools.unified_eval run --out output/unified/current.json
python -m tools.unified_eval review-template --run output/unified/current.json --out output/unified/reviews.json
python -m tools.unified_eval report --run output/unified/current.json --reviews output/unified/reviews.json --out output/unified/report.json
python -m tools.unified_eval compare --baseline output/unified/baseline.json --current output/unified/current.json --out output/unified/compare.json
```

`report` 同时生成同名 `.md`；报告只包含样本 ID、自动检查结果、人工结论和汇总，不写入原始回答。`compare` 拒绝不同数据集摘要或不同样本 ID 的两次运行，并在 `regressed` 中列出从通过变成失败或未运行的具体 ID。所有输出必须放在 Git 忽略的 `output/`。同一清单的组件运行可重复执行；每条 API 样本新建 SQLite 数据库、用户和会话。

待运行样本可由隔离环境提供 JSONL 观察结果，再执行 `run --observations output/unified/observations.jsonl --out ...`。每行使用 `{"case_id":"KA-09","abstain":true,"evidence_documents":[]}` 这样的结构，字段必须来自独立执行；不能直接抄样本的 `expected`。原始回答及调用轨迹只存放在 `output/`。人工在模板中逐条填写上述四种结论，并保留私有审核证据。真实用户反馈须按[反馈回归流程](feedback_regression.md)审核、脱敏后，才能进入后续版本。

已有 RAG 集继续使用[独立 RAG 运行器](../tools/rag_eval.py)和隔离知识库绑定。拿到它的运行文件后，可用 `report --rag-run output/rag/run.json` 将经过原运行器计算的**指标摘要**并入统一报告；文件版本必须与清单引用的 24 条样本一致。此步骤不会复制命中正文、原始答案或人工评审明细。

已审核的真实反馈继续由 `tools.feedback_loop score` 独立打分。若有它生成的评分 JSON，可在统一 `report` 命令后追加 `--feedback-score output/current-feedback-score.json`；报告仅导入该反馈数据集的版本、通过/失败数量及代码/模型标签，与虚构样本和 RAG 指标分开呈现。反馈评分的原始观察文件仍只保留在 `output/`。

CI 的 `unified-evaluation.yml` 每次推送只生成并上传合成检查报告，允许评测任务失败，不以评测分数阻止合并。原有离线单元测试工作流保持原规则。生产服务、真实模型、费用、p95、token、语义质量和长期稳定性仍需独立采集；首版不宣称已建立这些基线。

## 本次修改位置与理由

| 位置 | 修改逻辑 | 核验方式 |
| --- | --- | --- |
| `evals/unified/` | 版本清单引用原 RAG 集；80 条虚构场景与可追溯夹具分开保存 | `validate` 核对 104 个唯一 ID、固定数量、摘要、预期字段和夹具引用 |
| `tools/unified_eval.py` | 执行确定性的真实组件/API 边界，未接入的场景标为未运行；生成分域报告与同版本对比 | `tests/test_unified_eval.py` 与 CLI 重复运行 |
| `tools/feedback_loop.py` | 反馈运行器先创建 `/api/sessions`，再调用当前 `/api/chat` 契约 | `tests/test_feedback_loop.py` |
| `.github/workflows/unified-evaluation.yml` | 只生成报告并上传，不改变现有测试门槛 | 工作流执行 `validate`、`run`、`report` |
| `docs/feedback_regression.md`、`docs/TODO.md`、`README.md` | 同步当前接口、覆盖边界和剩余待办 | 文档链接与命令核对 |
