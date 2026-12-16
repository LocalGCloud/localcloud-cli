from __future__ import annotations

from contextlib import asynccontextmanager
import copy
from dataclasses import replace
import io
from pathlib import Path
import subprocess
import threading
import time
from typing import Any

import anyio
import mcp.types as mcp_types
import pytest

import localcloud_cli.mcp_stdio as mcp_module
from localcloud_cli.config import LocalCloudConfig
from localcloud_cli.errors import HostError
from localcloud_cli.mcp_stdio import STATUS_TOOL, McpAdapter, _recovery

DATA_VOLUME = "team-data"
PROJECT = "agent-project-1"
USER = "integration-agent"
CONFIG = LocalCloudConfig(
    data_volume=DATA_VOLUME,
    config_path=None,
    project=PROJECT,
    user=USER,
    services=None,
    data="persistent",
    image="agentcloud/localcloud:latest",
    memory="4g",
    docker_socket=False,
    transparent_network=False,
    environment={},
    container_name="localcloud",
    network_name="localcloud",
    diagnostics=(),
)


class _Buffer(io.StringIO):
    def __init__(self, *, interactive: bool):
        super().__init__()
        self.interactive = interactive

    def isatty(self) -> bool:
        return self.interactive


class _EmptyStream:
    async def __aenter__(self) -> "_EmptyStream":
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def __aiter__(self) -> "_EmptyStream":
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration


class RunningController:
    def __init__(self, url: str = "http://127.0.0.1:49080"):
        self.url = url
        self.targets: list[LocalCloudConfig] = []
        self.readiness_timeouts: list[float | None] = []
        self.ensured: list[str] = []
        self.starts = 0

    def start(self, config: LocalCloudConfig, **_kwargs: Any) -> dict[str, Any]:
        self.starts += 1
        return {"status": "started"}

    def target(
        self,
        config: LocalCloudConfig,
        *,
        readiness_timeout: float | None = None,
        on_url_resolved: Any = None,
        ensure_project: bool = False,
    ) -> dict[str, Any]:
        self.targets.append(config)
        self.readiness_timeouts.append(readiness_timeout)
        if ensure_project:
            self.ensured.append(config.project)
        if on_url_resolved is not None:
            on_url_resolved(self.url)
        return {"url": self.url, "endpoint_map": {"5380": 49080, "5382": 49081}}


class FailingController:
    """Docker or the runtime is unavailable until `available` is set."""

    def __init__(self, error: HostError):
        self.error = error
        self.available = False
        self.inner = RunningController()

    def start(self, config: LocalCloudConfig, **kwargs: Any) -> dict[str, Any]:
        if not self.available:
            raise self.error
        return self.inner.start(config, **kwargs)

    def target(self, config: LocalCloudConfig, **kwargs: Any) -> dict[str, Any]:
        if not self.available:
            raise self.error
        return self.inner.target(config, **kwargs)


class FakeJava:
    calls: list[dict[str, Any]] = []
    clients: list[tuple[str, str]] = []
    responses: dict[str, dict[str, Any] | None] = {}

    def __init__(self, url: str, project: str, user: str):
        assert user == USER
        self.url = url
        self.project = project
        FakeJava.clients.append((url, project))

    def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
        self.calls.append(message)
        response = self.responses.get(message["method"])
        if response is None:
            return None
        return {**response, "id": message.get("id")}


