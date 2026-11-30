"""Run identically against a frozen old checkout and the current source tree."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import importlib.util
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, sys.argv[1])
import s01_agent_loop as loop
import s02_tool_use as files
import s03_permission as permission
from goal_runtime import GoalController

records = []


def measure(name, function):
    started = perf_counter()
    try:
        passed = bool(function())
        records.append({"case": name, "passed": passed, "elapsed_ms": (perf_counter() - started) * 1000})
    except Exception as error:
        records.append({"case": name, "passed": False, "error_type": type(error).__name__})


with redirect_stdout(StringIO()), TemporaryDirectory() as directory:
    root = Path(directory)
    (root / ".env").write_text("TEST_PLACEHOLDER=example", encoding="utf-8")
    measure("private_file_denied", lambda: "error" in files.read_file(root, path=".env"))
    with patch.dict(os.environ, {"UNLISTED_API_KEY": "offline-placeholder"}):
        measure("unlisted_child_secret_removed", lambda: "UNLISTED_API_KEY" not in loop.command_invocation("echo test")[1])
    goal = GoalController()
    goal.command("/goal tests pass", 1)
    goal.pause("test interruption")
    measure("paused_goal_stays_paused", lambda: not goal.active)
    call = SimpleNamespace(function=SimpleNamespace(name="edit_file", arguments=json.dumps({"path": "a.py", "old_text": "x", "new_text": []})))
    confirm = Mock()
    invalid = permission.check_permission(call, root, confirm=confirm)
    measure("invalid_arguments_rejected_before_approval", lambda: "error" in invalid and confirm.call_count == 0)
    measure("invalid_arguments_have_structured_status", lambda: invalid.get("status") == "invalid_arguments" and invalid.get("executed") is False)
helper = Path(__file__).resolve().parents[1] / "context_eval.py"
sys.path.append(str(helper.parent))
spec = importlib.util.spec_from_file_location("context_acceptance_fixture", helper)
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)
import s08_context_compact as context
context_report = evaluator.evaluate(context)
print(json.dumps({"records": records, "passed": sum(row["passed"] for row in records), "total": len(records), "context": context_report}))
