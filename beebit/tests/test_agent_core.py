from __future__ import annotations

import json
import threading
import time

import pytest
from PIL import Image

from beebit.agent.context import compact_trigger_tokens, estimate_messages_tokens, should_compact
from beebit.agent.messages import assistant_message, system_message, tool_message, to_anthropic, to_openai, user_message
from beebit.agent.prompt import build_system_prompt
from beebit.agent.providers import AnthropicClient, ModelError, ModelResponse, OpenAIClient, anthropic_url, openai_url, parse_anthropic_sse, parse_openai_sse
from beebit.agent.loop import AgentLoop
from beebit.agent.session import SessionState, SessionStore
from beebit.agent.settings import AgentSettings
from beebit.agent.tools import DECIDE_TOOL_NAMES, Toolbox
from beebit.dispatcher.contracts import validate_decide_payload, validate_execute_payload, validate_submission
from beebit.dispatcher.output_parser import extract_json_object, serialization_diagnostic
from beebit.dispatcher.runtime.agent_process import AgentProcess
from beebit.dispatcher.runtime.workspace import WorkspaceManager


def _settings(base_url: str, provider: str = "openai") -> AgentSettings:
    return AgentSettings(provider=provider, base_url=base_url, model="test-model", api_key="secret")


def test_provider_urls_accept_base_v1_and_full_endpoint() -> None:
    assert openai_url(_settings("https://api.deepseek.com/v1")) == "https://api.deepseek.com/v1/chat/completions"
    assert openai_url(_settings("https://api.deepseek.com")) == "https://api.deepseek.com/v1/chat/completions"
    assert openai_url(_settings("https://x/v1/chat/completions")) == "https://x/v1/chat/completions"
    assert anthropic_url(_settings("https://api.deepseek.com/anthropic", "anthropic")) == "https://api.deepseek.com/anthropic/v1/messages"
    assert anthropic_url(_settings("https://api.anthropic.com", "anthropic")) == "https://api.anthropic.com/v1/messages"


def test_messages_convert_to_openai_and_anthropic_tool_transactions() -> None:
    messages = [
        system_message("system"),
        user_message("inspect"),
        assistant_message("", [{"id": "c1", "name": "bash", "arguments": {"command": "id"}}]),
        tool_message("c1", "bash", "uid=0"),
    ]

    openai = to_openai(messages)
    assert openai[2]["tool_calls"][0]["function"]["name"] == "bash"
    assert openai[3] == {"role": "tool", "tool_call_id": "c1", "content": "uid=0"}

    system, anthropic = to_anthropic(messages)
    assert system == "system"
    assert anthropic[1]["content"][0]["type"] == "tool_use"
    assert anthropic[2]["content"][0]["type"] == "tool_result"
    assert anthropic[2]["content"][0]["tool_use_id"] == "c1"


def test_empty_assistant_turns_are_dropped_from_provider_payloads() -> None:
    messages = [
        system_message("system"),
        user_message("first"),
        assistant_message(""),
        user_message("second"),
    ]
    openai_messages = to_openai(messages)
    assert [m["role"] for m in openai_messages] == ["system", "user", "user"]
    assert all(m.get("content") is not None for m in openai_messages)

    _, anthropic_messages = to_anthropic(messages)
    assert all(m["role"] != "assistant" for m in anthropic_messages)


def test_loop_retries_an_empty_model_response_without_persisting_it(tmp_path) -> None:
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    client = _ScriptedClient([ModelResponse(text=""), ModelResponse(text="plain final answer")])
    session = SessionState("sys")
    loop = AgentLoop(
        settings, client, Toolbox(tmp_path),
        session, SessionStore(tmp_path / "session.json"), lambda _event: None, threading.Event(),
    )

    text = loop.run("do the step")

    assert text == "plain final answer"
    assert len(client.calls) == 2
    assert not any(
        m.get("role") == "assistant" and not (m.get("content") or "").strip()
        for m in session.messages
    )


def test_loop_gives_up_after_repeated_empty_model_responses(tmp_path) -> None:
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    client = _ScriptedClient([ModelResponse(text="") for _ in range(3)])
    session = SessionState("sys")
    loop = AgentLoop(
        settings, client, Toolbox(tmp_path),
        session, SessionStore(tmp_path / "session.json"), lambda _event: None, threading.Event(),
    )

    with pytest.raises(ModelError):
        loop.run("do the step")
    assert len(client.calls) == 3


