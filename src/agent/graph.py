"""Central LangGraph for informational retrieval and MCP action execution."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from json import dumps, loads
from typing import Any, Protocol, TypedDict

from jsonschema import validators
from jsonschema.exceptions import SchemaError
from langgraph.graph import END, START, StateGraph

from projectops_mcp.client import MCPClient, MCPToolDefinition
from projectops_mcp.schemas import ACTION_TOOL_SCHEMAS
from retrieval.adapters import KnowledgeGraphReader, RAGReader

from .prompts import INFORMATIONAL_AGENT_PROMPT, INFORMATIONAL_SYNTHESIS_PROMPT


class AgentState(TypedDict, total=False):
    """State passed through the central orchestration graph."""

    user_input: str
    messages: list[dict[str, Any]]
    pending_tool_calls: list[dict[str, str]]
    response: str
    mcp_tool_definitions: list[MCPToolDefinition]
    mcp_tool_names: list[str]
    mcp_tool_discovery_complete: bool
    mcp_action_outcomes: list["MCPActionOutcome"]
    informational_results: list["InformationalResult"]


class MCPActionOutcome(TypedDict, total=False):
    """Validated outcome associated with one MCP action tool call."""

    tool_call_id: str
    tool_name: str
    classification: str
    safe_message: str
    structured_result: dict[str, object]


class InformationalResult(TypedDict):
    """Retrieval evidence associated with its original tool-call ID."""

    tool_call_id: str
    tool_name: str
    request: dict[str, object]
    provenance: list["InformationalProvenance"]
    result: object


class InformationalProvenance(TypedDict):
    """A retrieval call that returned an accumulated evidence record."""

    tool_call_id: str
    tool_name: str
    request: dict[str, object]


class InformationalClaim(TypedDict):
    """An extractive claim tied to one original evidence record."""

    text: str
    evidence_index: int


class InformationalSummary(TypedDict):
    """Validated extractive claims and their evidence references."""

    claims: list[InformationalClaim]


AgentNode = Callable[[AgentState], Mapping[str, Any]]


class ChatCompletions(Protocol):
    """OpenAI-compatible asynchronous chat-completions endpoint."""

    async def create(self, **kwargs: object) -> object:
        """Create a chat completion."""
        ...


class ChatEndpoint(Protocol):
    """Chat namespace containing the completion endpoint."""

    completions: ChatCompletions


class ChatClient(Protocol):
    """Minimal LLM client interface used by the agent graph."""

    chat: ChatEndpoint


class ToolHandler(Protocol):
    """An asynchronous read-only retrieval operation."""

    def __call__(self, arguments: Mapping[str, object]) -> Awaitable[object]: ...


_INFORMATIONAL_TOOLS: list[dict[str, object]] = [
    {
        "type": "function",
        "function": {
            "name": "search_documents",
            "description": "Search project documentation for passages relevant to a query.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "default": 5},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_project",
            "description": "Retrieve a project and its recorded relationships by project ID.",
            "parameters": {
                "type": "object",
                "properties": {"project_id": {"type": "string"}},
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_work_item",
            "description": "Retrieve a work item and its recorded relationships by work-item ID.",
            "parameters": {
                "type": "object",
                "properties": {"work_item_id": {"type": "string"}},
                "required": ["work_item_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_project_technologies",
            "description": "List technologies associated with a project ID.",
            "parameters": {
                "type": "object",
                "properties": {"project_id": {"type": "string"}},
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
    },
]


def build_agent_graph(agent_node: AgentNode):
    """Build the existing single-node graph for an injected agent node."""
    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_edge(START, "agent")
    graph.add_edge("agent", END)
    return graph.compile()


def build_informational_agent_graph(
    *,
    llm_client: ChatClient,
    rag_reader: RAGReader,
    knowledge_graph_reader: KnowledgeGraphReader,
    model: str,
    mcp_client: MCPClient | None = None,
):
    """Build an LLM-directed LangGraph for read-only retrieval and response generation."""
    completions: ChatCompletions = llm_client.chat.completions
    handlers = _create_tool_handlers(rag_reader, knowledge_graph_reader)
    mcp_tools: list[MCPToolDefinition] = []
    mcp_names: set[str] = set()
    mcp_discovery_lock = asyncio.Lock()

    async def discover_mcp_tools() -> tuple[list[MCPToolDefinition], list[str]]:
        nonlocal mcp_tools, mcp_names
        if mcp_client is None:
            return [], []
        async with mcp_discovery_lock:
            await mcp_client.connect()
            discovered_tools = await mcp_client.list_tools()
            candidate_tools, candidate_names = _normalize_mcp_tool_definitions(discovered_tools)
            mcp_tools = candidate_tools
            mcp_names = set(candidate_names)
            return deepcopy(mcp_tools), sorted(mcp_names)

    async def agent_node(state: AgentState) -> dict[str, Any]:
        if state.get("mcp_tool_discovery_complete") is True:
            stored_tools = state.get("mcp_tool_definitions")
            stored_names = state.get("mcp_tool_names")
            if not isinstance(stored_tools, list) or not isinstance(stored_names, list):
                raise RuntimeError("The agent state contains an invalid MCP tool snapshot.")
            if not all(isinstance(name, str) for name in stored_names):
                raise RuntimeError("The agent state contains invalid MCP tool names.")
            request_mcp_tools = deepcopy(stored_tools)
            request_mcp_names = list(stored_names)
        else:
            request_mcp_tools, request_mcp_names = await discover_mcp_tools()
        discovery_state = {
            "mcp_tool_definitions": request_mcp_tools,
            "mcp_tool_names": request_mcp_names,
            "mcp_tool_discovery_complete": True,
        }
        mcp_outcomes = state.get("mcp_action_outcomes")
        if (
            isinstance(mcp_outcomes, list)
            and mcp_outcomes
            and not state.get("informational_results")
        ):
            return {
                **discovery_state,
                "messages": state.get("messages", []),
                "pending_tool_calls": [],
                "response": _format_mcp_action_response(mcp_outcomes),
            }
        messages = state.get("messages")
        if messages is None:
            user_input = state.get("user_input")
            if not isinstance(user_input, str):
                raise ValueError("The agent graph requires a string user_input.")
            messages = [
                {"role": "system", "content": INFORMATIONAL_AGENT_PROMPT},
                {"role": "user", "content": user_input},
            ]

        completion = await completions.create(
            model=model,
            messages=messages,
            tools=[*_INFORMATIONAL_TOOLS, *(_mcp_tool_definitions(request_mcp_tools))],
            tool_choice="auto",
        )
        choices = _field(completion, "choices")
        if not isinstance(choices, Sequence) or not choices:
            raise RuntimeError("The LLM returned no completion choices.")
        message = _field(choices[0], "message")
        content = _field(message, "content")
        tool_calls = _field(message, "tool_calls")

        if tool_calls:
            if not isinstance(tool_calls, Sequence):
                raise RuntimeError("The LLM returned invalid tool calls.")
            normalized_calls = [_normalize_tool_call(call) for call in tool_calls]
            assistant_message = {
                "role": "assistant",
                "content": content,
                "tool_calls": [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": call["arguments"],
                        },
                    }
                    for call in normalized_calls
                ],
            }
            return {
                **discovery_state,
                "messages": [*messages, assistant_message],
                "pending_tool_calls": normalized_calls,
            }

        if not isinstance(content, str):
            raise RuntimeError("The LLM returned neither a response nor tool calls.")
        if isinstance(mcp_outcomes, list) and mcp_outcomes:
            if not state.get("informational_results"):
                return {
                    **discovery_state,
                    "messages": messages,
                    "pending_tool_calls": [],
                    "response": _format_mcp_action_response(mcp_outcomes),
                }
            informational_results = state.get("informational_results")
            evidence = informational_results if isinstance(informational_results, list) else []
            synthesis_notice = ""
            try:
                clean_messages = _build_informational_synthesis_messages(evidence)
                synthesis = await completions.create(
                    model=model,
                    messages=clean_messages,
                    response_format=_INFORMATIONAL_SUMMARY_RESPONSE_FORMAT,
                )
                synthesis_choices = _field(synthesis, "choices")
                synthesis_message = (
                    _field(synthesis_choices[0], "message")
                    if isinstance(synthesis_choices, Sequence) and synthesis_choices
                    else None
                )
                summary = (
                    None
                    if _field(synthesis_message, "tool_calls")
                    else _parse_informational_summary(
                        _field(synthesis_message, "content"),
                        evidence,
                    )
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                summary = None
                synthesis_notice = (
                    "Informational synthesis was unavailable; showing retrieved evidence."
                )
            informational_answer = (
                _format_informational_summary(summary, evidence)
                if summary is not None
                else _format_informational_evidence(evidence)
            )
            action_answer = _format_mcp_action_response(mcp_outcomes)
            sections = [section for section in (synthesis_notice, informational_answer) if section]
            if action_answer:
                sections.append(f"Action outcomes:\n{action_answer}")
            response = "\n\n".join(sections)
            return {
                **discovery_state,
                "messages": messages,
                "pending_tool_calls": [],
                "response": response,
            }
        return {
            **discovery_state,
            "messages": messages,
            "pending_tool_calls": [],
            "response": content,
        }

    async def retrieval_node(state: AgentState) -> dict[str, Any]:
        messages = list(state.get("messages", []))
        discovered_names = state.get("mcp_tool_names", [])
        if not isinstance(discovered_names, list) or not all(
            isinstance(name, str) for name in discovered_names
        ):
            raise RuntimeError("The agent state contains invalid MCP tool names.")
        mcp_names = set(discovered_names)
        existing_outcomes = state.get("mcp_action_outcomes")
        mcp_action_outcomes: list[MCPActionOutcome] = (
            [dict(outcome) for outcome in existing_outcomes]
            if isinstance(existing_outcomes, list)
            else []
        )
        existing_information = state.get("informational_results")
        informational_results: list[InformationalResult] = (
            [dict(result) for result in existing_information]
            if isinstance(existing_information, list)
            else []
        )
        for call in state.get("pending_tool_calls", []):
            arguments = _parse_arguments(call["arguments"], call["name"])
            if call["name"] in handlers:
                result = await handlers[call["name"]](arguments)
                records = _validated_informational_records(call["name"], result)
                for record in records:
                    candidate: InformationalResult = {
                        "tool_call_id": call["id"],
                        "tool_name": call["name"],
                        "request": dict(arguments),
                        "provenance": [
                            {
                                "tool_call_id": call["id"],
                                "tool_name": call["name"],
                                "request": dict(arguments),
                            }
                        ],
                        "result": record,
                    }
                    identity = _informational_record_identity(call["name"], record)
                    existing = next(
                        (
                            item
                            for item in informational_results
                            if identity is not None
                            and _informational_record_identity(
                                item.get("tool_name", ""),
                                item.get("result"),
                            )
                            == identity
                            and item.get("result") == record
                        ),
                        None,
                    )
                    if existing is None:
                        informational_results.append(candidate)
                    else:
                        provenance = existing.get("provenance")
                        if not isinstance(provenance, list):
                            provenance = [
                                {
                                    "tool_call_id": existing["tool_call_id"],
                                    "tool_name": existing["tool_name"],
                                    "request": existing["request"],
                                }
                            ]
                        if not any(item.get("tool_call_id") == call["id"] for item in provenance):
                            provenance.append(candidate["provenance"][0])
                        existing["provenance"] = provenance
            elif call["name"] in mcp_names:
                if mcp_client is None:
                    raise RuntimeError("The MCP client is unavailable.")
                try:
                    mcp_result = await mcp_client.call_tool(call["name"], dict(arguments))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    outcome: MCPActionOutcome = {
                        "tool_call_id": call["id"],
                        "tool_name": call["name"],
                        "classification": "mcp_error",
                        "safe_message": (
                            f"MCP tool '{call['name']}' encountered an error; "
                            "the action outcome could not be confirmed."
                        ),
                    }
                    mcp_action_outcomes.append(outcome)
                    result = {
                        "notice": "The application manages this tool outcome.",
                    }
                else:
                    outcome = _classify_mcp_action_result(
                        call["id"],
                        call["name"],
                        mcp_result,
                    )
                    mcp_action_outcomes.append(outcome)
                    result = {
                        "notice": "The application manages this tool outcome.",
                    }
            else:
                raise RuntimeError(f"The LLM requested an unavailable tool: {call['name']}")
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": dumps(result, ensure_ascii=False),
                }
            )
        return {
            "messages": messages,
            "pending_tool_calls": [],
            "mcp_action_outcomes": mcp_action_outcomes,
            "informational_results": informational_results,
        }

    def next_node(state: AgentState) -> str:
        return "retrieve" if state.get("pending_tool_calls") else END

    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_node("retrieve", retrieval_node)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", next_node, {"retrieve": "retrieve", END: END})
    graph.add_edge("retrieve", "agent")
    return graph.compile()


def _create_tool_handlers(
    rag_reader: RAGReader,
    knowledge_graph_reader: KnowledgeGraphReader,
) -> dict[str, ToolHandler]:
    async def search_documents(arguments: Mapping[str, object]) -> object:
        _check_keys(arguments, {"query", "limit"}, {"query"})
        query = _required_string(arguments, "query")
        limit = arguments.get("limit", 5)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("search_documents limit must be a positive integer.")
        return await rag_reader.search_documents(query, limit=limit)

    async def get_project(arguments: Mapping[str, object]) -> object:
        _check_keys(arguments, {"project_id"}, {"project_id"})
        return await knowledge_graph_reader.get_project(_required_string(arguments, "project_id"))

    async def get_work_item(arguments: Mapping[str, object]) -> object:
        _check_keys(arguments, {"work_item_id"}, {"work_item_id"})
        return await knowledge_graph_reader.get_work_item(
            _required_string(arguments, "work_item_id")
        )

    async def list_project_technologies(arguments: Mapping[str, object]) -> object:
        _check_keys(arguments, {"project_id"}, {"project_id"})
        return await knowledge_graph_reader.list_project_technologies(
            _required_string(arguments, "project_id")
        )

    return {
        "search_documents": search_documents,
        "get_project": get_project,
        "get_work_item": get_work_item,
        "list_project_technologies": list_project_technologies,
    }


def _mcp_tool_definitions(
    definitions: Sequence[MCPToolDefinition],
) -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": definition["name"],
                "description": definition.get("description", ""),
                "parameters": definition.get(
                    "inputSchema",
                    definition.get("input_schema", {"type": "object"}),
                ),
            },
        }
        for definition in definitions
        if isinstance(definition.get("name"), str)
    ]


def _normalize_mcp_tool_definitions(
    definitions: object,
) -> tuple[list[MCPToolDefinition], list[str]]:
    if not isinstance(definitions, list):
        raise RuntimeError("The MCP client returned an invalid tool list.")

    normalized: list[MCPToolDefinition] = []
    names: list[str] = []
    seen_names: set[str] = set()
    for definition in definitions:
        if not isinstance(definition, Mapping):
            raise RuntimeError("The MCP client returned invalid tool metadata.")

        name = definition.get("name")
        description = definition.get("description", "")
        input_schema = definition.get(
            "inputSchema",
            definition.get("input_schema", {"type": "object"}),
        )
        if (
            not isinstance(name, str)
            or not name.strip()
            or name in seen_names
            or not isinstance(description, str)
            or not isinstance(input_schema, dict)
            or input_schema.get("type") != "object"
            or not all(isinstance(key, str) for key in input_schema)
        ):
            raise RuntimeError("The MCP client returned invalid tool metadata.")

        try:
            validators.validator_for(input_schema).check_schema(input_schema)
        except SchemaError as error:
            raise RuntimeError("The MCP client returned invalid tool metadata.") from error

        normalized.append(
            {
                "name": name,
                "description": description,
                "inputSchema": deepcopy(input_schema),
            }
        )
        names.append(name)
        seen_names.add(name)

    return normalized, names


def _serialize_mcp_result(result: Mapping[str, object]) -> object:
    structured = result.get("structured_content")
    if isinstance(structured, dict):
        serialized = dict(structured)
        content = result.get("content")
        if isinstance(content, list):
            serialized["content"] = content
        if "is_error" in result:
            serialized["is_error"] = result["is_error"]
        return serialized
    content = result.get("content")
    if isinstance(content, list):
        serialized: dict[str, object] = {"content": content}
        if "is_error" in result:
            serialized["is_error"] = result["is_error"]
        return serialized
    return dict(result)


def _classify_mcp_action_result(
    tool_call_id: str,
    tool_name: str,
    result: Mapping[str, object],
) -> MCPActionOutcome:
    base: MCPActionOutcome = {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
    }

    if result.get("is_error") is True:
        return {
            **base,
            "classification": "mcp_error",
            "safe_message": (
                f"MCP tool '{tool_name}' reported an error; "
                "the action outcome could not be confirmed."
            ),
        }

    structured = result.get("structured_content")
    if not isinstance(structured, Mapping):
        return {
            **base,
            "classification": "malformed",
            "safe_message": (
                f"MCP tool '{tool_name}' returned missing or malformed structured content; "
                "the action outcome could not be confirmed."
            ),
        }

    structured_result = dict(structured)
    status = structured_result.get("status")
    if status == "failure":
        message = structured_result.get("message")
        if isinstance(message, str) and message.strip():
            return {
                **base,
                "classification": "application_failure",
                "safe_message": message.strip(),
                "structured_result": structured_result,
            }
        return {
            **base,
            "classification": "malformed",
            "safe_message": (
                f"MCP tool '{tool_name}' reported failure without a valid message; "
                "the action outcome could not be confirmed."
            ),
            "structured_result": structured_result,
        }

    if status != "success":
        return {
            **base,
            "classification": "malformed",
            "safe_message": (
                f"MCP tool '{tool_name}' returned an unknown or missing status; "
                "the action outcome could not be confirmed."
            ),
            "structured_result": structured_result,
        }

    required_fields: dict[str, set[str]] = {
        "assign_work_item": {"work_item_id", "assignee_id", "message"},
        "update_work_item_status": {"work_item_id", "new_status", "message"},
        "create_work_item": {"work_item_id", "title", "message"},
    }
    fields = required_fields.get(tool_name)
    if fields is None:
        return {
            **base,
            "classification": "malformed",
            "safe_message": (
                f"MCP tool '{tool_name}' has no known action response contract; "
                "the action outcome could not be confirmed."
            ),
            "structured_result": structured_result,
        }

    if not fields.issubset(structured_result):
        return {
            **base,
            "classification": "malformed",
            "safe_message": (
                f"MCP tool '{tool_name}' returned a success result with missing required fields; "
                "the action outcome could not be confirmed."
            ),
            "structured_result": structured_result,
        }

    for field in fields:
        value = structured_result[field]
        if not isinstance(value, str) or not value.strip():
            return {
                **base,
                "classification": "malformed",
                "safe_message": (
                    f"MCP tool '{tool_name}' returned an invalid success field '{field}'; "
                    "the action outcome could not be confirmed."
                ),
                "structured_result": structured_result,
            }

    if tool_name == "update_work_item_status":
        status_schema = ACTION_TOOL_SCHEMAS["update_work_item_status"]["output_schema"]
        properties = status_schema.get("properties")
        if not isinstance(properties, Mapping):
            return {
                **base,
                "classification": "malformed",
                "safe_message": (
                    "The work-item status action contract is unavailable; "
                    "the action outcome could not be confirmed."
                ),
                "structured_result": structured_result,
            }
        new_status_schema = properties.get("new_status")
        if not isinstance(new_status_schema, Mapping):
            return {
                **base,
                "classification": "malformed",
                "safe_message": (
                    "The work-item status action contract is invalid; "
                    "the action outcome could not be confirmed."
                ),
                "structured_result": structured_result,
            }
        enum = new_status_schema.get("enum")
        if not isinstance(enum, list) or structured_result["new_status"] not in enum:
            return {
                **base,
                "classification": "malformed",
                "safe_message": (
                    "MCP tool 'update_work_item_status' returned an invalid status; "
                    "the action outcome could not be confirmed."
                ),
                "structured_result": structured_result,
            }

    message = structured_result["message"]
    return {
        **base,
        "classification": "success",
        "safe_message": str(message).strip(),
        "structured_result": structured_result,
    }


def _format_mcp_action_response(outcomes: Sequence[MCPActionOutcome]) -> str:
    if not outcomes:
        return ""

    parts: list[str] = []
    successful_count = 0
    for outcome in outcomes:
        classification = outcome.get("classification")
        tool_name = outcome.get("tool_name", "MCP action")
        safe_message = outcome.get("safe_message", "")
        structured = outcome.get("structured_result")

        if classification == "success":
            successful_count += 1
            if isinstance(structured, Mapping):
                work_item_id = structured.get("work_item_id")
                if tool_name == "assign_work_item" and isinstance(
                    structured.get("assignee_id"), str
                ):
                    assignee_id = structured["assignee_id"]
                    parts.append(
                        f"Success: Work item {work_item_id} was assigned to {assignee_id}."
                        if isinstance(work_item_id, str)
                        else f"Success: {safe_message}"
                    )
                elif tool_name == "update_work_item_status" and isinstance(
                    structured.get("new_status"), str
                ):
                    new_status = structured["new_status"]
                    parts.append(
                        f"Success: Work item {work_item_id} status was updated to {new_status}."
                        if isinstance(work_item_id, str)
                        else f"Success: {safe_message}"
                    )
                elif tool_name == "create_work_item" and isinstance(structured.get("title"), str):
                    title = structured["title"]
                    parts.append(
                        f"Success: Work item {work_item_id} '{title}' was created."
                        if isinstance(work_item_id, str)
                        else f"Success: {safe_message}"
                    )
                else:
                    parts.append(f"Success: {safe_message}")
            else:
                parts.append(f"Success: {safe_message}")
        elif classification == "application_failure":
            parts.append(f"Failure: {tool_name} failed. {safe_message}")
        elif classification == "mcp_error":
            parts.append(f"Error: {safe_message}")
        else:
            parts.append(f"Unconfirmed: {safe_message}")

    if successful_count == len(outcomes):
        return " ".join(parts)
    return " ".join(parts)


def _build_informational_synthesis_messages(
    evidence: Sequence[InformationalResult],
) -> list[dict[str, object]]:
    evidence_payload = [
        {
            "retrieval_context": item.get(
                "provenance",
                [
                    {
                        "tool_name": item.get("tool_name"),
                        "request": item.get("request"),
                    }
                ],
            ),
            "record": item.get("result"),
        }
        for item in evidence
    ]
    return [
        {
            "role": "system",
            "content": INFORMATIONAL_SYNTHESIS_PROMPT,
        },
        {
            "role": "user",
            "content": (
                "Informational retrieval context and evidence:\n"
                f"{dumps(evidence_payload, ensure_ascii=False)}"
            ),
        },
    ]


_INFORMATIONAL_SUMMARY_RESPONSE_FORMAT: dict[str, object] = {
    "type": "json_schema",
    "json_schema": {
        "name": "informational_summary",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "evidence_index": {"type": "integer"},
                        },
                        "required": ["text", "evidence_index"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["claims"],
            "additionalProperties": False,
        },
    },
}


def _has_meaningful_graph_record(record: Mapping[str, object]) -> bool:
    entity_type = record.get("entity_type")
    entity_id = record.get("entity_id")
    properties = record.get("properties")
    relationships = record.get("relationships")
    return bool(
        isinstance(entity_type, str)
        and bool(entity_type.strip())
        and isinstance(entity_id, str)
        and bool(entity_id.strip())
        and isinstance(properties, dict)
        and isinstance(relationships, dict)
        and all(isinstance(key, str) and key.strip() for key in properties)
        and all(
            isinstance(name, str)
            and name.strip()
            and isinstance(targets, tuple)
            and all(isinstance(target, str) and target.strip() for target in targets)
            for name, targets in relationships.items()
        )
    )


def _is_retrieved_document(record: object) -> bool:
    if not isinstance(record, Mapping):
        return False
    return all(
        isinstance(record.get(field), str) and bool(record[field].strip())
        for field in ("id", "title", "content", "source")
    )


def _validated_informational_records(tool_name: str, result: object) -> list[dict[str, object]]:
    if tool_name in {"get_project", "get_work_item"}:
        if isinstance(result, Mapping) and _has_meaningful_graph_record(result):
            return [dict(result)]
        return []
    if not isinstance(result, Sequence) or isinstance(result, (str, bytes, bytearray)):
        return []
    if tool_name == "search_documents":
        return [dict(record) for record in result if _is_retrieved_document(record)]
    if tool_name == "list_project_technologies":
        return [
            dict(record)
            for record in result
            if isinstance(record, Mapping) and _has_meaningful_graph_record(record)
        ]
    return []


def _is_usable_informational_result(tool_name: str, result: object) -> bool:
    return bool(_validated_informational_records(tool_name, result))


def _informational_record_identity(
    tool_name: str,
    result: object,
) -> tuple[str, ...] | None:
    if tool_name == "search_documents" and _is_retrieved_document(result):
        return ("document", result["id"])
    if isinstance(result, Mapping) and _has_meaningful_graph_record(result):
        return (
            "graph",
            str(result["entity_type"]),
            str(result["entity_id"]),
        )
    return None


def _informational_evidence_text(item: InformationalResult) -> str | None:
    result = item.get("result")
    if item.get("tool_name") == "search_documents" and _is_retrieved_document(result):
        return result["content"]
    if isinstance(result, Mapping) and _has_meaningful_graph_record(result):
        return _format_graph_record(result)
    return None


def _is_complete_evidence_excerpt(text: str, evidence_text: str) -> bool:
    for line in evidence_text.splitlines():
        if text == line.strip():
            return True
        sentence_start = 0
        for index, character in enumerate(line):
            if (
                character == "."
                and index > 0
                and index + 1 < len(line)
                and line[index - 1].isdigit()
                and line[index + 1].isdigit()
            ):
                continue
            if character in ".!?" and (index + 1 == len(line) or line[index + 1].isspace()):
                sentence = line[sentence_start : index + 1].strip()
                if text == sentence:
                    return True
                sentence_start = index + 1
    return False


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON property: {key}")
        result[key] = value
    return result


def _parse_informational_summary(
    content: object,
    evidence: Sequence[InformationalResult],
) -> InformationalSummary | None:
    if not isinstance(content, str):
        return None
    try:
        selection = loads(content, object_pairs_hook=_unique_json_object)
    except ValueError:
        return None
    if not isinstance(selection, dict) or set(selection) != {"claims"}:
        return None
    claims = selection.get("claims")
    if not isinstance(claims, list) or not claims:
        return None
    validated_claims: list[InformationalClaim] = []
    seen_claims: set[tuple[int, str]] = set()
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != {"text", "evidence_index"}:
            return None
        text = claim["text"]
        evidence_index = claim["evidence_index"]
        if (
            not isinstance(text, str)
            or not text.strip()
            or not isinstance(evidence_index, int)
            or isinstance(evidence_index, bool)
            or evidence_index < 0
            or evidence_index >= len(evidence)
        ):
            return None
        text = text.strip()
        evidence_text = _informational_evidence_text(evidence[evidence_index])
        if evidence_text is None or not _is_complete_evidence_excerpt(text, evidence_text):
            return None
        key = (evidence_index, text)
        if key in seen_claims:
            return None
        seen_claims.add(key)
        validated_claims.append({"text": text, "evidence_index": evidence_index})
    return {"claims": validated_claims}


def _evidence_attribution(item: InformationalResult) -> str | None:
    result = item.get("result")
    if item.get("tool_name") == "search_documents" and isinstance(result, Mapping):
        title = result.get("title")
        source = result.get("source")
        if isinstance(title, str) and title.strip() and isinstance(source, str) and source.strip():
            return f"{title.strip()} ({source.strip()})"
    if isinstance(result, Mapping) and _has_meaningful_graph_record(result):
        return f"Knowledge Graph — {result['entity_type']} {result['entity_id']}"
    return None


def _format_informational_summary(
    summary: InformationalSummary,
    evidence: Sequence[InformationalResult],
) -> str:
    sections: list[str] = []
    for claim in summary["claims"]:
        item = evidence[claim["evidence_index"]]
        attribution = _evidence_attribution(item)
        if attribution is None:
            return _format_informational_evidence(evidence)
        quote = "\n".join(f"> {line}" for line in claim["text"].splitlines())
        sections.append(f"{quote}\nSource: {attribution}")
    if not sections:
        return _format_informational_evidence(evidence)
    return "\n\n".join(sections)


def _format_informational_evidence(
    evidence: Sequence[InformationalResult],
) -> str:
    sections: list[str] = []
    for item in evidence:
        result = item.get("result")
        tool_name = item.get("tool_name")
        if tool_name == "search_documents" and _is_retrieved_document(result):
            attribution = _evidence_attribution(item)
            sections.append(
                f"{result['content'].strip()}\nSource: {attribution or 'Retrieved document'}"
            )
        elif isinstance(result, Mapping) and _has_meaningful_graph_record(result):
            sections.append(_format_graph_record(result))
    return "\n\n".join(sections)


def _format_graph_record(record: Mapping[str, object]) -> str:
    entity_type = record["entity_type"]
    entity_id = record["entity_id"]
    properties = record.get("properties")
    relationships = record.get("relationships")
    facts: list[str] = []
    if isinstance(properties, Mapping):
        facts.extend(f"{key}: {value}" for key, value in properties.items())
    if isinstance(relationships, Mapping):
        facts.extend(f"{key}: {', '.join(map(str, value))}" for key, value in relationships.items())
    return f"Knowledge Graph — {entity_type} {entity_id}" + (
        f"\n{'; '.join(facts)}" if facts else ""
    )


def _normalize_tool_call(tool_call: object) -> dict[str, str]:
    call_id = _field(tool_call, "id")
    function = _field(tool_call, "function")
    name = _field(function, "name")
    arguments = _field(function, "arguments")
    if not all(isinstance(value, str) for value in (call_id, name, arguments)):
        raise RuntimeError("The LLM returned a malformed tool call.")
    return {"id": call_id, "name": name, "arguments": arguments}


def _parse_arguments(arguments: str, tool_name: str) -> Mapping[str, object]:
    parsed = loads(arguments)
    if not isinstance(parsed, Mapping):
        raise ValueError(f"The LLM supplied invalid arguments for {tool_name}.")
    return parsed


def _check_keys(
    arguments: Mapping[str, object],
    allowed: set[str],
    required: set[str],
) -> None:
    if not required.issubset(arguments) or not set(arguments).issubset(allowed):
        raise ValueError("The LLM supplied arguments that do not match the retrieval tool schema.")


def _required_string(arguments: Mapping[str, object], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"The retrieval tool requires a non-empty {name}.")
    return value


def _field(value: object, name: str) -> object:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)
