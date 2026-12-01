"""Conservative input planning; estimates are not tokenizer measurements."""

from dataclasses import dataclass
import json
import math

DEFAULT_CONTEXT_WINDOW = 327680
DEFAULT_OUTPUT_TOKENS = 4096


def validate_window(value):
    if type(value) is not int or value < 4096:
        raise ValueError("Context window must be an integer of at least 4096 tokens")
    return value


def estimate_request(messages, tools=()):
    from security_runtime import secure_messages

    messages = secure_messages(messages)
    projected = [{key: value for key, value in message.items() if not key.startswith("_")} for message in messages]
    size = len(json.dumps({"messages": projected, "tools": tools}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return math.ceil((math.ceil(size / 2) + 16 * len(messages) + 64 * len(tools) + 256) * 1.1)


@dataclass(frozen=True)
class ContextBudget:
    window: int = DEFAULT_CONTEXT_WINDOW
    requested_output: int = DEFAULT_OUTPUT_TOKENS

    def __post_init__(self):
        validate_window(self.window)
        if type(self.requested_output) is not int or self.requested_output <= 0:
            raise ValueError("Output token budget must be a positive integer")

    @property
    def output_tokens(self):
        return min(self.requested_output, self.window // 4)

    @property
    def safety_tokens(self):
        return max(512, math.ceil(self.window * 0.05))

    @property
    def input_limit(self):
        return self.window - self.output_tokens - self.safety_tokens

    @property
    def trigger(self):
        return self.input_limit * 80 // 100

    @property
    def target(self):
        return self.input_limit * 60 // 100

    @property
    def emergency_target(self):
        return self.input_limit * 45 // 100
