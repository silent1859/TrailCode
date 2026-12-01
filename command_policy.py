"""Conservative shell risk labels, never an automatic execution grant.

PowerShell and POSIX tokens are handled separately. This is a review aid and
small deny policy, not a complete shell interpreter or an OS sandbox.
"""

import base64
from dataclasses import dataclass
import os
import re
import shlex


@dataclass(frozen=True)
class CommandDecision:
    action: str
    reason: str


READ_ONLY = frozenset({"pwd", "ls", "cat", "head", "tail", "wc", "rg", "grep", "git",
                       "get-location", "get-childitem", "get-content", "select-string", "write-output"})
DENIED = frozenset({"sudo", "su", "doas", "shutdown", "reboot", "halt", "poweroff",
                    "format", "format.com", "diskpart", "bcdedit", "clear-disk", "format-volume"})
SENSITIVE = re.compile(r"(?:^|[\\/\s])(?:\.(?:env(?:\.[^\\/\s]*)?|ssh|aws|gnupg|codex|trailcode|codeagent)|"
                       r"\.git[\\/](?:hooks|config))(?:$|[\\/\s])", re.I)


def _powershell_tokens(command):
    """Keep quoted arguments together; retain syntax that requires review."""
    tokens, current, quote, index = [], [], None, 0
    while index < len(command):
        char = command[index]
        if quote:
            if char == quote:
                if index + 1 < len(command) and command[index + 1] == quote:
                    current.append(char)
                    index += 2
                    continue
                quote = None
            elif char == "`" and quote == '"' and index + 1 < len(command):
                index += 1
                current.append(command[index])
            else:
                current.append(char)
        elif char in "'\"":
            quote = char
        elif char == "`" and index + 1 < len(command):
            index += 1
            current.append(command[index])
        elif char.isspace() or char in ";|&(){}":
            if current:
                tokens.append("".join(current))
                current = []
            if char in ";|&(){}\n":
                tokens.append(char)
        else:
            current.append(char)
        index += 1
    if quote:
        raise ValueError("Unclosed PowerShell string")
    if current:
        tokens.append("".join(current))
    return tokens


def _tokens(command, shell):
    if shell == "powershell":
        return _powershell_tokens(command)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|(){}\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _program(token):
    return token.replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")


def _root_target(token):
    value = token.casefold().replace("\\", "/").rstrip("/")
    return (value in {"", "*", ".", "..", "~", "~/*", "$home", "${home}", "$home/*",
                      "$env:userprofile", "$env:userprofile/*", "$env:homedrive", "$env:systemroot"}
            or bool(re.fullmatch(r"[a-z]:(?:/\*)?", value)) or token in {"/", "/*"})


def classify(command, *, shell=None, _depth=0):
    shell = shell or ("powershell" if os.name == "nt" else "posix")
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        return CommandDecision("deny", "命令必须为不含 NUL 的非空字符串")
    if _depth > 3:
        return CommandDecision("review", "多层 Shell 包装，需要人工核对实际执行内容")
    try:
        tokens = _tokens(command, shell)
    except ValueError:
        return CommandDecision("review", "命令语法无法可靠分析，需要人工核对")
    segments, current = [], []
    for token in tokens:
        if token and set(token) <= set(";&|(){}\n"):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    complex_syntax = bool(re.search(r"[$`<>;|&(){}\n]", command))
    for argv in segments:
        program = _program(argv[0])
        if program in DENIED:
            return CommandDecision("deny", f"禁止系统管理或提权命令：{program}")
        lowered = [value.casefold() for value in argv[1:]]
        if program in {"rm", "rmdir", "rd", "remove-item", "del", "erase"}:
            recursive = any(value in {"-recurse", "-r", "/s"} or re.fullmatch(r"-[a-z]*r[a-z]*", value)
                            for value in lowered)
            targets = []
            for value in lowered:
                if value.startswith(("-path:", "-literalpath:")):
                    value = value.split(":", 1)[1]
                elif value.startswith(("-", "/s", "/q")):
                    continue
                targets.extend(value.split(","))
            if recursive and any(_root_target(value) for value in targets):
                return CommandDecision("deny", "禁止递归删除根目录、用户主目录或整个当前目录")
        if program in {"powershell", "pwsh", "bash", "sh", "zsh", "cmd"}:
            for index, option in enumerate(lowered):
                if index + 2 >= len(argv):
                    continue
                if option in {"-command", "-c", "/c", "-encodedcommand", "-enc"}:
                    nested = argv[index + 2]
                    nested_shell = "powershell" if program in {"powershell", "pwsh"} else "posix"
                    if option in {"-encodedcommand", "-enc"}:
                        try:
                            nested = base64.b64decode(nested, validate=True).decode("utf-16-le")
                        except (ValueError, UnicodeError):
                            return CommandDecision("review", "编码命令无法解码，需要人工核对")
                    decision = classify(nested, shell=nested_shell, _depth=_depth + 1)
                    if decision.action == "deny":
                        return decision
            complex_syntax = True
        if program not in READ_ONLY:
            complex_syntax = True
        if program == "git" and (not lowered or lowered[0] not in {"status", "diff", "log", "show", "ls-files"}
                                 or any(value.startswith(("--output", "--ext-diff", "--textconv")) for value in lowered)):
            complex_syntax = True
        if program == "rg" and any(value.startswith("--pre") for value in lowered):
            complex_syntax = True
    if SENSITIVE.search(command):
        return CommandDecision("review", "命令涉及凭据或运行时路径，文本检查不能替代文件隔离")
    if complex_syntax or not segments:
        return CommandDecision("review", "包含写入、动态语法、包装命令或未知程序，需核对完整命令")
    return CommandDecision("read_only", "识别为简单读取命令；仍需本次人工审批")
