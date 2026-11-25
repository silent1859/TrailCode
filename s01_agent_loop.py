"""Chapter 1: a DeepSeek coding agent with one command tool."""

import argparse
import base64
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
from threading import Lock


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

    env = os.environ.copy()
    env.pop("DEEPSEEK_API_KEY", None)
    if env.pop("CODEAGENT_DATABASE_URL", None):
        env.pop("PGPASSWORD", None)
    env["PYTHONIOENCODING"] = "utf-8"
    return argv, env


def run_command(command, workspace, *, full_output=False):
    argv, env = command_invocation(command)
    print(f"  $ {command!r}")
    try:
        result = subprocess.run(
            argv, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", timeout=COMMAND_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        result = {"error": f"Command timed out after {COMMAND_TIMEOUT}s"}
        if full_output:
            for name in ("stdout", "stderr"):
                output = getattr(exc, name) or ""
                result[name] = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output
        return result
    except (OSError, ValueError) as exc:
        return {"error": str(exc)}

    print(f"  退出码 {result.returncode}")
    return {
        "exit_code": result.returncode,
        "stdout": result.stdout if full_output else preview(result.stdout),
        "stderr": result.stderr if full_output else preview(result.stderr),
    }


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
               journal=None, on_model_response=None, stop_requested=None, tool_pool=None, goal=None):
    model_calls = 0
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
        response = client.chat.completions.create(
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
        try:
            request = messages if prepare_request is None else prepare_request(messages, round_tools, request_json)
        except ContextCapacityError as exc:
            reason = f"本轮未完成，上下文整理失败：{exc}"
            return goal.pause(reason) if goal_active else reason
        model_calls += 1
        if journal is not None:
            journal.model_call()
        tool_options = {"tools": round_tools} if round_tools else {}
        response = client.chat.completions.create(model=model, messages=request, extra_body=thinking, **tool_options)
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
                    messages.append({"role": "user", "content": f"[Goal 验收反馈] {decision.reason}\n继续处理尚未满足的条件。"})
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
            return goal_summary + (message.content or "模型没有返回文字。")

        results = []
        denied = False
        try:
            for index, call in enumerate(message.tool_calls):
                result = round_executor(call, workspace)
                results.append((call, result))
                if goal_active and result.get("status") == "permission_denied":
                    denied = True
                    results.extend((pending, {"error": "Tool was skipped after a permission denial"})
                                   for pending in message.tool_calls[index + 1:])
                    break
        except BaseException:
            interrupted = len(results)
            for index, call in enumerate(message.tool_calls[interrupted:], start=interrupted):
                error = "Tool processing was interrupted" if index == interrupted else "Tool was skipped after interruption"
                results.append((call, {"error": error}))
            append_tool_results(results)
            raise
        if after_tool_round is not None:
            after_tool_round(results)
        append_tool_results(results)
        if denied:
            return goal.pause("本轮有工具调用未获授权。")

    if goal_active:
        return goal.pause(limit_reason)
    return f"已达到 {max_model_calls} 次模型请求上限，模型未给出最终回答。"


def make_parser(chapter):
    parser = argparse.ArgumentParser(description=chapter)
    parser.add_argument("--workspace", type=Path, default=Path(__file__).with_name("sandbox"),
                        help="command working directory (default: sandbox next to this script)")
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
    with open_client(60) as client, session, worker_session, cron_session, team_session, report_session:
        if make_tool_executor is not None:
            tool_executor = make_tool_executor(client, model)
        if make_tool_pool is not None:
            tool_pool = make_tool_pool(client, model)
        while True:
            try:
                query = input("你 > ").strip()
                if query == "/exit":
                    break
                if not query:
                    continue
                if team is not None and team.handle_command(query):
                    continue
                with agent_lock:
                    if goal is not None:
                        query = goal.command(query, len(messages))
                        if query is None:
                            continue
                    if handle_command is not None and handle_command(query):
                        continue
                    if on_prompt is not None:
                        on_prompt(query)
                    turn_start = len(messages)
                    with (journal.turn(query) if journal is not None else nullcontext()):
                        messages.append({"role": "user", "content": query})
                        if journal is not None:
                            journal.record_history(messages)
                        try:
                            answer = agent_loop(client, model, messages, workspace,
                                                tools=tools, tool_executor=tool_executor,
                                                after_tool_round=after_tool_round, max_model_calls=max_model_calls,
                                                prepare_request=prepare_request, on_complete=on_complete, journal=journal,
                                                on_model_response=on_model_response, tool_pool=tool_pool, goal=goal)
                        finally:
                            if on_stop is not None:
                                on_stop(messages[turn_start:])
                    print(f"Agent > {answer}")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            except APIError as exc:
                if goal is not None and goal.active:
                    print(goal.pause(f"DeepSeek 请求失败（{type(exc).__name__}）。"))
                else:
                    print(f"DeepSeek 请求失败：{exc}")


if __name__ == "__main__":
    main()
