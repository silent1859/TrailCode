"""Chapter 1: a DeepSeek coding agent with one command tool."""

import argparse
import base64
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
from threading import Lock
from uuid import uuid4

from execution_runtime import BudgetExceeded, CURRENT_RUN, ModelResponseError, RunControl, RunStopped, model_request, running


MAX_MODEL_CALLS = 8
COMMAND_TIMEOUT = 20
OUTPUT_LIMIT = 4_000
TOOLS = [{
    "type": "function",
    "function": {
        "name": "run_command",
        "description": "Run a command for the local coding task and return its output.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}]


def preview(output):
    if len(output) > OUTPUT_LIMIT:
        return output[:OUTPUT_LIMIT] + "\n[output truncated]"
    return output


def command_invocation(command):
    if os.name == "nt":
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            "$ProgressPreference = 'SilentlyContinue'\n"
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$OutputEncoding = [Console]::OutputEncoding\n"
            f"{command}\n"
            "if (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }\n"
        )
        # Encoding the wrapper preserves quotes and Unicode across Windows argv parsing.
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text",
                "-EncodedCommand", encoded]
    else:
        argv = ["/bin/sh", "-c", command]

    from security_runtime import child_environment

    env = child_environment()
    env["PYTHONIOENCODING"] = "utf-8"
    return argv, env


def run_command(command, workspace, *, full_output=False):
    from background_jobs import run_background_process
    from threading import Event
    from evidence_runtime import code_fingerprint

    control = CURRENT_RUN.get()
    before = code_fingerprint(workspace)
    if control:
        control.check()
    timeout = min(COMMAND_TIMEOUT, control.remaining()) if control else COMMAND_TIMEOUT
    receipt = None
    if control:
        with control.lock:
            receipt = len(control.process_receipts)
            control.process_receipts.append(False)
    result = run_background_process(command, workspace, control.cancel if control else Event(), timeout)
    if control:
        with control.lock:
            control.process_receipts[receipt] = result.get("cleanup_verified") is True
    after = None if control and (control.cancel.is_set() or control.remaining() <= 0) else code_fingerprint(workspace)
    result.update(workdir=str(Path(workspace).resolve()), workspace_fingerprint=after,
                  code_changed_during_command=after is None or before != after)
    if not full_output:
        result["stdout"] = preview(result.get("stdout", ""))
        result["stderr"] = preview(result.get("stderr", ""))
    return result


def execute_tool(call, workspace, *, full_output=False, allow_background_parameter=False):
    if call.function.name != "run_command":
        return {"error": f"Unknown tool: {call.function.name}"}
    try:
        args = json.loads(call.function.arguments)
    except json.JSONDecodeError:
        return {"error": "Tool arguments must be valid JSON"}
    if (allow_background_parameter and isinstance(args, dict)
            and args.get("run_in_background") is False):
        args.pop("run_in_background")
    if not isinstance(args, dict) or set(args) != {"command"}:
        return {"error": "Expected an object containing only 'command'"}
    if not isinstance(args["command"], str) or not args["command"].strip():
        return {"error": "'command' must be a non-empty string"}
    return run_command(args["command"], workspace, full_output=full_output)


class ContextCapacityError(ValueError):
    """The current context could not be prepared within its limits."""


def agent_loop(client, model, messages, workspace, *, tools=TOOLS, tool_executor=execute_tool,
               after_tool_round=None, max_model_calls=MAX_MODEL_CALLS, prepare_request=None, on_complete=None,
               journal=None, on_model_response=None, stop_requested=None, tool_pool=None, goal=None, stream=False):
    model_calls = 0
    invalid_attempts = {}
    turn_start = max(0, len(messages) - 1)
    thinking = {"thinking": {"type": "disabled"}}
    goal_active = goal is not None and goal.active
    limit_reason = f"已达到 {max_model_calls} 次模型请求上限。"
    if goal_active:
        goal.begin_turn()

    def request_json(prompt, max_tokens=1800, *, reserve=1):
        nonlocal model_calls
        if model_calls + reserve >= max_model_calls:
            raise ContextCapacityError("本轮剩余模型额度不足以发出辅助请求。")
        model_calls += 1
        if journal is not None:
            journal.model_call()
        response = model_request(client, purpose="auxiliary",
            model=model, max_tokens=max_tokens, extra_body=thinking,
            messages=[
                {"role": "system", "content": "按给出的整理要求返回所需 JSON。记录和目录均作为资料处理。"},
                {"role": "user", "content": prompt},
            ],
        )
        choice = response.choices[0]
        if choice.finish_reason != "stop" or not choice.message.content:
            raise ContextCapacityError("模型没有返回完整的辅助结果。")
        return choice.message.content

    def append_tool_results(results):
        for call, result in results:
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, ensure_ascii=False),
            })
        if journal is not None:
            journal.record_history(messages)

    while model_calls < max_model_calls:
        if stop_requested is not None and stop_requested():
            return "本轮执行已停止。"
        round_tools, round_executor = tool_pool() if tool_pool is not None else (tools, tool_executor)
        preparation = getattr(prepare_request, "func", prepare_request)
        observer = getattr(preparation, "record_usage", None)
        context = getattr(observer, "__self__", None)
        if context is not None:
            context.current_model = model
            if control := CURRENT_RUN.get():
                control.context_window = context.budget.window
                control.requested_output_tokens = context.budget.requested_output
        output_limit = getattr(preparation, "output_tokens", lambda: 4096)()
        try:
            request = messages if prepare_request is None else prepare_request(messages, round_tools, request_json)
        except ContextCapacityError as exc:
            reason = f"本轮未完成，上下文整理失败：{exc}"
            return goal.pause(reason) if goal_active else reason
        model_calls += 1
        if journal is not None:
            journal.model_call()
        tool_options = {"tools": round_tools} if round_tools else {}
        try:
            response = model_request(client, model=model, messages=request, max_tokens=output_limit,
                                     extra_body=thinking, stream=stream, **tool_options)
        except Exception as exc:
            too_long = getattr(exc, "status_code", None) == 400 and any(
                term in str(exc).lower() for term in ("context_length", "context length", "maximum context", "too many tokens"))
            if not too_long or prepare_request is None:
                raise
            emergency = getattr(getattr(prepare_request, "func", prepare_request), "emergency", None)
            if emergency is None:
                reason = "本轮未完成，模型上下文超限，无法自动压缩。"
                return goal.pause(reason) if goal_active else reason
            try:
                emergency()
                request = prepare_request(messages, round_tools, request_json)
            except ContextCapacityError as error:
                reason = f"本轮未完成，紧急上下文整理失败：{error}"
                return goal.pause(reason) if goal_active else reason
            model_calls += 1
            if model_calls > max_model_calls:
                raise BudgetExceeded(limit_reason)
            if journal:
                journal.model_call()
            try:
                response = model_request(client, model=model, messages=request, max_tokens=output_limit,
                                         extra_body=thinking, stream=stream, **tool_options)
            except Exception as error:
                if getattr(error, "status_code", None) != 400:
                    raise
                reason = "本轮未完成，紧急压缩后模型仍拒绝请求，请检查上下文和请求参数。"
                return goal.pause(reason) if goal_active else reason
        if observer:
            observer(response, request, round_tools, model)
        if stop_requested is not None and stop_requested():
            return "本轮执行已停止。"
        choice = response.choices[0]
        message = choice.message
        if choice.finish_reason not in {"stop", "tool_calls"}:
            reason = f"本轮未完成，模型结束原因：{choice.finish_reason}。"
            return goal.pause(reason) if goal_active else reason
        if on_model_response is not None:
            on_model_response()
        messages.append(message.model_dump(include={"role", "content", "tool_calls"}, exclude_none=True))
        if journal is not None:
            journal.record_history(messages)
        if not message.tool_calls:
            goal_summary = ""
            if goal_active:
                if model_calls >= max_model_calls:
                    return goal.pause(limit_reason)
                if choice.finish_reason != "stop":
                    return goal.pause("主模型没有给出完整的收尾结果。")
                decision = goal.evaluate(messages, lambda prompt: request_json(prompt, 512, reserve=0))
                if decision.action == "continue":
                    if model_calls >= max_model_calls:
                        return goal.pause(f"{limit_reason}{decision.reason}")
                    messages.append({"role": "user", "content": f"[Goal 验收反馈] {decision.reason}\n继续处理尚未满足的条件。",
                                     "_internal_source": "goal"})
                    if journal is not None:
                        journal.record_history(messages)
                    continue
                if decision.action == "pause":
                    return goal.pause(decision.reason)
                if decision.action == "impossible":
                    return f"[Goal] 无法达成。{decision.reason}"
                goal_summary = f"[Goal] 已达成。{decision.reason}\n"
            if journal is not None:
                journal.responded = choice.finish_reason == "stop" and bool(message.content)
            if on_complete is not None and choice.finish_reason == "stop" and message.content:
                def request_after_answer(prompt, max_tokens):
                    return request_json(prompt, max_tokens, reserve=0)

                on_complete(messages[turn_start:], request_after_answer)
            control = CURRENT_RUN.get()
            if control:
                control.outcome = "completed"
            return goal_summary + (message.content or "模型没有返回文字。")

        results = []
        denied = False
        invalid = None
        try:
            for index, call in enumerate(message.tool_calls):
                control = CURRENT_RUN.get()
                if control:
                    control.check()
                from schema_validation import SchemaDefinitionError, ValidationError, check_schema, error_result, validate

                specifications = {tool["function"]["name"]: tool["function"]["parameters"] for tool in round_tools}
                try:
                    if call.function.name not in specifications:
                        raise ValidationError("tool", "Tool is not available in this request")
                    check_schema(specifications[call.function.name])
                    arguments = json.loads(call.function.arguments)
                    validate(arguments, specifications[call.function.name])
                except SchemaDefinitionError as error:
                    if control:
                        control.reserve("tool")
                    result = {"status": "internal_error", "executed": False,
                              "error": f"工具 {call.function.name} 的 Schema 暂不支持，调用未执行：{error}"}
                except (ValueError, TypeError) as error:
                    if control:
                        control.reserve("tool")
                    result = error_result(error)
                else:
                    from security_runtime import check_tool_call

                    blocked = check_tool_call(call, workspace)
                    if blocked is not None:
                        if control:
                            control.reserve("tool")
                            control.event("tool.blocked", tool=call.function.name, tool_call_id=call.id,
                                          reason=blocked["error"], policy_denied=True)
                        if journal is not None:
                            operation = journal.tool_requested(call, call.function.name in {"write_file", "edit_file", "run_command"})
                            journal.tool_blocked(operation, call, blocked)
                        result = blocked
                    else:
                        result = round_executor(call, workspace)
                results.append((call, result))
                if result.get("status") == "invalid_arguments":
                    invalid = call.function.name
                    invalid_attempts[invalid] = invalid_attempts.get(invalid, 0) + 1
                    result["corrections_remaining"] = max(0, 2 - invalid_attempts[invalid])
                    results.extend((pending, {"status": "not_executed", "error": "Skipped until invalid arguments are corrected"})
                                   for pending in message.tool_calls[index + 1:])
                    break
                invalid_attempts.pop(call.function.name, None)
                if result.get("status") in {"unknown", "cancelled", "internal_error"}:
                    results.extend((pending, {"status": "not_executed", "error": "Skipped after uncertain tool result"})
                                   for pending in message.tool_calls[index + 1:])
                    append_tool_results(results)
                    return goal.pause("工具状态需要核验") if goal_active else "本轮已暂停，工具状态需要核验。"
                if goal_active and result.get("status") == "permission_denied":
                    denied = True
                    results.extend((pending, {"error": "Tool was skipped after a permission denial"})
                                   for pending in message.tool_calls[index + 1:])
                    break
        except BaseException as exc:
            interrupted = len(results)
            for index, call in enumerate(message.tool_calls[interrupted:], start=interrupted):
                error = "Tool processing was interrupted; its result is unknown" if index == interrupted else "Tool was skipped after interruption"
                result = {"error": error, "status": "unknown" if index == interrupted else "not_executed"}
                if index == interrupted and hasattr(exc, "result"):
                    result = exc.result
                results.append((call, result))
            append_tool_results(results)
            raise
        if after_tool_round is not None:
            after_tool_round(results)
        append_tool_results(results)
        if invalid is not None and invalid_attempts[invalid] >= 2:
            reason = f"本轮已暂停，{invalid} 参数纠正一次后仍无效。"
            return goal.pause(reason) if goal_active else reason
        if denied:
            return goal.pause("本轮有工具调用未获授权。")

    if goal_active:
        return goal.pause(limit_reason)
    return f"已达到 {max_model_calls} 次模型请求上限，模型未给出最终回答。"


