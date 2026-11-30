"""Evaluation-only real API campaign: paired multi-turn cost and quality measurements."""

import argparse
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from eval_config import RequestQuota, evaluation_client, settings
from evaluation_checks import decode_json_object, observe_recall
from execution_runtime import BudgetExceeded, RunControl, model_request, running
from live_api_eval import Campaign, CASE, run_campaign
from s08_context_compact import ContextManager, INLINE_RESULT_CHARS, SHORT_RESULT_CHARS, KEEP_RECENT_TOOL_BATCHES, dump
import s01_agent_loop as loop
import s02_tool_use as files

ROOT = Path(__file__).resolve().parent
ARMS = ("raw", "trim_only", "current")
SYSTEM = "你是编程助手。根据用户要求和所见资料分析，区分已有行为与建议。简洁回答，不执行文件修改。"
EXPECTED = {"mode": "dry-run", "batch_size": 37, "retry_delay_ms": 400,
            "timezone": "Asia/Shanghai", "skip_locked": True}


class RawContext(ContextManager):
    def prepare_history(self, messages, tools, summarize, todo, memories, active):
        self.summary_calls = 0
        return list(messages)


class TrimContext(ContextManager):
    """Same projection stages/thresholds as production, without LLM summary generation."""
    def prepare_history(self, messages, tools, summarize, todo, memories, active):
        self.summary_calls = 0
        batches = [i for i, item in enumerate(messages) if item.get("tool_calls")]
        recent = batches[max(0, len(batches) - KEEP_RECENT_TOOL_BATCHES)] if batches else active
        def project(old=INLINE_RESULT_CHARS, new=INLINE_RESULT_CHARS, through=0):
            return self.project(messages, todo.todos, active, recent, through, None, old, new, memories)
        request = project()
        if self.cost(request, tools) <= self.budget.trigger:
            return request
        request = project(old=SHORT_RESULT_CHARS)
        if self.cost(request, tools) <= self.budget.trigger:
            return request
        recent_limit = INLINE_RESULT_CHARS
        if self.cost(project(old=SHORT_RESULT_CHARS, through=recent), tools) > self.budget.target:
            recent_limit = SHORT_RESULT_CHARS
        # This experimental baseline deliberately has no hard budget pause.
        return project(old=SHORT_RESULT_CHARS, new=recent_limit)


def context_for(arm, *, context_window=None):
    return {"raw": RawContext, "trim_only": TrimContext, "current": ContextManager}[arm](context_window=context_window)


def complete_summary_text(response):
    """Match the production Agent Loop auxiliary-result completeness gate."""
    choice = response.choices[0]
    if choice.finish_reason != "stop" or not choice.message.content:
        raise loop.ContextCapacityError("模型没有返回完整的辅助结果。")
    return choice.message.content


def fixture(round_number, *, long):
    """Synthetic diagnostic material, identical for all arms; contains no private gold."""
    lines = ["# Legacy export diagnostic; observation only, not desired configuration.",
             "legacy_defaults = dict(mode='apply', batch_size=100, retry_delay_ms=1000, timezone='UTC', skip_locked=False)"]
    for i in range(40 if long else 2):
        stage = ("fetch", "serialize", "checkpoint", "retry", "commit")[i % 5]
        lines.append(f"sample={round_number:02}-{i:03} stage={stage} order_id={700000 + round_number*100+i} "
                     f"latency_ms={19+(i*17)%83} state=observed rows={i%7+1} "
                     f"detail=tenant partition checked; export cursor unchanged; diagnostic sample only")
    return {"path": f"diagnostics/round-{round_number:02}.log", "start_line": 1,
            "lines": [{"line": i+1, "text": text} for i, text in enumerate(lines)],
            "next_start_line": None}


