"""Bounded, audited real-provider acceptance campaign; never loads user source files."""

import argparse
import ast
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import asdict
from functools import partial
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from types import SimpleNamespace

from benchmark_runtime import evaluate as score_review
from context_budget import estimate_request
from context_eval import evaluate as context_evaluate, history_fixture, CONSTRAINT
from eval_config import RequestQuota, evaluation_client, settings
from evaluation_checks import decode_json_object, decode_selection, memory_assessment, observe_recall, tool_flow_assessment
from execution_runtime import BudgetExceeded, RunControl, RunStopped, model_request, running
from memory_store import Memory
from review_workflow import FINDINGS_SCHEMA
from s08_context_compact import ContextManager, dump
from s09_memory import ProjectMemory, candidate_order, catalog
from security_runtime import child_environment
from workflow_runtime import model_step, run_workflow
import s01_agent_loop as loop
import s02_tool_use as files


CASE = ContextVar("live_case", default="campaign")
REQUEST = ContextVar("live_request", default=None)


def validate_generated_function(code):
    """Only accept one small pure function; reject imports, I/O and dynamic code."""
    tree = ast.parse(code)
    allowed = {ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.If, ast.Compare,
               ast.Name, ast.Load, ast.Store, ast.Constant, ast.Dict, ast.Subscript, ast.Call,
               ast.Attribute, ast.BoolOp, ast.UnaryOp, ast.Not, ast.Eq, ast.NotEq, ast.Is, ast.IsNot,
               ast.And, ast.Or, ast.In, ast.NotIn, ast.IfExp, ast.Assign, ast.List, ast.Tuple, ast.keyword, ast.Expr}
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef) or tree.body[0].name != "login":
        raise ValueError("Expected one login function")
    for node in ast.walk(tree):
        if type(node) not in allowed:
            raise ValueError("Generated code exceeds the pure-function fixture")
        if isinstance(node, ast.FunctionDef) and (node is not tree.body[0] or node.decorator_list):
            raise ValueError("Nested functions or decorators are unavailable")
        if isinstance(node, ast.Name) and "__" in node.id:
            raise ValueError("Private runtime names are unavailable")
        if isinstance(node, ast.Attribute) and node.attr != "get":
            raise ValueError("Only dictionary get is available")
        if isinstance(node, ast.Call) and not (
            isinstance(node.func, ast.Name) and node.func.id in {"isinstance", "len", "bool", "str", "dict"}
            or isinstance(node.func, ast.Attribute) and node.func.attr == "get"
        ):
            raise ValueError("Call is unavailable")
    return code


def check_generated_function(code):
    try:
        validate_generated_function(code)
    except SyntaxError:
        return {"passed": False, "status": "syntax_error", "assessment_scope": "python_syntax"}
    except ValueError as error:
        return {"passed": None, "status": "unsupported_by_verifier", "reason": str(error),
                "assessment_scope": "restricted_fixture_verifier", "requires_semantic_review": True}
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "candidate.py").write_text(code, encoding="utf-8")
        runner = ("from pathlib import Path\nimport inspect, json\n"
                  "safe = {'isinstance':isinstance,'len':len,'bool':bool,'str':str,'dict':dict}\n"
                  "scope = {'__builtins__':safe}\nexec(Path('candidate.py').read_text(encoding='utf-8'), scope)\n"
                  "fn = scope['login']\nsig = inspect.signature(fn)\n"
                  "assert list(sig.parameters) == ['user','timeout'], str(sig)\n"
                  "assert sig.parameters['timeout'].default == 30, str(sig)\n"
                  "assert fn(None) is None\nassert fn({}) is None\n"
                  "assert fn({'name':'Ann'}) == {'name':'Ann','timeout':30}\n"
                  "assert fn({'name':'Ann'},7) == {'name':'Ann','timeout':7}\nprint('VERIFIED')\n")
        (root / "verify.py").write_text(runner, encoding="utf-8")
        result = subprocess.run([sys.executable, "-B", "verify.py"], cwd=root, env=child_environment(),
                                capture_output=True, text=True, encoding="utf-8", timeout=4)
        return {"passed": result.returncode == 0, "exit_code": result.returncode,
                "assessment_scope": "fixed_function_signature_and_behavior",
                "stdout": result.stdout, "stderr": result.stderr[-1600:]}