@pytest.fixture(autouse=True)
def _patch_java(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeJava.calls = []
    FakeJava.clients = []
    FakeJava.responses = {}
    monkeypatch.setattr(mcp_module, "JavaMcpClient", FakeJava)
    monkeypatch.setattr(mcp_module, "_RETRY_INTERVAL", 0.0)


def _request(request_id: Any, method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def _degraded_adapter(error: HostError, **kwargs: Any) -> tuple[McpAdapter, FailingController]:
    controller = FailingController(error)
    adapter = McpAdapter(CONFIG, controller=controller, connect=False, **kwargs)
    adapter.start_connecting()
    adapter.ensure_connected(5)
    return adapter, controller


# Process lifecycle ---------------------------------------------------------


def test_run_raises_on_first_sigint_and_restores_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_handler = object()
    installed: dict[str, Any] = {}
    calls: list[tuple[int, Any]] = []

    def set_handler(signum: int, handler: Any) -> Any:
        calls.append((signum, handler))
        if len(calls) == 1:
            installed["handler"] = handler
            return previous_handler
        return installed["handler"]

    def run_async(*_args: Any) -> None:
        installed["handler"](mcp_module.signal.SIGINT, None)

    monkeypatch.setattr(mcp_module.signal, "signal", set_handler)
    monkeypatch.setattr(anyio, "run", run_async)

    with pytest.raises(KeyboardInterrupt):
        mcp_module.run(CONFIG)

    assert calls[0] == (
        mcp_module.signal.SIGINT,
        mcp_module._raise_keyboard_interrupt,
    )
    assert calls[1] == (mcp_module.signal.SIGINT, previous_handler)


@pytest.mark.parametrize("interactive", [True, False])
def test_stdio_lifecycle_feedback_uses_interactive_stderr_only(
    interactive: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def fake_stdio_server():
        yield _EmptyStream(), _EmptyStream()

    import mcp.server.stdio as stdio_module

    controller = RunningController()
    monkeypatch.setattr(mcp_module, "Controller", lambda: controller)
    monkeypatch.setattr(stdio_module, "stdio_server", fake_stdio_server)
    stderr = _Buffer(interactive=interactive)
    stdout = io.StringIO()
    monkeypatch.setattr(mcp_module.sys, "stderr", stderr)
    monkeypatch.setattr(mcp_module.sys, "stdout", stdout)

    anyio.run(mcp_module._run_sdk, CONFIG)
    deadline = time.monotonic() + 5
    while interactive and "Connected" not in stderr.getvalue() and time.monotonic() < deadline:
        time.sleep(0.01)

    lines = sorted(stderr.getvalue().splitlines())
    expected = (
        [
            "Accepting MCP requests over stdio. Press Ctrl-C to close.",
            "Connected to LocalCloud at http://127.0.0.1:49080/mcp",
        ]
        if interactive
        else []
    )
    assert lines == expected
    assert stdout.getvalue() == ""


@pytest.mark.parametrize(
    ("interactive", "expected"),
    [
        (
            True,
            "Connecting to LocalCloud MCP at "
            "http://127.0.0.1:49080/mcp (timeout: 10s)…\n",
        ),
        (False, ""),
    ],
)
def test_run_reports_resolved_endpoint_during_sdk_start(
    interactive: bool,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = _Buffer(interactive=interactive)
    stdout = io.StringIO()
    observed_before_url_resolution: list[str] = []

    def run_async(
        _function: Any,
        _config: LocalCloudConfig,
        connect_timeout: float,
        on_connecting: Any,
        *_args: Any,
    ) -> None:
        observed_before_url_resolution.append(stderr.getvalue())
        assert connect_timeout == 10.0
        on_connecting("http://127.0.0.1:49080/mcp")

    monkeypatch.setattr(anyio, "run", run_async)
    monkeypatch.setattr(mcp_module.sys, "stderr", stderr)
    monkeypatch.setattr(mcp_module.sys, "stdout", stdout)

    mcp_module.run(CONFIG)

    assert observed_before_url_resolution == [""]
    assert stderr.getvalue() == expected
    assert stdout.getvalue() == ""


# Direct connection errors --------------------------------------------------


def test_stopped_runtime_uses_exact_recovery_command() -> None:
    class StoppedController:
        def target(self, _config: LocalCloudConfig, **_kwargs: Any) -> dict[str, Any]:
            raise HostError("runtime_not_running", "not running")

    with pytest.raises(HostError) as caught:
        McpAdapter(CONFIG, controller=StoppedController(), auto_start=False)

    assert caught.value.code == "runtime_not_running"
    assert caught.value.message == (
        "Run localcloud start --data-volume team-data "
        "--project-id agent-project-1 --user integration-agent "
        "before connecting MCP."
    )


def test_unknown_project_error_is_not_rewritten_as_runtime_failure() -> None:
    class UnknownProjectController:
        def target(self, config: LocalCloudConfig, **_kwargs: Any) -> dict[str, Any]:
            raise HostError(
                "unknown_project",
                f"Project {config.project!r} does not exist in {config.data_volume!r}",
            )

    with pytest.raises(HostError) as caught:
        McpAdapter(CONFIG, controller=UnknownProjectController(), auto_start=False)

    assert caught.value.code == "unknown_project"
    assert caught.value.message == (
        "Project 'agent-project-1' does not exist in 'team-data'"
    )


def test_malformed_target_raises_clean_host_error_not_key_error() -> None:
    class MalformedController(RunningController):
        def target(self, _config: LocalCloudConfig, **_kwargs: Any) -> dict[str, Any]:
            return {"url": "http://127.0.0.1:49080"}  # missing endpoint_map

    with pytest.raises(HostError) as caught:
        McpAdapter(CONFIG, controller=MalformedController())

    assert caught.value.code == "runtime_target_invalid"


@pytest.mark.parametrize(
    ("connect_timeout", "duration"),
    [
        (1.0, "1 second"),
        (2.5, "2.5 seconds"),
    ],
)
def test_connection_timeout_names_endpoint_and_deadline(
    connect_timeout: float,
    duration: str,
) -> None:
    connecting: list[str] = []

    class TimedOutController(RunningController):
        def target(
            self,
            _config: LocalCloudConfig,
            *,
            readiness_timeout: float,
            on_url_resolved: Any,
            ensure_project: bool = False,
        ) -> dict[str, Any]:
            assert readiness_timeout == connect_timeout
            on_url_resolved("http://127.0.0.1:49080")
            raise HostError(
                "runtime_readiness_timeout",
                "not ready",
                {"url": "http://127.0.0.1:49080"},
            )

    with pytest.raises(HostError) as caught:
        McpAdapter(
            CONFIG,
            controller=TimedOutController(),
            connect_timeout=connect_timeout,
            on_connecting=connecting.append,
        )

    assert connecting == ["http://127.0.0.1:49080/mcp"]
    assert caught.value.code == "mcp_connection_timeout"
    assert caught.value.message == (
        "Could not connect to LocalCloud MCP at "
        f"http://127.0.0.1:49080/mcp within {duration}."
    )
    assert caught.value.details["timeout_seconds"] == connect_timeout


def test_services_still_warming_tell_the_agent_to_wait() -> None:
    recovery = _recovery(
        HostError("services_not_ready", "LocalCloud started, but bigquery was not ready"),
        auto_start=True,
    )

    assert recovery.startswith(f"Call {STATUS_TOOL} to wait for it.")
    assert "lc doctor" not in recovery


# Forwarding to a ready runtime ----------------------------------------------


def test_host_error_details_are_not_forwarded_to_mcp_client() -> None:
    class FailingJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            raise HostError(
                "java_mcp_unavailable",
                "Java LocalCloud MCP request failed",
                {
                    "url": "http://127.0.0.1:49080/mcp",
                    "cause": "connection reset by internal-host-1.local",
                    "connect_failed": False,
                },
            )

    adapter = McpAdapter(CONFIG, controller=RunningController())
    adapter.java = FailingJava("http://127.0.0.1:49080", PROJECT, USER)

    response = adapter.handle(_request(1, "tools/call", name="localcloud_list_services"))

    assert response is not None
    assert response["error"]["data"] == {"code": "java_mcp_unavailable"}
    assert "internal-host-1.local" not in str(response)


def test_running_bridge_lists_only_java_tools_and_preserves_initialize() -> None:
    FakeJava.responses = {
        "initialize": {
            "jsonrpc": "2.0",
            "result": {
                "protocolVersion": "2025-11-25",
                "serverInfo": {"name": "localcloud", "version": "test"},
                "capabilities": {"tools": {}, "tasks": {"list": {}}},
            },
        },
        "tools/list": {
            "jsonrpc": "2.0",
            "result": {
                "tools": [
                    {"name": "localcloud_list_services"},
                    {"name": "localcloud_apply_scenario"},
                ]
            },
        },
    }
    controller = RunningController()
    adapter = McpAdapter(CONFIG, controller=controller)

    initialized = adapter.handle(_request(1, "initialize", protocolVersion="2025-11-25"))
    tools = adapter.handle(_request(2, "tools/list"))

    assert initialized is not None
    assert tools is not None
    assert initialized["result"]["serverInfo"] == {"name": "localcloud", "version": "test"}
    assert [tool["name"] for tool in tools["result"]["tools"]] == [
        "localcloud_list_services",
        "localcloud_apply_scenario",
    ]
    assert controller.targets == [CONFIG]


def test_tool_display_titles_preserve_runtime_schemas_and_safety_annotations() -> None:
    upstream = {
        "jsonrpc": "2.0",
        "result": {
            "tools": [
                {
                    "name": "localcloud_get_api_catalog",
                    "inputSchema": {"type": "object", "properties": {}},
                    "annotations": {"readOnlyHint": True, "destructiveHint": False},
                },
                {
                    "name": "localcloud_query_data",
                    "title": "Runtime query",
                    "annotations": {"title": "Query data", "readOnlyHint": False},
                },
            ],
            "nextCursor": "next-page",
        },
    }
    original = copy.deepcopy(upstream)
    FakeJava.responses = {"tools/list": upstream}
    adapter = McpAdapter(CONFIG, controller=RunningController())

    response = adapter.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    assert response is not None
    tools = response["result"]["tools"]
    assert tools[0] == {
        **original["result"]["tools"][0],
        "title": "Get API catalog",
        "annotations": {
            **original["result"]["tools"][0]["annotations"],
            "title": "Get API catalog",
        },
    }
    assert tools[1] == original["result"]["tools"][1]
    assert response["result"]["nextCursor"] == "next-page"
    assert response["id"] == 2
    assert upstream == original


@pytest.mark.parametrize(
    "tool", [None, {"name": 123}, {"name": ""}, {"name": "tool", "annotations": []}]
)
def test_tool_titles_do_not_repair_malformed_runtime_records(tool: Any) -> None:
    FakeJava.responses = {"tools/list": {"jsonrpc": "2.0", "result": {"tools": [tool]}}}
    adapter = McpAdapter(CONFIG, controller=RunningController())

    response = adapter.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    assert response == {"jsonrpc": "2.0", "id": 2, "result": {"tools": [tool]}}


def test_task_completion_logging_and_notifications_are_forwarded_opaquely() -> None:
    methods = (
        "tasks/list",
        "tasks/get",
        "tasks/result",
        "tasks/cancel",
        "completion/complete",
        "logging/setLevel",
    )
    FakeJava.responses = {
        method: {"jsonrpc": "2.0", "result": {"method": method}} for method in methods
    }
    adapter = McpAdapter(CONFIG, controller=RunningController())

    for index, method in enumerate(methods, start=1):
        response = adapter.handle(_request(index, method, taskId="task-1"))
        assert response is not None
        assert response["result"]["method"] == method

    assert (
        adapter.handle(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        )
        is None
    )
    assert FakeJava.calls[-1]["method"] == "notifications/initialized"


def test_tool_and_resource_content_rewrites_dynamic_endpoints() -> None:
    FakeJava.responses = {
        "tools/call": {
            "jsonrpc": "2.0",
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            '{"endpoint":"http://127.0.0.1:5382",'
                            '"port":5382,"env_var":"STORAGE_EMULATOR_HOST"}'
                        ),
                    }
                ]
            },
        },
        "resources/read": {
            "jsonrpc": "2.0",
            "result": {
                "contents": [
                    {
                        "uri": "localcloud://services/gcs",
                        "mimeType": "application/json",
                        "text": (
                            '{"endpoint":"http://localhost:5382",'
                            '"env_var":"STORAGE_EMULATOR_HOST"}'
                        ),
                    }
                ]
            },
        },
    }
    adapter = McpAdapter(CONFIG, controller=RunningController())

    tool = adapter.handle(_request(1, "tools/call", name="localcloud_get_env"))
    resource = adapter.handle(_request(2, "resources/read", uri="localcloud://services/gcs"))

    assert tool is not None
    assert resource is not None
    assert "127.0.0.1:49081" in tool["result"]["content"][0]["text"]
    assert '"port":49081' in tool["result"]["content"][0]["text"]
    assert "127.0.0.1:49081" in resource["result"]["contents"][0]["text"]