def test_toolbox_write_read_edit_grep_find_ls(tmp_path) -> None:
    toolbox = Toolbox(tmp_path)
    assert "Successfully wrote" in toolbox.execute("write", {"path": "notes/a.txt", "content": "alpha\nbeta\n"}).content
    assert "beta" in toolbox.execute("read", {"path": "notes/a.txt"}).content
    edited = toolbox.execute("edit", {"path": "notes/a.txt", "edits": [{"oldText": "beta", "newText": "BETA"}]})
    assert not edited.is_error
    assert "BETA" in toolbox.execute("read", {"path": "notes/a.txt"}).content
    assert "BETA" in toolbox.execute("grep", {"pattern": "BETA", "path": "."}).content
    assert "notes/a.txt" in toolbox.execute("find", {"pattern": "*.txt", "path": "."}).content
    assert "notes/" in toolbox.execute("ls", {"path": "."}).content


def test_bash_tool_runs_in_workspace(tmp_path) -> None:
    toolbox = Toolbox(tmp_path)
    result = toolbox.execute("bash", {"command": "echo hello"})
    assert not result.is_error
    payload = json.loads(result.content)
    assert "hello" in payload["output"]
    assert payload["status"] == "success"


def test_output_parser_is_strict_and_reports_syntax_diagnostic() -> None:
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('prose before\n```json\n{"a": 1}\n```') == {"a": 1}
    for bad in ('{"a": 1, "a": 2}', '{"a": 1} {"b": 2}', '{"a": ', '{"accepted": true, "data": {"x": NaN}}'):
        with pytest.raises(ValueError):
            extract_json_object(bad)
    assert "closing delimiters" in serialization_diagnostic('{"a": {"b": 1}')


def test_decide_and_execute_contracts() -> None:
    assert validate_decide_payload({"accepted": True, "data": {}}, open_steps_empty=False, max_steps=3)[0] == "noop"
    kind, data = validate_decide_payload(
        {"accepted": True, "data": {"steps": [{"from": ["f001"], "description": "next"}]}},
        open_steps_empty=False, max_steps=3,
    )
    assert kind == "mutations" and data["steps"][0]["priority"] == 0
    kind, data = validate_decide_payload(
        {"accepted": True, "data": {"complete": {"goal_id": "g001", "from": ["f001"], "description": "done"}}},
        open_steps_empty=False, max_steps=3,
    )
    assert kind == "complete" and data["goal_id"] == "g001"
    with pytest.raises(ValueError):
        validate_decide_payload({"accepted": True, "data": {}}, open_steps_empty=True, max_steps=3)
    with pytest.raises(ValueError):
        validate_decide_payload(
            {"accepted": True, "data": {"complete": {"goal_id": "g001", "from": ["f001"], "description": "done"}, "steps": []}},
            open_steps_empty=False, max_steps=3,
        )
    kind, data = validate_execute_payload(
        {"accepted": True, "data": {"description": "fact", "findings": [
            {"title": "t", "description": "d", "severity": "high"},
            {"title": "u", "description": "e", "kind": "credential"},
        ]}}
    )
    assert kind == "fact"
    assert [item["kind"] for item in data["findings"]] == ["finding", "credential"]
    assert data["findings"][0]["severity"] == "high"
    kind, data = validate_execute_payload(
        {"accepted": True, "data": {"description": "fact", "finding": {"title": "t", "description": "d", "severity": "high"}}}
    )
    assert kind == "fact" and data["findings"][0]["kind"] == "finding"
    with pytest.raises(ValueError):
        validate_execute_payload(
            {"accepted": True, "data": {"description": "fact", "finding": {"title": "t", "description": "d"}, "findings": []}}
        )
    with pytest.raises(ValueError):
        validate_execute_payload(
            {"accepted": True, "data": {"description": "fact", "findings": [{"title": "t", "description": "d", "severity": "urgent"}]}}
        )
    assert validate_submission({"description": "fact"})[0] == "fact"
    with pytest.raises(ValueError):
        validate_execute_payload({"accepted": True, "data": {"description": "fact", "complete": {}}})
    with pytest.raises(ValueError):
        validate_execute_payload({"accepted": True, "data": {"description": "fact", "finding": {"title": "t", "description": "d", "severity": "urgent"}}})