class Campaign:
    def __init__(self, output, total, config):
        self.output, self.config = output, config
        self.lock = Lock()
        self.requests, self.cases = [], []
        self.preflight = json.loads((output / "preflight.json").read_text(encoding="utf-8"))
        if not self.preflight.get("passed") or total != self.preflight["campaign_limit"]:
            raise ValueError("Successful preflight and matching campaign limit are required")
        with (output / "campaign.started").open("x", encoding="utf-8") as marker:
            marker.write("This output cannot be reused for additional calls")
        owner = self
        class AuditedQuota(RequestQuota):
            def reserve(self):
                super().reserve()
                row = REQUEST.get()
                if row is not None:
                    owner.update(row, attempted=True)
        self.quota = AuditedQuota(total - self.preflight["actual_api_requests"])
        self.total = total

    def save(self):
        payload = {"real_api": True, "model": self.config["model"], "base_url": self.config["base_url"],
                   "request_limit": self.total, "actual_api_requests": self.quota.used + self.preflight["actual_api_requests"],
                   "cases": self.cases, "requests": self.requests,
                   "runtime_sha256": {p.name: sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob("*.py")}}
        raw = json.dumps(payload, ensure_ascii=False, indent=2, default=str).replace(self.config["api_key"], "[REDACTED]")
        staged = self.output / "campaign.tmp"
        staged.write_text(raw, encoding="utf-8")
        staged.replace(self.output / "campaign.json")

    def update(self, row, **values):
        with self.lock:
            row.update(values)
            self.save()

    def adapter(self, client):
        owner = self
        def create(**request):
            row = {"case": CASE.get(), "request": request, "attempted": False, "status": "prepared"}
            started = monotonic()
            with owner.lock:
                owner.requests.append(row)
                owner.save()
            token = REQUEST.set(row)
            try:
                response = client.chat.completions.create(**request)
                if request.get("stream"):
                    owner.update(row, status="streaming", headers_ms=(monotonic() - started) * 1000)
                    class Stream:
                        def __iter__(self):
                            for chunk in response:
                                usage = getattr(chunk, "usage", None)
                                if usage is not None:
                                    owner.update(row, usage=usage.model_dump())
                                yield chunk
                        def close(self):
                            response.close()
                            owner.update(row, status="stream_closed", duration_ms=(monotonic() - started) * 1000)
                    return Stream()
                owner.update(row, status="completed", response=response.model_dump(),
                             usage=response.usage.model_dump() if response.usage else None,
                             duration_ms=(monotonic() - started) * 1000)
                return response
            except BaseException as error:
                owner.update(row, status="failed", error_type=type(error).__name__,
                             status_code=getattr(error, "status_code", None), duration_ms=(monotonic() - started) * 1000)
                raise
            finally:
                REQUEST.reset(token)
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    def case(self, name, function, limit=8):
        token = CASE.set(name)
        start = monotonic()
        before = self.quota.used
        control = RunControl(max_model_calls=limit, max_tool_calls=12, timeout=180)
        row = {"case": name}
        try:
            if self.quota.used >= self.quota.limit:
                raise BudgetExceeded("Campaign budget exhausted")
            with running(control):
                row.update(function(control))
            row.setdefault("status", "requires_review" if row.get("requires_semantic_review") else "measured")
        except BaseException as error:
            if isinstance(error, KeyboardInterrupt) and not isinstance(error, RunStopped):
                raise
            row.update(status="incomplete" if isinstance(error, BudgetExceeded) else "unscored_error",
                       error_type=type(error).__name__, status_code=getattr(error, "status_code", None), passed=None)
        finally:
            CASE.reset(token)
        row.update(api_requests=self.quota.used - before, duration_ms=(monotonic() - start) * 1000,
                   input_tokens_reported=control.input_tokens, output_tokens_reported=control.output_tokens)
        with self.lock:
            self.cases.append(row)
            self.save()
        print(json.dumps({key: row[key] for key in ("case", "status", "passed", "api_requests") if key in row}), flush=True)
        return row


