import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from execution_runtime import BudgetExceeded
from live_api_eval import Campaign, check_generated_function, validate_generated_function


class LiveEvaluationHarnessTest(unittest.TestCase):
    def test_generated_function_is_verified_with_real_python(self):
        result = check_generated_function("def login(user, timeout=30):\n    if not user:\n        return None\n    return {'name':user['name'],'timeout':timeout}\n")
        self.assertTrue(result["passed"], result)

    def test_generated_code_cannot_import_or_call_runtime(self):
        for code in ("import os\ndef login(user, timeout=30):\n    return None\n",
                     "def login(user, timeout=30):\n    return __import__('os')\n",
                     "def login(user, timeout=30):\n    return user.__class__\n"):
            with self.subTest(code=code), self.assertRaises(ValueError):
                validate_generated_function(code)

    def test_global_budget_counts_failed_attempts_and_redacts_audit(self):
        with TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "preflight.json").write_text(json.dumps({"passed":True,"campaign_limit":2,"actual_api_requests":1}),encoding="utf-8")
            secret = "fixture-private-key"
            campaign = Campaign(output, 2, {"model":"offline","base_url":"https://example.invalid","api_key":secret})
            def create(**kwargs):
                campaign.quota.reserve()
                raise ConnectionError("offline injected failure")
            client = campaign.adapter(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
            with self.assertRaises(ConnectionError):
                client.chat.completions.create(messages=[{"role":"user","content":secret}])
            with self.assertRaises(BudgetExceeded):
                client.chat.completions.create(messages=[])
            report = json.loads((output / "campaign.json").read_text(encoding="utf-8"))
            self.assertEqual(report["actual_api_requests"], 2)
            self.assertEqual(sum(row["attempted"] for row in report["requests"]), 1)
            self.assertNotIn(secret, (output / "campaign.json").read_text(encoding="utf-8"))
