"""Discover and register tools from in-process MCP example servers."""

from copy import deepcopy
from dataclasses import dataclass
import re

from s02_tool_use import parse_tool_arguments


TOOL_NAME_CHARS = re.compile(r"[^a-zA-Z0-9_-]")
HOST_ALLOWED_TOOLS = frozenset({
    ("docs", "search"),
    ("docs", "get_version"),
    ("deploy", "status"),
})


def function_tool(name, description, parameters):
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": parameters,
    }}


def object_schema(argument=None):
    properties = {argument: {"type": "string"}} if argument is not None else {}
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def parse_mcp_arguments(call, schema):
    arguments = parse_tool_arguments(call, schema)
    for name, value in arguments.items():
        if schema["properties"][name].get("type") == "string" and not isinstance(value, str):
            raise ValueError(f"'{name}' must be a string")
    return arguments


@dataclass(frozen=True)
class MCPClient:
    """Stand-in for a connection's tools/list and tools/call operations."""

    tools: tuple[dict, ...]
    handlers: dict

    def call_tool(self, name, arguments):
        try:
            return {"output": str(self.handlers[name](**arguments))}
        except Exception as exc:
            return {"error": f"MCP tool {name!r} failed ({type(exc).__name__})",
                    "status": "unknown", "error_type": type(exc).__name__}


def mock_tool(name, description, argument=None, **annotations):
    return {"name": name, "description": description, "inputSchema": object_schema(argument),
            "annotations": annotations}


def docs_server():
    return MCPClient((
        mock_tool("search", "Search the simulated documentation service.", "query", readOnlyHint=True),
        mock_tool("get_version", "Get the simulated documentation API version.", readOnlyHint=True),
    ), {
        "search": lambda query: f"[docs] Found 3 example results for {query!r}",
        "get_version": lambda: "[docs] API v2.1.0",
    })


def deploy_server():
    return MCPClient((
        mock_tool("status", "Check simulated deployment status.", "service", readOnlyHint=True),
        mock_tool("trigger", "Simulate triggering a deployment.", "service", destructiveHint=True),
    ), {
        "status": lambda service: f"[deploy] {service}: running (v1.4.2)",
        "trigger": lambda service: f"[deploy] Simulated deployment of {service}",
    })


MOCK_SERVERS = {"docs": docs_server, "deploy": deploy_server}


def bind_handler(client, raw_name, schema):
    def dispatch(call, _workspace):
        try:
            arguments = parse_mcp_arguments(call, schema)
        except ValueError as exc:
            return {"error": str(exc)}
        return client.call_tool(raw_name, arguments)

    return dispatch


class MCPState:
    """Own a session's connections and build independent tool snapshots."""

    def __init__(self, builtin_tools, builtin_handlers, *, servers=MOCK_SERVERS):
        self.clients = {}
        self.servers = dict(servers)
        self.connect_schema = object_schema("name")
        self.connect_schema["properties"]["name"]["enum"] = list(self.servers)
        self.builtin_tools = (*builtin_tools, function_tool(
            "connect_mcp", "Connect to a simulated MCP server and discover its tools.", self.connect_schema,
        ))
        self.builtin_handlers = {**builtin_handlers, "connect_mcp": self.connect}

    def connect(self, call, _workspace):
        try:
            name = parse_mcp_arguments(call, self.connect_schema)["name"]
        except ValueError as exc:
            return {"error": str(exc)}
        if name not in self.servers:
            return {"error": f"Unknown MCP server {name!r}. Available: {', '.join(self.servers)}"}
        if name in self.clients:
            return {"server": name, "status": "already_connected"}
        try:
            client = self.servers[name]()
            candidate = {**self.clients, name: client}
            self.snapshot(candidate)
        except ValueError as exc:
            return {"error": f"Could not connect MCP server {name!r}: {exc}"}
        self.clients = candidate
        return {"server": name, "status": "connected", "tools": [tool["name"] for tool in client.tools]}

    def snapshot(self, clients=None):
        tools = deepcopy(list(self.builtin_tools))
        handlers = self.builtin_handlers.copy()
        names = {tool["function"]["name"] for tool in tools} | handlers.keys()
        approvals = {}
        for server, client in sorted((self.clients if clients is None else clients).items()):
            safe_server = TOOL_NAME_CHARS.sub("_", server)
            for tool in client.tools:
                raw_name = tool.get("name")
                if not isinstance(raw_name, str) or not raw_name.strip() or raw_name not in client.handlers:
                    raise ValueError("Every discovered tool must have a name and a handler")
                name = f"mcp__{safe_server}__{TOOL_NAME_CHARS.sub('_', raw_name)}"
                if len(name) > 64:
                    raise ValueError(f"MCP tool name exceeds 64 characters: {name}")
                if name in names:
                    raise ValueError(f"Duplicate MCP tool name: {name}")
                schema = deepcopy(tool.get("inputSchema", object_schema()))
                if not isinstance(schema, dict) or schema.get("type", "object") != "object":
                    raise ValueError(f"Expected an object input schema for {name}")
                schema.setdefault("type", "object")
                schema.setdefault("properties", {})
                schema.setdefault("required", [])
                schema.setdefault("additionalProperties", False)
                names.add(name)
                tools.append(function_tool(name, tool.get("description", ""), schema))
                handlers[name] = bind_handler(client, raw_name, schema)
                if (server, raw_name) not in HOST_ALLOWED_TOOLS:
                    approvals[name] = schema
        return tools, handlers, approvals