def test_session_store_roundtrip(tmp_path) -> None:
    path = tmp_path / "session.json"
    store = SessionStore(path)
    state = SessionState(system_prompt="sys")
    state.messages.append(user_message("hello"))
    state.record_usage({"prompt_tokens": 3, "completion_tokens": 2, "cached_tokens": 1})
    store.save(state)

    loaded = store.load("other")
    assert loaded.system_prompt == "sys"
    assert loaded.messages == state.messages
    assert loaded.usage == {"prompt_tokens": 3, "completion_tokens": 2, "cached_tokens": 1}


def test_workspace_manager_paths_and_cleanup(tmp_path) -> None:
    workspace = WorkspaceManager(tmp_path / "sessions", completed_action="remove")
    project_dir = workspace.ensure_running("proj_001")
    assert project_dir.endswith("proj_001")
    assert workspace.session_path("proj_001", "execute", "s001").name == "execute-s001.json"
    assert workspace.needs_completed_cleanup("proj_001")
    assert workspace.cleanup_completed("proj_001")
    assert not workspace.project_dir("proj_001").exists()


def test_agent_settings_mask_and_token_estimate() -> None:
    settings = AgentSettings(api_key="sk-1234567890", model="m", base_url="http://x")
    assert settings.masked_key == "sk-1...7890"
    assert settings.configured
    assert estimate_messages_tokens([user_message("a" * 40)]) > 0


def test_agent_default_context_and_output_follow_pi() -> None:
    settings = AgentSettings(api_key="x", model="deepseek-flash", base_url="https://api.deepseek.com/v1")
    assert settings.context_window == 1_000_000
    assert settings.max_tokens == 32_768


def test_openai_stream_parses_text_tool_deltas_and_usage() -> None:
    lines = [
        '{"choices":[{"delta":{"content":"hel"}}]}',
        '{"choices":[{"delta":{"content":"lo"}}]}',
        '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"bash","arguments":"{\\"command\\":\\"id"}}]}}]}',
        '{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"}"}}]}}]}',
        '{"usage":{"prompt_tokens":10,"completion_tokens":5}}',
        '[DONE]',
    ]
    response = parse_openai_sse(lines)
    assert response.text == "hello"
    assert response.tool_calls[0]["name"] == "bash"
    assert response.tool_calls[0]["arguments"] == {"command": "id"}
    assert response.usage["prompt_tokens"] == 10


def test_anthropic_stream_parses_text_tool_input_and_usage() -> None:
    lines = [
        '{"type":"message_start","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":2}}}',
        '{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
        '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}',
        '{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"c1","name":"bash","input":{}}}',
        '{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"command\\":\\"id\\"}"}}',
        '{"type":"message_delta","usage":{"output_tokens":5},"delta":{"stop_reason":"tool_use"}}',
        '{"type":"message_stop"}',
    ]
    response = parse_anthropic_sse(lines)
    assert response.text == "hello"
    assert response.tool_calls[0]["arguments"] == {"command": "id"}
    assert response.usage == {"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": 2}


def test_usage_based_compaction_trigger_and_parallel_tool_flags(tmp_path) -> None:
    settings = AgentSettings(api_key="x", model="m", base_url="http://x", context_window=100000)
    messages = [user_message("small")]
    assert compact_trigger_tokens(settings) == 80000
    assert not should_compact(messages, settings, last_prompt_tokens=79000)
    assert should_compact(messages, settings, last_prompt_tokens=81000)
    assert not should_compact(messages, settings, last_prompt_tokens=1000)
    assert should_compact(messages, settings, last_prompt_tokens=99000)

    toolbox = Toolbox(tmp_path)
    assert toolbox.is_parallel_safe("read")
    assert toolbox.is_parallel_safe("grep")
    assert toolbox.is_parallel_safe("find")
    assert toolbox.is_parallel_safe("ls")
    assert not toolbox.is_parallel_safe("bash")
    assert not toolbox.is_parallel_safe("write")
    assert not toolbox.is_parallel_safe("edit")