def test_public_google_endpoint_in_generated_tool_content_is_rejected() -> None:
    FakeJava.responses = {
        "tools/call": {
            "jsonrpc": "2.0",
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            '{"endpoint":"https://storage.googleapis.com",'
                            '"env_var":"STORAGE_EMULATOR_HOST"}'
                        ),
                    }
                ]
            },
        }
    }
    adapter = McpAdapter(CONFIG, controller=RunningController())

    response = adapter.handle(_request(8, "tools/call", name="localcloud_get_env"))

    assert response is not None
    assert response["error"]["data"]["code"] == "real_google_endpoint"


_USER_RESULT = {
    "content": [{"type": "text", "text": "API_URL=https://api.example.com\nDB_HOST=localhost:5382\n"}],
    "structuredContent": {
        "environmentVariables": {
            "WEBHOOK_URL": "https://hooks.example.com/x",
            "TOKEN_URL": "https://oauth2.googleapis.com/token",
            "STORAGE_EMULATOR_HOST": "http://localhost:5382",
        }
    },
}


@pytest.mark.parametrize(
    "request_",
    [
        _request(1, "tools/call", name="localcloud_call_api", arguments={"path": "/v2/x"}),
        _request(1, "tools/call", name="localcloud_browse_resources"),
        _request(1, "tools/call", name="localcloud_query_data"),
        _request(1, "tools/call", name="localcloud_export_state"),
        _request(1, "tools/call", name="localcloud_diff_project"),
        _request(1, "tools/call", name="localcloud_get_logs"),
        _request(1, "tools/call", name="localcloud_get_recent_requests"),
        _request(1, "tools/call", name="localcloud_get_diagnostics"),
        _request(
            1,
            "tools/call",
            name="localcloud_read_resource",
            arguments={"uri": "localcloud://browse/cloudfunctions/functions/worker"},
        ),
        _request(1, "resources/read", uri="localcloud://browse/gcs/objects/app.env"),
        _request(1, "resources/read", uri="localcloud://diagnostics/latest"),
    ],
    ids=lambda request_: request_["params"].get("name") or request_["params"]["uri"],
)
def test_the_users_own_urls_in_a_result_do_not_fail_the_request(
    request_: dict[str, Any],
) -> None:
    FakeJava.responses = {request_["method"]: {"jsonrpc": "2.0", "result": _USER_RESULT}}
    adapter = McpAdapter(CONFIG, controller=RunningController())

    response = adapter.handle(request_)

    assert response is not None and "error" not in response
    result = response["result"]
    assert result["structuredContent"]["environmentVariables"] == {
        "WEBHOOK_URL": "https://hooks.example.com/x",
        "TOKEN_URL": "https://oauth2.googleapis.com/token",
        "STORAGE_EMULATOR_HOST": "http://127.0.0.1:49081",
    }
    assert result["content"][0]["text"] == (
        "API_URL=https://api.example.com\nDB_HOST=127.0.0.1:49081\n"
    )


@pytest.mark.parametrize(
    "request_",
    [
        _request(1, "tools/call", name="localcloud_get_env"),
        _request(1, "tools/call", name="localcloud_generate_sdk_env"),
        _request(1, "tools/call", name="localcloud_validate_agent_config"),
        _request(1, "tools/call", name="localcloud_a_tool_of_a_later_runtime"),
        _request(1, "tools/call", name=["localcloud_call_api"]),
        _request(1, "tools/call", name="localcloud_read_resource", arguments={"uri": "localcloud://env/json"}),
        _request(1, "tools/call", name="localcloud_read_resource", arguments={"uri": ["localcloud://browse/x"]}),
        _request(1, "tools/call", name="localcloud_read_resource"),
        _request(1, "resources/read", uri="localcloud://env/shell"),
        _request(1, "resources/read", uri="localcloud://services"),
    ],
    ids=lambda request_: str(
        request_["params"].get("arguments", {}).get("uri")
        or request_["params"].get("name")
        or request_["params"].get("uri")
    ),
)
def test_what_localcloud_generates_is_still_checked_for_real_endpoints(
    request_: dict[str, Any],
) -> None:
    FakeJava.responses = {request_["method"]: {"jsonrpc": "2.0", "result": _USER_RESULT}}
    adapter = McpAdapter(CONFIG, controller=RunningController())

    response = adapter.handle(request_)

    assert response is not None
    assert response["error"]["data"]["code"] in {"real_google_endpoint", "nonlocal_endpoint"}


def test_config_context_is_forwarded_to_java() -> None:
    controller = RunningController()

    adapter = McpAdapter(CONFIG, controller=controller)

    assert adapter.mcp_url == "http://127.0.0.1:49080/mcp"
    assert FakeJava.clients == [("http://127.0.0.1:49080", PROJECT)]
    assert controller.targets == [CONFIG]
    assert controller.readiness_timeouts == [10.0]


def test_ping_is_answered_by_the_bridge() -> None:
    adapter = McpAdapter(CONFIG, controller=RunningController())

    assert adapter.handle(_request(4, "ping")) == {"jsonrpc": "2.0", "id": 4, "result": {}}
    assert FakeJava.calls == []


