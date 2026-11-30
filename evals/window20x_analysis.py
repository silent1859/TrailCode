"""Offline accounting, contract audit and recovery capability control for the 20x campaign."""
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from multiturn_api_eval import usage_totals
from evals.compaction_live_comparison import load_before,recovery_control
import s08_context_compact as current


def analyze(parent):
    records=json.loads((parent/"campaign.json").read_text(encoding="utf-8"))
    initial=json.loads((parent/"mechanism-comparison/campaign.json").read_text(encoding="utf-8"))
    corrected=json.loads((parent/"mechanism-comparison/correction-followup/campaign.json").read_text(encoding="utf-8"))
    complete=json.loads((parent/"complete-summary-with-correction.json").read_text(encoding="utf-8"))
    preflight=json.loads((parent/"preflight.json").read_text(encoding="utf-8"))
    rows=[{"case":"preflight","usage":preflight["usage"],"attempted":True},
          *records["requests"],*initial["requests"],*corrected["requests"]]
    usage=usage_totals(rows)
    assert usage["total_tokens"]==complete["known_total_tokens"]==759280
    assert usage["missing_usage_requests"]==complete["missing_usage_requests"]==2
    assert sum(r.get("attempted",True) for r in rows)==complete["actual_api_requests"]==96
    result={"scope":"offline report validation and contract audit; no API calls", "usage":usage,
            "actual_api_requests":96,"per_turn":[],"summary_contract_errors":[],"component":[],"code_change_scope":{}}
    for scenario,rounds in (("short",4),("long",12)):
        sums={a:0 for a in ("raw","trim_only","current")}
        fixed=[]
        for arm in sums:
            history=json.loads((parent/f"{scenario}-{arm}-history.json").read_text(encoding="utf-8"))
            fixed.append([m for m in history if m["role"] in {"user","tool"} or m.get("tool_calls")])
        assert fixed[0]==fixed[1]==fixed[2]
        for n in range(1,rounds+1):
            row={"scenario":scenario,"turn":n}
            for arm in sums:
                prefix=f"multiturn/{scenario}/{arm}/turn-{n:02}/"
                tokens=usage_totals([r for r in records["requests"] if r["case"].startswith(prefix)])
                sums[arm]+=tokens["total_tokens"]
                row[arm]={**tokens,"cumulative":sums[arm]}
            result["per_turn"].append(row)
    all_summary=[]
    for group in (records,initial,corrected):
        for r in group["requests"]:
            is_summary=(r["case"].startswith("stress/") and r["request"]["max_tokens"]==30720) or group is not records
            if not is_summary: continue
            all_summary.append(r)
            choice=r["response"]["choices"][0]
            prompt=r["request"]["messages"][-1]["content"].split("\n上次摘要无效：",1)[0]
            source_rows=[json.loads(line) for line in prompt.split("\nrecords:\n",1)[1].splitlines()]
            allowed={x["ref_id"] for x in source_rows}
            errors=[]
            if choice["finish_reason"]=="length":
                errors.append({"kind":"truncated"})
            else:
                summary=json.loads(choice["message"]["content"])
                for field,items in summary.items():
                    for item in items:
                        refs=item.get("source_refs",[])
                        unknown=sorted(set(refs)-allowed)
                        if "source_refs" not in item:
                            errors.append({"kind":"missing_source_refs_key","field":field,"text":item["text"]})
                        if len(refs)>8:
                            errors.append({"kind":"too_many_refs","field":field,"count":len(refs),"text":item["text"]})
                        if unknown:
                            errors.append({"kind":"unknown_source_id","field":field,"unknown":unknown,"text":item["text"]})
            result["summary_contract_errors"].append({"case":r["case"],"cap":r["request"]["max_tokens"],
                "finish":choice["finish_reason"],"usage":r["usage"],"errors":errors})
    result["large_output_summaries"]={**usage_totals([r for r in all_summary if r["request"]["max_tokens"]==30720]),
                                      "requests":sum(r["request"]["max_tokens"]==30720 for r in all_summary),
                                      "truncated":sum(r["request"]["max_tokens"]==30720 and r["response"]["choices"][0]["finish_reason"]=="length" for r in all_summary)}
    for c in initial["cases"]+corrected["cases"]:
        result["component"].append({k:c.get(k) for k in ("case","summary_valid","validation_error","input_tokens_reported","output_tokens_reported")})
    hashes={c["source_record_hash"] for c in initial["cases"]}
    assert len(hashes)==1
    result["same_component_source_records"]=True
    plan=json.loads((parent/"mechanism-comparison/plan.json").read_text(encoding="utf-8"))
    context=current.ContextManager();context.index(plan["fixture"])
    before,_=load_before()
    result["recovery_control"]={"before":{"read_by_ref":hasattr(before.ContextManager(),"read_source"),
                                         "history_search":hasattr(before.ContextManager(),"search_history"),
                                         "append_omitted_item":hasattr(before.ContextManager(),"append_summary")},
                                "after":recovery_control(context,plan["fixture"],plan["covered_boundary"])}
    baseline=ROOT/".codeagent/window20x-before-20261129-2be74a"
    manifest=json.loads((baseline/"manifest.json").read_text(encoding="utf-8"))
    changed=[name for name,digest in manifest.items() if sha256((ROOT/name).read_bytes()).hexdigest()!=digest]
    result["code_change_scope"]={"changed_from_pre_window_snapshot":changed,
        "unchanged_since_api_campaign":all(sha256((ROOT/name).read_bytes()).hexdigest()==digest for name,digest in records["runtime_sha256"].items())}
    assert result["code_change_scope"]["unchanged_since_api_campaign"]
    assert {n for n in changed if n.endswith('.py') and not n.startswith('tests')}=={'context_budget.py','s08_context_compact.py','multiturn_api_eval.py'}
    return result


if __name__=="__main__":
    parent=Path(sys.argv[1]);result=analyze(parent)
    output=parent/"report-analysis.json"
    if output.exists():raise ValueError("Preserve earlier analysis")
    output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({k:result[k] for k in ('actual_api_requests','usage','large_output_summaries','recovery_control','code_change_scope')},ensure_ascii=False))
