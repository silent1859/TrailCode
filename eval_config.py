"""Evaluation-only provider settings and a shared ceiling on actual API attempts."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
from threading import Lock
from types import SimpleNamespace
from urllib.parse import urlsplit

from execution_runtime import BudgetExceeded


def settings(env_file=None):
    values = {}
    path = Path(env_file) if env_file else Path(__file__).with_name(".env")
    if path.exists():
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, separator, value = line.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
                raise ValueError(f"Invalid env file syntax at line {number}")
            value = value.strip()
            if value[:1] in {"'", '"'}:
                if len(value) < 2 or value[-1] != value[0]:
                    raise ValueError(f"Invalid env quoting at line {number}")
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].rstrip()
            values[key.strip()] = value
    values.update(os.environ)
    key_name = values.get("TRAILCODE_EVAL_API_KEY_ENV", "DEEPSEEK_API_KEY")
    key = values.get(key_name, "")
    model = values.get("TRAILCODE_EVAL_MODEL") or values.get("DEEPSEEK_MODEL", "deepseek-flash")
    base = values.get("TRAILCODE_EVAL_BASE_URL", "https://api.deepseek.com").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid evaluation base URL")
    if not key.strip():
        raise ValueError("Evaluation API key is not configured")
    options = values.get("TRAILCODE_EVAL_DEEPSEEK_OPTIONS", "on" if parsed.hostname.endswith("deepseek.com") else "off")
    if options not in {"on", "off"}:
        raise ValueError("TRAILCODE_EVAL_DEEPSEEK_OPTIONS must be on or off")
    return {"api_key": key, "model": model, "base_url": base, "deepseek_options": options == "on"}


class RequestQuota:
    def __init__(self, limit):
        if type(limit) is not int or limit <= 0:
            raise ValueError("An explicit positive total API request limit is required")
        self.limit, self.used, self.lock = limit, 0, Lock()

    def reserve(self):
        with self.lock:
            if self.used >= self.limit:
                raise BudgetExceeded("Evaluation total API request budget exhausted")
            self.used += 1


@contextmanager
def evaluation_client(configuration, quota):
    from openai import OpenAI

    with OpenAI(api_key=configuration["api_key"], base_url=configuration["base_url"], timeout=30, max_retries=0) as client:
        def create(**request):
            quota.reserve()
            if not configuration["deepseek_options"]:
                request.pop("extra_body", None)
            return client.chat.completions.create(**request)
        yield SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