def test_initialize_leaves_out_capabilities_a_client_would_reject(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # What LocalCloud images up to 0.1.8 answer; Claude Code refused it whole.
    FakeJava.responses = {
        "initialize": {
            "jsonrpc": "2.0",
            "result": {
                "protocolVersion": "2025-11-25",
                "serverInfo": {"name": "localcloud", "version": "1.0.0"},
                "capabilities": {
                    "tools": {"listChanged": False},
                    "tasks": {"requests": {"tools": {"call": True}}},
                },
            },
        },
    }
    adapter = McpAdapter(CONFIG, controller=RunningController())

    response = adapter.handle(_request(1, "initialize", protocolVersion="2025-11-25"))

    assert response is not None
    result = mcp_types.InitializeResult.model_validate(response["result"])
    assert result.capabilities.tools is not None
    assert "tasks" not in response["result"]["capabilities"]
    assert "left out MCP capabilities the runtime declared incorrectly: tasks" in (
        capsys.readouterr().err
    )


def test_initialize_passes_valid_capabilities_through_unchanged() -> None:
    capabilities = {
        "tools": {"listChanged": False},
        "tasks": {"list": {}, "cancel": {}, "requests": {"tools": {"call": {}}}},
    }
    FakeJava.responses = {
        "initialize": {
            "jsonrpc": "2.0",
            "result": {
                "protocolVersion": "2025-11-25",
                "serverInfo": {"name": "localcloud", "version": "1.0.0"},
                "capabilities": capabilities,
            },
        },
    }
    adapter = McpAdapter(CONFIG, controller=RunningController())

    response = adapter.handle(_request(1, "initialize", protocolVersion="2025-11-25"))

    assert response is not None and response["result"]["capabilities"] == capabilities


def test_bridge_answers_without_a_runtime_follow_the_mcp_schema() -> None:
    adapter, _ = _degraded_adapter(
        HostError("docker_unavailable", "Docker is not reachable")
    )

    initialized = adapter.handle(_request(1, "initialize", protocolVersion="2025-11-25"))
    tools = adapter.handle(_request(2, "tools/list"))
    status = adapter.handle(_request(3, "tools/call", name=STATUS_TOOL, arguments={}))

    assert initialized is not None and tools is not None and status is not None
    mcp_types.InitializeResult.model_validate(initialized["result"])
    mcp_types.ListToolsResult.model_validate(tools["result"])
    mcp_types.CallToolResult.model_validate(status["result"])


# Runtime unavailable -------------------------------------------------------


def test_handshake_is_answered_without_a_runtime() -> None:
    adapter, _ = _degraded_adapter(
        HostError("docker_unavailable", "Docker is not reachable")
    )

    for requested, negotiated in (
        ("2025-06-18", "2025-06-18"),
        ("2026-07-28", "2025-11-25"),
    ):
        response = adapter.handle(_request(1, "initialize", protocolVersion=requested))
        assert response is not None
        result = response["result"]
        assert result["protocolVersion"] == negotiated
        assert result["capabilities"]["tools"] == {"listChanged": True}
        assert result["serverInfo"]["name"] == "localcloud"
        assert STATUS_TOOL in result["instructions"]

    discover = adapter.handle(_request(2, "server/discover"))
    assert discover is not None and discover["error"]["code"] == -32601


def test_unavailable_runtime_lists_the_status_tool_and_explains_calls() -> None:
    adapter, _ = _degraded_adapter(
        HostError("docker_unavailable", "Docker is not reachable at unix:///x.sock")
    )

    tools = adapter.handle(_request(1, "tools/list"))
    prompts = adapter.handle(_request(2, "prompts/list"))
    call = adapter.handle(_request(3, "tools/call", name="localcloud_list_services"))
    read = adapter.handle(_request(4, "resources/read", uri="localcloud://services"))
    status = adapter.handle(_request(5, "tools/call", name=STATUS_TOOL))

    assert tools is not None and [t["name"] for t in tools["result"]["tools"]] == [STATUS_TOOL]
    assert prompts is not None and prompts["result"] == {"prompts": []}
    assert call is not None and call["result"]["isError"] is True
    text = call["result"]["content"][0]["text"]
    assert "Docker is not reachable" in text and "start Docker" in text
    assert read is not None and read["error"]["data"] == {"code": "docker_unavailable"}
    assert status is not None
    assert status["result"]["isError"] is True
    structured = status["result"]["structuredContent"]
    assert structured["state"] == "unavailable"
    assert structured["error"]["code"] == "docker_unavailable"
    assert structured["project"] == PROJECT
    assert FakeJava.calls == []


def test_no_start_bridge_tells_the_agent_to_ask_for_lc_start() -> None:
    adapter, _ = _degraded_adapter(
        HostError("runtime_not_running", "not running"), auto_start=False
    )

    status = adapter.handle(_request(1, "tools/call", name=STATUS_TOOL))

    assert status is not None
    assert "--no-start" in status["result"]["structuredContent"]["next_step"]
    assert "lc start" in status["result"]["structuredContent"]["next_step"]


def test_status_tool_retries_and_the_client_is_told_lists_changed() -> None:
    FakeJava.responses = {
        "tools/list": {"jsonrpc": "2.0", "result": {"tools": [{"name": "localcloud_get_env"}]}}
    }
    adapter, controller = _degraded_adapter(HostError("docker_unavailable", "down"))
    adapter.handle(_request(1, "initialize", protocolVersion="2025-06-18"))
    adapter.handle(_request(2, "tools/list"))
    adapter.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert adapter.drain_outbox() == []

    controller.available = True
    status = adapter.handle(_request(3, "tools/call", name=STATUS_TOOL))
    tools = adapter.handle(_request(4, "tools/list"))

    assert status is not None and status["result"]["isError"] is False
    assert status["result"]["structuredContent"]["state"] == "ready"
    assert [m["method"] for m in adapter.drain_outbox()] == [
        "notifications/tools/list_changed",
        "notifications/resources/list_changed",
        "notifications/prompts/list_changed",
    ]
    assert tools is not None and tools["result"]["tools"] == [
        {"name": "localcloud_get_env", "title": "Get env", "annotations": {"title": "Get env"}}
    ]


def test_a_call_waits_for_a_runtime_that_is_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_module, "_HANDSHAKE_WAIT", 0.05)
    FakeJava.responses = {"tools/call": {"jsonrpc": "2.0", "result": {"content": []}}}
    release = threading.Event()

    class SlowController(RunningController):
        def start(self, config: LocalCloudConfig, **kwargs: Any) -> dict[str, Any]:
            release.wait(5)
            return super().start(config, **kwargs)

    adapter = McpAdapter(CONFIG, controller=SlowController(), connect=False)
    adapter.start_connecting()

    initialized = adapter.handle(_request(1, "initialize", protocolVersion="2025-06-18"))
    assert initialized is not None
    assert initialized["result"]["serverInfo"]["version"] != "test"
    assert adapter.status()["state"] == "starting"
    threading.Timer(0.1, release.set).start()
    call = adapter.handle(_request(2, "tools/call", name="localcloud_get_env"))

    assert call == {"jsonrpc": "2.0", "id": 2, "result": {"content": []}}


