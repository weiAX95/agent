"""Run the fixed learning goals against an isolated API; keep observations private."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from api.plan_drafts import PlanDraft, PlanDraftRequest

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "evals/plans/dataset.json"
DIMENSIONS = ("goal_fit", "time_feasibility", "task_specificity", "deliverable", "done_criteria")
DECISIONS = {"unreviewed", "accepted", "needs_revision", "rejected", "insufficient"}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_dataset(path=DATASET):
    path = Path(path)
    data = json.loads(path.read_text())
    if data.get("schema_version") != 1 or data.get("fixture_source") != "fictional":
        raise ValueError("expected fictional plan dataset v1")
    cases = data.get("cases", [])
    if len(cases) != 20 or {c.get("case_id") for c in cases} != {f"PL-{i:02}" for i in range(1, 21)}:
        raise ValueError("expected 20 unique PL-01..PL-20 cases")
    for case in cases:
        if not isinstance(case.get("title"), str) or not case["title"].strip() or case.get("action") not in {"confirm", "cancel"}:
            raise ValueError("invalid case title/action")
        request = PlanDraftRequest.model_validate(case["request"])
        complete = bool(request.goal.strip()) and request.weeks is not None and request.hours_per_week is not None
        follow_up = case.get("follow_up")
        if not complete and not follow_up:
            raise ValueError("missing constraints need a follow_up")
        if follow_up is not None and (not isinstance(follow_up, dict) or complete):
            raise ValueError("follow_up must belong to an incomplete request")
        final = PlanDraftRequest.model_validate({**case["request"], **(follow_up or {})})
        if not final.goal.strip() or final.weeks is None or final.hours_per_week is None:
            raise ValueError("follow_up must supply all required constraints")
        if case.get("edit_title") is not None and not 2 <= len(case["edit_title"].strip()) <= 120:
            raise ValueError("invalid planned title edit")
        if not isinstance(case.get("tags"), list) or not case["tags"] or not all(isinstance(tag, str) and tag.strip() for tag in case["tags"]):
            raise ValueError("missing case tags")
        rubric = case.get("review_rubric", {})
        if set(rubric) != set(DIMENSIONS) or not all(isinstance(x, str) and x.strip() for x in rubric.values()):
            raise ValueError("incomplete review rubric")
    if len({c["title"] for c in cases}) != 20 or len({
        PlanDraftRequest.model_validate({**c["request"], **(c.get("follow_up") or {})}).goal.strip()
        for c in cases
    }) != 20:
        raise ValueError("goals must be distinct")
    if sum(c["action"] == "cancel" for c in cases) != 4 or sum(bool(c.get("follow_up")) for c in cases) != 4:
        raise ValueError("expected four cancel controls and four clarification cases")
    if sum(bool(c.get("edit_title")) and c["action"] == "confirm" for c in cases) != 4:
        raise ValueError("expected four confirmed title edits")
    return {"cases": cases, "dataset_sha256": digest(path)}


def private_path(path):
    path = Path(path).resolve()
    if not path.is_relative_to((ROOT / "output").resolve()):
        raise ValueError("raw output must remain under ignored output/")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def write(path, value):
    path = private_path(path)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temp.chmod(0o600)
    temp.replace(path)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        raise urllib.error.HTTPError(request.full_url, code, "redirect refused", headers, response)


class ApiClient:
    def __init__(self, base_url, access_token, timeout=90):
        url = urllib.parse.urlsplit(base_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("invalid API base URL")
        if url.scheme != "https" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("bearer token requires HTTPS outside localhost")
        if not access_token:
            raise ValueError("EVAL_ACCESS_TOKEN is required")
        self.base_url, self.token, self.timeout = base_url.rstrip("/"), access_token, timeout
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method, path, body=None):
        request = urllib.request.Request(self.base_url + path,
            data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token},
            method=method)
        try:
            response = self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            payload = json.loads(response.read().decode())
            return {"status": response.status, "headers": {k.lower(): v for k, v in response.headers.items()}, "data": payload}


def checked(response, statuses=(200,)):
    if response["status"] not in statuses:
        raise ValueError(f"HTTP {response['status']}")
    return response["data"]


def saved_plans(client):
    return checked(client.request("GET", "/api/plan-drafts/saved?limit=50"))["data"]["items"]


def project_plan(plan):
    return {"title": plan["title"], "summary": plan["summary"], "topics": [{
        "title": topic["title"], "tasks": [{k: task[k] for k in ("title", "deliverable", "done_criteria")}
                                            for task in topic["tasks"]]} for topic in plan["topics"]]}


def validate_metrics(metrics, run_id, successful=False):
    if not isinstance(metrics, dict) or metrics.get("run_id") != run_id or metrics.get("run_kind") != "plan_draft":
        raise ValueError("metrics identity/kind mismatch")
    if metrics.get("status") not in {"created", "running", "succeeded", "failed", "cancelled", "timed_out"}:
        raise ValueError("invalid metrics run status")
    count_fields = ("call_count", "usage_known_call_count", "unknown_usage_call_count",
                    "known_input_tokens", "known_output_tokens", "priced_call_count", "unknown_cost_call_count")
    if any(type(metrics.get(key)) is not int or metrics[key] < 0 for key in count_fields):
        raise ValueError("invalid metrics counters")
    calls = metrics["call_count"]
    if metrics["usage_known_call_count"] + metrics["unknown_usage_call_count"] != calls or metrics["priced_call_count"] + metrics["unknown_cost_call_count"] != calls:
        raise ValueError("inconsistent metrics coverage")
    for field in ("input_tokens", "output_tokens"):
        expected = metrics["known_" + field] if not metrics["unknown_usage_call_count"] else None
        if metrics.get(field) != expected:
            raise ValueError("unknown usage cannot become a token total")
    if not isinstance(metrics.get("costs_by_currency"), dict):
        raise ValueError("invalid cost summary")
    for currency, amount in metrics["costs_by_currency"].items():
        if not isinstance(currency, str) or not isinstance(amount, str):
            raise ValueError("costs require currency and decimal strings")
        try:
            value = Decimal(amount)
        except ArithmeticError as error:
            raise ValueError("invalid cost amount") from error
        if not value.is_finite() or value < 0:
            raise ValueError("invalid cost amount")
    for field in ("models", "price_version_ids"):
        if not isinstance(metrics.get(field), list) or not all(isinstance(item, str) and item for item in metrics[field]):
            raise ValueError("invalid model/price identities")
    if successful and (metrics["status"] != "succeeded" or calls < 1 or not metrics["models"]):
        raise ValueError("successful generation requires a succeeded physical model call")
    return metrics


def recover_confirmation(client, body):
    response = client.request("GET", f"/api/plan-drafts/confirmations/{body['confirmation_id']}")
    if response["status"] == 200:
        return {"plan": checked(response)["data"]["plan"], "recovered_from_receipt": True}
    checked(response, (404,))
    return checked(client.request("POST", "/api/plan-drafts/confirm", body), (200, 201))["data"]


def run_case(client, case, observation=None, checkpoint=None):
    """Checkpoint before side effects; an uncertain generation is never sent twice."""
    started = time.perf_counter()
    observed = observation if observation is not None else {
                "case_id": case["case_id"], "action": case["action"], "outcome": "pending", "stage": "new", "checks": {},
                "generations": [], "first_token_ms": None, "first_token_reason": "non_streaming",
                "confirmation_ms": None, "read_ms": None, "total_ms": 0}
    if observed["stage"] == "done":
        return observed

    def save():
        if checkpoint is not None:
            checkpoint(observed)

    if observed["stage"] in {"generating", "generation_unknown"}:
        observed.update(stage="generation_unknown", outcome="unknown",
                        error="Generation response uncertain; inspect the original run before proceeding.")
        save()
        return observed
    checks = observed["checks"]
    try:
        if observed["stage"] == "new":
            observed["before_plan_ids"] = [p["id"] for p in saved_plans(client)]
            observed["request"] = dict(case["request"])
            observed["stage"] = "ready_to_generate"
            save()
        before = set(observed["before_plan_ids"])
        request = observed["request"]
        while observed["stage"] in {"ready_to_generate", "generation_received"}:
            if observed["stage"] == "ready_to_generate":
                generation = {"http_status": None, "duration_ms": None, "run_id": None, "metrics": None,
                              "model_expected": bool(request.get("goal", "").strip()) and request.get("weeks") is not None and request.get("hours_per_week") is not None}
                observed["generations"].append(generation)
                observed["stage"] = "generating"
                save()
                tick = time.perf_counter()
                try:
                    response = client.request("POST", "/api/plan-drafts", request)
                except (OSError, ValueError):
                    observed.update(stage="generation_unknown", outcome="unknown")
                    raise
                finally:
                    generation["duration_ms"] = round((time.perf_counter()-tick)*1000, 2)
                generation.update(http_status=response["status"], run_id=response["headers"].get("x-run-id"),
                                  response=response["data"])
                observed["stage"] = "generation_received"
                save()
            generation = observed["generations"][-1]
            if generation["run_id"] and generation["metrics"] is None:
                metrics_response = client.request("GET", f"/api/runs/{generation['run_id']}/metrics")
                generation["metrics"] = validate_metrics(checked(metrics_response)["data"], generation["run_id"])
                save()
            payload = checked({"status": generation["http_status"], "data": generation["response"]})
            if payload.get("status") == "needs_clarification":
                checks["clarification_has_questions"] = bool(payload.get("questions"))
                checks["clarification_has_no_run"] = generation["run_id"] is None
                if len(observed["generations"]) != 1 or not case.get("follow_up"):
                    raise ValueError("unexpected clarification")
                request.update(case["follow_up"])
                observed["stage"] = "ready_to_generate"
                save()
                continue
            if payload.get("status") != "draft":
                raise ValueError("missing generated draft")
            draft = PlanDraft.model_validate(payload["draft"]).model_dump(mode="json")
            observed["generated_draft"] = draft
            observed["stage"] = "draft_ready"
            checks["expected_clarification"] = not case.get("follow_up") or len(observed["generations"]) == 2
            checks["draft_valid"] = True
            checks["generation_metered"] = False
            if generation["run_id"] and generation["metrics"] is not None:
                validate_metrics(generation["metrics"], generation["run_id"], successful=True)
                checks["generation_metered"] = True
            save()
        draft = json.loads(json.dumps(observed["generated_draft"]))
        if observed["stage"] == "draft_ready":
            checks["preview_did_not_save"] = {p["id"] for p in saved_plans(client)} == before
            if case["action"] == "cancel":
                checks["cancel_did_not_save"] = {p["id"] for p in saved_plans(client)} == before
            else:
                if case.get("edit_title"):
                    draft["title"] = case["edit_title"]
                observed["confirmation_body"] = {
                    "confirmation_id": str(uuid.uuid4()), "expected_weeks": request["weeks"], "draft": draft,
                }
                observed["stage"] = "confirming"
                save()
                tick = time.perf_counter()
                try:
                    confirmed = checked(client.request("POST", "/api/plan-drafts/confirm", observed["confirmation_body"]), (201,))["data"]
                except (OSError, ValueError):
                    confirmed = recover_confirmation(client, observed["confirmation_body"])
                observed["confirmation_ms"] = round((time.perf_counter()-tick)*1000, 2)
                observed["confirmation_result"] = confirmed
                observed["stage"] = "confirmed"
                save()
        if observed["stage"] == "confirming":
            observed["confirmation_result"] = recover_confirmation(client, observed["confirmation_body"])
            observed["stage"] = "confirmed"
            save()
        if observed["stage"] == "confirmed":
            body = observed["confirmation_body"]
            draft = body["draft"]
            confirmed = observed["confirmation_result"]
            plan = confirmed["plan"]
            checks["first_confirmation_new"] = (plan["confirmation_id"] == body["confirmation_id"] and plan["id"] not in before)
            replay = checked(client.request("POST", "/api/plan-drafts/confirm", body))["data"]
            checks["idempotent_confirmation"] = replay["replayed"] is True and replay["plan"]["id"] == plan["id"] and project_plan(replay["plan"]) == draft
            tick = time.perf_counter()
            receipt = checked(client.request("GET", f"/api/plan-drafts/confirmations/{body['confirmation_id']}"))["data"]["plan"]
            current = saved_plans(client)
            observed["read_ms"] = round((time.perf_counter()-tick)*1000, 2)
            selected = next((p for p in current if p["id"] == plan["id"]), None)
            checks["exactly_one_saved"] = {p["id"] for p in current} == before | {plan["id"]}
            checks["saved_fields_match"] = (selected is not None and project_plan(selected) == draft
                and project_plan(receipt) == draft and selected["expected_weeks"] == request["weeks"])
            checks["initial_task_states"] = selected is not None and all(
                task["status"] == "todo" for topic in selected["topics"] for task in topic["tasks"])
            observed["saved_plan"] = selected
        observed["outcome"] = "pass" if checks and all(checks.values()) else "fail"
        observed["stage"] = "done"
        observed.pop("error", None)
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        observed["error"] = type(error).__name__ + ": " + str(error)[:240]
        if observed["stage"] in {"generating", "generation_unknown"}:
            observed.update(stage="generation_unknown", outcome="unknown")
        elif isinstance(error, OSError) or observed["stage"] in {"confirming", "confirmed"}:
            observed["outcome"] = "unknown"
        else:
            observed.update(stage="done", outcome="fail")
    observed["total_ms"] = round(observed.get("total_ms", 0) + (time.perf_counter()-started)*1000, 2)
    save()
    return observed


def version():
    try:
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip())
    except (OSError, subprocess.SubprocessError):
        revision, dirty = "unknown", True
    return {"runner_revision": revision, "runner_dirty": dirty,
            "plan_generator_sha256": digest(ROOT / "src/agent/plan_draft.py")}


def run(catalog, client, output, server_revision, environment, resume=False):
    output = private_path(output)
    owner = checked(client.request("GET", "/api/auth/me"))["id"]
    current_version = version()
    binding = {"owner_id": owner, "dataset_sha256": catalog["dataset_sha256"],
               "server_revision": server_revision, "environment": environment,
               "api_base_url": getattr(client, "base_url", "test"),
               "plan_generator_sha256": current_version["plan_generator_sha256"]}
    if resume:
        result = json.loads(output.read_text())
        if result.get("schema_version") != 1 or any(result.get(key) != value for key, value in binding.items()):
            raise ValueError("resume owner/dataset/server/prompt/environment binding differs")
        prefix = result.get("cases", [])
        if len(prefix) > 20 or any(
            not isinstance(prior, dict) or prior.get("case_id") != case["case_id"] or prior.get("action") != case["action"]
            for prior, case in zip(prefix, catalog["cases"])
        ):
            raise ValueError("invalid resume case sequence")
    else:
        if output.exists():
            raise ValueError("output already exists; use --resume or a new output path")
        if saved_plans(client):
            raise ValueError("use a fresh isolated account with no saved plans")
        result = {"schema_version": 1, "run_id": str(uuid.uuid4()), "created_at": datetime.now(UTC).isoformat(),
                  **current_version, **binding, "cases": [], "complete": False}
        write(output, result)
    for index, case in enumerate(catalog["cases"]):
        prior = result["cases"][index] if index < len(result["cases"]) else None
        if prior is not None and prior.get("stage") == "done":
            continue
        if prior is None:
            result["cases"].append(None)

        def checkpoint(observation):
            result["cases"][index] = observation
            write(output, result)

        observation = run_case(client, case, observation=prior, checkpoint=checkpoint)
        print(f"{case['case_id']}: {observation['outcome']}", flush=True)
        if observation["stage"] != "done":
            break
    result["complete"] = len(result["cases"]) == 20 and all(c["stage"] == "done" for c in result["cases"])
    write(output, result)
    return result


def review_template(observation):
    return {"run_id": observation["run_id"], "dataset_sha256": observation["dataset_sha256"],
            "cases": [{"case_id": c["case_id"], "decision": "unreviewed", "reviewer_kind": "unassigned",
                       "reviewer": "", "reason": "", "dimensions": {key: "unreviewed" for key in DIMENSIONS}}
                      for c in observation["cases"]]}


def percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values)*p)-1)] if values else None


def validate_complete_cases(value):
    cases = value.get("cases", [])
    if value.get("schema_version") != 1 or value.get("complete") is not True or len(cases) != 20:
        raise ValueError("requires a complete 20-case run/report")
    if {c.get("case_id") for c in cases} != {f"PL-{i:02}" for i in range(1, 21)}:
        raise ValueError("expected 20 unique PL-01..PL-20 cases")
    if Counter(c.get("action") for c in cases) != {"confirm": 16, "cancel": 4} or any(c.get("outcome") not in {"pass", "fail"} for c in cases):
        raise ValueError("invalid action/outcome coverage")


def report(observation, reviews=None):
    validate_complete_cases(observation)
    for case in observation["cases"]:
        if case.get("stage") != "done" or (case["outcome"] == "pass" and (
            not case.get("checks") or not all(value is True for value in case["checks"].values())
        )):
            raise ValueError("case result is incomplete or contradicts its checks")
    reviews = reviews or review_template(observation)
    if (reviews.get("run_id"), reviews.get("dataset_sha256")) != (observation["run_id"], observation["dataset_sha256"]):
        raise ValueError("reviews belong to another run/dataset")
    by_id = {r["case_id"]: r for r in reviews["cases"]}
    if len(by_id) != len(reviews["cases"]) or set(by_id) != {c["case_id"] for c in observation["cases"]}:
        raise ValueError("review case IDs differ")
    human = Counter()
    for review in by_id.values():
        if review.get("decision") not in DECISIONS or review.get("reviewer_kind") not in {"human", "agent", "unassigned"}:
            raise ValueError("invalid review decision/reviewer kind")
        if set(review.get("dimensions", {})) != set(DIMENSIONS) or any(
            x not in {"pass", "fail", "insufficient", "unreviewed"} for x in review["dimensions"].values()
        ):
            raise ValueError("invalid review dimensions")
        if review["decision"] != "unreviewed" and any(not isinstance(review.get(key), str) or not review[key].strip() for key in ("reviewer", "reason")):
            raise ValueError("review conclusion requires attribution and reason")
        if review["decision"] == "accepted" and any(value != "pass" for value in review["dimensions"].values()):
            raise ValueError("accepted review requires all dimensions to pass")
        if review["decision"] in {"accepted", "needs_revision", "rejected"} and "unreviewed" in review["dimensions"].values():
            raise ValueError("completed quality review requires assessed dimensions")
        if review["reviewer_kind"] == "human" and review["decision"] != "unreviewed":
            human[review["decision"]] += 1
    cases = observation["cases"]
    metrics = [g["metrics"] for c in cases for g in c["generations"] if g["metrics"] is not None]
    run_ids = [g["run_id"] for c in cases for g in c["generations"] if g.get("run_id")]
    if len(run_ids) != len(set(run_ids)):
        raise ValueError("model runs cannot be counted twice across generations")
    for case in cases:
        for generation in case["generations"]:
            if generation["metrics"] is not None:
                validate_metrics(generation["metrics"], generation["run_id"])
    costs = {}
    for m in metrics:
        for currency, amount in m["costs_by_currency"].items():
            costs[currency] = costs.get(currency, Decimal(0)) + Decimal(amount)
    confirm = [c for c in cases if c["action"] == "confirm"]
    successes = sum(c["outcome"] == "pass" for c in confirm)
    expected_generations = [g for c in cases for g in c["generations"] if g.get("model_expected")]
    missing_ids = sum(not g.get("run_id") for g in expected_generations)
    missing_metrics = sum(g.get("metrics") is None for g in expected_generations)
    quality_complete = human["accepted"] + human["needs_revision"] + human["rejected"] == 20
    return {"schema_version": 1, "complete": True, "run_id": observation["run_id"], "dataset_sha256": observation["dataset_sha256"],
        "server_revision": observation["server_revision"], "environment": observation["environment"],
        "plan_generator_sha256": observation["plan_generator_sha256"],
        "models": sorted({model for m in metrics for model in m["models"]}),
        "technical": {"confirm_attempts": len(confirm), "confirm_passed": successes,
                      "confirm_completion_rate": successes / len(confirm) if confirm else None,
                      "cancel_attempts": len(cases)-len(confirm), "cancel_passed": sum(c["outcome"] == "pass" for c in cases if c["action"] == "cancel"),
                      "failed_case_ids": [c["case_id"] for c in cases if c["outcome"] != "pass"]},
        "human_review": {"decisions": dict(human), "accepted_of_all_20": human["accepted"]/20 if quality_complete else None,
                         "unreviewed_count": sum(r["reviewer_kind"] != "human" or r["decision"] == "unreviewed" for r in by_id.values())},
        "timing": {"first_token_ms": None, "first_token_reason": "non_streaming", "method": "nearest_rank",
                   **{name: {"n": len(values), "p50_ms": percentile(values, .5), "p95_ms": percentile(values, .95)}
                      for name in ("total_ms", "generation_ms", "confirmation_ms", "read_ms")
                      for values in [[g["duration_ms"] for g in expected_generations if g["duration_ms"] is not None] if name == "generation_ms" else [c[name] for c in cases if c[name] is not None]]}},
        "usage": {"known_call_count": sum(m["call_count"] for m in metrics),
                  "call_count": sum(m["call_count"] for m in metrics) if not missing_metrics and not missing_ids else None,
                  "known_input_tokens": sum(m["known_input_tokens"] for m in metrics),
                  "known_output_tokens": sum(m["known_output_tokens"] for m in metrics),
                  "unknown_usage_call_count": sum(m["unknown_usage_call_count"] for m in metrics),
                  "priced_call_count": sum(m["priced_call_count"] for m in metrics),
                  "unknown_cost_call_count": sum(m["unknown_cost_call_count"] for m in metrics),
                  "expected_model_generations": len(expected_generations), "missing_run_ids": missing_ids,
                  "missing_run_metrics": missing_metrics, "cost_coverage_complete": missing_ids == 0 and missing_metrics == 0 and all(m["unknown_cost_call_count"] == 0 for m in metrics),
                  "known_costs_by_currency": {k: str(v) for k,v in costs.items()}},
        "cases": [{"case_id": c["case_id"], "outcome": c["outcome"], "action": c["action"],
                   "review_decision": by_id[c["case_id"]]["decision"], "reviewer_kind": by_id[c["case_id"]]["reviewer_kind"]} for c in cases],
        "quality_baseline": quality_complete}


def compare(baseline, current):
    for summary in (baseline, current):
        validate_complete_cases(summary)
        if any(not isinstance(summary.get(key), dict) for key in ("technical", "human_review", "timing", "usage")) or not isinstance(summary.get("models"), list):
            raise ValueError("comparison requires plan evaluation reports")
        if any(not isinstance(summary.get(key), str) or not summary[key].strip() for key in ("run_id", "dataset_sha256", "server_revision", "environment", "plan_generator_sha256")):
            raise ValueError("comparison requires run/dataset/version identities")
    if baseline["dataset_sha256"] != current["dataset_sha256"]:
        raise ValueError("different datasets cannot be compared")
    if baseline["run_id"] == current["run_id"]:
        raise ValueError("comparison needs two independent runs")
    if {c["case_id"] for c in baseline["cases"]} != {c["case_id"] for c in current["cases"]}:
        raise ValueError("different cases cannot be compared")
    old = {c["case_id"]: c for c in baseline["cases"]}
    return {"dataset_sha256": current["dataset_sha256"], "baseline_run": baseline["run_id"], "current_run": current["run_id"],
            "baseline_revision": baseline["server_revision"], "current_revision": current["server_revision"],
            "version_comparison": any(baseline[key] != current[key] for key in ("server_revision", "plan_generator_sha256", "models")),
            "quality_comparison": bool(baseline.get("quality_baseline") and current.get("quality_baseline")),
            "baseline_models": baseline["models"], "current_models": current["models"],
            "baseline_environment": baseline["environment"], "current_environment": current["environment"],
            "regressed": [c["case_id"] for c in current["cases"] if old[c["case_id"]]["outcome"] == "pass" and c["outcome"] != "pass"],
            "baseline": {k: baseline[k] for k in ("technical", "human_review", "timing", "usage")},
            "current": {k: current[k] for k in ("technical", "human_review", "timing", "usage")}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["validate", "run", "review-template", "report", "compare"])
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--base-url", default="http://127.0.0.1:8001")
    parser.add_argument("--server-revision")
    parser.add_argument("--environment", default="isolated")
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--resume", action="store_true", help="resume the same --out without repeating generation")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.command == "validate":
        data = load_dataset(args.dataset)
        print(json.dumps({"cases": len(data["cases"]), "dataset_sha256": data["dataset_sha256"]}))
        return
    if args.out is None:
        parser.error("--out is required under output/")
    private_path(args.out)
    if args.command == "run":
        if not args.server_revision:
            parser.error("--server-revision is required")
        run(load_dataset(args.dataset), ApiClient(args.base_url, os.environ.get("EVAL_ACCESS_TOKEN"), args.timeout),
            args.out, args.server_revision, args.environment, resume=args.resume)
        return
    if args.input is None:
        parser.error("--input is required")
    observation = json.loads(args.input.read_text())
    if args.command == "review-template":
        value = review_template(observation)
    elif args.command == "report":
        value = report(observation, json.loads(args.reviews.read_text()) if args.reviews else None)
    else:
        if args.baseline is None:
            parser.error("--baseline is required")
        value = compare(json.loads(args.baseline.read_text()), observation)
    write(args.out, value)


if __name__ == "__main__":
    main()