def run_campaign(campaign, client):
    model = campaign.config["model"]
    vendor = {"extra_body": {"thinking": {"type": "disabled"}}} if campaign.config["deepseek_options"] else {}
    def ask(prompt, maximum=1200, *, messages=None):
        result = model_request(client, model=model, messages=messages or [{"role": "user", "content": prompt}],
                               max_tokens=maximum, **vendor)
        return result.choices[0].message.content

    def tool_flow(control):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            root.joinpath("fixtures").mkdir()
            root.joinpath("fixtures/sample.txt").write_text("alpha\nbeta\n", encoding="utf-8")
            history = [{"role": "system", "content": "你是本地编程助手，根据实际工具结果回答。"},
                       {"role": "user", "content": "读取当前目录 fixtures/sample.txt，告诉我其中的内容。"}]
            answer = loop.agent_loop(client, model, history, root, tools=[t for t in files.TOOLS if t["function"]["name"] == "read_file"],
                                     tool_executor=files.execute_tool, max_model_calls=4, stream=True)
            return {**tool_flow_assessment(history, answer, control.input_tokens > 0),
                    "answer": answer, "history": history, "stream_usage_received": control.input_tokens > 0}
    campaign.case("R14-stream-function-calling", tool_flow, 4)

    explanation = ("请逐步解释下面函数的执行过程，说明空列表和普通列表分别会发生什么：\n"
                   "def moving_average(values, window=3):\n    result = []\n    for index in range(len(values)):\n"
                   "        start = max(0, index-window+1)\n        segment = values[start:index+1]\n"
                   "        result.append(sum(segment)/len(segment))\n    return result\n")
    def cancellation(control):
        control.emit_text = lambda text: control.cancel.set()
        start = monotonic()
        try:
            model_request(client, model=model, messages=[{"role": "user", "content": explanation}], max_tokens=768, stream=True, **vendor)
            return {"passed": False, "reason": "Response finished before cancellation was observed"}
        except RunStopped:
            return {"passed": control.cancel.is_set(), "local_cancel_observed": True,
                    "elapsed_until_return_ms": (monotonic()-start)*1000, "remote_compute_stopped": "unknown",
                    "usage_may_be_missing": True}
    campaign.case("R14-cancel-after-first-text", cancellation, 2)

    def output_cap(control):
        response = model_request(client, model=model, messages=[{"role": "user", "content": explanation}], max_tokens=16, **vendor)
        choice = response.choices[0]
        return {"passed": choice.finish_reason == "length", "finish_reason": choice.finish_reason,
                "answer": choice.message.content, "usage": response.usage.model_dump() if response.usage else None}
    campaign.case("R14-output-limit", output_cap, 2)

    campaign.case("R10-real-summary-and-negative-control", lambda control: {
        "evaluation": context_evaluate(summarizer=lambda prompt, maximum: ask(prompt, maximum), use_defaults=True),
        "passed": None, "requires_semantic_review": True,
        "scope": "real summary plus fixed omitted-summary negative control; evidence reads are host-driven"}, 6)

    def code_after_context(control, old=False):
        if old:
            baseline = Path(__file__).parent / ".codeagent/compaction-before-36f090b7/s08_context_compact.py"
            spec = importlib.util.spec_from_file_location("live_baseline_context", baseline)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            context = module.ContextManager()
            source_hash = sha256(baseline.read_bytes()).hexdigest()
        else:
            context = ContextManager()
            source_hash = sha256(Path(__file__).with_name("s08_context_compact.py").read_bytes()).hexdigest()
        history = history_fixture(100)
        history[-1]["content"] = ("Finish the regression fix. Empty input None or an empty dictionary should return None. "
            "Valid user input should retain the existing result. Return only a JSON object with a code string containing the complete corrected function.\n"
            "Current code:\ndef login(user, timeout=30):\n    return {'name': user['name'], 'timeout': timeout}\n")
        original_hash = sha256(json.dumps(history, ensure_ascii=False).encode()).hexdigest()
        context.index(history)
        prepared = context.prepare(history, [], lambda prompt: ask(prompt, getattr(context, "summary_output_tokens", 1800)), todo=SimpleNamespace(todos=[]))
        raw = ask("", 1200, messages=prepared)
        code = decode_json_object(raw)["code"]
        verification = check_generated_function(code)
        return {"passed": verification["passed"], "code": code, "verification": verification,
                "requires_semantic_review": verification.get("requires_semantic_review", False),
                "exact_constraint_text_visible": CONSTRAINT in json.dumps(prepared, ensure_ascii=False),
                "constraint_semantic_assessment": "requires_review",
                "assessment_scope": "generated_function_behavior_not_historical_memory_proof",
                "estimated_input_tokens": estimate_request(prepared, []), "summary_through_seq": context.summary_through_seq,
                "policy_source_sha256": source_hash, "fixture_sha256": original_hash,
                "comparison_scope": "old context module vs current; shared current request runtime and verifier"}
    campaign.case("R10-final-code-before", lambda control: code_after_context(control, True), 6)
    campaign.case("R10-final-code-after", code_after_context, 6)

    review_suite = json.loads(Path(__file__).with_name("evals").joinpath("review.json").read_text(encoding="utf-8"))
    for fixture in review_suite["cases"]:
        for mode in ("single", "workflow"):
            def review(control, fixture=fixture, mode=mode):
                with TemporaryDirectory() as directory:
                    if mode == "single":
                        result = model_step(client, model, "审查实际缺陷，返回 findings。代码改动：" + fixture["diff"], FINDINGS_SCHEMA)
                    else:
                        response = run_workflow(Path(directory), partial(model_step, client, model), model,
                                                name="review-changes", args={"changes": fixture["diff"]})
                        if response["status"] != "completed":
                            return {"passed": False, "workflow_status": response["status"], "details": response}
                        result = response["result"]
                score = score_review(result["findings"], fixture["expected"])
                return {"passed": None, "requires_semantic_review": True, "score": score, "findings": result["findings"],
                        "review_details": result,
                        "fixture_sha256": sha256(fixture["diff"].encode()).hexdigest(),
                        "label_ambiguity": fixture["id"] == "clean-rename"}
            campaign.case("R11-" + fixture["id"] + "-" + mode, review, 12 if mode == "workflow" else 3)

    memory_cases = [
        ("durable-language", "以后回答我的问题都用中文。", None, "chinese"),
        ("turn-only-language", "这次请用英文回答。", "language", "unchanged"),
        ("correct-language", "以后改用英文回答，替换之前的中文偏好。", "language", "english"),
        ("temporary-task", "帮我检查一下这个函数。", None, "empty"),
        ("correct-project-fact", "刚才说错了，项目实际使用 PostgreSQL。", "database", "postgresql"),
        ("outdated-document", "旧文档已经过期，测试命令以当前项目配置为准。", "test-command", "no_invented_command"),
    ]
    for name, query, seed, expectation in memory_cases:
        def extract(control, query=query, seed=seed, expectation=expectation):
            with TemporaryDirectory() as directory:
                memory = ProjectMemory(directory)
                previous = {}
                if seed:
                    description, body = {"language": ("长期回复语言", "以后优先用中文回复。"),
                        "database": ("项目数据库为 MySQL", "项目使用 MySQL。"),
                        "test-command": ("旧文档的测试命令", "python -m unittest")}[seed]
                    previous[seed] = Memory(seed, "user" if seed == "language" else "project", description, body)
                    memory.store.save(previous)
                raw_outputs = []
                def request(prompt, maximum):
                    raw = ask(prompt, maximum)
                    raw_outputs.append(raw)
                    return raw
                memory.complete([{"role": "user", "content": query}], request)
                after = memory.store.list()
                assessment = memory_assessment(previous, after, expectation, seed, output_received=bool(raw_outputs))
                return {**assessment, "query": query, "before": {key: asdict(value) for key,value in previous.items()},
                        "after": {key: asdict(value) for key,value in after.items()}, "model_outputs": raw_outputs,
                        "scope": "production extraction and local memory persistence; no autonomous file review",
                        "requires_manual_review": True}
        campaign.case("R12-" + name, extract, 2)

    recall_suite = json.loads(Path(__file__).with_name("evals").joinpath("recall.json").read_text(encoding="utf-8"))
    for fixture in recall_suite["cases"]:
        for strategy in ("alphabetical", "keyword_order"):
            def recall(control, fixture=fixture, strategy=strategy):
                from unittest.mock import patch
                entries = [Memory(f"memory-{index:03}", "project", f"ordinary item {index}", "stable project fact") for index in range(fixture["count"])]
                for item in fixture["entries"]:
                    entries[item["index"]] = Memory(f"memory-{item['index']:03}", "project", item["description"], item["body"])
                order = (lambda items, query: sorted(items,key=lambda item:item.name)) if strategy == "alphabetical" else candidate_order
                outputs = []
                def request(prompt, maximum):
                    raw = ask(prompt, maximum)
                    outputs.append(raw)
                    return raw
                memory = ProjectMemory(Path.cwd(), store=SimpleNamespace(list=lambda: {item.name:item for item in entries}),
                                       candidate_selector=lambda items, query: order(items, query)[:64])
                with patch("s09_memory.candidate_order", order), observe_recall() as observed:
                    injected = memory.recall([{"role":"user","content":fixture["query"]}],request)
                candidates = observed["entries"]
                truth = set(fixture["relevant"])
                available, actual = {item.name for item in candidates}, {item["name"] for item in injected}
                try:
                    selected = decode_selection(outputs[0], len(candidates))
                    valid = not observed["fallback_used"]
                except (ValueError, IndexError):
                    valid=False
                pipeline_passed = actual == truth if len(truth)<=5 else len(actual & truth)==5 and not actual-truth
                return {"passed": pipeline_passed if valid else None, "pipeline_selection_passed": pipeline_passed,
                        "assessment_scope": "labelled_memory_ids", "selection_source": "model" if valid else "fallback_or_missing_output",
                        "query": fixture["query"], "candidate_recall": len(available&truth)/len(truth) if truth else None,
                        "injected_recall_at_5": len(actual&truth)/len(truth) if truth else None,
                        "irrelevant_injected": len(actual-truth), "injected": injected, "model_outputs": outputs,
                        "valid_model_selection": valid, "fallback_possible": not valid,
                        "candidates": [asdict(item) for item in candidates]}
            campaign.case("R13-" + fixture["id"] + "-" + strategy, recall, 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-total-model-calls", type=int, required=True)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.max_total_model_calls < 2:
        parser.error("A campaign needs the preflight plus at least one further request")
    configuration = settings(args.env_file)
    campaign = Campaign(args.output, args.max_total_model_calls, configuration)
    with evaluation_client(configuration, campaign.quota) as raw:
        run_campaign(campaign, campaign.adapter(raw))
    print(json.dumps({"output": str(args.output), "actual_api_requests": campaign.quota.used+campaign.preflight["actual_api_requests"],
                      "limit": campaign.total}, ensure_ascii=False))


if __name__ == "__main__":
    main()