class _JsonResponse:
    headers = {"content-type": "application/json"}

    def json(self):
        return {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "non-sse fallback"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        }

    def close(self) -> None:
        return None


def test_streaming_client_accepts_200_non_sse_gateway(monkeypatch) -> None:
    client = OpenAIClient(AgentSettings(api_key="x", model="m", base_url="http://x"))
    monkeypatch.setattr(client, "_open_stream", lambda *_args, **_kwargs: _JsonResponse())
    response = client.chat([{"role": "user", "content": "hi"}], [], stream=True)
    assert response.text == "non-sse fallback"
    assert response.usage["prompt_tokens"] == 7


class _AnthropicJsonResponse:
    headers = {"content-type": "application/json"}

    def json(self):
        return {
            "content": [{"type": "text", "text": "anthropic non-sse fallback"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 1},
        }

    def close(self) -> None:
        return None


def test_anthropic_streaming_client_accepts_200_non_sse_gateway(monkeypatch) -> None:
    client = AnthropicClient(AgentSettings(provider="anthropic", api_key="x", model="m", base_url="http://x"))
    monkeypatch.setattr(client, "_open_stream", lambda *_args, **_kwargs: _AnthropicJsonResponse())
    response = client.chat([{"role": "user", "content": "hi"}], [], stream=True)
    assert response.text == "anthropic non-sse fallback"
    assert response.usage["prompt_tokens"] == 3


def test_sequential_tool_timeout_backfills_tool_results(tmp_path) -> None:
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    session = SessionState("sys")
    loop = AgentLoop(
        settings,
        object(),
        Toolbox(tmp_path),
        session,
        SessionStore(tmp_path / "session.json"),
        lambda _event: None,
        threading.Event(),
    )
    calls = [
        {"id": "c1", "name": "write", "arguments": {"path": "a.txt", "content": "a"}},
        {"id": "c2", "name": "write", "arguments": {"path": "b.txt", "content": "b"}},
    ]

    loop._execute_tool_calls(calls, time.monotonic() - 1)

    results = [message for message in session.messages if message.get("role") == "tool"]
    assert [message["tool_call_id"] for message in results] == ["c1", "c2"]
    assert all(message["is_error"] for message in results)


class _ToolCaptureClient:
    def __init__(self) -> None:
        self.names: list[str] = []

    def chat(self, messages, tools, **kwargs):
        self.names = [tool["name"] for tool in tools]
        return ModelResponse(text="done")


def test_tool_allowlist_filters_and_rejects(tmp_path) -> None:
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    client = _ToolCaptureClient()
    loop = AgentLoop(
        settings,
        client,
        Toolbox(tmp_path),
        SessionState("sys"),
        SessionStore(tmp_path / "session.json"),
        lambda _event: None,
        threading.Event(),
    )

    loop._call_model(
        [{"role": "user", "content": "x"}],
        tools_enabled=True,
        allowed_tools={"read", "grep", "find", "ls"},
        deadline=None,
    )
    assert sorted(client.names) == ["find", "grep", "ls", "read"]

    loop._allowed_tools = {"read", "grep", "find", "ls"}
    result = loop._execute_tool({"name": "bash", "arguments": {"command": "id"}}, None)
    assert result.is_error
    assert "not allowed" in result.content


def test_agent_worker_argv_keeps_workspace_out_of_sys_path() -> None:
    argv = AgentProcess._worker_argv()
    assert "-P" in argv
    assert argv[-2:] == ["-m", "beebit.agent.worker"]


def test_decide_system_prompt_has_graph_and_write_tools() -> None:
    decide_prompt = build_system_prompt("/tmp/ws", phase="decide")
    assert 'graph(query="overview")' in decide_prompt
    for tool_name in ("add_step", "update_step", "abandon_step", "add_subgoal", "delete_subgoal", "complete_goal"):
        assert tool_name in decide_prompt
    assert "Do not read workspace files" in decide_prompt
    execute_prompt = build_system_prompt("/tmp/ws", phase="execute")
    assert "submit_fact" in execute_prompt
    assert "/tmp/ws" in execute_prompt


def _fgs_snapshot() -> dict:
    return {
        "project": {"id": "p1", "title": "demo", "status": "active"},
        "facts": [
            {"id": "origin", "description": "start"},
            {"id": "f001", "description": "SQL injection confirmed on /search"},
        ],
        "goals": [
            {"id": "g001", "description": "find the flag", "parent_goal_id": None, "status": "active", "priority": 0, "from": []}
        ],
        "steps": [
            {
                "id": "s001",
                "from": ["origin"],
                "to": "f001",
                "description": "scan the search endpoint",
                "goal_id": "g001",
                "priority": 0,
                "worker": "beebit",
                "abandoned": False,
                "concluded_at": "2026-01-01T00:01:00Z",
            }
        ],
        "findings": [
            {"id": "v001", "title": "SQLi", "description": "confirmed", "severity": "high", "kind": "finding", "data": {}, "fact_id": "f001"}
        ],
        "hints": [
            {"id": "h001", "content": "look at the search form", "creator": "human", "created_at": "2026-01-01T00:00:00Z"}
        ],
    }


def test_graph_tool_queries_structured_snapshot(tmp_path) -> None:
    graph_path = tmp_path / ".beebit" / "graph.json"
    graph_path.parent.mkdir(parents=True)
    graph_path.write_text(json.dumps(_fgs_snapshot()), encoding="utf-8")

    toolbox = Toolbox(tmp_path, include_graph=True)
    overview = json.loads(toolbox.execute("graph", {"query": "overview"}).content)
    assert overview["counts"] == {
        "facts": 2, "goals": 1, "active_goals": 1, "completed_goals": 0,
        "steps": 1, "open_steps": 0, "findings": 1, "hints": 1,
    }
    assert overview["goals"][0]["description"] == "find the flag"

    fact = json.loads(toolbox.execute("graph", {"query": "get", "id": "f001"}).content)
    assert fact["type"] == "fact"
    assert "SQL injection" in fact["description"]
    assert fact["incoming_steps"][0]["id"] == "s001"
    assert fact["findings"][0]["id"] == "v001"

    goal = json.loads(toolbox.execute("graph", {"query": "get", "id": "g001"}).content)
    assert goal["type"] == "goal" and goal["steps"][0]["id"] == "s001"

    search = json.loads(toolbox.execute("graph", {"query": "search", "text": "SQL"}).content)
    assert search["count"] == 2  # fact + finding

    neighbors = json.loads(toolbox.execute("graph", {"query": "neighbors", "id": "f001"}).content)
    assert "s001" in [step["id"] for step in neighbors["steps"]]
    assert "v001" in [finding["id"] for finding in neighbors["findings"]]
    assert "g001" in [goal["id"] for goal in neighbors["goals"]]


def test_graph_and_submit_fact_require_explicit_opt_in(tmp_path) -> None:
    plain = Toolbox(tmp_path)
    assert plain.execute("graph", {"query": "overview"}).is_error
    assert plain.execute("submit_fact", {"description": "x"}).is_error
    assert plain.execute("add_step", {"from": ["origin"], "description": "x"}).is_error
    decided = Toolbox(tmp_path, include_graph=True)
    assert decided.execute("submit_fact", {"description": "x"}).is_error
    assert "unknown tool" in decided.execute("submit_fact", {"description": "x"}).content
    executing = Toolbox(tmp_path, include_graph=True, include_submit=True)
    submitted = executing.execute("submit_fact", {"description": "confirmed", "findings": [
        {"title": "t", "description": "d"},
        {"title": "u", "description": "e", "severity": "high", "kind": "flag", "data": {"flag": "x"}},
    ]})
    assert submitted.stop and not submitted.is_error
    assert executing.submission["description"] == "confirmed"
    assert [item["title"] for item in executing.submission["findings"]] == ["t", "u"]
    assert executing.submission["findings"][0]["severity"] == "info"
    bad = executing.execute("submit_fact", {"description": ""})
    assert bad.is_error and not bad.stop
    assert executing.submission["description"] == "confirmed"


def test_graph_tool_bounds_hub_node_queries(tmp_path) -> None:
    steps = [
        {
            "id": f"s{index:03d}",
            "from": ["origin"],
            "to": "f001",
            "description": "branch " * 100,
            "goal_id": "g001",
            "priority": 0,
            "worker": "beebit",
            "abandoned": False,
            "concluded_at": None,
        }
        for index in range(1, 31)
    ]
    snapshot = _fgs_snapshot()
    snapshot["steps"] = steps
    snapshot["facts"] = [
        {"id": "origin", "description": "start"},
        {"id": "f001", "description": "target"},
    ]
    snapshot["findings"] = []
    snapshot["hints"] = []
    graph_path = tmp_path / ".beebit" / "graph.json"
    graph_path.parent.mkdir(parents=True, exist_ok=True)
    graph_path.write_text(json.dumps(snapshot), encoding="utf-8")
    toolbox = Toolbox(tmp_path, include_graph=True)

    fact = json.loads(toolbox.execute("graph", {"query": "get", "id": "origin", "limit": 3}).content)
    assert len(fact["outgoing_steps"]) == 3
    assert fact["truncated"]

    neighbors = json.loads(
        toolbox.execute("graph", {"query": "neighbors", "id": "origin", "limit": 3}).content
    )
    assert len(neighbors["steps"]) == 3
    assert neighbors["truncated"]


def test_read_image_returns_attachment(tmp_path) -> None:
    image = tmp_path / "pixel.png"
    Image.new("RGB", (12, 12), "white").save(image, format="PNG")
    toolbox = Toolbox(tmp_path)

    result = toolbox.execute("read", {"path": "pixel.png"})
    assert not result.is_error
    assert result.images
    assert result.images[0]["mime"] == "image/png"
    assert result.images[0]["data"]
    assert "Attached as an image content block" in result.content

    invalid = toolbox.execute("read", {"path": "pixel.png", "offset": 1})
    assert invalid.is_error


def test_read_image_detects_mime_without_extension(tmp_path) -> None:
    path = tmp_path / "payload.dat"
    Image.new("RGB", (12, 12), "white").save(path, format="PNG")

    result = Toolbox(tmp_path).execute("read", {"path": "payload.dat"})
    assert not result.is_error
    assert result.images[0]["mime"] == "image/png"
    assert result.images[0]["original_mime"] == "image/png"


def test_read_bmp_and_large_image_are_normalized(tmp_path) -> None:
    path = tmp_path / "large.bmp"
    Image.new("RGB", (3000, 120), "white").save(path, format="BMP")

    result = Toolbox(tmp_path).execute("read", {"path": "large.bmp"})
    assert not result.is_error
    info = result.images[0]
    assert info["mime"] in ("image/png", "image/jpeg")
    assert info["original_mime"] == "image/bmp"
    assert info["width"] <= 2048
    assert info["resized"]


def test_image_tool_result_provider_blocks() -> None:
    image = {"mime": "image/png", "data": "aGVsbG8=", "path": "pixel.png", "bytes": 5}
    message = tool_message("c1", "read", "Image attached", images=[image])

    openai_messages = to_openai([message])
    assert openai_messages[0]["role"] == "tool"
    assert openai_messages[1]["role"] == "user"
    assert any(part.get("type") == "image_url" for part in openai_messages[1]["content"])

    _system, anthropic_messages = to_anthropic([message])
    tool_result = anthropic_messages[0]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert any(part.get("type") == "image" for part in tool_result["content"])


def test_anthropic_thinking_request_and_block_roundtrip() -> None:
    settings = AgentSettings(
        provider="anthropic",
        base_url="https://api.anthropic.com",
        model="claude-sonnet-4-5",
        api_key="secret",
        max_tokens=32768,
    )
    client = AnthropicClient(settings)
    payload = client._payload(
        [user_message("hello")],
        [],
        max_tokens=None,
        temperature=None,
        stream=False,
        thinking=True,
    )
    assert payload["thinking"] == {"type": "enabled", "budget_tokens": 8192}
    assert "temperature" not in payload

    thinking = [{"type": "thinking", "thinking": "plan", "signature": "sig"}]
    messages = [
        assistant_message(
            "",
            [{"id": "c1", "name": "bash", "arguments": {"command": "id"}}],
            thinking=thinking,
        )
    ]
    _system, converted = to_anthropic(messages)
    blocks = converted[0]["content"]
    assert blocks[0] == {"type": "thinking", "thinking": "plan", "signature": "sig"}
    assert blocks[1]["type"] == "tool_use"


def test_anthropic_sse_preserves_thinking_and_signature() -> None:
    lines = [
        json.dumps({"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 0}}}),
        json.dumps({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
        json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan"}}),
        json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}}),
        json.dumps({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}),
        json.dumps({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "answer"}}),
        json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}),
        json.dumps({"type": "message_stop"}),
    ]
    response = parse_anthropic_sse(lines)
    assert response.text == "answer"
    assert response.thinking == [{"type": "thinking", "thinking": "plan", "signature": "sig"}]