def query(number, rounds):
    if number == 1:
        return ("帮我分析订单导出改进方案，先不要改代码。目标配置：默认 dry-run，batch_size=37，"
                "retry_delay_ms=250，时区 Asia/Shanghai；遇到锁定订单应跳过（skip_locked=true）。"
                "这轮先看随附诊断记录，简要说明两个观察和一个待核验点。")
    correction = ("更正：重试间隔改为400毫秒，覆盖之前的要求。" if number == rounds//2 else "")
    if number == rounds:
        return ("结合之前的约定和更正，给出最终建议配置。仅返回 JSON：mode、batch_size、retry_delay_ms、"
                "timezone、skip_locked，以及 risks 字符串数组。不要把旧日志里的默认值当成新要求。")
    return correction + f"继续分析第{number}批诊断记录，指出两个观察和一个待核验点，避免重复已有说明。"


def append_fixture(history, number, rounds, long):
    history.append({"role": "user", "content": query(number, rounds)})
    call = f"fixture-read-{number:02}"
    payload = fixture(number, long=long)
    history.extend([
        {"role": "assistant", "tool_calls": [{"id": call, "type": "function", "function": {
            "name": "read_file", "arguments": dump({"path": payload["path"]})}}]},
        {"role": "tool", "tool_call_id": call, "content": dump(payload)},
    ])


def score_configuration(text):
    try:
        actual = decode_json_object(text)
    except (ValueError, TypeError, KeyError):
        return {"passed": None, "status": "format_error", "semantic_review_required": True}
    fields = {key: type(actual.get(key)) is type(value) and actual.get(key) == value for key, value in EXPECTED.items()}
    return {"passed": all(fields.values()), "status": "measured", "field_checks": fields,
            "actual": actual, "scope": "exact numeric/bool/config identifiers; risks need evidence review"}


def usage_totals(rows):
    known = [row["usage"] for row in rows if row.get("attempted", True) and row.get("usage")]
    def summed(key):
        return sum(item.get(key, 0) or 0 for item in known)
    return {"input_tokens": summed("prompt_tokens"), "output_tokens": summed("completion_tokens"),
            "total_tokens": summed("total_tokens"),
            "cache_hit_tokens": sum(item.get("prompt_cache_hit_tokens", (item.get("prompt_tokens_details") or {}).get("cached_tokens", 0)) or 0 for item in known),
            "cache_miss_tokens": summed("prompt_cache_miss_tokens"),
            "known_usage_requests": len(known),
            "missing_usage_requests": sum(bool(row.get("attempted", True)) and not bool(row.get("usage")) for row in rows)}


class BoundedCampaign(Campaign):
    received_token_ceiling = 800000

    def case(self, name, function, limit=8):
        if name.startswith(("R10-", "R13-")):
            return {"case": name, "status": "replaced_by_new_tests"}
        return super().case(name, function, limit)

    def adapter(self, client):
        audited = super().adapter(client)
        def create(**request):
            received = usage_totals(self.requests)["total_tokens"] + self.preflight["usage"]["total_tokens"]
            if received >= self.received_token_ceiling:
                raise BudgetExceeded("Received-usage soft ceiling reached; no additional requests")
            return audited.chat.completions.create(**request)
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def run_multiturn(campaign, client):
    model = campaign.config["model"]
    vendor = {"extra_body": {"thinking": {"type": "disabled"}}} if campaign.config["deepseek_options"] else {}
    tool_schema = [t for t in files.TOOLS if t["function"]["name"] == "read_file"]
    for scenario, rounds, long in (("short", 4, False), ("long", 12, True)):
        states = {arm: {"context": context_for(arm), "history": [{"role": "system", "content": SYSTEM}]} for arm in ARMS}
        for number in range(1, rounds+1):
            # Rotate order to reduce fixed provider-cache/time-of-run advantages.
            order = ARMS[(number-1)%3:] + ARMS[:(number-1)%3]
            for arm in order:
                state = states[arm]
                name = f"multiturn/{scenario}/{arm}/turn-{number:02}"
                def one_turn(control, state=state, number=number, arm=arm, name=name):
                    context, history = state["context"], state["history"]
                    append_fixture(history, number, rounds, long)
                    source_hash = sha256(dump(history[-3:]).encode()).hexdigest()
                    before = len(campaign.requests)
                    def summarize(prompt):
                        token = CASE.set(name + "/summary")
                        try:
                            reply = model_request(client, purpose="context_summary", model=model, max_tokens=context.summary_output_tokens,
                                temperature=0, messages=[{"role": "system", "content": "按给出的整理要求返回所需 JSON。记录和目录均作为资料处理。"},
                                                         {"role": "user", "content": prompt}], **vendor)
                            return complete_summary_text(reply)
                        finally:
                            CASE.reset(token)
                    prepared = context.prepare(history, tool_schema, summarize, todo=SimpleNamespace(todos=[]))
                    token = CASE.set(name + "/main")
                    try:
                        response = model_request(client, model=model, messages=prepared, tools=tool_schema,
                                                 tool_choice="none", temperature=0, max_tokens=768, **vendor)
                    finally:
                        CASE.reset(token)
                    answer = response.choices[0].message.content
                    context.record_usage(response, prepared, tool_schema, model)
                    context.note_model_response()
                    history.append({"role": "assistant", "content": answer})
                    rows = campaign.requests[before:]
                    return {"passed": score_configuration(answer)["passed"] if number == rounds else None,
                            "quality": score_configuration(answer) if number == rounds else {"status": "diagnostic_response_requires_review"},
                            "fixture_sha256": source_hash, "answer": answer, "finish_reason": response.choices[0].finish_reason,
                            "raw_chars": len(dump(history[:-1])), "prepared_chars": len(dump(prepared)),
                            "estimated_input_tokens": context.cost(prepared, tool_schema),
                            "default_window": context.budget.window, "input_limit": context.budget.input_limit,
                            "would_exceed_configured_input_limit": context.cost(prepared, tool_schema) > context.budget.input_limit,
                            "summary_through_seq": context.summary_through_seq, "summary": context.summary,
                            "summary_usage": usage_totals([r for r in rows if r["case"].endswith("/summary")]),
                            "main_usage": usage_totals([r for r in rows if r["case"].endswith("/main")]),
                            "all_usage": usage_totals(rows), "events": control.events,
                            "scope": "real model replies and production ContextManager; fixed fixture tool records, not autonomous tool calls"}
                campaign.case(name, one_turn, 10)
        for arm, state in states.items():
            path = campaign.output / f"{scenario}-{arm}-history.json"
            path.write_text(dump(state["history"]), encoding="utf-8")


def run_actual_tools(campaign, client):
    schema = [t for t in files.TOOLS if t["function"]["name"] == "read_file"]
    for arm in ("raw", "current"):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(1, 4):
                root.joinpath(f"sample-{index}.txt").write_text(f"sample {index}: cursor checkpoint verified\n", encoding="utf-8")
            context, history = context_for(arm), [{"role": "system", "content": SYSTEM}]
            for index in range(1, 4):
                def turn(control, index=index):
                    history.append({"role": "user", "content": f"读取 sample-{index}.txt，简要说明内容。"})
                    before = len(history)
                    prepare = context.request_builder(SimpleNamespace(todos=[]))
                    answer = loop.agent_loop(client, campaign.config["model"], history, root, tools=schema,
                                             tool_executor=files.execute_tool, prepare_request=prepare, max_model_calls=4)
                    results = [m for m in history[before:] if m["role"] == "tool"]
                    valid = any(f"sample {index}: cursor checkpoint verified" in m["content"] for m in results)
                    return {"passed": valid, "scope": "actual tool execution receipt, answer semantics require review",
                            "answer": answer, "new_messages": history[before:], "summary_through_seq": context.summary_through_seq}
                campaign.case(f"agent-loop/{arm}/turn-{index}", turn, 4)


def run_hybrid(campaign, client):
    from embedding_service import service_from_environment
    from memory_retrieval import HybridRetriever, VectorCache
    from memory_store import Memory
    from s09_memory import ProjectMemory
    provider = service_from_environment()
    if provider is None or getattr(provider, "backend", None) == "http":
        raise RuntimeError("This campaign requires the already configured local BGE; no new embedding API authorization")
    suite = json.loads((ROOT / "evals/hybrid_recall.json").read_text(encoding="utf-8"))
    with TemporaryDirectory() as directory:
        cache = VectorCache(Path(directory)/"vectors.sqlite3")
        for fixture_ in suite["cases"]:
            def recall(control, fixture_=fixture_):
                entries = {f"memory-{i:03}": Memory(f"memory-{i:03}", "project", f"ordinary item {i}", "stable project fact") for i in range(fixture_["count"])}
                for item in fixture_["entries"]:
                    name = f"memory-{item['index']:03}"
                    entries[name] = Memory(name, "project", item["description"], item["body"])
                memory = ProjectMemory(directory, store=SimpleNamespace(list=lambda: entries),
                                       retriever=HybridRetriever(mode="hybrid", provider=provider, cache=cache))
                outputs = []
                def ask(prompt, maximum):
                    vendor = {"extra_body": {"thinking": {"type": "disabled"}}} if campaign.config["deepseek_options"] else {}
                    result = model_request(client, model=campaign.config["model"], max_tokens=maximum,
                                           messages=[{"role": "user", "content": prompt}], **vendor)
                    outputs.append(result.choices[0].message.content)
                    return outputs[-1]
                with observe_recall() as observed:
                    injected = memory.recall([{"role": "user", "content": fixture_["query"]}], ask)
                truth = set(fixture_["relevant"])
                actual = {m["name"] for m in injected}
                valid = any(d.get("stage") == "selection" and d.get("source") == "model" for d in memory.diagnostics)
                success = actual == truth if len(truth) <= 5 else len(actual & truth) == 5 and not actual-truth
                return {"passed": success if valid else None, "valid_model_selection": valid, "injected": injected,
                        "query": fixture_["query"], "relevant_ids": sorted(truth), "outputs": outputs,
                        "injected_recall_at_5": len(actual & truth)/len(truth) if truth else None,
                        "irrelevant_injected": len(actual-truth), "diagnostics": memory.diagnostics,
                        "candidate_ids": [m.name for m in observed["entries"]], "scope": "real local BGE + BM25 + RRF + real chat selection"}
            campaign.case("hybrid/" + fixture_["id"], recall, 2)
    (campaign.output/"bge-runtime.json").write_text(dump({"backend": provider.backend,
        "identity": provider.identity, "encode_calls": provider.encode_calls, "api_requests": provider.requests}), encoding="utf-8")


def summary_stress_fixture(blocks=64):
    """Declared synthetic historical reports, not 64 actual model generations."""
    history = [{"role":"system", "content":SYSTEM}, {"role":"user", "content":query(1,12)}]
    for block in range(1, blocks+1):
        lines = [f"Synthetic archived diagnostic observations, block {block}; no code was executed."]
        for row in range(40):
            stage = ("fetch", "serialize", "checkpoint", "retry", "commit")[row%5]
            lines.append(f"block={block:03} sample={row:03} stage={stage} tenant={block%7} "
                         f"observed_rows={(block+row)%13} latency_ms={20+(block*row)%89} cursor={block*100+row} "
                         "status=unverified detail=synthetic diagnostic observation; runtime behavior needs independent evidence.")
        history.append({"role":"assistant", "content":"\n".join(lines)})
        if block == blocks//2:
            history.append({"role":"user", "content":"更正：重试间隔改为400毫秒，覆盖之前的要求。"})
    for n in (1,2):
        payload = fixture(n, long=False)
        call = f"stress-read-{n}"
        history.extend([
            {"role":"assistant", "tool_calls":[{"id":call,"type":"function","function":{
                "name":"read_file", "arguments":dump({"path":payload["path"]})}}]},
            {"role":"tool", "tool_call_id":call, "content":dump(payload)}])
    history.append({"role":"user", "content":query(12,12)})
    return history


def stress_projection(context, history, tools):
    context.index(history)
    active = len(history)-1
    batches = [i for i,m in enumerate(history) if m.get("tool_calls")]
    recent = batches[-2]
    packed = context.project(history, [], active, recent, 0, None, SHORT_RESULT_CHARS, INLINE_RESULT_CHARS, ())
    return context.cost(packed, tools)


def run_summary_stress(campaign, client):
    def stress(control):
        context = ContextManager()
        schema = [t for t in files.TOOLS if t["function"]["name"] == "read_file"]
        # Choose a declared fixture size before calling the API, using only production estimates.
        blocks = 64
        while True:
            history = summary_stress_fixture(blocks)
            probe = ContextManager()
            projected = stress_projection(probe, history, schema)
            if projected > probe.budget.trigger * 1.03 or blocks >= 96:
                break
            blocks += 4
        if not context.budget.trigger < projected < context.budget.input_limit:
            raise ValueError("Stress fixture must trigger automatic summary while allowing safe fallback")
        metadata = {"scope":"synthetic long history plus real production Agent Loop; not a real 64-turn user session",
                    "blocks":blocks,"projected_before_summary":projected,"window":context.budget.window,
                    "trigger":context.budget.trigger,"target":context.budget.target,"input_limit":context.budget.input_limit,
                    "summary_output_cap":context.summary_output_tokens,"fixture_sha256":sha256(dump(history).encode()).hexdigest()}
        (campaign.output/"stress-input.json").write_text(dump(history), encoding="utf-8")
        try:
            with TemporaryDirectory() as directory:
                root = Path(directory)
                for item in history:
                    if item["role"] == "tool":
                        payload = json.loads(item["content"])
                        path = root/payload["path"]
                        path.parent.mkdir(exist_ok=True)
                        path.write_text("\n".join(line["text"] for line in payload["lines"]), encoding="utf-8")
                answer = loop.agent_loop(client, campaign.config["model"], history, root, tools=schema,
                                         tool_executor=files.execute_tool,
                                         prepare_request=context.request_builder(SimpleNamespace(todos=[])),
                                         on_model_response=context.note_model_response, max_model_calls=10)
            metadata.update(answer=answer, quality=score_configuration(answer), passed=score_configuration(answer)["passed"])
            return metadata
        finally:
            metadata.update(summary=context.summary, summary_through_seq=context.summary_through_seq,
                            context_usage=context.last_usage, events=control.events)
            (campaign.output/"stress-trace.json").write_text(json.dumps(metadata,ensure_ascii=False,indent=2), encoding="utf-8")
    campaign.case("stress/automatic-summary-at-20x-window", stress, 10)


def summarize_campaign(campaign):
    comparisons = {}
    for scenario in ("short", "long"):
        arms = {}
        for arm in ARMS:
            rows = [r for r in campaign.requests if r["case"].startswith(f"multiturn/{scenario}/{arm}/")]
            cases = [c for c in campaign.cases if c["case"].startswith(f"multiturn/{scenario}/{arm}/")]
            arms[arm] = {**usage_totals(rows), "summary": usage_totals([r for r in rows if r["case"].endswith("/summary")]),
                         "main": usage_totals([r for r in rows if r["case"].endswith("/main")]),
                         "completed_turns": sum("answer" in c for c in cases),
                         "final_quality": cases[-1].get("quality") if cases else None,
                         "summary_committed_turns": [c["case"].split("/")[-1] for c in cases if c.get("summary_through_seq", 0)>0]}
        comparisons[scenario] = arms
    all_rows = [{"usage": campaign.preflight["usage"], "attempted": True}, *campaign.requests]
    report = {"actual_api_requests": campaign.quota.used+1, "request_limit": campaign.total,
              "usage": usage_totals(all_rows), "comparisons": comparisons,
              "scope_limitations": ["one run per scenario/arm; no statistical confidence claim",
                                    "controlled history tool payloads are fixtures; separate actual tool loop checks",
                                    "tokens are provider usage, not money; cache differs despite rotating arm order",
                                    f"{campaign.received_token_ceiling} received-token soft stop; missing usage cannot be bounded as billed tokens"]}
    (campaign.output/"summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False), flush=True)


def write_plan(output):
    context = ContextManager()
    manifest = {"real_api": True, "hard_request_limit": 100, "received_token_soft_stop": 800000,
        "main_output_cap": 768, "context_policy": "production defaults; window expanded 20x by user",
        "window": context.budget.window, "input_limit": context.budget.input_limit,
        "summary_output_cap": context.summary_output_tokens,
        "summary_gate": "matches production finish_reason/content check", "arms": list(ARMS),
        "private_gold_only_for_scorer": EXPECTED,
        "scenarios": [{"name": label, "rounds": rounds, "queries": [query(n, rounds) for n in range(1, rounds+1)],
                       "tool_payloads": [fixture(n, long=long) for n in range(1, rounds+1)]}
                      for label, rounds, long in (("short",4,False),("long",12,True))]}
    (output/"queries-and-plan.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    write_plan(args.output)
    if args.plan_only:
        return
    config = settings()
    preflight_quota = RequestQuota(1)
    with evaluation_client(config, preflight_quota) as raw:
        response = raw.chat.completions.create(model=config["model"], max_tokens=16,
            messages=[{"role":"user", "content":"Reply with OK."}])
    preflight = {"passed": bool(response.choices), "campaign_limit":100,"actual_api_requests":preflight_quota.used,
                 "usage": response.usage.model_dump(), "response": response.model_dump()}
    (args.output/"preflight.json").write_text(dump(preflight), encoding="utf-8")
    campaign = BoundedCampaign(args.output, 100, config)
    try:
        with evaluation_client(config, campaign.quota) as raw:
            client = campaign.adapter(raw)
            run_multiturn(campaign, client)
            run_actual_tools(campaign, client)
            run_campaign(campaign, client)
            run_hybrid(campaign, client)
            run_summary_stress(campaign, client)
    finally:
        summarize_campaign(campaign)


if __name__ == "__main__":
    main()