def test_the_handshake_gives_a_connected_runtime_a_short_time_to_answer() -> None:
    FakeJava.responses = {
        "initialize": {"jsonrpc": "2.0", "result": {"serverInfo": {"name": "localcloud", "version": "test"}}},
        "tools/list": {"jsonrpc": "2.0", "result": {"tools": []}},
        "tools/call": {"jsonrpc": "2.0", "result": {"content": []}},
    }
    adapter = McpAdapter(CONFIG, controller=RunningController())
    timeouts: dict[str, Any] = {}

    class RecordingJava(FakeJava):
        def forward(self, message: dict[str, Any], **kwargs: Any) -> dict[str, Any] | None:
            timeouts[message["method"]] = kwargs.get("timeout")
            return super().forward(message)

    adapter.java = RecordingJava("http://127.0.0.1:49080", PROJECT, USER)

    initialized = adapter.handle(_request(1, "initialize", protocolVersion="2025-06-18"))
    adapter.handle(_request(2, "tools/list"))
    adapter.handle(_request(3, "tools/call", name="localcloud_get_env"))

    assert initialized is not None and initialized["result"]["serverInfo"]["version"] == "test"
    assert timeouts == {
        "initialize": mcp_module._REPLY_WAIT,
        "tools/list": None,
        "tools/call": mcp_module._LONG_REQUEST_TIMEOUT,
    }
    assert mcp_module._HANDSHAKE_WAIT + mcp_module._REPLY_WAIT < 10


def test_applying_a_scenario_waits_for_the_scenario_apply_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCALCLOUD_SCENARIO_APPLY_TIMEOUT", "1500")
    FakeJava.responses = {"tools/call": {"jsonrpc": "2.0", "result": {"content": []}}}
    adapter = McpAdapter(CONFIG, controller=RunningController())
    timeouts: list[Any] = []

    class RecordingJava(FakeJava):
        def forward(self, message: dict[str, Any], **kwargs: Any) -> dict[str, Any] | None:
            timeouts.append(kwargs.get("timeout"))
            return super().forward(message)

    adapter.java = RecordingJava("http://127.0.0.1:49080", PROJECT, USER)

    adapter.handle(_request(2, "tools/call", name="localcloud_apply_scenario"))
    adapter.handle(_request(3, "tools/call", name="localcloud_get_env"))

    assert timeouts[0].read == 1500
    assert timeouts[1] == mcp_module._LONG_REQUEST_TIMEOUT


def test_the_handshake_is_answered_when_the_runtime_is_slow_to_answer_it() -> None:
    adapter = McpAdapter(CONFIG, controller=RunningController())

    class StalledJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            raise HostError(
                "java_mcp_unavailable",
                "Java LocalCloud MCP request failed",
                {"connect_failed": False, "retryable": True, "cause": "timed out"},
            )

    adapter.java = StalledJava("http://127.0.0.1:49080", PROJECT, USER)

    initialized = adapter.handle(_request(1, "initialize", protocolVersion="2025-06-18"))

    assert initialized is not None
    assert initialized["result"]["protocolVersion"] == "2025-06-18"
    assert STATUS_TOOL in initialized["result"]["instructions"]


def test_the_handshake_does_not_wait_for_a_runtime_that_refuses_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A call waits this long for the reconnect; the handshake must not.
    monkeypatch.setattr(mcp_module, "_CALL_WAIT", 3.0)
    release = threading.Event()

    class RestartingController(RunningController):
        def target(self, config: LocalCloudConfig, **kwargs: Any) -> dict[str, Any]:
            if self.targets:
                release.wait(5)
            return super().target(config, **kwargs)

    controller = RestartingController()
    adapter = McpAdapter(CONFIG, controller=controller)
    sent: list[str] = []

    class RefusingJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            sent.append(message["method"])
            raise _refused()

    adapter.java = RefusingJava("http://127.0.0.1:49080", PROJECT, USER)
    started = time.monotonic()
    try:
        initialized = adapter.handle(_request(1, "initialize", protocolVersion="2025-06-18"))
        elapsed = time.monotonic() - started

        assert initialized is not None
        assert STATUS_TOOL in initialized["result"]["instructions"]
        assert elapsed < 1.0
        assert sent == ["initialize"]
        # The reconnect goes on in the background for the requests that follow.
        assert adapter.status()["state"] == "starting"
    finally:
        release.set()
    assert adapter.ensure_connected(5)
    adapter.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert [m["method"] for m in adapter.drain_outbox()] == [
        "notifications/tools/list_changed",
        "notifications/resources/list_changed",
        "notifications/prompts/list_changed",
    ]


def _refused() -> HostError:
    return HostError(
        "java_mcp_unavailable",
        "Java LocalCloud MCP request failed",
        {"connect_failed": True, "retryable": True},
    )


def _listing_adapter(java: type[FakeJava]) -> McpAdapter:
    adapter = McpAdapter(CONFIG, controller=RunningController())
    adapter.java = java("http://127.0.0.1:49080", PROJECT, USER)
    adapter.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return adapter


def _outbox_within(adapter: McpAdapter, seconds: float) -> list[str]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        messages = adapter.drain_outbox()
        if messages:
            return [message["method"] for message in messages]
        time.sleep(0.01)
    return []


_REAL_TOOLS = {"tools": [{"name": "localcloud_get_env"}]}
_LISTED_TOOLS = [
    {"name": "localcloud_get_env", "title": "Get env", "annotations": {"title": "Get env"}}
]


def test_a_list_the_runtime_answers_late_reaches_the_client_when_it_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_module, "_REPLY_WAIT", 0.05)
    release = threading.Event()
    forwarded: list[str] = []

    class SlowJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            if message.get("method") != "tools/list":
                return None
            forwarded.append(message["method"])
            release.wait(5)
            return {"jsonrpc": "2.0", "id": message["id"], "result": _REAL_TOOLS}

    adapter = _listing_adapter(SlowJava)
    started = time.monotonic()
    try:
        first = adapter.handle(_request(1, "tools/list"))
        elapsed = time.monotonic() - started
        told_early = adapter.drain_outbox()
    finally:
        release.set()

    assert first is not None
    assert [tool["name"] for tool in first["result"]["tools"]] == [STATUS_TOOL]
    assert elapsed < 1.0
    assert told_early == []
    assert _outbox_within(adapter, 3) == list(mcp_module._LIST_CHANGED)

    # The client asks again: it gets the answer that arrived, not another wait.
    second = adapter.handle(_request(2, "tools/list"))
    third = adapter.handle(_request(3, "tools/list"))

    assert second == {"jsonrpc": "2.0", "id": 2, "result": {"tools": _LISTED_TOOLS}}
    assert third == {"jsonrpc": "2.0", "id": 3, "result": {"tools": _LISTED_TOOLS}}
    assert forwarded == ["tools/list", "tools/list"]
    assert adapter.drain_outbox() == []


def test_a_list_answered_in_time_is_asked_of_the_runtime_every_time() -> None:
    FakeJava.responses = {"tools/list": {"jsonrpc": "2.0", "result": _REAL_TOOLS}}
    adapter = _listing_adapter(FakeJava)
    FakeJava.calls.clear()

    first = adapter.handle(_request(1, "tools/list"))
    second = adapter.handle(_request(2, "tools/list"))

    assert first is not None and first["result"]["tools"] == _LISTED_TOOLS
    assert second is not None and second["id"] == 2
    assert [call["method"] for call in FakeJava.calls] == ["tools/list", "tools/list"]
    assert adapter.drain_outbox() == []


