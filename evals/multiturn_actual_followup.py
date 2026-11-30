"""Bounded actual Agent Loop long-history follow-up within the parent 100-call ceiling."""
import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eval_config import evaluation_client, settings
from execution_runtime import BudgetExceeded
from live_api_eval import Campaign
from multiturn_api_eval import usage_totals
from s08_context_compact import ContextManager
import s01_agent_loop as loop
import s02_tool_use as files


def main(parent):
    original = json.loads((parent/"summary.json").read_text(encoding="utf-8"))
    remaining = 100-original["actual_api_requests"]
    if remaining != 4:
        raise ValueError("This follow-up requires the preserved 96-attempt parent")
    output = parent/"actual-long-followup"
    output.mkdir(exist_ok=False)
    preflight = {"passed":True,"campaign_limit":remaining,"actual_api_requests":0,
                 "inherited_provider_preflight":"../preflight.json", "scope":"No new preflight request; shares parent authorization"}
    (output/"preflight.json").write_text(json.dumps(preflight),encoding="utf-8")
    config = settings()
    campaign = Campaign(output,remaining,config)
    with evaluation_client(config,campaign.quota) as raw:
        audited = campaign.adapter(raw)
        def create(**request):
            if original["usage"]["total_tokens"]+usage_totals(campaign.requests)["total_tokens"] >= 400000:
                raise BudgetExceeded("Shared received-token ceiling reached")
            return audited.chat.completions.create(**request)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        def turn(control):
            history=json.loads((parent/"long-current-history.json").read_text(encoding="utf-8"))
            users=[i for i,m in enumerate(history) if m["role"]=="user"]
            history=history[:users[5]+3]
            context=ContextManager()
            schema=[t for t in files.TOOLS if t["function"]["name"]=="read_file"]
            result={"scope":"Actual agent_loop.request_json completeness check; same round-6 prefix from controlled current arm; read_file schema only"}
            try:
                with TemporaryDirectory() as directory:
                    root=Path(directory)
                    for item in history:
                        if item["role"]=="tool":
                            value=json.loads(item["content"])
                            path=root/value["path"]
                            path.parent.mkdir(exist_ok=True)
                            path.write_text("\n".join(line["text"] for line in value["lines"]),encoding="utf-8")
                    result["answer"]=loop.agent_loop(client,config["model"],history,root,tools=schema,
                        tool_executor=files.execute_tool,prepare_request=context.request_builder(SimpleNamespace(todos=[])),max_model_calls=4)
                result["passed"]=bool(result["answer"])
            finally:
                result.update(events=control.events,summary=context.summary,summary_through_seq=context.summary_through_seq,
                              history=history,context_usage=context.last_usage)
                (output/"trace.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
            return result
        campaign.case("agent-loop/long-default-policy-turn-06",turn,4)
    followup=usage_totals(campaign.requests)
    complete={"parent_api_requests":original["actual_api_requests"],"followup_api_requests":campaign.quota.used,
              "actual_api_requests":original["actual_api_requests"]+campaign.quota.used,
              "hard_request_limit":100,"received_token_soft_stop":400000,
              "known_total_tokens":original["usage"]["total_tokens"]+followup["total_tokens"],
              "followup_usage":followup,"parent_usage":original["usage"],
              "missing_usage_requests":original["usage"]["missing_usage_requests"]+followup["missing_usage_requests"]}
    (parent/"complete-summary.json").write_text(json.dumps(complete,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(complete),flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("parent",type=Path)
    main(parser.parse_args().parent)
