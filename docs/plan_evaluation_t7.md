# 20 个学习目标的计划评估

此评估跟踪真实接口的计划流程、模型用量与计划可执行性。目录为 `evals/plans/`，运行器为 `tools/plan_eval.py`，与已有 104 条统一组件/RAG 样本分开统计。结构通过、成功保存和人工接受分别报告，均不能由另一项替代。

## 固定输入与流程

20 个虚构目标按 `PL-01`～`PL-20` 固定，覆盖不同基础、技术方向和时间预算。4 题先缺少约束并提供固定补充，4 题按预定动作取消，16 题确认；其中 4 题预先指定标题编辑。每题包含目标匹配、时间可行性、任务具体性、产出和完成标准五项评审准则。文件 SHA-256 随每次运行保存；改动输入后必须重新建立基线。

运行必须使用专门的隔离账号和可丢弃数据库。初次运行要求账号没有已保存计划；每题实际请求草稿接口，校验澄清与 Run 关联，检查预览没有写入正式计划，再按固定动作取消或确认。确认使用固定 UUID，检查重放返回同一计划、回执和重新读取的字段一致，所有新任务为待办。运行不发送真实用户反馈，不自动把样本写入长期记忆。

执行示例（`EVAL_ACCESS_TOKEN` 为隔离账号登录所得令牌，保留在进程环境中）：

```bash
python -m tools.plan_eval validate
python -m tools.plan_eval run --base-url http://127.0.0.1:8001 \
  --server-revision <实际部署的提交> --environment isolated-postgres \
  --out output/plans/baseline.json
python -m tools.plan_eval review-template --input output/plans/baseline.json \
  --out output/plans/baseline-reviews.json
python -m tools.plan_review_packet --input output/plans/baseline.json \
  --out output/plans/baseline-review.md
python -m tools.plan_eval report --input output/plans/baseline.json \
  --reviews output/plans/baseline-reviews.json --out output/plans/baseline-report.json
python -m tools.plan_eval compare --baseline output/plans/baseline-report.json \
  --input output/plans/candidate-report.json --out output/plans/comparison.json
```

原始草稿、确认请求和逐题观察只放在 Git 忽略的 `output/`。计划保存只用于检查技术流程，不代表作者已经接受或实际执行了这些计划。费用与模型不会从 `.env` 的配置名称猜测。

运行会在发送生成前、收到草稿后和确认前保存检查点。中断后用相同账号、版本和输出路径加 `--resume` 继续；已经生成的草稿不会重新请求模型，已经发出的确认通过原确认 ID 查询或按原内容重试。生成请求若已发出但结果未知，则保留未知状态供核对，不能以自动重发掩盖额外调用。默认拒绝覆盖已有输出文件。

## 运行关联与用量口径

`POST /api/plan-drafts` 和计划复盘草稿成功响应带 `X-Run-ID`；模型运行开始后的 HTTP 错误也保留该标识。缺参数的直接澄清没有模型调用、没有 Run ID；复盘模型给出澄清时已经执行过模型，仍带真实 Run ID。

`GET /api/runs/{run_id}/metrics` 只返回当前用户的运行计量，他人或不存在的运行均为 404。接口不返回提示词、回答、API key 或上游连接地址。

| 字段 | 含义 |
| --- | --- |
| `run_id / run_kind / status` | 持久运行身份与终态；两种草稿沿用 `plan_draft` |
| `call_count / models / price_version_ids` | 实际物理调用数量、模型名称和调用时的价格快照 |
| `known_input_tokens / known_output_tokens` | 每个物理调用最新真实供应商用量的已知小计，排除估算和传输回执 |
| `usage_known_call_count / unknown_usage_call_count` | 输入输出均有真实用量的调用数，以及其余调用数 |
| `input_tokens / output_tokens` | 所有调用用量完整时的总量；任一调用不完整则为 `null` |
| `costs_by_currency` | 复用网关已确认费用选择规则，按币种返回十进制字符串的已知小计 |
| `priced_call_count / unknown_cost_call_count` | 有确认费用的调用数与费用未知的调用数；未知不会填零 |

失败与重试发生的真实调用也消耗费用，应随对应 Run 汇总。无物理调用的运行可以明确为 0；无法关联到 Run 或读取计量的请求不能据此推断为零费用。`server_revision` 是部署方显式提供的版本标签；运行器同时记录自身代码版本、工作树状态和计划生成模块的 SHA-256。进行版本比较前需核对服务实际使用该源码和环境。

## 时间与质量

当前计划接口为非流式 JSON，`first_token_ms=null`，理由为 `non_streaming`。分别记录生成响应、确认、确认后读取和完整流程耗时；分位数使用 nearest rank 并报告样本数。生成耗时包含失败调用；澄清与取消单独保留，不能把计划的完整响应耗时当作首 token。

每个样本人工填写五项准则，结论为 `accepted / needs_revision / rejected / insufficient / unreviewed`，注明评审人和原因。先阅读 `baseline-review.md` 中的实际草稿，再填写 JSON 模板；材料只展示观察，不自动给出质量结论。机器或 Agent 的检查可以作为独立辅助观察，不能计作人工接受；未完成全套人工评审时接受率未知，质量基线保持未完成。

比较要求相同固定输入、完整独立运行和一致样本 ID。相同代码/提示/模型的两次运行只用于观察波动，不算版本改进。报告分别给出技术通过、人工结论、耗时和费用覆盖，不以结构校验自动推导质量提升。

## 当前交付边界

已建立计量关联、固定目录、可恢复运行器与私有评审材料。前两轮真实版本运行见 [T7 实测报告](plan_eval_results_20261210.md)，保留原版通过和候选 PL-05 失败。后续增加一次结构修正与运行边界检查，第三轮自然 20 题全部通过但未触发修正，分支另经受控故障注入验证，见 [第三轮记录](plan_schema_repair_results_20261210.md)。第四轮状态提示候选虽技术通过，内容出现依赖与约束回归，已撤回并保留[同题结果和机制反例](plan_prerequisites_results_20261211.md)。历史记录不被新结果替换。人工评审全部未填写、费用缺少确认价格，因此 T7 的完整质量基线仍未完成。