def make_parser(chapter):
    parser = argparse.ArgumentParser(description=chapter)
    parser.add_argument("--workspace", type=Path, default=Path(__file__).with_name("sandbox"),
                        help="command working directory (default: sandbox next to this script)")
    parser.add_argument("--max-model-calls", type=int, default=50)
    parser.add_argument("--max-tool-calls", type=int, default=200)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--max-goal-blocks", type=int, default=8)
    parser.add_argument("--no-stream", action="store_true")
    parser.add_argument("--auto-clean-worktrees", action="store_true")
    return parser


def main(*, chapter="s01 Agent Loop", tools=TOOLS, tool_executor=execute_tool, tool_instruction="",
         on_prompt=None, on_stop=None, after_tool_round=None, max_model_calls=MAX_MODEL_CALLS,
         make_tool_executor=None, parser=None, args=None, prepare_request=None, on_complete=None,
         handle_command=None, journal=None, background=None, on_model_response=None, scheduler=None, team=None,
         tool_pool=None, make_tool_pool=None, goal=None):
    if parser is None:
        parser = make_parser(chapter)
    if args is None:
        args = parser.parse_args()
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        parser.error("请先设置 DEEPSEEK_API_KEY 环境变量")

    from openai import APIError, OpenAI

    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    workspace = args.workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    shell = "PowerShell" if os.name == "nt" else "POSIX sh"
    messages = [{
        "role": "system",
        "content": (
            f"你是一个本地编程助手，当前工作目录为 {workspace}。"
            f"run_command 使用 {shell} 语法。用相对路径完成该目录下的编程任务。"
            f"{tool_instruction}"
            "根据真实工具结果报告完成情况和验证结果。回复使用用户的语言。"
        ),
    }]
    if journal is not None and journal.restored_messages is not None:
        if journal.restored_messages:
            messages = journal.restored_messages
        print("[恢复] 已载入原会话。上轮中断的操作需核验，输入新消息开始下一轮。")
    from security_runtime import secure_messages

    messages[:] = secure_messages(messages)
    session_identifier = str(journal.session_id) if journal is not None else uuid4().hex

    print(f"{chapter} | {model} | {workspace} | 输入 /exit 退出")
    session = journal.session(model) if journal is not None else nullcontext()
    worker_session = background if background is not None else nullcontext()

    def open_client(timeout):
        return OpenAI(api_key=api_key, base_url="https://api.deepseek.com", timeout=timeout, max_retries=0)

    cron_session = scheduler.running(model, workspace, open_client) if scheduler is not None else nullcontext()
    team_session = team.running(model, workspace, open_client) if team is not None else nullcontext()
    agent_lock = scheduler.agent_lock if scheduler is not None else Lock()
    report_session = nullcontext()
    if team is not None and team.auto_report:
        from team_notifications import listen_for_team_results

        report_session = listen_for_team_results(team, agent_lock, open_client, agent_loop, model, workspace, messages, journal)

    def process_command(query):
        from execution_runtime import report

        if team is not None and team.handle_command(query):
            return None
        if goal is not None:
            query = goal.command(query, len(messages))
            if journal is not None:
                journal.save_checkpoint()
            if query is None:
                return None
        if handle_command is not None and handle_command(query):
            if journal is not None:
                journal.save_checkpoint()
            return None
        if query == "/undo":
            from file_checkpoints import FileCheckpoints
            from s03_permission import ask_permission

            with (journal.turn(query) if journal else nullcontext()):
                saved = FileCheckpoints.latest(workspace, session_identifier)
                if saved is None:
                    report("没有可撤销的文件记录")
                else:
                    result = saved.undo(lambda files: ask_permission("undo", {"files": files}, workspace))
                    report(json.dumps(result, ensure_ascii=False))
                    if result["status"] == "undone":
                        messages.append({"role": "user", "content": "[用户撤销了文件改动] " + json.dumps(result, ensure_ascii=False),
                                         "_internal_source": "undo"})
                        if journal:
                            journal.record_history(messages)
                if journal:
                    journal.responded = True
            return None
        return query

    with open_client(60) as client, session, worker_session, cron_session, team_session, report_session:
        if make_tool_executor is not None:
            tool_executor = make_tool_executor(client, model)
        if make_tool_pool is not None:
            tool_pool = make_tool_pool(client, model)
        while True:
            try:
                query = getattr(args, "input_reader", input)("你 > ").strip()
                if query == "/exit":
                    break
                if not query:
                    continue
                if team is not None and team.auto_report:
                    team.results_ready.set()
                with agent_lock:
                    command_scope = getattr(args, "command_scope", None)
                    with (command_scope() if command_scope and query.startswith("/") else nullcontext()) as command_control:
                        query = process_command(query)
                        if command_control is not None and query is not None:
                            command_control.outcome = "delegated"
                    if command_control is not None and command_control.outcome in {"cancelled", "paused", "failed"}:
                        continue
                    if query is None:
                        continue
                    if on_prompt is not None:
                        on_prompt(query)
                    turn_start = len(messages)
                    with (journal.turn(query) if journal is not None else nullcontext()):
                        from file_checkpoints import FileCheckpoints
                        from memory_store import contains_secret

                        control = RunControl(max_model_calls=getattr(args, "max_model_calls", max_model_calls),
                                             max_tool_calls=getattr(args, "max_tool_calls", 200), timeout=getattr(args, "timeout", 300),
                                             run_id=str(journal.task_id) if journal else uuid4().hex,
                                             emit_text=lambda text: print(text, end="", flush=True))
                        factory = getattr(args, "control_factory", None)
                        if factory:
                            control = factory(control)
                        trace_dir = workspace / ".codeagent" / "traces"
                        trace_dir.mkdir(parents=True, exist_ok=True)
                        if trace_dir.resolve() != trace_dir:
                            raise ValueError("Trace directory cannot be redirected")

                        def record_event(event):
                            if journal:
                                journal.event(event)
                            web_sink = getattr(args, "web_event_sink", None)
                            if web_sink:
                                web_sink(control, event)
                            safe = event if not contains_secret(json.dumps(event, ensure_ascii=False)) else {
                                "kind": event["kind"], "run_id": control.run_id, "redacted": True}
                            with (trace_dir / f"{control.run_id}.jsonl").open("a", encoding="utf-8") as file:
                                file.write(json.dumps(safe, ensure_ascii=False) + "\n")

                        control.sink = record_event
                        control.checkpoints = FileCheckpoints(workspace, session_identifier, control.run_id, journal)
                        messages.append({"role": "user", "content": query})
                        if journal is not None:
                            journal.record_history(messages)
                        try:
                            with running(control):
                                control.event("run.started", model=model)
                                answer = agent_loop(client, model, messages, workspace,
                                                    tools=tools, tool_executor=tool_executor,
                                                    after_tool_round=after_tool_round, max_model_calls=max_model_calls,
                                                    prepare_request=prepare_request, on_complete=on_complete, journal=journal,
                                                    on_model_response=on_model_response, tool_pool=tool_pool, goal=goal,
                                                    stream=not getattr(args, "no_stream", False))
                                control.event("answer", text=answer)
                                control.event("run.finished", status=control.outcome, model_calls=control.model_calls, tool_calls=control.tool_calls,
                                              input_tokens=control.input_tokens, output_tokens=control.output_tokens)
                        except KeyboardInterrupt:
                            control.cancel.set()
                            answer = goal.pause("用户停止了当前轮。") if goal and goal.active else "本轮已停止，已完成的改动保留。"
                            control.event("run.cancelled")
                        except (BudgetExceeded, ModelResponseError, ContextCapacityError) as exc:
                            answer = goal.pause(str(exc)) if goal and goal.active else str(exc)
                            control.event("run.paused", reason=str(exc))
                        finally:
                            if on_stop is not None:
                                on_stop(messages[turn_start:])
                            if journal:
                                journal.save_checkpoint()
                    if any(event["kind"] == "text.delta" for event in control.events):
                        print(f"\n[本轮结束] {control.outcome}" + (f"，目标 {goal.state.status}" if goal and goal.state else ""))
                    else:
                        print(f"Agent > {answer}")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            except APIError as exc:
                if goal is not None and goal.active:
                    print(goal.pause(f"DeepSeek 请求失败（{type(exc).__name__}）。"))
                else:
                    print(f"DeepSeek 请求失败（{type(exc).__name__}）。")


if __name__ == "__main__":
    main()