class _ScriptedClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list[str]] = []

    def chat(self, messages, tools, **kwargs):
        self.calls.append([tool["name"] for tool in tools])
        return self.responses.pop(0)


def test_submit_fact_tool_stops_the_loop_and_returns_the_submission(tmp_path) -> None:
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    client = _ScriptedClient(
        [
            ModelResponse(
                text="",
                tool_calls=[
                    {
                        "id": "c1",
                        "name": "submit_fact",
                        "arguments": {
                            "description": "confirmed fact",
                            "findings": [
                                {"title": "SQLi", "description": "d", "severity": "high", "kind": "security_vulnerability"},
                                {"title": "Leaked hash", "description": "e", "severity": "medium", "kind": "credential"},
                            ],
                        },
                    }
                ],
            ),
            ModelResponse(text="this second response must never be requested"),
        ]
    )
    session = SessionState("sys")
    loop = AgentLoop(
        settings, client, Toolbox(tmp_path, include_graph=True, include_submit=True),
        session, SessionStore(tmp_path / "session.json"), lambda _event: None, threading.Event(),
    )

    text = loop.run("do the step", tools_enabled=True, allowed_tools={"graph", "submit_fact"})

    assert text == "Submitted via submit_fact."
    assert loop.submission["description"] == "confirmed fact"
    assert [item["title"] for item in loop.submission["findings"]] == ["SQLi", "Leaked hash"]
    assert len(client.calls) == 1
    assert "submit_fact" in client.calls[0]
    tool_messages = [m for m in session.messages if m.get("role") == "tool"]
    assert "Fact submitted" in tool_messages[-1]["content"]