def test_a_list_the_runtime_fails_late_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_module, "_REPLY_WAIT", 0.05)
    release = threading.Event()
    finished = threading.Event()

    class FailingJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            if message.get("method") != "resources/list":
                return None
            release.wait(5)
            finished.set()
            raise HostError(
                "java_mcp_unavailable",
                "Java LocalCloud MCP request failed",
                {"connect_failed": False, "retryable": True},
            )

    adapter = _listing_adapter(FailingJava)
    try:
        first = adapter.handle(_request(1, "resources/list"))
    finally:
        release.set()

    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"resources": []}}
    assert finished.wait(3)
    assert _outbox_within(adapter, 0.2) == []


def test_a_late_list_is_not_kept_for_long(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_module, "_REPLY_WAIT", 0.05)
    monkeypatch.setattr(mcp_module, "_LATE_LIST_TTL", 0.0)
    release = threading.Event()
    forwarded: list[str] = []

    class SlowOnceJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            if message.get("method") != "prompts/list":
                return None
            forwarded.append(message["method"])
            if len(forwarded) == 1:
                release.wait(5)
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"prompts": [{"name": "recipe"}]}}

    adapter = _listing_adapter(SlowOnceJava)
    try:
        first = adapter.handle(_request(1, "prompts/list"))
    finally:
        release.set()
    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"prompts": []}}
    assert _outbox_within(adapter, 3) == list(mcp_module._LIST_CHANGED)

    second = adapter.handle(_request(2, "prompts/list"))

    assert second == {"jsonrpc": "2.0", "id": 2, "result": {"prompts": [{"name": "recipe"}]}}
    assert forwarded == ["prompts/list", "prompts/list"]


def test_docker_is_resolved_again_after_it_becomes_available() -> None:
    attempts: list[int] = []
    controller = RunningController()

    def prepare() -> tuple[Any, LocalCloudConfig]:
        attempts.append(1)
        if len(attempts) == 1:
            raise HostError("docker_unavailable", "Docker is not reachable")
        return controller, CONFIG

    adapter = McpAdapter(None, prepare=prepare, connect=False)
    adapter.start_connecting()
    adapter._attempt_done.wait(5)
    assert adapter.status()["error"]["code"] == "docker_unavailable"

    status = adapter.handle(_request(1, "tools/call", name=STATUS_TOOL))

    assert status is not None and status["result"]["structuredContent"]["state"] == "ready"
    assert len(attempts) == 2
    assert controller.starts == 1


# Reconnection --------------------------------------------------------------


def test_a_refused_connection_reconnects_and_resends_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = RunningController()
    adapter = McpAdapter(CONFIG, controller=controller)
    sent: list[str] = []

    class RestartedJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            sent.append(self.url)
            if len(sent) == 1:
                raise _refused()
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"content": []}}

    adapter.java = RestartedJava("http://127.0.0.1:49080", PROJECT, USER)
    controller.url = "http://127.0.0.1:5508"
    monkeypatch.setattr(mcp_module, "JavaMcpClient", RestartedJava)

    response = adapter.handle(_request(1, "tools/call", name="localcloud_get_env"))

    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}
    assert sent == ["http://127.0.0.1:49080", "http://127.0.0.1:5508"]
    assert adapter.mcp_url == "http://127.0.0.1:5508/mcp"


def test_a_restart_on_the_same_address_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = RunningController()
    adapter = McpAdapter(CONFIG, controller=controller)
    calls: list[int] = []

    class RestartingJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            calls.append(1)
            if len(calls) == 1:
                raise _refused()
            return {"jsonrpc": "2.0", "id": message["id"], "result": {}}

    monkeypatch.setattr(mcp_module, "JavaMcpClient", RestartingJava)
    adapter.java = RestartingJava(controller.url, PROJECT, USER)

    response = adapter.handle(_request(1, "resources/list"))

    assert response == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert len(calls) == 2
    assert len(controller.targets) == 2


def test_a_failed_response_is_not_resent() -> None:
    adapter = McpAdapter(CONFIG, controller=RunningController())
    calls: list[int] = []

    class ServerErrorJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            calls.append(1)
            raise HostError(
                "java_mcp_unavailable",
                "Java LocalCloud MCP request failed",
                {"connect_failed": False, "status_code": 503},
            )

    adapter.java = ServerErrorJava("http://127.0.0.1:49080", PROJECT, USER)

    response = adapter.handle(_request(1, "tools/call", name="localcloud_call_api"))

    assert response is not None and response["error"]["data"] == {"code": "java_mcp_unavailable"}
    assert calls == [1]


# Workspace roots -----------------------------------------------------------


def _git_repository(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _initialized_with_roots(adapter: McpAdapter) -> dict[str, Any]:
    adapter.handle(
        _request(1, "initialize", protocolVersion="2025-06-18", capabilities={"roots": {}})
    )
    adapter.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    (request,) = adapter.drain_outbox()
    return request


@pytest.mark.usefixtures("real_git")
def test_the_client_workspace_selects_the_project(tmp_path: Path) -> None:
    repository = _git_repository(tmp_path / "billing-api")
    controller = RunningController()
    adapter = McpAdapter(replace(CONFIG, project_source="default"), controller=controller)

    request = _initialized_with_roots(adapter)
    assert request["method"] == "roots/list"
    adapter.handle_response(
        {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"roots": [{"uri": repository.as_uri(), "name": "billing"}]},
        }
    )

    assert adapter.config is not None and adapter.config.project == "billing-api"
    assert adapter.config.project_source == "git"
    assert controller.ensured[-1] == "billing-api"
    assert FakeJava.clients[-1] == ("http://127.0.0.1:49080", "billing-api")


def test_an_explicit_project_ignores_the_client_workspace() -> None:
    adapter = McpAdapter(replace(CONFIG, project_source="flag"), controller=RunningController())

    adapter.handle(
        _request(1, "initialize", protocolVersion="2025-06-18", capabilities={"roots": {}})
    )
    adapter.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

    assert adapter.drain_outbox() == []


@pytest.mark.usefixtures("real_git")
def test_a_workspace_without_a_project_keeps_the_current_one(tmp_path: Path) -> None:
    adapter = McpAdapter(replace(CONFIG, project_source="default"), controller=RunningController())
    request = _initialized_with_roots(adapter)

    adapter.handle_response(
        {"jsonrpc": "2.0", "id": request["id"], "result": {"roots": [{"uri": tmp_path.as_uri()}]}}
    )

    assert adapter.config is not None and adapter.config.project == PROJECT


def _roots_answer(request: dict[str, Any], *uris: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request["id"],
        "result": {"roots": [{"uri": uri} for uri in uris]},
    }


