"""Identical workloads against the actual pre-change snapshot and new policy."""

from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

source = Path(sys.argv[1]).resolve()
helper_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(source))
sys.path.append(str(helper_root))
import s08_context_compact as context_module
spec = importlib.util.spec_from_file_location("shared_compaction_fixtures", helper_root / "context_eval.py")
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
budget_spec = importlib.util.spec_from_file_location("shared_budget_measurement", helper_root / "context_budget.py")
budget_module = importlib.util.module_from_spec(budget_spec)
sys.modules[budget_spec.name] = budget_module
budget_spec.loader.exec_module(budget_module)
rows = []
for case in ("faithful", "omitted_constraint", *(["pinned"] if "--include-pin-control" in sys.argv[2:] else [])):
    context = context_module.ContextManager()
    if case == "pinned":
        context.pins = [fixtures.CONSTRAINT]
    history = fixtures.history_fixture(100)
    context.index(history)
    old_ref = context.ref_ids[3]
    calls = []
    def summarize(prompt):
        calls.append(prompt)
        return fixtures.summary_reply(prompt, context_module.SUMMARY_FIELDS, omit_constraint=case != "faithful")
    with redirect_stdout(StringIO()):
        request = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
    page = context.read_source(old_ref, section="lines", start_line=1, end_line=1)
    rows.append({"case": case, "request_chars": context_module.request_size(request, []),
                 "evaluation_role": "manual_pin_control" if case == "pinned" else "unpinned_primary",
                 "estimated_input_tokens": budget_module.estimate_request(request, []),
                 "summary_calls": len(calls), "constraint_preserved": fixtures.CONSTRAINT in context_module.dump(request),
                 "exact_constraint_text_present": fixtures.CONSTRAINT in context_module.dump(request),
                 "assessment_scope": "fixed_fixture_contract_not_model_quality",
                 "original_evidence_readable": fixtures.EVIDENCE in page.get("content", ""),
                 "policy": "token_window" if getattr(context, "max_chars", None) is None else "legacy_characters"})
print(json.dumps({"records": rows, "source_hashes": {file.name: sha256(file.read_bytes()).hexdigest() for file in sorted(source.glob("*.py"))}}))