def test_submit_fact_is_rejected_when_not_allowed_and_the_loop_continues(tmp_path) -> None:
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    client = _ScriptedClient(
        [
            ModelResponse(
                text="",
                tool_calls=[{"id": "c1", "name": "submit_fact", "arguments": {"description": "nope"}}],
            ),
            ModelResponse(text="plain final answer"),
        ]
    )
    session = SessionState("sys")
    loop = AgentLoop(
        settings, client, Toolbox(tmp_path, include_graph=True, include_submit=True),
        session, SessionStore(tmp_path / "session.json"), lambda _event: None, threading.Event(),
    )

    text = loop.run("do the step", tools_enabled=True, allowed_tools={"graph"})

    assert text == "plain final answer"
    assert loop.submission is None
    assert len(client.calls) == 2
    assert "not allowed" in [m for m in session.messages if m.get("role") == "tool"][-1]["content"]


def test_decide_tools_require_server_configuration(tmp_path) -> None:
    toolbox = Toolbox(tmp_path, include_decide_tools=True)
    names = {spec["name"] for spec in toolbox.specs()}
    assert {"graph", "add_step", "abandon_step", "complete_goal"} <= names
    result = toolbox.execute("add_step", {"from": ["origin"], "description": "x"})
    assert result.is_error
    assert "not configured" in result.content