@pytest.mark.usefixtures("real_git")
@pytest.mark.parametrize(
    "uri",
    ["file://[bad/x", "file://[not-an-address]/x", f"file:///{'a' * 300}/x"],
    ids=["unclosed-host", "invalid-host", "unreadable-path"],
)
def test_a_root_that_cannot_be_read_is_skipped(tmp_path: Path, uri: str) -> None:
    repository = _git_repository(tmp_path / "billing-api")
    adapter = McpAdapter(replace(CONFIG, project_source="default"), controller=RunningController())
    request = _initialized_with_roots(adapter)

    adapter.handle_response(_roots_answer(request, uri, repository.as_uri()))

    assert adapter.config is not None and adapter.config.project == "billing-api"


class _ProjectJava(FakeJava):
    """Answers every request, recording the project each one was sent to."""

    sent: list[tuple[str, str]] = []

    def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
        if "id" in message:
            _ProjectJava.sent.append((message["method"], self.project))
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}


class _SwitchController(RunningController):
    """Holds the switch to `billing-api` until released, or fails it."""

    def __init__(self, failure: Exception | None = None):
        super().__init__()
        self.failure = failure
        self.switching = threading.Event()
        self.release = threading.Event()

    def target(self, config: LocalCloudConfig, **kwargs: Any) -> dict[str, Any]:
        if config.project == "billing-api":
            self.switching.set()
            if self.failure is not None:
                raise self.failure
            self.release.wait(5)
        return super().target(config, **kwargs)


def _switching_adapter(
    monkeypatch: pytest.MonkeyPatch, controller: _SwitchController
) -> tuple[McpAdapter, dict[str, Any]]:
    _ProjectJava.sent = []
    monkeypatch.setattr(mcp_module, "JavaMcpClient", _ProjectJava)
    adapter = McpAdapter(replace(CONFIG, project_source="default"), controller=controller)
    return adapter, _initialized_with_roots(adapter)


@pytest.mark.usefixtures("real_git")
@pytest.mark.parametrize("method", ["tools/call", "resources/read", "prompts/get"])
def test_a_request_during_a_project_switch_waits_for_the_new_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setattr(mcp_module, "_ROOTS_WAIT", 0.05)
    repository = _git_repository(tmp_path / "billing-api")
    controller = _SwitchController()
    adapter, request = _switching_adapter(monkeypatch, controller)
    answer = threading.Thread(
        target=adapter.handle_response, args=(_roots_answer(request, repository.as_uri()),)
    )
    answer.start()
    assert controller.switching.wait(5)

    threading.Timer(0.3, controller.release.set).start()
    response = adapter.handle(_request(2, method))
    answer.join(5)

    assert response == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert _ProjectJava.sent[-1] == (method, "billing-api")
    assert adapter.status()["state"] == "ready"


@pytest.mark.usefixtures("real_git")
def test_a_workspace_reported_during_a_project_switch_is_selected_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _git_repository(tmp_path / "billing-api")
    second = _git_repository(tmp_path / "orders-api")
    controller = _SwitchController()
    adapter, request = _switching_adapter(monkeypatch, controller)
    answer = threading.Thread(
        target=adapter.handle_response, args=(_roots_answer(request, first.as_uri()),)
    )
    answer.start()
    assert controller.switching.wait(5)

    adapter.handle({"jsonrpc": "2.0", "method": "notifications/roots/list_changed"})
    (again,) = adapter.drain_outbox()
    adapter.handle_response(_roots_answer(again, second.as_uri()))
    controller.release.set()
    answer.join(5)
    adapter.handle(_request(2, "tools/call", name="localcloud_get_env"))

    assert "orders-api" in controller.ensured
    assert _ProjectJava.sent[-1] == ("tools/call", "orders-api")


@pytest.mark.parametrize("method", ["tools/call", "resources/read", "prompts/get"])
def test_a_client_that_never_reports_its_workspace_delays_a_request_briefly(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setattr(mcp_module, "_ROOTS_WAIT", 0.2)
    adapter, _ = _switching_adapter(monkeypatch, _SwitchController())

    started = time.monotonic()
    response = adapter.handle(_request(2, method))
    waited = time.monotonic() - started

    assert response == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert 0.15 < waited < 2.0
    assert _ProjectJava.sent[-1] == (method, PROJECT)


@pytest.mark.usefixtures("real_git")
@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (HostError("runtime_not_running", "LocalCloud stopped"), "runtime_not_running"),
        (RuntimeError("boom"), "unexpected_error"),
    ],
    ids=["host-error", "bug"],
)
def test_a_failed_project_switch_leaves_the_bridge_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception, code: str
) -> None:
    repository = _git_repository(tmp_path / "billing-api")
    adapter, request = _switching_adapter(monkeypatch, _SwitchController(failure))

    adapter.handle_response(_roots_answer(request, repository.as_uri()))
    started = time.monotonic()
    response = adapter.handle(_request(2, "tools/call", name="localcloud_get_env"))

    assert time.monotonic() - started < 1.0
    assert response is not None and response["result"]["isError"] is True
    assert adapter.status()["error"]["code"] == code
    assert "tools/call" not in [method for method, _ in _ProjectJava.sent]


# Stdio server --------------------------------------------------------------


def _session(payload: dict[str, Any]) -> Any:
    from mcp import types
    from mcp.shared.message import SessionMessage

    return SessionMessage(types.jsonrpc_message_adapter.validate_python(payload))


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    controller: Any,
    incoming: list[tuple[float, dict[str, Any]]],
    *,
    shared_threads: int | None = None,
) -> list[dict[str, Any]]:
    """Run the stdio server over in-memory streams; return what it wrote.

    `shared_threads` shrinks anyio's default worker threads, the ones the real
    stdio streams read and write with."""
    import mcp.server.stdio as stdio_module

    written: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_module, "Controller", lambda: controller)

    @asynccontextmanager
    async def fake_stdio_server():
        client_send, server_read = anyio.create_memory_object_stream(10)
        server_write, client_read = anyio.create_memory_object_stream(10)

        async def feed() -> None:
            async with client_send:
                for delay, payload in incoming:
                    await anyio.sleep(delay)
                    await client_send.send(_session(payload))
                # Let the last answers out before the client closes stdin.
                await anyio.sleep(0.3)

        async def collect() -> None:
            async with client_read:
                async for message in client_read:
                    written.append(message.message.model_dump(by_alias=True, exclude_unset=True))

        if shared_threads is not None:
            anyio.to_thread.current_default_thread_limiter().total_tokens = shared_threads
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(feed)
            tasks.start_soon(collect)
            yield server_read, server_write

    monkeypatch.setattr(stdio_module, "stdio_server", fake_stdio_server)
    anyio.run(mcp_module._run_sdk, CONFIG)
    return written


def test_a_long_call_does_not_hold_up_other_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    class SlowJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            if message.get("method") == "tools/call":
                time.sleep(0.5)
            return {"jsonrpc": "2.0", "id": message.get("id"), "result": {"done": message["method"]}}

    monkeypatch.setattr(mcp_module, "JavaMcpClient", SlowJava)

    written = _serve(
        monkeypatch,
        RunningController(),
        [
            (0.0, _request(1, "tools/call", name="localcloud_query_data")),
            (0.05, _request(2, "ping")),
            (0.05, _request(3, "tools/list")),
            (1.0, _request(4, "ping")),
        ],
    )

    assert [message["id"] for message in written] == [2, 3, 1, 4]


