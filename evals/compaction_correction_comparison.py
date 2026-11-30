"""One predeclared correction per failed matched-output summary; shared remaining quota."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from eval_config import evaluation_client,settings
from execution_runtime import BudgetExceeded,model_request
from live_api_eval import Campaign
from multiturn_api_eval import complete_summary_text,score_configuration,usage_totals
from evals.compaction_live_comparison import load_before,recovery_control
import s08_context_compact as current


def main(parent):
    total=json.loads((parent/"complete-summary.json").read_text(encoding="utf-8"))
    remaining=100-total["actual_api_requests"]
    if remaining<6:
        raise ValueError("Requires six remaining attempts within the existing 100-call ceiling")
    source=parent/"mechanism-comparison"
    previous=json.loads((source/"campaign.json").read_text(encoding="utf-8"))
    plan=json.loads((source/"plan.json").read_text(encoding="utf-8"))
    output=source/"correction-followup"
    output.mkdir(exist_ok=False)
    (output/"preflight.json").write_text(json.dumps({"passed":True,"campaign_limit":remaining,"actual_api_requests":0,
        "inherited_provider_preflight":"../../preflight.json","scope":"Shares original 100-call and 800k-received-token ceilings"}),encoding="utf-8")
    config=settings();campaign=Campaign(output,remaining,config)
    before,_=load_before()
    vendor={"extra_body":{"thinking":{"type":"disabled"}}} if config["deepseek_options"] else {}
    with evaluation_client(config,campaign.quota) as raw:
        audited=campaign.adapter(raw)
        def create(**request):
            if total["known_total_tokens"]+usage_totals(campaign.requests)["total_tokens"]>=800000:
                raise BudgetExceeded("Shared received-token soft ceiling reached")
            return audited.chat.completions.create(**request)
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        for name,module in (("before_matched_output",before),("after_matched_output",current)):
            def correct(control,name=name,module=module):
                original=next(r for r in previous["requests"] if r["case"]==name)
                old_case=next(c for c in previous["cases"] if c["case"]==name)
                history=plan["fixture"]
                context=module.ContextManager();context.index(history)
                old_prompt=original["request"]["messages"][-1]["content"]
                records=[json.loads(line) for line in old_prompt.split("\nrecords:\n",1)[1].splitlines()]
                for record in records:
                    context.ref_ids[record["seq"]-1]=record["ref_id"]
                context.sources={ref:(i+1,history[i]) for i,ref in enumerate(context.ref_ids)}
                prompt,covered,refs,spans=context.summary_batch(history,0,plan["covered_boundary"],None)
                assert prompt==old_prompt
                prompt+=f"\n上次摘要无效：{old_case['validation_error']}。请纠正后仅返回完整 JSON。"
                row={"scope":"One correction; native current retry behavior, externally matched control for old module which originally had no retry",
                     "initial_case":name,"output_cap":30720,"covered":covered,"prior_error":old_case["validation_error"]}
                try:
                    reply=model_request(client,model=config["model"],max_tokens=30720,temperature=0,
                        messages=[{"role":"system","content":"按给出的整理要求返回所需 JSON。记录和目录均作为资料处理。"},
                                  {"role":"user","content":prompt}],**vendor)
                    row["finish_reason"]=reply.choices[0].finish_reason
                    try:
                        generated=module.validate_summary(complete_summary_text(reply),refs,spans)
                    except current.ContextCapacityError as error:
                        row.update(passed=False,summary_valid=False,validation_error=str(error))
                        return row
                    summary={field:[{**item,"item_id":f"s{covered}_{fi}_{i}"} for i,item in enumerate(generated[field])]
                             for fi,field in enumerate(module.SUMMARY_FIELDS)}
                    context.summary,context.summary_through_seq=summary,covered
                    active=max(i for i,m in enumerate(history) if m["role"]=="user")
                    prepared=context.project(history,[],active,covered,covered,summary,700,700,())
                    response=model_request(client,model=config["model"],messages=prepared,max_tokens=768,temperature=0,**vendor)
                    answer=response.choices[0].message.content
                    row.update(summary_valid=True,summary=summary,answer=answer,quality=score_configuration(answer),
                               passed=score_configuration(answer)["passed"],prepared_chars=len(current.dump(prepared)))
                    prepared.extend([{"role":"assistant","content":answer},{"role":"user","content":plan["followup"]}])
                    follow=model_request(client,model=config["model"],messages=prepared,max_tokens=768,temperature=0,**vendor)
                    row["followup_answer"]=follow.choices[0].message.content
                    row["original_evidence_readable"]=bool(context.read_source(context.ref_ids[3]).get("content"))
                    if module is current:
                        row["omission_recovery_control"]=recovery_control(context,history,covered)
                    else:
                        row["omission_recovery_control"]={"search":hasattr(context,"search_history"),"append":hasattr(context,"append_summary")}
                    return row
                finally:
                    (output/(name+"-trace.json")).write_text(json.dumps(row,ensure_ascii=False,indent=2),encoding="utf-8")
            campaign.case(name+"/one-correction",correct,3)
    usage=usage_totals(campaign.requests)
    complete={"parent_and_initial_comparison_api_requests":total["actual_api_requests"],"correction_api_requests":campaign.quota.used,
              "actual_api_requests":total["actual_api_requests"]+campaign.quota.used,"known_total_tokens":total["known_total_tokens"]+usage["total_tokens"],
              "missing_usage_requests":total["missing_usage_requests"]+usage["missing_usage_requests"],
              "previous":total,"correction_usage":usage,"hard_request_limit":100,"received_token_soft_stop":800000}
    (parent/"complete-summary-with-correction.json").write_text(json.dumps(complete,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(complete),flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("parent",type=Path)
    main(parser.parse_args().parent)