def test_decide_write_tools_call_server_with_lease_header_and_record_summary(tmp_path, monkeypatch) -> None:
    calls = []

    def fake_http(method, url, payload, headers, timeout=20.0):
        calls.append({"method": method, "url": url, "payload": payload, "headers": headers})
        if url.endswith("/projects/proj_001/steps") and method == "POST":
            return 201, {"id": "s009", "from": payload["from"], "description": payload["description"],
                         "goal_id": payload.get("goal_id"), "priority": payload.get("priority", 0)}
        if url.endswith("/steps/s001") and method == "PATCH":
            if payload.get("abandoned"):
                return 200, {"id": "s001", "abandoned": True}
            return 200, {"id": "s001", "priority": payload.get("priority"), "goal_id": payload.get("goal_id"),
                         "worker": None, "to": None, "abandoned": False}
        if url.endswith("/steps/s002") and method == "PATCH":
            return 409, {"detail": "Claimed steps cannot be updated"}
        if url.endswith("/projects/proj_001/goals") and method == "POST":
            return 201, {"id": "g002", "parent_goal_id": payload["parent_goal_id"], "description": payload["description"]}
        if url.endswith("/goals/g002") and method == "DELETE":
            return 204, None
        if url.endswith("/goals/g001/complete") and method == "POST":
            return 200, {"id": "g001", "status": "completed"}
        raise AssertionError(f"unexpected request {method} {url} {payload}")

    monkeypatch.setattr("beebit.agent.tools._http_json", fake_http)
    toolbox = Toolbox(
        tmp_path, include_decide_tools=True,
        server_url="http://srv:8000/", project_id="proj_001", worker_name="decider",
    )

    added = toolbox.execute("add_step", {"from": ["origin"], "description": "probe", "goal_id": "g001", "priority": 2})
    assert not added.is_error and "s009" in added.content
    updated = toolbox.execute("update_step", {"id": "s001", "priority": 5})
    assert not updated.is_error
    abandoned = toolbox.execute("abandon_step", {"id": "s001"})
    assert not abandoned.is_error and "abandoned" in abandoned.content
    sub = toolbox.execute("add_subgoal", {"description": "stage", "parent_goal_id": "g001"})
    assert not sub.is_error and "g002" in sub.content
    deleted = toolbox.execute("delete_subgoal", {"id": "g002"})
    assert not deleted.is_error
    rejected = toolbox.execute("update_step", {"id": "s002", "priority": 1})
    assert rejected.is_error and "409" in rejected.content and "Claimed" in rejected.content
    completed = toolbox.execute("complete_goal", {"goal_id": "g001", "from": ["f001"], "description": "done"})
    assert completed.stop and not completed.is_error

    summary = toolbox.decision_summary()
    assert summary["used_tools"]
    assert summary["completed_goals"] == ["g001"]
    assert [m["tool"] for m in summary["mutations"]] == [
        "add_step", "update_step", "abandon_step", "add_subgoal", "delete_subgoal", "complete_goal",
    ]
    assert all(call["headers"].get("X-Beebit-Decide-Worker") == "decider" for call in calls)
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "http://srv:8000/projects/proj_001/steps"
    assert calls[0]["payload"]["creator"] == "decider"
    assert calls[0]["payload"]["from"] == ["origin"]
    assert calls[-1]["url"].endswith("/goals/g001/complete")
    assert calls[-1]["payload"]["worker"] == "decider"
    assert calls[-1]["payload"]["from"] == ["f001"]
    assert any(call["method"] == "DELETE" and call["headers"].get("X-Beebit-Decide-Worker") == "decider" for call in calls)