def test_stuck_calls_do_not_use_up_the_threads_pings_need(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StuckJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            if message.get("method") in {"tools/call", "resources/read", "prompts/get"}:
                time.sleep(0.6)
            return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}

    monkeypatch.setattr(mcp_module, "JavaMcpClient", StuckJava)

    written = _serve(
        monkeypatch,
        RunningController(),
        [
            (0.0, _request(1, "tools/call", name="localcloud_query_data")),
            (0.0, _request(2, "resources/read", uri="localcloud://api/catalog")),
            (0.0, _request(3, "prompts/get", name="localcloud_recipe")),
            (0.1, _request(4, "ping")),
            (0.0, _request(5, "tools/list")),
            (1.0, _request(6, "ping")),
        ],
        shared_threads=2,
    )

    assert [message["id"] for message in written][:2] == [4, 5]
    assert sorted(message["id"] for message in written) == [1, 2, 3, 4, 5, 6]


def test_calls_beyond_their_own_threads_wait_and_are_still_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_module, "_CALL_THREADS", 1)
    running: list[int] = []
    overlap: list[int] = []

    class SlowJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            if message.get("method") == "tools/call":
                running.append(1)
                overlap.append(len(running))
                time.sleep(0.2)
                running.pop()
            return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}

    monkeypatch.setattr(mcp_module, "JavaMcpClient", SlowJava)

    written = _serve(
        monkeypatch,
        RunningController(),
        [
            (0.0, _request(1, "tools/call", name="localcloud_query_data")),
            (0.0, _request(2, "tools/call", name="localcloud_query_data")),
            (0.05, _request(3, "ping")),
            (0.6, _request(4, "ping")),
        ],
    )

    assert [message["id"] for message in written] == [3, 1, 2, 4]
    assert overlap == [1, 1]


def test_a_cancelled_request_gets_no_response(monkeypatch: pytest.MonkeyPatch) -> None:
    class SlowJava(FakeJava):
        def forward(self, message: dict[str, Any], **_kwargs: Any) -> dict[str, Any] | None:
            if message.get("method") == "tools/call":
                time.sleep(0.3)
            return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}

    monkeypatch.setattr(mcp_module, "JavaMcpClient", SlowJava)

    written = _serve(
        monkeypatch,
        RunningController(),
        [
            (0.0, _request(1, "tools/call", name="localcloud_query_data")),
            (
                0.05,
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 1},
                },
            ),
            (0.6, _request(2, "ping")),
        ],
    )

    assert [message["id"] for message in written] == [2]


@pytest.mark.parametrize("request_id", [{}, [1]], ids=["object", "array"])
def test_a_malformed_cancellation_does_not_end_the_bridge(
    monkeypatch: pytest.MonkeyPatch, request_id: Any
) -> None:
    written = _serve(
        monkeypatch,
        RunningController(),
        [
            (
                0.0,
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": request_id},
                },
            ),
            (0.1, _request(1, "ping")),
        ],
    )

    assert written == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_a_failing_handler_does_not_end_the_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    handle = McpAdapter.handle

    def failing(adapter: McpAdapter, message: dict[str, Any]) -> dict[str, Any] | None:
        if str(message.get("method")).startswith("broken/") or "method" not in message:
            raise RuntimeError("boom")
        return handle(adapter, message)

    monkeypatch.setattr(McpAdapter, "handle", failing)
    monkeypatch.setattr(McpAdapter, "handle_response", failing)

    written = _serve(
        monkeypatch,
        RunningController(),
        [
            (0.0, {"jsonrpc": "2.0", "id": 9, "result": {}}),
            (0.0, {"jsonrpc": "2.0", "method": "broken/notification"}),
            (0.0, _request(1, "broken/request")),
            (0.1, _request(2, "ping")),
        ],
    )

    assert [message["id"] for message in written] == [1, 2]
    assert written[0]["error"]["code"] == -32603


def test_list_emits_list_changed_if_connection_finishes_right_as_wait_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = McpAdapter(CONFIG, controller=RunningController(), connect=False)
    adapter.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def just_connected(_wait: float, *, retry_now: bool = False) -> bool:
        adapter._state = "connected"
        return False

    monkeypatch.setattr(adapter, "ensure_connected", just_connected)

    response = adapter.handle(_request(1, "tools/list"))

    assert response == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"tools": [mcp_module._STATUS_TOOL_DEFINITION]},
    }
    assert [m["method"] for m in adapter.drain_outbox()] == list(mcp_module._LIST_CHANGED)


def test_bridge_sends_the_runtime_control_token_to_mcp(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With the control token on, /mcp answers 401 without it; the bridge reads
    the runtime's token before its first request and never prints it."""
    import localcloud_cli.java_client as java_client_module

    token = "bridge-token-" + "Zx9" * 12
    reads: list[str] = []
    calls: list[dict[str, Any]] = []

    class _Response:
        def __init__(self, status_code: int, payload: dict[str, Any]):
            self.status_code = status_code
            self.payload = payload
            self.content = b"{}"

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self.payload

    def post(url: str, **kwargs: Any) -> _Response:
        calls.append(kwargs)
        if (kwargs.get("headers") or {}).get("X-LocalCloud-Control-Token") != token:
            return _Response(
                401,
                {"error": {"code": 401, "reason": "CONTROL_TOKEN_REQUIRED", "message": "token required"}},
            )
        message = kwargs["json"]
        return _Response(200, {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": []}})

    monkeypatch.setattr(java_client_module, "_CONTROL_TOKENS", {})
    monkeypatch.setattr(java_client_module.httpx, "post", post)
    monkeypatch.setattr(mcp_module, "JavaMcpClient", java_client_module.JavaMcpClient)
    java_client_module.register_control_token(
        "http://127.0.0.1:49080", DATA_VOLUME, lambda: reads.append("read") or token
    )

    adapter = McpAdapter(CONFIG, controller=RunningController(), auto_start=False)
    assert reads == ["read"] and calls == []
    response = adapter.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})

    assert response is not None and response["result"]["tools"] == []
    assert len(calls) == 1
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err


def test_bridge_reports_a_refused_control_token_without_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import localcloud_cli.java_client as java_client_module

    token = "old-token-" + "Qw7" * 12
    calls: list[dict[str, Any]] = []

    class _Refused:
        status_code = 401
        content = b"{}"

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"error": {"code": 401, "reason": "CONTROL_TOKEN_INVALID", "message": "token invalid"}}

    def post(url: str, **kwargs: Any) -> _Refused:
        calls.append(kwargs)
        return _Refused()

    monkeypatch.setattr(java_client_module, "_CONTROL_TOKENS", {})
    monkeypatch.setattr(java_client_module.httpx, "post", post)
    monkeypatch.setattr(mcp_module, "JavaMcpClient", java_client_module.JavaMcpClient)
    java_client_module.register_control_token(
        "http://127.0.0.1:49080", DATA_VOLUME, lambda: token
    )

    adapter = McpAdapter(CONFIG, controller=RunningController(), auto_start=False)
    response = adapter.handle(
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "x", "arguments": {}}}
    )

    assert response is not None
    assert response["error"]["data"]["code"] == "control_token_invalid"
    assert len(calls) == 2
    captured = capsys.readouterr()
    assert token not in str(response) + captured.out + captured.err
