"""Create a private, unreviewed reading packet from observed plan runs."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "evals/plans/dataset.json"
DIMENSIONS = {
    "goal_fit": "目标匹配", "time_feasibility": "时间可行性",
    "task_specificity": "任务具体性", "deliverable": "产出", "done_criteria": "完成标准",
}
CHECKS = {
    "clarification_has_questions": "澄清包含补充问题", "clarification_has_no_run": "澄清未调用模型",
    "expected_clarification": "按预定约束完成澄清", "draft_valid": "草稿结构有效",
    "generation_metered": "生成关联真实模型计量", "preview_did_not_save": "预览未保存正式计划",
    "cancel_did_not_save": "取消未创建正式计划", "first_confirmation_new": "首次确认产生新计划",
    "idempotent_confirmation": "同次确认重放未重复创建", "exactly_one_saved": "只新增一份正式计划",
    "saved_fields_match": "重新读取字段与确认草稿一致", "initial_task_states": "初始任务均为待办",
}


def text(value):
    """Render every observation as literal text, including Markdown/HTML payloads."""
    if value is None:
        return "未知／未记录"
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    value = html.escape(value, quote=False)
    value = re.sub(r"([\\`*_{}\[\]()#+.!|>-])", r"\\\1", value)
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ⏎ ")


def private_path(path):
    output = ROOT / "output"
    resolved = Path(path).resolve()
    if output.is_symlink() or not resolved.is_relative_to(output.resolve()) or resolved == output.resolve():
        raise ValueError("input and output must stay under ignored output/")
    return resolved


def load_catalog():
    raw = DATASET.read_bytes()
    dataset = json.loads(raw)
    cases = dataset.get("cases", [])
    if dataset.get("schema_version") != 1 or dataset.get("fixture_source") != "fictional":
        raise ValueError("expected fictional plan dataset v1")
    ids = [c.get("case_id") for c in cases if isinstance(c, dict)]
    if len(cases) != 20 or len(ids) != 20 or set(ids) != {f"PL-{i:02}" for i in range(1, 21)}:
        raise ValueError("expected 20 unique dataset case IDs")
    for case in cases:
        if set(case.get("review_rubric", {})) != set(DIMENSIONS):
            raise ValueError("dataset rubric is incomplete")
    return {"dataset_sha256": hashlib.sha256(raw).hexdigest(), "cases": cases}


def input_lines(request):
    if not isinstance(request, dict):
        return ["- 输入：未知／未记录"]
    weeks, hours = request.get("weeks"), request.get("hours_per_week")
    total = weeks * hours if type(weeks) is int and type(hours) is int else None
    return [f"- 目标：{text(request.get('goal') or '未提供')}",
            f"- 时间预算：{text(weeks)} 周；每周 {text(hours)} 小时；合计 {text(total)} 小时",
            f"- 基础与边界：{text(request.get('background'))}"]


def draft_lines(draft):
    if not isinstance(draft, dict):
        return ["未记录真实生成草稿；不按题目要求补写主题或任务。"]
    lines = [f"- 生成标题：{text(draft.get('title'))}", f"- 生成摘要：{text(draft.get('summary'))}"]
    topics = draft.get("topics")
    if not isinstance(topics, list) or not topics:
        return lines + ["- 主题／任务：未知／未记录"]
    for index, topic in enumerate(topics, 1):
        if not isinstance(topic, dict):
            lines.append(f"- 主题 {index}：观察结构不可读取")
            continue
        lines += ["", f"**主题 {index}：{text(topic.get('title'))}**", ""]
        tasks = topic.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            lines.append("- 任务：未知／未记录")
            continue
        for task_index, task in enumerate(tasks, 1):
            if not isinstance(task, dict):
                lines.append(f"- 任务 {task_index}：观察结构不可读取")
                continue
            lines += [f"- 任务 {task_index}：{text(task.get('title'))}",
                      f"  - 产出：{text(task.get('deliverable'))}",
                      f"  - 完成标准：{text(task.get('done_criteria'))}"]
    return lines


def metric_lines(observation):
    if observation.get("first_token_ms") is None and observation.get("first_token_reason") == "non_streaming":
        first = "不适用（非流式接口，未测量首 token）"
    else:
        first = text(observation.get("first_token_ms"))
    lines = [f"- 首 token 毫秒：{first}",
             f"- 总耗时毫秒：{text(observation.get('total_ms'))}；确认：{text(observation.get('confirmation_ms'))}；重新读取：{text(observation.get('read_ms'))}"]
    generations = observation.get("generations", [])
    if not isinstance(generations, list) or not generations:
        return lines + ["- 模型运行、token 与费用：未知／未记录"]
    for number, generation in enumerate(generations, 1):
        if not isinstance(generation, dict):
            lines.append(f"- 生成请求 {number}：观察结构不可读取")
            continue
        lines += [f"- 生成请求 {number}：HTTP {text(generation.get('http_status'))}；耗时 {text(generation.get('duration_ms'))} 毫秒；Run {text(generation.get('run_id'))}"]
        metrics = generation.get("metrics")
        if not isinstance(metrics, dict):
            lines.append("  - 模型、token 与费用：未知／未记录（澄清请求可能未调用模型）")
            continue
        lines += [f"  - 实际模型：{text(metrics.get('models'))}；运行状态：{text(metrics.get('status'))}",
                  f"  - 物理调用：{text(metrics.get('call_count'))}；未知用量调用：{text(metrics.get('unknown_usage_call_count'))}",
                  f"  - 输入 token 总数：{text(metrics.get('input_tokens'))}；输出 token 总数：{text(metrics.get('output_tokens'))}",
                  f"  - 已知输入小计：{text(metrics.get('known_input_tokens'))}；已知输出小计：{text(metrics.get('known_output_tokens'))}",
                  f"  - 已知费用小计（按币种，非完整费用保证）：{text(metrics.get('costs_by_currency'))}",
                  f"  - 未知费用调用：{text(metrics.get('unknown_cost_call_count'))}；价格版本：{text(metrics.get('price_version_ids'))}"]
    return lines


def render_packet(observation, catalog):
    if not isinstance(observation, dict) or observation.get("schema_version") != 1:
        raise ValueError("expected plan observation schema v1")
    if observation.get("dataset_sha256") != catalog["dataset_sha256"]:
        raise ValueError("dataset SHA-256 differs from the observed run")
    cases = observation.get("cases")
    if not isinstance(cases, list):
        raise ValueError("observation cases must be a list")
    expected = {case["case_id"]: case for case in catalog["cases"]}
    observed = {}
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("case_id"), str):
            raise ValueError("invalid observation case ID")
        case_id = case["case_id"]
        if case_id not in expected or case_id in observed:
            raise ValueError("unknown or duplicate observation case ID")
        if case.get("action") != expected[case_id]["action"]:
            raise ValueError("observation action differs from dataset")
        observed[case_id] = case
    done = sum(c.get("stage") == "done" for c in cases)
    complete = observation.get("complete") is True and done == 20 and len(cases) == 20
    state = "已完成 20 题技术运行，人工结论仍全部待填写。" if complete else "未完成：部分题目未运行或结果待核对；不能视作完整基线。"
    lines = ["# 学习计划人工评审材料", "", state, "",
             "默认结论全部为未评审。自动通过或脚本确认不表示人类接受；请阅读真实草稿再填写结论。",
             "原始观察仅作为数据展示；本材料不会修改运行 JSON，也不自动生成质量评分。", "",
             f"- Run：{text(observation.get('run_id'))}",
             f"- 运行时间：{text(observation.get('created_at'))}",
             f"- 数据集 SHA-256：{text(observation.get('dataset_sha256'))}",
             f"- 服务端版本：{text(observation.get('server_revision'))}",
             f"- 运行器版本：{text(observation.get('runner_revision'))}；工作区有修改：{text(observation.get('runner_dirty'))}",
             f"- 计划生成代码 SHA-256：{text(observation.get('plan_generator_sha256'))}",
             f"- 环境：{text(observation.get('environment'))}",
             f"- 观察覆盖：{len(cases)}/20；完成阶段：{done}/20；未运行：{20-len(cases)}", ""]
    for case in catalog["cases"]:
        case_id = case["case_id"]
        actual = observed.get(case_id)
        lines += [f"## {case_id}：{text(case.get('title'))}", "", "### 固定测试输入", ""]
        lines += input_lines(case.get("request"))
        if case.get("follow_up") is not None:
            lines += ["", "预定澄清补充（是否实际执行需核对观察）：", ""] + input_lines(case["follow_up"])
        lines += [f"- 预定动作：{text(case['action'])}；预定标题编辑：{text(case.get('edit_title') or '无')}", "", "### 真实运行观察", ""]
        if actual is None:
            lines += ["未运行：没有此目标的独立观察，不展示推测的主题、任务或自动结果。"]
        else:
            state = "已到完成阶段" if actual.get("stage") == "done" else "未完成／待核对"
            lines += [f"- 运行状态：{state}；阶段：{text(actual.get('stage'))}；自动结果：{text(actual.get('outcome'))}",
                      f"- 实际脚本动作：{text(actual.get('action'))}（不代表人类接受）"]
            checks = actual.get("checks")
            if isinstance(checks, dict) and checks:
                lines += [f"- 自动检查 {text(CHECKS.get(key, key))}：{'通过' if value is True else '失败' if value is False else '未知／未记录'}"
                          for key, value in checks.items()]
            else:
                lines.append("- 自动检查：未知／未记录")
            if actual.get("error"):
                lines.append(f"- 错误／待核对原因：{text(actual['error'])}")
            if isinstance(actual.get("request"), dict):
                lines += ["", "观察中保存的生成输入：", ""] + input_lines(actual["request"])
            lines += ["", "真实生成草稿：", ""] + draft_lines(actual.get("generated_draft"))
            saved = actual.get("saved_plan")
            if isinstance(saved, dict):
                lines += ["", f"保存后重新读取的标题：{text(saved.get('title'))}"]
            lines += ["", "指标（未知不记为零）：", ""] + metric_lines(actual)
        lines += ["", "### 人工评审（待填写）", "", "- 结论：未评审", "- 评审者：待填写（注明人类或 Agent）", "- 理由与所需修改：待填写", ""]
        for dimension, label in DIMENSIONS.items():
            lines += [f"- {label}：未评审；依据：待填写。准则：{text(case['review_rubric'][dimension])}"]
        lines.append("")
    return "\n".join(lines)


def write_packet(input_path, output_path):
    source, target = private_path(input_path), private_path(output_path)
    if source == target or target.suffix.lower() != ".md":
        raise ValueError("output must be a separate Markdown file")
    observation = json.loads(source.read_text(encoding="utf-8"))
    packet = render_packet(observation, load_catalog())
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".review-", dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(packet)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    print(write_packet(args.input, args.out))


if __name__ == "__main__":
    main()