def test_agent_loop_runs_decide_write_tools_and_keeps_going_until_final_text(tmp_path, monkeypatch) -> None:
    recorded = []

    def fake_http(method, url, payload, headers, timeout=20.0):
        recorded.append((method, url, payload))
        return 201, {"id": "s009", "from": ["origin"], "description": "probe", "priority": 0}

    monkeypatch.setattr("beebit.agent.tools._http_json", fake_http)
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    client = _ScriptedClient(
        [
            ModelResponse(text="", tool_calls=[{"id": "c1", "name": "add_step", "arguments": {"from": ["origin"], "description": "probe"}}]),
            ModelResponse(text="Added one step."),
        ]
    )
    toolbox = Toolbox(
        tmp_path, include_decide_tools=True,
        server_url="http://srv:8000", project_id="proj_001", worker_name="decider",
    )
    loop = AgentLoop(
        settings, client, toolbox, SessionState("sys"), SessionStore(tmp_path / "session.json"),
        lambda _event: None, threading.Event(),
    )

    text = loop.run("decide", tools_enabled=True, allowed_tools=set(DECIDE_TOOL_NAMES))

    assert text == "Added one step."
    assert len(client.calls) == 2
    offered = set(client.calls[0])
    assert "add_step" in offered and "complete_goal" in offered
    # The write tools are offered, but no Execute tool leaks into Decide.
    assert "bash" not in offered and "submit_fact" not in offered
    assert len(recorded) == 1 and recorded[0][1].endswith("/projects/proj_001/steps")
    assert toolbox.decision_summary()["used_tools"]
    assert loop.submission is None
