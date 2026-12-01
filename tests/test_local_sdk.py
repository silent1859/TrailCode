"""Real OpenAI SDK against a loopback HTTP fixture; no provider or real key."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import Mock

from openai import OpenAI, RateLimitError

from execution_runtime import ModelResponseError, RunControl, RunStopped, model_request, running
import s01_agent_loop as loop
from s08_context_compact import ContextManager
from trailcode import ReplayClient


def completion(content="done"):
    return {"id": "local-test", "object": "chat.completion", "created": 0, "model": "local-fixture",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}}


def chunk(delta=None, reason=None, usage=None):
    return {"id": "local-test", "object": "chat.completion.chunk", "created": 0, "model": "local-fixture",
            "choices": [] if usage else [{"index": 0, "delta": delta or {}, "finish_reason": reason}],
            **({"usage": usage} if usage else {})}


def sse(chunks):
    return "".join("data: " + json.dumps(item) + "\n\n" for item in chunks) + "data: [DONE]\n\n"


@contextmanager
def endpoint(respond):
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            status, content_type, value = respond(body, len(requests))
            raw = (value if isinstance(value, str) else json.dumps(value)).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Retry-After", "0.1")
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with OpenAI(api_key="offline-dummy-key", base_url=f"http://127.0.0.1:{server.server_port}/v1", timeout=5, max_retries=0) as client:
            yield client, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


class LocalSDKTest(unittest.TestCase):
    def test_429_retries_once_and_counts_actual_requests_and_usage(self):
        def respond(body, count):
            return (429, "application/json", {"error": {"message": "retry", "type": "rate_limit"}}) if count == 1 else (200, "application/json", completion())
        with endpoint(respond) as (client, requests), running(RunControl()) as control:
            answer = model_request(client, model="local-fixture", messages=[{"role": "user", "content": "hello"}])
            self.assertEqual(answer.choices[0].message.content, "done")
            self.assertEqual((len(requests), control.model_calls, control.input_tokens, control.output_tokens), (2, 2, 11, 3))

    def test_repeated_429_stops_after_two_actual_attempts(self):
        with endpoint(lambda *args: (429, "application/json", {"error": {"message": "retry", "type": "rate_limit"}})) as (client, requests), running(RunControl()):
            with self.assertRaises(RateLimitError):
                model_request(client, model="local-fixture", messages=[])
            self.assertEqual(len(requests), 2)

    def test_complete_sse_assembles_tool_arguments_and_final_usage(self):
        stream = sse([chunk({"tool_calls": [{"index": 0, "id": "call_one", "type": "function", "function": {"name": "read_file", "arguments": '{"path":'}}]}),
                      chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"a.py"}'}}]}), chunk(reason="tool_calls"),
                      chunk(usage={"prompt_tokens": 13, "completion_tokens": 7, "total_tokens": 20})])
        with endpoint(lambda *args: (200, "text/event-stream", stream)) as (client, requests), running(RunControl()) as control:
            answer = model_request(client, model="local-fixture", messages=[], stream=True)
            self.assertEqual(json.loads(answer.choices[0].message.tool_calls[0].function.arguments), {"path": "a.py"})
            self.assertEqual((control.input_tokens, control.output_tokens), (13, 7))
            self.assertTrue(requests[0]["stream_options"]["include_usage"])

    def test_partial_sse_never_dispatches_tool_or_retries_text(self):
        for delta in ({"content": "partial answer"}, {"tool_calls": [{"index": 0, "id": "call_one", "function": {"name": "edit_file", "arguments": '{"path":'}}]}):
            with self.subTest(delta=delta), endpoint(lambda *args: (200, "text/event-stream", sse([chunk(delta)]))) as (client, requests), running(RunControl()):
                dispatch = Mock(side_effect=AssertionError("incomplete tool must not execute"))
                with self.assertRaises(ModelResponseError):
                    loop.agent_loop(client, "local-fixture", [{"role": "user", "content": "hello"}], Path.cwd(), tools=[], tool_executor=dispatch, stream=True)
                self.assertEqual(len(requests), 1)
                dispatch.assert_not_called()

    def test_real_sdk_context_rejection_enters_emergency_once(self):
        def respond(body, count):
            return (400, "application/json", {"error": {"message": "maximum context length exceeded", "code": "context_length_exceeded"}}) if count == 1 else (200, "application/json", completion())
        def prepare(messages, tools, ask):
            return [{"role": "user", "content": "short" if prepare.emergency.called else "long"}]
        prepare.emergency = Mock()
        with endpoint(respond) as (client, requests), running(RunControl()):
            answer = loop.agent_loop(client, "local-fixture", [{"role": "user", "content": "task"}], Path.cwd(), tools=[], prepare_request=prepare)
            self.assertEqual(answer, "done")
            prepare.emergency.assert_called_once()
            self.assertEqual([next(message["content"] for message in row["messages"] if message["role"] == "user")
                              for row in requests], ["long", "short"])

    def test_cancellation_returns_promptly_and_late_response_cannot_dispatch(self):
        entered, release, returned = Event(), Event(), Event()
        def respond(body, count):
            entered.set()
            release.wait(4)
            returned.set()
            return 200, "application/json", completion()
        control, errors = RunControl(), []
        dispatch = Mock()
        with endpoint(respond) as (client, requests):
            def run():
                try:
                    with running(control):
                        loop.agent_loop(client, "local-fixture", [{"role": "user", "content": "task"}], Path.cwd(), tools=[], tool_executor=dispatch)
                except BaseException as exc:
                    errors.append(exc)
            thread = Thread(target=run)
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                start = monotonic()
                control.cancel.set()
                thread.join(1)
                self.assertFalse(thread.is_alive())
                self.assertLess(monotonic() - start, 1)
                self.assertIsInstance(errors[0], RunStopped)
            finally:
                release.set()
                thread.join(4)
            self.assertTrue(returned.wait(2))
            dispatch.assert_not_called()
            self.assertEqual(len(requests), 1)

    def test_context_output_configuration_does_not_overwrite_usage_counter(self):
        from types import SimpleNamespace
        context = ContextManager(output_tokens=2048)
        client = ReplayClient([{"content": "done"}])
        prepare = context.request_builder(SimpleNamespace(todos=[]))
        with running(RunControl()) as control:
            loop.agent_loop(client, "offline", [{"role": "system", "content": "system"}, {"role": "user", "content": "hello"}], Path.cwd(), tools=[], prepare_request=prepare)
            self.assertEqual(control.requested_output_tokens, 2048)
            self.assertEqual(control.output_tokens, 0)
