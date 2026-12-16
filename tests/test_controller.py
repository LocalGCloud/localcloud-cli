from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest  # pyright: ignore[reportMissingImports]

import identity_fixtures

import localcloud_cli.controller as controller_module
import localcloud_cli.endpoints as endpoints_module
from localcloud_cli.config import (
    ACTIVE_RUNTIME_SCHEMA_VERSION,
    ActiveRuntime,
    HostPaths,
    LocalCloudConfig,
    data_volume_lock,
    load_active_runtime,
    load_config,
    runtime_settings,
    save_active_runtime,
)
from localcloud_cli.constants import DEFAULTS_CONFIG_LABEL
from localcloud_cli.controller import Controller
from localcloud_cli.docker_runtime import DockerRunPlan, RuntimeRecord
from localcloud_cli.errors import HostError


class FakeRuntime:
    def __init__(self) -> None:
        self.record: RuntimeRecord | None = None
        self.creates = 0
        self.starts = 0
        self.restarts = 0
        self.stops = 0
        self.removes: list[bool] = []
        self.remove_network_calls: list[bool] = []
        self.ready = True
        self.ready_delay = 0.0
        self.recreation = {
            "container": "managed",
            "network": "managed",
            "data_volume": "managed",
        }
        self.preferred: list[str | None] = []
        self.preflights: list[str | None] = []
        self.preflight_pulls: list[bool] = []
        self.create_pulls: list[bool] = []
        self.preflight_error: HostError | None = None
        self.preflight_delay = 0.0
        self.remove_delay = 0.0
        self.readiness_deadlines: list[float | None] = []
        self.prepared_images: list[tuple[Any, bool] | None] = []
        self.preview_network_exists: list[bool | None] = []
        self.preview_remove_network: list[bool] = []
        self.wait_error: HostError | None = None
        self.log_calls: list[tuple[LocalCloudConfig, RuntimeRecord, int]] = []
        self.follow_calls: list[tuple[LocalCloudConfig, RuntimeRecord]] = []
        self.mysql_host_ip: str | None = None
        self.doctor_report: dict[str, Any] = {"status": "ok", "warning": "runtime warning"}
        self.effective: tuple[str, ...] | None = None
        self.image_details_result: dict[str, Any] = {
            "location": "Local",
            "image_id": "qualified",
            "sha": "sha256:qualified",
            "formatted": "(ID: qualified)",
        }
        self.image_details_images: list[str] = []
        self.image_status_images: list[str] = []
        self.ready_timeouts: list[float] = []
        self.planned_ports: dict[str, tuple[tuple[str, int], ...]] | None = None
        self.health_document: dict[str, Any] | None = {
            "status": "healthy",
            "console": {"enabled": True},
        }
        self.health_urls: list[str] = []
        self.create_error: HostError | None = None
        self.service_state_list: list[dict[str, Any]] | None = None
        self.restore_calls: list[RuntimeRecord] = []
        self.restore_error: Exception | None = None
        self.companion_warning_list: list[str] = []
        self.orphan_removals: list[list[dict[str, Any]]] = []
        self.service_failures_list: list[dict[str, Any]] = []
        self.service_failure_urls: list[str] = []




    def resolve(
        self,
        _config: LocalCloudConfig,
        *,
        preferred_container_id: str | None = None,
        require: bool = False,
    ) -> RuntimeRecord | None:
        self.preferred.append(preferred_container_id)
        if self.record is None and require:
            raise HostError("runtime_not_found", "not found")
        return self.record

    def preflight_create(
        self,
        _config: LocalCloudConfig,
        replacing: RuntimeRecord | None = None,
        *,
        pull: bool | None = None,
        observer: Any | None = None,
        local_only: bool = False,
    ) -> tuple[Any, bool]:
        # Mirror DockerRuntime.preflight_create: an omitted pull means pull.
        pull = False if local_only else (True if pull is None else pull)
        if self.preflight_delay:
            controller_module.time.sleep(self.preflight_delay)
        self.preflights.append(
            None if replacing is None else str(replacing.container_id)
        )
        self.preflight_pulls.append(pull)
        if self.preflight_error is not None:
            raise self.preflight_error
        return None, pull

    def plan_run(
        self,
        config: LocalCloudConfig,
        _image: Any,
        *,
        replacing: RuntimeRecord | None = None,
    ) -> DockerRunPlan:
        _ = replacing
        return DockerRunPlan(
            image=config.image,
            name=config.container_name,
            network_name=config.network_name,
            mem_limit=config.memory,
            volumes={
                config.data_volume: {
                    "bind": "/var/lib/localcloud",
                    "mode": "rw",
                }
            },
            ports=self.planned_ports
            or {
                "5380/tcp": (("127.0.0.1", 5380),),
                "5381/tcp": (("127.0.0.1", 5381),),
            },
            environment=config.environment,
            labels={},
        )

    def has_canonical_ports(
        self,
        config: LocalCloudConfig,
        runtime: RuntimeRecord,
    ) -> bool:
        if config.port_range is not None:
            start, end = config.port_range
            return all(
                start <= host_port <= end
                for bindings in runtime.published_ports.values()
                for _host_ip, host_port in bindings
            )
        expected = set(range(5380, 5406))
        if config.tls_enabled:
            expected.update((config.tls_port, 5392, 5393, 5394))
        return all(
            any(
                host_port == port
                for _host_ip, host_port in runtime.published_ports.get(
                    f"{port}/tcp", ()
                )
            )
            for port in expected
        )

    def inspect_run_plan(
        self,
        config: LocalCloudConfig,
        _current: RuntimeRecord,
    ) -> DockerRunPlan:
        return self.plan_run(config, None)


    def preview_create_commands(
        self,
        _config: LocalCloudConfig,
        run_plan: DockerRunPlan,
        *,
        volume_exists: bool | None = None,
        network_exists: bool | None = None,
    ) -> tuple[str, ...]:
        self.preview_network_exists.append(network_exists)
        _ = volume_exists, network_exists
        return (run_plan.command(),)

    def preview_remove_commands(
        self,
        config: LocalCloudConfig,
        current: RuntimeRecord,
        *,
        remove_volume: bool,
        remove_network: bool = True,
    ) -> tuple[str, ...]:
        self.preview_remove_network.append(remove_network)
        # Like DockerRuntime: stop if running, the container, then the volume.
        commands = (
            [f"docker stop -t 30 {current.name}"] if current.state == "running" else []
        )
        commands.append(f"docker rm {current.container_id}")
        if remove_volume:
            commands.append(f"docker volume rm -f {config.data_volume}")
        return tuple(commands)

    def create(
        self,
        config: LocalCloudConfig,
        *,
        pull: bool = False,
        readiness_deadline: float | None = None,
        observer: Any | None = None,
        prepared_image: tuple[Any, bool] | None = None,
        run_plan: DockerRunPlan | None = None,
    ) -> RuntimeRecord:
        self.creates += 1
        self.create_pulls.append(pull)
        self.readiness_deadlines.append(readiness_deadline)
        self.prepared_images.append(prepared_image)
        if self.create_error is not None:
            if self.create_error.code == "services_not_ready":
                # Like DockerRuntime.create: the container runs, its services lag.
                self.record = _record(config, container_id=f"container-{self.creates}")
            raise self.create_error
        self.record = replace(
            _record(config, container_id=f"container-{self.creates}"),
            volume_created=self.creates == 1,
        )
        return self.record

    def start(
        self,
        _config: LocalCloudConfig,
        current: RuntimeRecord,
        *,
        readiness_deadline: float | None = None,
        observer: Any | None = None,
    ) -> RuntimeRecord:
        self.readiness_deadlines.append(readiness_deadline)
        if current.state != "running":
            self.starts += 1
        if self.wait_error is not None:
            raise self.wait_error
        self.ready = True
        self.record = replace(current, state="running", health="healthy")
        return self.record

    def restart(
        self,
        _config: LocalCloudConfig,
        current: RuntimeRecord,
        *,
        readiness_deadline: float | None = None,
        observer: Any | None = None,
    ) -> RuntimeRecord:
        self.restarts += 1
        self.readiness_deadlines.append(readiness_deadline)
        self.record = replace(current, state="running", health="healthy")
        return self.record

    def stop(
        self,
        _config: LocalCloudConfig,
        current: RuntimeRecord,
        *,
        observer: Any | None = None,
    ) -> RuntimeRecord:
        self.stops += 1
        self.record = replace(current, state="exited", health=None)
        return self.record

    def remove(
        self,
        _config: LocalCloudConfig,
        _current: RuntimeRecord,
        *,
        remove_volume: bool,
        remove_network: bool = True,
        observer: Any | None = None,
    ) -> None:
        if self.remove_delay:
            controller_module.time.sleep(self.remove_delay)
        self.removes.append(remove_volume)
        self.remove_network_calls.append(remove_network)
        self.record = None

    def recreation_ownership(
        self, _config: LocalCloudConfig
    ) -> dict[str, str]:
        return dict(self.recreation)

    def logs(
        self,
        config: LocalCloudConfig,
        current: RuntimeRecord,
        *,
        tail: int,
    ) -> str:
        self.log_calls.append((config, current, tail))
        return f"tail={tail}"

    def follow_logs(self, config: LocalCloudConfig, current: RuntimeRecord) -> str:
        self.follow_calls.append((config, current))
        return "follow"

    def mysql_companion_host_ip(self, _config: LocalCloudConfig) -> str | None:
        return self.mysql_host_ip

    def is_ready(
        self,
        _current: RuntimeRecord,
        *,
        timeout: float = 3.0,
    ) -> bool:
        self.ready_timeouts.append(timeout)
        if self.ready_delay:
            controller_module.time.sleep(min(self.ready_delay, timeout))
        return self.ready

    def effective_services(self, _current: RuntimeRecord) -> tuple[str, ...] | None:
        return self.effective

    def service_failures(
        self, url: str, *, timeout: float = 3.0
    ) -> list[dict[str, Any]]:
        self.service_failure_urls.append(url)
        return list(self.service_failures_list)

    def health(self, url: str, *, timeout: float = 3.0) -> dict[str, Any] | None:
        self.health_urls.append(url)
        return self.health_document

    def doctor(self) -> dict[str, Any]:
        return dict(self.doctor_report)

    def port_diagnostics(
        self,
        *,
        tls_enabled: bool = False,
        tls_port: int | None = None,
        local_only: bool = True,
        mysql_port: int | None = None,
        config: LocalCloudConfig | None = None,
    ) -> dict[str, Any]:
        self.port_diagnostics_mysql_port = (
            config.mysql_port if config is not None else mysql_port
        )
        return {
            "canonical_ports": list(range(5380, 5406)),
            "all_canonical_available": True,
            "occupied_ports": [],
            "localcloud_ports": [],
            "alternative_range": None,
            "status": "available",
        }

    def image_status(self, image_name: str) -> str:
        self.image_status_images.append(image_name)
        return "available locally"

    def image_details(self, image_name: str) -> dict[str, Any]:
        self.image_details_images.append(image_name)
        return dict(self.image_details_result)

    def cleanup_resources(
        self, invalid: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "removed": [{"kind": e["kind"], "name": e["name"]} for e in invalid],
            "failures": [],
        }

    def remove_orphaned_children(
        self, orphaned: list[dict[str, Any]]
    ) -> dict[str, Any]:
        self.orphan_removals.append(orphaned)
        return {
            "removed": [{"kind": e["kind"], "name": e["name"]} for e in orphaned],
            "failures": [],
        }

    def companion_warnings(self, _config: LocalCloudConfig) -> list[str]:
        return list(self.companion_warning_list)

    def service_states(self, _runtime: RuntimeRecord) -> list[dict[str, Any]] | None:
        return self.service_state_list

    def restore_previous_runtime(
        self,
        config: LocalCloudConfig,
        previous: RuntimeRecord,
        *,
        observer: Any | None = None,
    ) -> RuntimeRecord:
        self.restore_calls.append(previous)
        if self.restore_error is not None:
            raise self.restore_error
        self.record = replace(
            _record(config, container_id="container-restored"),
            image_id=previous.image_id,
        )
        return self.record


class FakeJavaClient:
    projects: set[str] = {"local-gcp-project"}
    reset_projects: list[str] = []
    seeds: list[tuple[str, str, bool]] = []
    fail_seed = False
    seed_attempts = 0
    create_calls = 0
    catalog_failures: list[Exception] = []
    catalog_error: Exception | None = None
    timeouts: list[float] = []
    create_error: Exception | None = None
    create_failures: list[Exception] = []
    create_commits_before_error = False

    def __init__(
        self,
        _url: str,
        project: str,
        user: str,
        timeout: float = 60.0,
    ):
        self.project = project
        self.user = user
        type(self).timeouts.append(timeout)

    def list_projects(self) -> list[dict[str, str]]:
        if type(self).catalog_failures:
            raise type(self).catalog_failures.pop(0)
        error = type(self).catalog_error
        if error is not None:
            raise error
        return [
            {"project_id": project}
            for project in sorted(type(self).projects)
        ]

    def project_exists(self) -> bool:
        return any(
            item["project_id"] == self.project
            for item in self.list_projects()
        )

    def create_project(self) -> None:
        type(self).create_calls += 1
        if type(self).create_failures:
            raise type(self).create_failures.pop(0)
        error = type(self).create_error
        if error is not None:
            if type(self).create_commits_before_error:
                type(self).projects.add(self.project)
            raise error
        type(self).projects.add(self.project)

    def reset_project(self) -> None:
        type(self).reset_projects.append(self.project)

    def seed_project(self, yaml: str, *, volatile_only: bool) -> None:
        type(self).seed_attempts += 1
        if type(self).fail_seed:
            raise RuntimeError("seed failed")
        type(self).seeds.append((self.project, yaml, volatile_only))


@pytest.fixture(autouse=True)
def fake_java(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeJavaClient.projects = {"local-gcp-project"}
    FakeJavaClient.reset_projects = []
    FakeJavaClient.seeds = []
    FakeJavaClient.fail_seed = False
    FakeJavaClient.seed_attempts = 0
    FakeJavaClient.create_calls = 0
    FakeJavaClient.catalog_failures = []
    FakeJavaClient.catalog_error = None
    FakeJavaClient.create_error = None
    FakeJavaClient.create_failures = []
    FakeJavaClient.create_commits_before_error = False
    FakeJavaClient.timeouts = []
    monkeypatch.setattr(controller_module, "JavaMcpClient", FakeJavaClient)
    monkeypatch.setattr(
        endpoints_module,
        "environment_config",
        lambda _environment, project, user, output_format: {
            "GOOGLE_CLOUD_PROJECT": project,
            "LOCALCLOUD_USER": user,
        },
    )


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _java_transport_error(
    *,
    status_code: int = 503,
    retryable: bool = True,
) -> HostError:
    return HostError(
        "java_mcp_unavailable",
        "Java LocalCloud MCP request failed",
        {
            "url": "http://127.0.0.1:49080/mcp",
            "method": "tools/call",
            "cause": f"HTTP {status_code}",
            "retryable": retryable,
            "status_code": status_code,
        },
    )


def _java_connection_refused() -> HostError:
    return HostError(
        "java_project_api_unavailable",
        "Java LocalCloud project API request failed",
        {
            "url": "http://127.0.0.1:49080/projects",
            "method": "POST",
            "cause": "[Errno 61] Connection refused",
            "retryable": True,
            "connect_failed": True,
        },
    )


def _paths(tmp_path: Path) -> HostPaths:
    return HostPaths(home=tmp_path / "home", locks=tmp_path / "home" / "locks")


def _config(
    tmp_path: Path,
    *,
    paths: HostPaths,
    yaml: str | None = None,
    **kwargs: Any,
) -> LocalCloudConfig:
    if yaml is not None:
        (tmp_path / "localcloud.yaml").write_text(yaml, encoding="utf-8")
    return load_config(directory=tmp_path, paths=paths, **kwargs)


def _record(
    config: LocalCloudConfig,
    *,
    container_id: str = "container-existing",
    origin: str = "managed",
    ownership: dict[str, str] | None = None,
    state: str = "running",
    image_id: str = "sha256:image",
    configured_image_id: str | None = "sha256:image",
    published_ports: dict[str, tuple[tuple[str, int], ...]] | None = None,
) -> RuntimeRecord:
    return RuntimeRecord(
        data_volume=config.data_volume,
        origin=origin,
        ownership=ownership
        or {
            "container": "managed",
            "network": "managed",
            "data_volume": "managed",
        },
        name=config.container_name or "localcloud",
        container_id=container_id,
        state=state,
        health="healthy" if state == "running" else None,
        url="http://127.0.0.1:49080",
        connect_url="http://127.0.0.1:49080",
        endpoint_map={"5380": 49080},
        network_name=config.network_name or "localcloud",
        mount={
            "type": "volume",
            "source": config.data_volume,
            "destination": "/var/lib/localcloud",
            "mode": "rw",
            "read_write": True,
        },
        configured_image=config.image,
        configured_image_id=configured_image_id,
        actual_image=config.image,
        image_id=image_id,
        config_hash=config.config_hash,
        config_path=str(config.config_path) if config.config_path else "<defaults>",
        runtime_settings=runtime_settings(config),
        services=(
            "<default>"
            if config.services is None
            else ",".join(config.services)
        ),
        data=config.data,
        labels={},
        drift={},
        published_ports=published_ports
        or {
            f"{port}/tcp": (("127.0.0.1", port),)
            for port in range(5380, 5406)
        },
    )


def _controller(tmp_path: Path) -> tuple[Controller, FakeRuntime, HostPaths]:
    paths = _paths(tmp_path)
    runtime = FakeRuntime()
    return Controller(runtime=cast(Any, runtime), paths=paths), runtime, paths


class _RuntimeObserver:
    def __init__(self) -> None:
        self.logs: list[str] = []
        self.debug_messages: list[str] = []
        self.stopping_calls: list[tuple[LocalCloudConfig, Any]] = []
        self.starting_calls: list[LocalCloudConfig] = []

    def runtime_logs(self, value: str) -> None:
        self.logs.append(value)

    def debug(self, value: str) -> None:
        self.debug_messages.append(value)

    def stopping(self, config: LocalCloudConfig, current: Any = None) -> None:
        self.stopping_calls.append((config, current))

    def starting(self, config: LocalCloudConfig) -> None:
        self.starting_calls.append(config)


def test_start_uses_selected_project_as_context_without_creating_it(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(
        tmp_path,
        paths=paths,
        project="new-project",
        user="agent@example.test",
    )
    FakeJavaClient.catalog_error = _java_transport_error(
        status_code=403,
        retryable=False,
    )

    result = controller.start(config)

    assert result["status"] == "started"
    assert result["data_volume"] == "localcloud-data"
    assert result["project"] == "new-project"
    assert result["origin"] == "managed"
    assert result["ownership"]["data_volume"] == "managed"
    assert result["container"]["id"] == "container-1"
    assert result["mcp"]["args"] == [
        "mcp",
        "--data-volume",
        "localcloud-data",
        "--project-id",
        "new-project",
        "--user",
        "agent@example.test",
    ]
    assert runtime.creates == 1
    assert FakeJavaClient.create_calls == 0
    active = load_active_runtime(paths)
    assert active is not None
    assert active.data_volume == config.data_volume
    assert active.image == config.image
    assert active.container_id == "container-1"


def test_start_reports_docker_logs_to_observer(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    _ = paths
    config = _config(tmp_path, paths=paths)
    observer = _RuntimeObserver()

    result = controller.start(config, observer=observer)

    assert result["status"] == "started"
    # Progress logs continue the readiness wait's cursor.
    assert runtime.follow_calls
    assert observer.logs == ["follow"]
    # _runtime_logs uses tail=20 for the result dict.
    assert result["logs"] == "tail=20"


def test_start_debug_emits_one_copyable_ranged_run_command(
    tmp_path: Path,
) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    observer = _RuntimeObserver()

    controller.start(config, observer=observer)

    commands = [
        message
        for message in observer.debug_messages
        if message.startswith("docker run ")
    ]
    assert len(commands) == 1
    assert "5380-5381:5380-5381/tcp" in commands[0]
    assert not any(
        message.startswith(("Lifecycle action", "Published ports"))
        for message in observer.debug_messages
    )


def test_restart_reports_docker_logs_to_observer(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    _ = paths
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, state="exited")
    observer = _RuntimeObserver()

    result = controller.restart(config, observer=observer)

    assert result["status"] == "restarted"
    assert runtime.follow_calls
    assert observer.logs == ["follow"]
    # _runtime_logs uses tail=20 for the result dict.
    assert result["logs"] == "tail=20"


def test_restart_replacement_reports_runtime_logs_once(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    observer = _RuntimeObserver()

    result = controller.restart(config, pull=True, observer=observer)

    assert isinstance(result, dict)
    assert result["status"] == "restarted"
    assert observer.logs == ["follow"]
    assert len(runtime.follow_calls) == 1


def test_start_adopts_attached_container_without_reconfiguration(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(
        original,
        origin="attached",
        ownership={
            "container": "attached",
            "network": "attached",
            "data_volume": "attached",
        },
    )
    changed = _config(tmp_path, paths=paths, yaml="host:\n  memory: 8g\n")

    result = controller.start(changed)

    assert result["status"] == "already_running"
    assert result["origin"] == "attached"
    assert result["container"]["id"] == "container-existing"
    assert runtime.removes == []
    assert runtime.creates == 0


def test_start_reuses_stopped_same_volume_container(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, state="exited")

    result = controller.start(config)

    assert result["status"] == "started"
    assert result["container"]["id"] == "container-existing"
    assert runtime.starts == 1
    assert runtime.creates == 0
    assert runtime.removes == []
    assert runtime.readiness_deadlines
    assert runtime.readiness_deadlines[0] is not None


def test_start_retries_transient_project_catalog_readiness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    transient = _java_transport_error()
    FakeJavaClient.catalog_failures = [transient, transient]
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    result = controller.start(config, ensure_project=True)

    assert result["status"] == "already_running"
    assert result["container"]["id"] == "container-existing"
    assert clock.now == 2.0
    assert runtime.creates == 0
    assert runtime.starts == 0
    assert runtime.restarts == 0
    assert all(0 < timeout <= 5 for timeout in FakeJavaClient.timeouts)


def test_start_readiness_deadline_begins_after_slow_image_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    clock = FakeClock()
    runtime.preflight_delay = 95.0
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    result = controller.start(config)

    assert result["status"] == "started"
    assert clock.now == 95.0
    assert runtime.readiness_deadlines == [155.0]
    assert runtime.prepared_images == [(None, False)]


def test_start_replacement_deadline_begins_after_slow_image_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    clock = FakeClock()
    runtime.preflight_delay = 95.0
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    result = controller.start(config, pull=True)

    assert result["status"] == "started"
    assert clock.now == 95.0
    assert runtime.preflight_pulls == [True]
    assert runtime.readiness_deadlines == [155.0]
    assert runtime.prepared_images == [(None, True)]


def test_start_replacement_deadline_begins_after_graceful_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    clock = FakeClock()
    runtime.remove_delay = 28.0
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    result = controller.start(config, pull=True)

    assert result["status"] == "started"
    assert runtime.removes
    assert runtime.readiness_deadlines == [88.0]


def test_start_fails_immediately_for_permanent_project_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    FakeJavaClient.catalog_error = _java_transport_error(
        status_code=403,
        retryable=False,
    )
    monkeypatch.setattr(
        controller_module.time,
        "sleep",
        lambda _seconds: pytest.fail("permanent errors must not be retried"),
    )

    with pytest.raises(HostError) as caught:
        controller.start(config, ensure_project=True)

    assert caught.value.code == "project_create_failed"
    cause = caught.value.details["cause"]
    assert cause["details"]["status_code"] == 403
    assert cause["details"]["retryable"] is False
    assert runtime.creates == 0
    assert runtime.starts == 0
    assert runtime.restarts == 0


def test_start_project_readiness_uses_one_shared_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    FakeJavaClient.catalog_error = _java_transport_error()
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    with pytest.raises(HostError) as caught:
        controller.start(config, ensure_project=True)

    assert caught.value.code == "runtime_readiness_timeout"
    assert caught.value.details["phase"] == "project_catalog"
    assert caught.value.details["timeout_seconds"] == 60.0
    assert (
        caught.value.details["last_error"]["details"]["status_code"]
        == 503
    )
    assert clock.now == 60.0


def test_start_creates_project_without_applying_seed(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    (tmp_path / "seed.yaml").write_text(
        "projects:\n  - projectId: new-project\n",
        encoding="utf-8",
    )
    config = _config(
        tmp_path,
        paths=paths,
        yaml="context:\n  project: new-project\nhost:\n  seed: seed.yaml\n",
    )
    runtime.record = _record(config)

    result = controller.start(config, ensure_project=True)

    assert result["status"] == "already_running"
    assert FakeJavaClient.create_calls == 1
    assert FakeJavaClient.seed_attempts == 0
    assert runtime.creates == 0
    assert runtime.starts == 0
    assert runtime.restarts == 0


def test_start_observes_project_after_transient_create_response_failure(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    (tmp_path / "seed.yaml").write_text(
        "projects:\n  - projectId: new-project\n",
        encoding="utf-8",
    )
    config = _config(
        tmp_path,
        paths=paths,
        yaml="context:\n  project: new-project\nhost:\n  seed: seed.yaml\n",
    )
    runtime.record = _record(config)
    FakeJavaClient.create_error = _java_transport_error()
    FakeJavaClient.create_commits_before_error = True

    result = controller.start(config, ensure_project=True)

    assert result["status"] == "already_running"
    assert FakeJavaClient.create_calls == 1
    assert FakeJavaClient.seed_attempts == 0


def test_start_preserves_transient_create_failure_at_visibility_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(
        tmp_path,
        paths=paths,
        yaml="context:\n  project: new-project\n",
    )
    runtime.record = _record(config)
    FakeJavaClient.create_error = _java_transport_error()
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    with pytest.raises(HostError) as caught:
        controller.start(config, ensure_project=True)

    assert caught.value.code == "runtime_readiness_timeout"
    assert caught.value.details["phase"] == "project_visibility"
    last_error = caught.value.details["last_error"]
    assert last_error["details"]["status_code"] == 503
    assert last_error["details"]["retryable"] is True
    assert FakeJavaClient.create_calls == 1
    assert clock.now == 60.0


def test_start_resends_project_creation_the_gateway_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(
        tmp_path,
        paths=paths,
        yaml="context:\n  project: new-project\n",
    )
    runtime.record = _record(config)
    FakeJavaClient.create_failures = [
        _java_connection_refused(),
        _java_connection_refused(),
    ]
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    result = controller.start(config, ensure_project=True)

    assert result["status"] == "already_running"
    assert FakeJavaClient.create_calls == 3
    assert "new-project" in FakeJavaClient.projects
    assert clock.now < 5.0


def test_start_reports_project_creation_refused_until_the_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(
        tmp_path,
        paths=paths,
        yaml="context:\n  project: new-project\n",
    )
    runtime.record = _record(config)
    FakeJavaClient.create_error = _java_connection_refused()
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    with pytest.raises(HostError) as caught:
        controller.start(config, ensure_project=True)

    assert caught.value.code == "runtime_readiness_timeout"
    assert caught.value.details["phase"] == "project_create"
    assert caught.value.details["last_error"]["details"]["connect_failed"] is True
    assert FakeJavaClient.create_calls > 1
    assert clock.now == 60.0


def test_start_waits_for_running_same_volume_container_without_restart(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        origin="attached",
        ownership={
            "container": "attached",
            "network": "attached",
            "data_volume": "attached",
        },
        published_ports={
            f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
            for offset, port in enumerate(range(5380, 5406))
        },
    )
    runtime.ready = False

    result = controller.start(config)

    assert result["status"] == "already_running"
    assert result["container"]["id"] == "container-existing"
    assert runtime.starts == 0
    assert runtime.restarts == 0
    assert runtime.creates == 0
    assert runtime.readiness_deadlines
    assert runtime.readiness_deadlines[0] is not None


def test_start_does_not_restart_running_attached_container_when_wait_fails(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        origin="attached",
        ownership={
            "container": "attached",
            "network": "attached",
            "data_volume": "attached",
        },
    )
    runtime.ready = False
    runtime.wait_error = HostError(
        "health_timeout",
        "LocalCloud did not become healthy",
    )

    with pytest.raises(HostError) as caught:
        controller.start(config)

    assert caught.value is runtime.wait_error
    assert runtime.starts == 0
    assert runtime.restarts == 0
    assert runtime.creates == 0



def test_reconfiguration_preflight_preserves_current_runtime_on_failure(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(original)
    runtime.preflight_error = HostError(
        "managed_image_capability_missing", "replacement is incompatible"
    )
    changed = _config(tmp_path, paths=paths, yaml="host:\n  memory: 8g\n")

    with pytest.raises(HostError) as caught:
        controller.start(changed)

    assert caught.value.code == "managed_image_capability_missing"
    assert runtime.removes == []
    assert runtime.record is not None


@pytest.mark.parametrize("command", ["start", "restart", "reset"])
@pytest.mark.parametrize("local_only", [False, True])
def test_changing_local_only_replaces_managed_container_and_preserves_volume(
    tmp_path: Path, command: str, local_only: bool
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = replace(_config(tmp_path, paths=paths), local_only=not local_only)
    runtime.record = _record(original)
    changed = replace(original, local_only=local_only)

    getattr(controller, command)(changed)

    assert runtime.removes == [False]
    assert runtime.creates == 1
    assert runtime.record.runtime_settings["local_only"] is local_only
    steps = controller._manual_purge_steps(changed, runtime.record)
    assert ("--local-only" in steps[-1]) is local_only



def test_managed_container_on_attached_volume_can_be_reconfigured(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(
        original,
        origin="attached",
        ownership={
            "container": "managed",
            "network": "managed",
            "data_volume": "attached",
        },
    )
    changed = _config(tmp_path, paths=paths, yaml="host:\n  memory: 8g\n")

    result = controller.start(changed)

    assert result["status"] == "reconfigured"
    assert result["changed_fields"] == ["config_path", "memory"]
    assert runtime.removes == [False]
    assert runtime.creates == 1


def test_reconfigure_with_unchanged_network_name_never_tears_down_network(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(original)
    changed = _config(tmp_path, paths=paths, yaml="host:\n  memory: 8g\n")

    result = controller.start(changed)

    # A memory change is unrelated to the network - `docker network create`
    # never varies with it, so the still-valid network must be left alone
    # instead of being torn down and recreated.
    assert result["status"] == "reconfigured"
    assert runtime.remove_network_calls == [False]
    assert runtime.preview_network_exists[-1] is True


def test_reconfigure_to_ephemeral_preserves_existing_persistent_volume(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    assert original.data == "persistent"
    runtime.record = _record(original)
    changed = _config(tmp_path, paths=paths, yaml="host:\n  data: ephemeral\n")

    result = controller.start(changed)

    assert result["status"] == "reconfigured"
    # The existing volume already holds persistent data; an implicit
    # reconfigure must never discard it just because the new config no
    # longer requests persistence, since `remove()` runs before `create()`
    # can prove the replacement will actually succeed.
    assert runtime.removes == [False]
    assert runtime.creates == 1


def test_restart_never_replaces_attached_container(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(
        original,
        origin="attached",
        ownership={
            "container": "attached",
            "network": "attached",
            "data_volume": "attached",
        },
    )
    changed = _config(tmp_path, paths=paths, yaml="host:\n  memory: 8g\n")

    result = controller.restart(changed)

    assert result["status"] == "restarted"
    assert result["container"]["id"] == "container-existing"
    assert runtime.restarts == 1
    assert runtime.removes == []


def test_restart_with_pull_replaces_runtime_and_requests_image_pull(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    result = controller.restart(config, pull=True)

    assert result["status"] == "restarted"
    assert runtime.preflight_pulls == [True]
    assert runtime.removes == [False]
    assert runtime.creates == 1
    assert runtime.restarts == 0


def test_restart_without_pull_replaces_runtime_without_image_pull(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    result = controller.restart(config, pull=False)

    assert result["status"] == "restarted"
    assert runtime.preflight_pulls == [False]
    assert runtime.removes == [False]
    assert runtime.creates == 1
    assert runtime.restarts == 0


def test_restart_defaults_to_replacing_runtime_without_image_pull(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    result = controller.restart(config)

    assert result["status"] == "restarted"
    assert runtime.preflight_pulls == [False]
    assert runtime.removes == [False]
    assert runtime.creates == 1
    assert runtime.restarts == 0


def test_restart_replaces_managed_runtime_with_noncanonical_ports(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        published_ports={
            f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
            for offset, port in enumerate(range(5380, 5406))
        },
    )

    result = controller.restart(config)

    assert result["status"] == "reconfigured"
    assert result["changed_fields"] == ["ports"]
    assert runtime.removes == [False]
    assert runtime.creates == 1
    assert runtime.restarts == 0


def test_configured_port_range_needs_no_confirmation(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, port_range="6000-6099")
    runtime.planned_ports = {
        f"{port}/tcp": (("127.0.0.1", 6000 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }

    result = controller.start(config)

    assert result["status"] == "started"
    assert runtime.creates == 1


def test_restart_keeps_the_port_range_the_runtime_was_started_with(
    tmp_path: Path,
) -> None:
    # `lc start --port-range 6000-6099` then `lc restart`: the restart keeps
    # the runtime in its range instead of proposing (and, non-interactively,
    # refusing) a move back to the canonical ports.
    controller, runtime, paths = _controller(tmp_path)
    ranged_ports = {
        f"{port}/tcp": (("127.0.0.1", 6000 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }
    runtime.record = _record(
        _config(tmp_path, paths=paths, port_range="6000-6099"),
        published_ports=ranged_ports,
    )
    runtime.planned_ports = ranged_ports

    result = controller.restart(_config(tmp_path, paths=paths))

    assert result["status"] == "restarted"
    assert "changed_fields" not in result
    assert runtime.creates == 1
    assert runtime.record.runtime_settings is not None
    assert runtime.record.runtime_settings["port_range"] == "6000-6099"


def test_restart_port_range_flag_replaces_the_recorded_range(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(
        _config(tmp_path, paths=paths, port_range="6000-6099"),
        published_ports={
            f"{port}/tcp": (("127.0.0.1", 6000 + offset),)
            for offset, port in enumerate(range(5380, 5406))
        },
    )
    runtime.planned_ports = {
        f"{port}/tcp": (("127.0.0.1", 7000 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }

    result = controller.restart(
        _config(tmp_path, paths=paths, port_range="7000-7099")
    )

    assert result["status"] == "reconfigured"
    assert "ports" in result["changed_fields"]
    assert runtime.record.runtime_settings is not None
    assert runtime.record.runtime_settings["port_range"] == "7000-7099"


def test_restart_requires_confirmation_before_alternative_port_replacement(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    alternative_ports = {
        f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }
    runtime.record = _record(config, published_ports=alternative_ports)
    runtime.planned_ports = alternative_ports

    with pytest.raises(HostError) as caught:
        controller.restart(config)

    assert caught.value.code == "port_mapping_confirmation_required"
    assert caught.value.details["mappings"][0] == {
        "host_ip": "127.0.0.1",
        "host_port": 5508,
        "container_port": 5380,
        "protocol": "tcp",
    }
    assert runtime.stops == 0
    assert runtime.removes == []
    assert runtime.creates == 0
    assert runtime.record.state == "running"


def test_start_requires_confirmation_before_alternative_port_create(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.planned_ports = {
        f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }

    with pytest.raises(HostError) as caught:
        controller.start(config)

    assert caught.value.code == "port_mapping_confirmation_required"
    assert runtime.creates == 0


def test_restart_declined_alternative_mapping_does_not_mutate_docker(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    alternative_ports = {
        f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }
    runtime.record = _record(config, published_ports=alternative_ports)
    runtime.planned_ports = alternative_ports

    with pytest.raises(HostError) as caught:
        controller.restart(config, confirm_port_mapping=lambda _plan: False)

    assert caught.value.code == "port_mapping_declined"
    assert runtime.stops == 0
    assert runtime.removes == []
    assert runtime.creates == 0
    assert runtime.record.state == "running"


def test_restart_asks_about_alternative_ports_while_the_runtime_still_runs(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    alternative_ports = {
        f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }
    runtime.record = _record(config, published_ports=alternative_ports)
    runtime.planned_ports = alternative_ports
    stops_when_asked: list[int] = []

    def decline(_plan: DockerRunPlan) -> bool:
        stops_when_asked.append(runtime.stops)
        return False

    with pytest.raises(HostError) as caught:
        controller.restart(config, confirm_port_mapping=decline)

    assert caught.value.code == "port_mapping_declined"
    assert stops_when_asked == [0]
    assert runtime.stops == 0
    assert runtime.record.state == "running"


def test_restart_preflight_failure_leaves_the_running_runtime_untouched(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    runtime.preflight_error = HostError(
        "invalid_image", "Selected LocalCloud image could not be pulled"
    )

    with pytest.raises(HostError) as caught:
        controller.restart(config, pull=True)

    assert caught.value.code == "invalid_image"
    assert runtime.stops == 0
    assert runtime.removes == []
    assert runtime.creates == 0
    assert runtime.record.state == "running"


def test_restart_dry_run_prints_alternative_mapping_without_confirmation(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    alternative_ports = {
        f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }
    runtime.record = _record(config, published_ports=alternative_ports)
    runtime.planned_ports = alternative_ports

    result = controller.restart(
        config,
        dry_run=True,
        confirm_port_mapping=lambda _plan: pytest.fail(
            "dry-run must not request confirmation"
        ),
    )

    assert isinstance(result, str)
    assert "127.0.0.1:5508-5533:5380-5405/tcp" in result
    assert runtime.removes == []
    assert runtime.creates == 0


def test_restart_accepts_confirmed_alternative_mapping(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    alternative_ports = {
        f"{port}/tcp": (("127.0.0.1", 5508 + offset),)
        for offset, port in enumerate(range(5380, 5406))
    }
    runtime.record = _record(config, published_ports=alternative_ports)
    runtime.planned_ports = alternative_ports
    proposed: list[DockerRunPlan] = []

    def confirm(plan: DockerRunPlan) -> bool:
        proposed.append(plan)
        return True

    result = controller.restart(
        config,
        confirm_port_mapping=confirm,
    )

    assert result["status"] == "reconfigured"
    assert proposed[0].ports == alternative_ports
    assert runtime.removes == [False]
    assert runtime.creates == 1


def test_start_with_pull_replaces_running_runtime(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    result = controller.start(config, pull=True)

    assert result["status"] == "started"
    assert runtime.preflight_pulls == [True]
    assert runtime.removes == [False]
    assert runtime.creates == 1

def test_restart_replaces_container_when_local_image_id_is_updated(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        image_id="sha256:old-image",
        configured_image_id="sha256:new-image",
    )

    result = controller.restart(config)

    assert result["status"] == "reconfigured"
    assert result["changed_fields"] == ["image"]
    assert runtime.removes == [False]
    assert runtime.creates == 1
    assert runtime.restarts == 0


def test_restart_replaces_container_when_services_override_changes(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(original)
    changed = _config(tmp_path, paths=paths, services=["bigquery"])

    result = controller.restart(changed)

    assert result["status"] == "reconfigured"
    assert result["changed_fields"] == [
        "docker_socket",
        "effective_services",
        "services",
        "services_source",
    ]
    assert runtime.removes == [False]
    assert runtime.creates == 1
    assert runtime.restarts == 0


_HEADLESS_HEALTH = {"status": "healthy", "console": {"enabled": False}}


def test_restart_keeps_a_headless_runtime_headless(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(_config(tmp_path, paths=paths, console=False))
    runtime.health_document = _HEADLESS_HEALTH

    result = controller.restart(_config(tmp_path, paths=paths))

    assert result["status"] == "restarted"
    assert "changed_fields" not in result
    assert result["console"] == "disabled"
    assert runtime.record.runtime_settings is not None
    assert runtime.record.runtime_settings["environment"] == {
        "LOCALCLOUD_CONSOLE": "false"
    }
    # The Console check and the Console row share one /health request.
    assert len(runtime.health_urls) == 1


def test_start_reuses_a_headless_runtime_without_the_flag(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(_config(tmp_path, paths=paths, console=False))
    runtime.health_document = _HEADLESS_HEALTH

    result = controller.start(_config(tmp_path, paths=paths))

    assert result["status"] == "already_running"
    assert result["console"] == "disabled"
    assert runtime.creates == 0


def test_restart_with_ui_turns_the_console_back_on(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(_config(tmp_path, paths=paths, console=False))

    result = controller.restart(_config(tmp_path, paths=paths, console=True))

    assert result["status"] == "reconfigured"
    assert "console" not in result
    assert runtime.record.runtime_settings is not None
    assert runtime.record.runtime_settings["environment"] == {
        "LOCALCLOUD_CONSOLE": "true"
    }
    assert runtime.health_urls == []


def test_start_without_ui_warns_when_the_image_predates_headless_mode(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.health_document = {"status": "healthy"}

    result = controller.start(_config(tmp_path, paths=paths, console=False))

    assert result["status"] == "started"
    assert "predates headless mode" in result["warning"]
    assert result["console"] == "served (the image predates headless mode)"


def test_start_without_ui_fails_when_the_console_is_still_served(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)

    with pytest.raises(HostError) as error:
        controller.start(_config(tmp_path, paths=paths, console=False))

    assert error.value.code == "console_not_disabled"


def test_status_reports_a_headless_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(_config(tmp_path, paths=paths, console=False))
    runtime.health_document = _HEADLESS_HEALTH

    assert controller.status(_config(tmp_path, paths=paths))["console"] == "disabled"

    runtime.health_document = {"status": "healthy"}
    assert controller.status(_config(tmp_path, paths=paths))["console"] == (
        "served (the image predates headless mode)"
    )

    runtime.health_document = None
    assert controller.status(_config(tmp_path, paths=paths))["console"] == (
        "unknown (/health did not answer)"
    )


def test_server_console_enabled_does_not_undo_no_ui_on_restart(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    yaml = "server:\n  console:\n    enabled: true\n"
    runtime.record = _record(_config(tmp_path, paths=paths, yaml=yaml, console=False))
    runtime.health_document = _HEADLESS_HEALTH

    result = controller.restart(_config(tmp_path, paths=paths))

    assert result["status"] == "restarted"
    assert result["console"] == "disabled"
    assert runtime.record.runtime_settings is not None
    assert runtime.record.runtime_settings["environment"] == {
        "LOCALCLOUD_CONSOLE": "false"
    }
    # The config asks for the Console, the runtime keeps it off: say so.
    assert result["warning"] == (
        "localcloud.yaml sets server.console.enabled: true, but this runtime "
        "keeps the Console off as it was started (--no-ui); run lc restart --ui "
        "to apply the configuration."
    )
    assert controller.status(_config(tmp_path, paths=paths))["warning"] == result["warning"]


def test_server_console_disabled_warns_when_ui_keeps_the_console_on(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    yaml = "server:\n  console:\n    enabled: false\n"
    runtime.record = _record(_config(tmp_path, paths=paths, yaml=yaml, console=True))

    result = controller.start(_config(tmp_path, paths=paths))

    assert result["status"] == "already_running"
    assert "console" not in result
    assert result["warning"] == (
        "localcloud.yaml sets server.console.enabled: false, but this runtime "
        "keeps the Console on as it was started (--ui); run lc restart --no-ui "
        "to apply the configuration."
    )


def test_a_runtime_without_a_recorded_console_mode_gets_no_inheritance_warning(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(_config(tmp_path, paths=paths))
    yaml = "server:\n  console:\n    enabled: true\n"

    result = controller.status(_config(tmp_path, paths=paths, yaml=yaml))

    assert "warning" not in result


def test_server_console_enabled_still_sets_a_runtime_no_flag_chose(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(_config(tmp_path, paths=paths))
    runtime.health_document = _HEADLESS_HEALTH
    yaml = "server:\n  console:\n    enabled: false\n"

    result = controller.restart(_config(tmp_path, paths=paths, yaml=yaml))

    assert result["console"] == "disabled"
    assert runtime.record.runtime_settings is not None
    assert runtime.record.runtime_settings["environment"] == {}


_ATTACHED = {"container": "attached", "network": "attached", "data_volume": "attached"}


@pytest.mark.parametrize(
    ("console", "health"),
    [(False, {"status": "healthy", "console": {"enabled": True}}), (True, _HEADLESS_HEALTH)],
)
def test_ui_flag_on_a_container_lc_did_not_create_explains_it_cannot_change_it(
    tmp_path: Path, console: bool, health: dict[str, Any]
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(
        _config(tmp_path, paths=paths), origin="attached", ownership=_ATTACHED
    )
    runtime.health_document = health

    with pytest.raises(HostError) as error:
        controller.start(_config(tmp_path, paths=paths, console=console))

    assert error.value.code == "console_mode_unmanaged"
    assert ("--ui" if console else "--no-ui") in error.value.message
    assert "lc did not create it" in error.value.message
    assert load_active_runtime(paths) is None


def test_container_lc_did_not_create_starts_without_a_ui_flag(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(
        _config(tmp_path, paths=paths), origin="attached", ownership=_ATTACHED
    )
    runtime.health_document = _HEADLESS_HEALTH

    result = controller.start(_config(tmp_path, paths=paths))

    assert result["status"] == "already_running"
    assert "warning" not in result


@pytest.mark.parametrize("command", ["start", "restart"])
@pytest.mark.parametrize("saved_runtime", [False, True])
def test_plain_lifecycle_command_uses_default_image(
    tmp_path: Path, command: str, saved_runtime: bool
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    custom = _config(tmp_path, paths=paths, image="localcloud-go:example-full-arm64")
    runtime.record = _record(custom)
    if saved_runtime:
        controller._record_active(runtime.record, custom)

    plain = _config(tmp_path, paths=paths)
    assert (plain.image, plain.image_source) == ("agentcloud/localcloud:lite", "default")
    result = getattr(controller, command)(plain)

    assert result["status"] == "reconfigured"
    assert runtime.record.configured_image == plain.image
    active = load_active_runtime(paths)
    assert active is not None and active.image == plain.image


def test_lite_flag_still_replaces_a_full_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.record = _record(_config(tmp_path, paths=paths, lite=False))

    result = controller.restart(_config(tmp_path, paths=paths, lite=True))

    assert result["status"] == "reconfigured"
    assert runtime.record.configured_image == "agentcloud/localcloud:lite"


def test_start_of_a_stopped_runtime_does_not_count_the_registry_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, state="exited")
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    def no_newer_image(*_args: Any, **_kwargs: Any) -> tuple[Any, bool]:
        clock.sleep(95.0)
        return None, False

    runtime.preflight_create = no_newer_image  # type: ignore[method-assign]

    result = controller.start(config, pull=True)

    assert result["status"] == "started"
    assert runtime.readiness_deadlines == [155.0]


def test_start_attaches_to_running_runtime_without_replacing_when_local_image_differs(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        image_id="sha256:old-image",
        configured_image_id="sha256:new-image",
    )

    result = controller.start(config)

    assert result["status"] == "already_running"
    assert runtime.removes == []
    assert runtime.creates == 0


def test_start_with_allow_replace_false_reuses_running_container_even_if_reconfig_needed(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(original)
    changed = _config(tmp_path, paths=paths, services=["bigquery"])

    result = controller.start(changed, allow_replace=False)

    assert result["status"] == "already_running"
    assert runtime.removes == []
    assert runtime.creates == 0


def test_stop_preserves_attached_ephemeral_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, yaml="host:\n  data: ephemeral\n")
    runtime.record = _record(
        config,
        origin="attached",
        ownership={
            "container": "attached",
            "network": "attached",
            "data_volume": "attached",
        },
    )

    result = controller.stop(config)

    assert result["status"] == "stopped"
    assert result["container"]["name"] == config.container_name
    assert result["container"]["id"] == "container-existing"
    assert runtime.stops == 1
    assert runtime.removes == []


@pytest.mark.parametrize("data", ["persistent", "ephemeral"])
def test_stop_reports_not_running_without_mutating_stopped_runtime(
    tmp_path: Path, data: str,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = replace(_config(tmp_path, paths=paths), data=data)
    runtime.record = replace(_record(config), state="exited", health=None, url=None)

    result = controller.stop(config)

    assert result["status"] == "not_running"
    assert result["container"]["name"] == config.container_name
    assert result["container"]["id"] == "container-existing"
    assert result["container"]["state"] == "exited"
    assert runtime.stops == 0
    assert runtime.removes == []


def test_stop_removes_fully_managed_ephemeral_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, yaml="host:\n  data: ephemeral\n")
    runtime.record = _record(config)
    controller._record_active(runtime.record, config)
    assert load_active_runtime(paths) is not None

    result = controller.stop(config)

    assert result["status"] == "stopped"
    assert result["container"]["state"] == "removed"
    assert runtime.removes == [True]
    assert load_active_runtime(paths) is None


@pytest.mark.parametrize("stop_last_active", [False, True])
def test_ephemeral_stop_clears_only_the_selected_runtime(
    tmp_path: Path, stop_last_active: bool,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(
        tmp_path, paths=paths, yaml="host:\n  data: ephemeral\n", data_volume="ephemeral-a",
    )
    other_config = _config(tmp_path, paths=paths, data_volume="ephemeral-b")
    record = _record(config, container_id="container-a")
    other_record = _record(other_config, container_id="container-b")
    records = [(record, config), (other_record, other_config)]
    if stop_last_active:
        records.reverse()
    for remembered_record, remembered_config in records:
        controller._record_active(remembered_record, remembered_config)
    other_active = load_active_runtime(paths, data_volume=other_config.data_volume)
    assert other_active is not None
    runtime.record = record

    result = controller.stop(config)

    assert result["container"]["state"] == "removed"
    assert load_active_runtime(paths, data_volume=config.data_volume) is None
    assert load_active_runtime(paths, data_volume=other_config.data_volume) == other_active
    assert load_active_runtime(paths) == other_active


def test_ephemeral_stop_preserves_state_when_removal_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, yaml="host:\n  data: ephemeral\n")
    runtime.record = _record(config)
    controller._record_active(runtime.record, config)
    before = paths.active_runtime.read_bytes()

    def fail_remove(*args: Any, **kwargs: Any) -> None:
        raise HostError("cleanup_failed", "Runtime removal failed")

    monkeypatch.setattr(runtime, "remove", fail_remove)

    with pytest.raises(HostError, match="Runtime removal failed"):
        controller.stop(config)

    assert paths.active_runtime.read_bytes() == before


def test_reset_all_rejects_attached_resources_before_mutation(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.recreation["data_volume"] = "attached"

    with pytest.raises(HostError) as caught:
        controller.reset(config, all_projects=True)

    assert caught.value.code == "ownership_forbidden"
    assert runtime.removes == []
    assert runtime.creates == 0


def test_reset_all_refuses_and_prints_manual_volume_steps(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    with pytest.raises(HostError) as caught:
        controller.reset(config, all_projects=True)

    assert caught.value.code == "manual_volume_removal_required"
    steps = caught.value.details["steps"]
    assert any(
        line == f"docker volume rm -f {config.data_volume}" for line in steps
    )
    assert any(line.startswith("localcloud start ") for line in steps)
    assert runtime.removes == []
    assert runtime.creates == 0


def test_reset_all_steps_remove_the_stopped_container_before_its_volume(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    with pytest.raises(HostError) as caught:
        controller.reset(config, all_projects=True)

    # `stop` keeps a persistent runtime's container, and Docker refuses to
    # delete a volume that a container, running or not, still mounts.
    assert [
        step for step in caught.value.details["steps"] if not step.startswith("#")
    ][:-1] == [
        f"localcloud stop --data-volume {config.data_volume}",
        "docker rm container-existing",
        f"docker volume rm -f {config.data_volume}",
    ]
    assert runtime.preview_remove_network == [False]


def test_reset_all_steps_leave_removal_to_stop_for_a_managed_ephemeral_runtime(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, yaml="host:\n  data: ephemeral\n")
    runtime.record = _record(config)

    with pytest.raises(HostError) as caught:
        controller.reset(config, all_projects=True)

    assert [
        step for step in caught.value.details["steps"] if not step.startswith("#")
    ][:-1] == [
        f"localcloud stop --data-volume {config.data_volume}",
        f"docker volume rm -f {config.data_volume}",
    ]


def test_reset_all_dry_run_renders_manual_steps_without_mutating(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    plan = controller.reset(config, all_projects=True, dry_run=True)

    assert isinstance(plan, str)
    assert "# action: reset-all" in plan
    assert f"docker volume rm -f {config.data_volume}" in plan
    assert runtime.removes == []
    assert runtime.creates == 0


def test_selected_project_reset_uses_attached_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        origin="attached",
        ownership={
            "container": "attached",
            "network": "attached",
            "data_volume": "attached",
        },
    )

    result = controller.reset(config)

    assert result["reset_scope"] == "project"
    assert FakeJavaClient.reset_projects == [config.project]
    assert runtime.removes == []


def test_reset_replacement_never_pulls_the_image(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = replace(_record(config), config_hash="stale")

    controller.reset(config)

    assert runtime.removes
    assert runtime.preflight_pulls == [False]
    assert FakeJavaClient.reset_projects == [config.project]


def test_reset_uses_an_existing_custom_image_without_recreating(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    custom = _config(tmp_path, paths=paths, image="localcloud-go:example-full-arm64")
    runtime.record = _record(custom)

    controller.reset(_config(tmp_path, paths=paths))

    assert runtime.removes == []
    assert runtime.creates == 0
    assert FakeJavaClient.reset_projects == [custom.project]


def test_reset_creation_never_pulls_the_image(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)

    controller.reset(config)

    assert runtime.creates == 1
    assert runtime.preflight_pulls == [False]


def test_status_uses_active_container_as_tie_break_hint(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, container_id="preferred-id")
    controller.start(config)

    controller.status(config)

    assert runtime.preferred[-1] == "preferred-id"


def test_status_reports_runtime_identity_and_image(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, data_volume="team-data")
    runtime.record = _record(config)

    result = controller.status(config)

    assert result["status"] == "running"
    assert result["data_volume"] == "team-data"
    assert result["container"]["configured_image"] == config.image
    assert result["container"]["actual_image"] == config.image
    assert result["container"]["image_details"]["formatted"] == (
        "(ID: qualified)"
    )
    assert result["mount"]["source"] == "team-data"


@pytest.mark.parametrize(
    ("host_ip", "warns"), [("0.0.0.0", True), ("127.0.0.1", False), (None, False)]
)
def test_local_only_status_warns_when_mysql_is_exposed(
    tmp_path: Path, host_ip: str | None, warns: bool
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, local_only=True)
    runtime.record = replace(_record(config), mysql_port=5406)
    runtime.mysql_host_ip = host_ip

    result = controller.status(config)

    mysql = [m for m in result["port_mappings"] if m.get("service") == "cloudsql-mysql"]
    assert mysql == [
        {
            "host_ip": host_ip,
            "host_port": 5406,
            "container_port": "5406",
            "protocol": "tcp",
            "service": "cloudsql-mysql",
        }
    ]
    assert ("--local-only" in result.get("warning", "")) is warns


def test_status_looks_up_details_for_the_image_it_renders(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = replace(
        _record(config),
        actual_image="example/custom-localcloud:latest",
    )

    result = controller.status(config)

    assert result["container"]["configured_image"] == config.image
    assert result["container"]["actual_image"] == "example/custom-localcloud:latest"
    assert runtime.image_details_images == ["example/custom-localcloud:latest"]


def test_status_describes_the_container_image_after_the_tag_moves(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = replace(
        _record(config),
        image_id="sha256:running",
        configured_image_id="sha256:pulled-later",
    )

    result = controller.status(config)

    assert result["container"]["configured_image"] == config.image
    assert runtime.image_details_images == ["sha256:running"]


def test_status_uses_server_reported_effective_services_when_ready(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    runtime.effective = ("bigtable", "gcs")

    result = controller.status(config)

    assert result["services"] == ["bigtable", "gcs"]


def test_status_reports_services_unavailable_when_server_state_cannot_be_read(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    runtime.effective = None

    result = controller.status(config)

    assert result["services"] == "unavailable"


def test_absent_status_reports_services_unavailable_rather_than_configured_yaml(
    tmp_path: Path,
) -> None:
    controller, _runtime, paths = _controller(
        tmp_path
    )
    config = _config(
        tmp_path, paths=paths, yaml="services:\n  enabled: [gcs]\n"
    )

    result = controller.status(config)

    assert result["status"] == "not_created"
    assert result["services"] == "unavailable"


def test_target_returns_only_connection_context(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    resolved: list[str] = []

    result = controller.target(config, on_url_resolved=resolved.append)

    assert result == {
        "url": "http://127.0.0.1:49080",
        "connect_url": "http://127.0.0.1:49080",
        "endpoint_map": {"5380": 49080},
    }
    assert resolved == ["http://127.0.0.1:49080"]


def test_target_readiness_timeout_is_bounded_and_reports_resolved_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    runtime.ready = False
    resolved: list[str] = []
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    with pytest.raises(HostError) as caught:
        controller.target(
            config,
            readiness_timeout=10.0,
            on_url_resolved=resolved.append,
        )

    assert caught.value.code == "runtime_readiness_timeout"
    assert caught.value.details["url"] == "http://127.0.0.1:49080"
    assert caught.value.details["timeout_seconds"] == 10.0
    assert resolved == ["http://127.0.0.1:49080"]
    assert clock.now == 10.0
    assert runtime.ready_timeouts
    assert all(0 < timeout <= 3.0 for timeout in runtime.ready_timeouts)


def test_target_readiness_timeout_bounds_project_catalog_request(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    result = controller.target(config, readiness_timeout=10.0)

    assert result["url"] == "http://127.0.0.1:49080"
    assert FakeJavaClient.timeouts[-1] == 5.0


def test_target_recomputes_project_budget_after_health_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    runtime.ready_delay = 2.5
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    result = controller.target(config, readiness_timeout=3.0)

    assert result["url"] == "http://127.0.0.1:49080"
    assert clock.now == 2.5
    assert FakeJavaClient.timeouts[-1] == 0.5


def test_target_timeout_does_not_retry_nonretryable_project_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    FakeJavaClient.catalog_error = _java_transport_error(
        status_code=403,
        retryable=False,
    )
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)

    with pytest.raises(HostError) as caught:
        controller.target(config, readiness_timeout=10.0)

    assert caught.value.code == "project_lookup_failed"
    assert clock.now == 0.0


def test_target_requires_existing_project(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, project="missing")
    runtime.record = _record(config)

    with pytest.raises(HostError) as caught:
        controller.target(config)

    assert caught.value.code == "unknown_project"
    assert "--data-volume localcloud-data" in caught.value.message


def test_logs_and_remembered_config_use_resolved_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, yaml="host:\n  memory: 6g\n")
    runtime.record = _record(config)

    assert controller.remembered_config(config) == str(
        (tmp_path / "localcloud.yaml").resolve()
    )
    assert controller.logs(config, tail=17)["logs"] == "tail=17"
    assert len(runtime.preferred) == 1


def test_mutating_command_revalidates_remembered_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    controller.remembered_config(config)
    controller.stop(config, dry_run=True)

    assert len(runtime.preferred) == 2


def test_remembered_config_marks_resolved_builtin_defaults(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    assert controller.remembered_config(config) == DEFAULTS_CONFIG_LABEL


@pytest.mark.parametrize("command", ["start", "restart", "reset"])
def test_lifecycle_does_not_call_seed_api(tmp_path: Path, command: str) -> None:
    controller, runtime, paths = _controller(tmp_path)
    (tmp_path / "seed.yaml").write_bytes(b"\xff")
    config = _config(tmp_path, paths=paths, yaml="host:\n  seed: missing.yaml\n")
    runtime.record = _record(config)
    FakeJavaClient.fail_seed = True
    getattr(controller, command)(config)
    assert FakeJavaClient.seed_attempts == 0


@pytest.mark.parametrize("command", ["start", "restart"])
def test_lifecycle_removes_legacy_seed_mount_and_preserves_volume(tmp_path: Path, command: str) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = replace(_record(config), legacy_seed_mount=True)
    getattr(controller, command)(config)
    assert runtime.creates == 1
    assert runtime.removes == [False]
    assert FakeJavaClient.seed_attempts == 0


def test_doctor_reports_malformed_active_state_without_failing(
    tmp_path: Path,
) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    (paths.home / "active-runtime.json").write_text(
        json.dumps({"schema_version": 999}), encoding="utf-8"
    )

    result = controller.doctor()

    assert result["status"] == "ok"
    assert result["active_runtime"] is None
    assert result["active_runtime_diagnostics"][0]["code"] == "invalid_active_runtime"
    assert "malformed" in result["warning"]


def test_doctor_reports_stale_active_state_warning(tmp_path: Path) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    active = ActiveRuntime(
        schema_version=ACTIVE_RUNTIME_SCHEMA_VERSION,
        data_volume="default",
        image="agentcloud/localcloud:latest",
        container_id="c" * 12,
        container_name="localcloud-default",
        network_name="localcloud-default",
    )
    save_active_runtime(paths, active)

    result = controller.doctor()

    assert result["status"] == "ok"
    assert result["active_runtime"]["state"] == "stale"
    assert "Last active container info is stale at" in result["warning"]
    assert "active-runtime.json: its container no longer exists; the next 'lc start' on default creates one" in result["warning"]


def test_doctor_includes_port_availability(tmp_path: Path) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)

    result = controller.doctor()

    assert result["status"] == "ok"
    assert "port_availability" in result
    port_avail = result["port_availability"]
    assert port_avail["status"] == "available"
    assert port_avail["all_canonical_available"] is True
    assert port_avail["occupied_ports"] == []
    assert port_avail["localcloud_ports"] == []
    assert isinstance(port_avail["canonical_ports"], list)
    assert len(port_avail["canonical_ports"]) > 0


def test_doctor_port_conflict_warning(tmp_path: Path) -> None:
    """When FakeRuntime reports port conflicts, doctor should include a warning."""
    controller, runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)

    # Override port_diagnostics to simulate a conflict with alternative range.
    original_port_diagnostics = runtime.port_diagnostics

    def _conflicting_port_diagnostics(**kwargs: Any) -> dict[str, Any]:
        return {
            "canonical_ports": list(range(5380, 5406)),
            "all_canonical_available": False,
            "occupied_ports": [{"port": 5380, "status": "in_use", "owner": "ssh, pid 7"}],
            "localcloud_ports": [],
            "alternative_range": list(range(5508, 5534)),
            "status": "conflict_with_alternative",
        }

    runtime.port_diagnostics = _conflicting_port_diagnostics  # type: ignore[assignment]

    result = controller.doctor()

    assert result["port_availability"]["status"] == "conflict_with_alternative"
    assert (
        "Canonical LocalCloud ports are unavailable (in use: 5380 (ssh, pid 7)); "
        "an alternative range 5508-5533 will be used"
    ) in result["warning"]
    assert "5508" in result["warning"]


def test_status_absent_includes_port_availability(tmp_path: Path) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)

    config = _config(tmp_path, paths=paths)
    result = controller.status(config)

    assert result["status"] == "not_created"
    assert "port_availability" in result
    port_avail = result["port_availability"]
    assert port_avail["status"] == "available"
    assert isinstance(port_avail["canonical_ports"], list)


def test_status_running_includes_port_mappings(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        state="running",
        published_ports={
            "5380/tcp": (("127.0.0.1", 5380),),
            "5381/tcp": (("127.0.0.1", 5381),),
        },
    )

    result = controller.status(config)

    assert result["status"] == "running"
    assert "port_mappings" in result
    assert "port_availability" not in result
    mappings = result["port_mappings"]
    assert len(mappings) == 2
    assert mappings[0]["host_port"] == 5380
    assert mappings[0]["container_port"] == "5380"
    assert mappings[0]["protocol"] == "tcp"


def _seed_cleanup_state(paths: HostPaths, runtime: FakeRuntime) -> None:
    paths.home.mkdir(parents=True, exist_ok=True)
    paths.locks.mkdir(parents=True, exist_ok=True)
    (paths.home / "active-runtime.json").write_text(
        json.dumps({"schema_version": 999}), encoding="utf-8"
    )
    (paths.home / "state.db").touch()
    (paths.home / "daemon.lock").touch()
    lock_name = "a" * 64 + ".lock"
    (paths.locks / lock_name).touch()
    (paths.locks / "active-runtime.lock").touch()
    runtime.doctor_report = {
        "status": "ok",
        "invalid_ownership": [
            {"kind": "container", "name": "broken", "error": {}}
        ],
    }


def test_cleanup_dry_run_reports_candidates_without_removing(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    _seed_cleanup_state(paths, runtime)

    result = controller.cleanup(dry_run=True)

    assert result["dry_run"] is True
    assert result["docker_resources"] == [
        {"kind": "container", "name": "broken", "error": {}}
    ]
    assert result["active_runtime_stale"] is True
    assert "state.db" in result["legacy_host_state"]
    assert "daemon.lock" in result["legacy_host_state"]
    assert any(name.endswith(".lock") and len(name) == 69 for name in result["legacy_locks"])
    # Files preserved in dry-run mode.
    assert (paths.home / "active-runtime.json").exists()
    assert (paths.home / "state.db").exists()
    assert (paths.home / "daemon.lock").exists()
    assert (paths.locks / ("a" * 64 + ".lock")).exists()


def test_cleanup_defaults_to_removing_state(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    _seed_cleanup_state(paths, runtime)

    result = controller.cleanup()

    assert result["dry_run"] is False
    assert result["docker_resources"] == [
        {"kind": "container", "name": "broken"}
    ]
    assert not (paths.home / "active-runtime.json").exists()
    assert not (paths.home / "state.db").exists()
    assert not (paths.home / "daemon.lock").exists()
    assert not (paths.locks / ("a" * 64 + ".lock")).exists()
    # active-runtime.lock is not a hash lock and must survive.
    assert (paths.locks / "active-runtime.lock").exists()


def test_restart_restores_the_previous_runtime_when_the_new_image_fails(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, image_id="sha256:old")
    runtime.create_error = HostError(
        "environment_create_failed", "Managed LocalCloud runtime could not be created"
    )

    with pytest.raises(HostError) as raised:
        controller.restart(config)

    error = raised.value
    assert [record.image_id for record in runtime.restore_calls] == ["sha256:old"]
    assert error.code == "environment_create_failed"
    # The restored runtime exists again: the details must not contradict it.
    assert error.details["previous_runtime_removed"] is False
    assert error.details["previous_runtime_restored"] is True
    assert error.details["rolled_back_to_image"] == "sha256:old"
    assert "previous runtime was restored" in error.message
    assert runtime.record is not None and runtime.record.state == "running"


def test_failed_restore_is_reported_with_the_original_failure(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, image_id="sha256:old")
    runtime.create_error = HostError("environment_create_failed", "new image failed")
    runtime.restore_error = RuntimeError("old image refused the schema")

    with pytest.raises(HostError) as raised:
        controller.restart(config)

    assert raised.value.message == "new image failed"
    assert raised.value.details["rollback_error"] == "old image refused the schema"
    assert "rolled_back_to_image" not in raised.value.details


def test_restart_does_not_restore_when_the_configuration_changed(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = replace(
        _record(config, image_id="sha256:old"), config_hash="previous-config"
    )
    runtime.create_error = HostError("environment_create_failed", "new settings failed")

    with pytest.raises(HostError) as raised:
        controller.restart(config)

    assert runtime.restore_calls == []
    assert raised.value.message == "new settings failed"


def test_start_restart_and_status_warn_when_the_mysql_companion_cannot_start(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    runtime.companion_warning_list = ["The Cloud SQL MySQL companion could not start"]

    assert "companion could not start" in controller.restart(config)["warning"]
    assert "companion could not start" in controller.status(config)["warning"]
    runtime.companion_warning_list = []
    assert "warning" not in controller.status(config)


def test_cleanup_removes_orphaned_children_and_dry_run_only_lists_them(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    orphan = {
        "kind": "container",
        "name": "localcloud-mysql-gone",
        "service": "cloudsql-mysql",
        "data_volume": "gone",
        "state": "running",
    }
    runtime.doctor_report = {"status": "ok", "orphaned_children": [orphan]}

    dry = controller.cleanup(dry_run=True)
    assert dry["orphaned_children"] == [orphan]
    assert runtime.orphan_removals == []

    done = controller.cleanup()
    assert done["orphaned_children"] == [
        {"kind": "container", "name": "localcloud-mysql-gone"}
    ]
    assert runtime.orphan_removals == [[orphan]]


def test_start_says_where_each_service_comes_from_and_what_it_overrode(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, services=["gcs"])
    runtime.record = _record(config)
    runtime.service_state_list = [
        {"id": "gcs", "enabled": True, "source": "profile-env"},
        {
            "id": "bigquery",
            "enabled": False,
            "source": "profile-env",
            "overridden_saved_enabled": True,
        },
    ]

    result = controller.status(config)

    assert result["services"] == ["gcs"]
    assert result["service_sources"] == "--services: gcs"
    assert result["saved_settings"] == (
        "not applied, bigquery (enabled) overridden by --services; "
        "a start without that choice restores them"
    )


def test_restart_warns_about_a_service_enabled_without_published_ports(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, services=["gcs"])
    runtime.record = _record(config)
    runtime.service_state_list = [
        {"id": "gcs", "enabled": True, "source": "profile-env"},
        {"id": "bigquery", "enabled": True, "source": "persisted"},
    ]

    result = controller.restart(config)

    assert "Enabled but not published by this runtime: bigquery" in result["warning"]


def test_status_without_service_states_has_no_source_rows(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    result = controller.status(config)

    assert "service_sources" not in result
    assert "saved_settings" not in result


def test_cleanup_with_nothing_to_clean(tmp_path: Path) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)

    result = controller.cleanup()

    assert result["status"] == "ok"
    assert result["docker_resources"] == []
    assert result["active_runtime_stale"] is False
    assert result["legacy_host_state"] == []
    assert result["legacy_locks"] == []
    assert result["failures"] == []


def test_cleanup_reports_resources_that_could_not_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    runtime.doctor_report = {
        "status": "ok",
        "invalid_ownership": [
            {"kind": "container", "name": "broken", "error": {}},
            {"kind": "network", "name": "busy-network", "error": {}},
        ],
    }
    failure = {
        "kind": "network",
        "name": "busy-network",
        "cause": "network busy-network has active endpoints",
    }
    monkeypatch.setattr(
        runtime,
        "cleanup_resources",
        lambda _invalid: {
            "removed": [{"kind": "container", "name": "broken"}],
            "failures": [failure],
        },
    )

    result = controller.cleanup()

    assert result["status"] == "partial"
    assert result["docker_resources"] == [{"kind": "container", "name": "broken"}]
    assert result["failures"] == [failure]


def test_start_includes_image_status_and_logs(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)

    result = controller.start(config)

    assert result["container"]["image_status"] == "available locally"
    assert "logs" in result
    assert isinstance(result["logs"], str)


def test_doctor_includes_image_details(tmp_path: Path) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)

    result = controller.doctor()

    assert "(ID: qualified)" in result["default_image"]
    assert result["image_details"]["location"] == "Local"
    assert "image_status" not in result


def test_doctor_reports_the_image_and_ports_start_would_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALCLOUD_IMAGE", "agentcloud/localcloud:0.1.2")

    result = controller.doctor()

    assert result["default_image"].startswith("agentcloud/localcloud:0.1.2 ")
    assert runtime.port_diagnostics_mysql_port == 5406


def test_status_includes_image_status_for_absent_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)

    result = controller.status(config)

    assert result["status"] == "not_created"
    assert result["container"]["image_status"] == "available locally"
    assert runtime.image_details_images == [config.image]
    assert runtime.image_status_images == []


def test_status_reuses_doctor_details_for_image_not_available_locally(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.image_details_result = {
        "location": "Remote",
        "image_id": "not available locally",
        "sha": "unknown",
        "formatted": "(not available locally)",
    }

    result = controller.status(config)

    assert result["container"]["configured_image"] == config.image
    assert result["container"]["image_details"]["formatted"] == (
        "(not available locally)"
    )
    assert result["container"]["image_status"] == "not available locally"
    assert runtime.image_status_images == []


def test_start_tails_runtime_logs_with_specified_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    observer = _RuntimeObserver()

    time_seq = [100.0, 100.2, 100.5, 101.1]
    monkeypatch.setattr(
        controller_module.time,
        "monotonic",
        lambda: time_seq.pop(0) if time_seq else 102.0,
    )
    monkeypatch.setattr(controller_module.time, "sleep", lambda _s: None)

    result = controller.start(config, observer=observer, tail=1.0)
    assert result["status"] == "started"
    # One read after readiness, then the tail phase keeps following.
    assert len(runtime.follow_calls) > 2


def test_start_with_zero_tail_does_not_tail_after_readiness(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    observer = _RuntimeObserver()

    result = controller.start(config, observer=observer, tail=0.0)
    assert result["status"] == "started"
    # Only the read right after readiness; tail=0 means no tail phase.
    assert len(runtime.follow_calls) == 1


def test_tail_runtime_logs_handles_continuous_mode_on_interrupt(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    observer = _RuntimeObserver()

    runtime.record = _record(config)
    calls = [0]

    def interrupting_logs(*args: Any, **kwargs: Any) -> str:
        calls[0] += 1
        if calls[0] > 1:
            raise KeyboardInterrupt()
        return "log line"

    runtime.follow_logs = interrupting_logs  # type: ignore[assignment]
    controller._tail_runtime_logs(observer, config, runtime.record, tail=-1.0)
    assert observer.logs == ["log line"]


@pytest.mark.parametrize("fate", ["stopped", "removed", "replaced"])
def test_continuous_tail_ends_once_its_container_no_longer_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fate: str
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    observer = _RuntimeObserver()
    tailed = runtime.record = _record(config)
    polls = [0]

    def follow_logs(_config: LocalCloudConfig, _current: RuntimeRecord) -> str:
        polls[0] += 1
        if polls[0] == 1:
            return "log line"
        if polls[0] == 2:
            # Tailing holds no lock, so another command gets to the runtime.
            runtime.record = {
                "stopped": replace(tailed, state="exited", health=None),
                "removed": None,
                "replaced": _record(config, container_id="container-other"),
            }[fate]
            return "last line"
        if fate == "stopped":
            return ""
        raise HostError("container_missing", "container no longer exists")

    def sleep(_seconds: float) -> None:
        assert polls[0] < 10, "still polling a container that no longer runs"

    runtime.follow_logs = follow_logs  # type: ignore[assignment]
    monkeypatch.setattr(controller_module.time, "sleep", sleep)

    controller._tail_runtime_logs(observer, config, tailed, tail=-1.0)

    assert observer.logs == ["log line", "last line"]


def _data_volume_lock_is_free(paths: HostPaths, data_volume: str) -> bool:
    acquired = threading.Event()

    def take() -> None:
        with data_volume_lock(paths, data_volume):
            acquired.set()

    threading.Thread(target=take, daemon=True).start()
    return acquired.wait(1.0)


@pytest.mark.parametrize("command", ["start", "restart"])
def test_log_tailing_does_not_hold_the_data_volume_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    lock_free: list[bool] = []
    recorded: list[str | None] = []

    def tail(*_args: Any, **_kwargs: Any) -> None:
        lock_free.append(_data_volume_lock_is_free(paths, config.data_volume))
        active = load_active_runtime(paths)
        recorded.append(None if active is None else active.container_id)

    monkeypatch.setattr(controller, "_tail_runtime_logs", tail)

    getattr(controller, command)(config, observer=_RuntimeObserver(), tail=-1.0)

    # stop, restart, reset and the MCP auto-start can run while this command
    # follows logs, and they find the runtime it has already recorded.
    assert lock_free == [True]
    assert recorded == ["container-1"]


@pytest.mark.parametrize("command", ["start", "restart"])
@pytest.mark.parametrize("fate", ["stopped", "removed", "replaced"])
def test_runtime_gone_while_its_logs_were_followed_is_reported_as_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, fate: str
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)

    def tail(*_args: Any, **_kwargs: Any) -> None:
        # Tailing holds no lock, so another command gets to the runtime.
        assert runtime.record is not None
        runtime.record = {
            "stopped": replace(runtime.record, state="exited", health=None),
            "removed": None,
            "replaced": _record(config, container_id="container-other"),
        }[fate]

    monkeypatch.setattr(controller, "_tail_runtime_logs", tail)

    with pytest.raises(HostError) as error:
        getattr(controller, command)(config, observer=_RuntimeObserver(), tail=-1.0)

    assert error.value.code == "runtime_not_running"
    assert "stopped while its logs were being followed" in error.value.message


@pytest.mark.parametrize("command", ["start", "restart"])
@pytest.mark.parametrize("tailing", [{"observer": None}, {"tail": 0.0}])
def test_result_is_read_under_the_data_volume_lock_when_nothing_is_tailed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, tailing: dict[str, Any]
) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    lock_free: list[bool] = []
    payload = controller._payload

    def locked_payload(*args: Any, **kwargs: Any) -> dict[str, Any]:
        lock_free.append(_data_volume_lock_is_free(paths, config.data_volume))
        return payload(*args, **kwargs)

    monkeypatch.setattr(controller, "_payload", locked_payload)

    getattr(controller, command)(
        config, **{"observer": _RuntimeObserver(), "tail": 5.0, **tailing}
    )

    # Without a tail there is nothing to wait for, so a queued stop cannot
    # slip in between the start and the result that reports it.
    assert lock_free == [False]


def test_start_when_already_running_skips_tailing_and_observer_starting(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    class CustomObserver:
        def __init__(self) -> None:
            self.started_calls = 0
            self.logs: list[str] = []

        def starting(self, _cfg: Any) -> None:
            self.started_calls += 1

        def runtime_logs(self, value: str) -> None:
            self.logs.append(value)

    observer = CustomObserver()
    result = controller.start(config, observer=observer, tail=5.0)
    assert result["status"] == "already_running"
    assert observer.started_calls == 0
    assert observer.logs == []
    assert result.get("logs") is None


def test_start_dry_run_renders_exact_run_without_mutating(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)

    result = controller.start(config, dry_run=True)

    assert isinstance(result, str)
    assert "# action: create" in result
    assert "docker run -d --name localcloud" in result
    assert "-p 127.0.0.1:5380-5381:5380-5381/tcp" in result
    assert runtime.creates == 0
    assert runtime.starts == 0
    assert runtime.removes == []
    assert not paths.locks.exists()
    assert load_active_runtime(paths) is None


def test_dry_run_rejects_pull_without_inspecting_or_mutating(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)

    with pytest.raises(HostError) as caught:
        controller.start(config, pull=True, dry_run=True)

    assert caught.value.code == "dry_run_pull_conflict"
    assert runtime.preflights == []
    assert runtime.creates == 0


def test_restart_without_runtime_initializes_status(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)

    result = controller.restart(config)

    assert isinstance(result, dict)
    assert result["status"] == "restarted"
    assert runtime.creates == 1


def test_reset_and_stop_dry_runs_do_not_mutate(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    project_plan = controller.reset(config, dry_run=True)
    all_plan = controller.reset(config, all_projects=True, dry_run=True)
    runtime.record = replace(
        runtime.record,
        data="ephemeral",
        origin="managed",
    )
    stop_plan = controller.stop(config, dry_run=True)

    assert isinstance(project_plan, str)
    assert "[LocalCloud API] reset project=" in project_plan
    assert isinstance(all_plan, str)
    assert "# action: reset-all" in all_plan
    assert isinstance(stop_plan, str)
    assert "# action: remove" in stop_plan
    assert runtime.creates == 0
    assert runtime.removes == []
    assert runtime.stops == 0


def test_reused_start_debug_reports_copyable_ranged_run_command(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    observer = _RuntimeObserver()

    result = controller.start(config, observer=observer)

    assert isinstance(result, dict)
    assert result["status"] == "already_running"
    commands = [
        message
        for message in observer.debug_messages
        if message.startswith("docker run ")
    ]
    assert len(commands) == 1
    assert "5380-5381:5380-5381/tcp" in commands[0]


def test_reset_dry_run_plans_managed_unready_restart(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    runtime.ready = False

    plan = controller.reset(config, dry_run=True)

    assert isinstance(plan, str)
    assert "docker restart -t 30 localcloud" in plan
    assert runtime.restarts == 0


def test_reset_dry_run_rejects_unready_attached_runtime(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        origin="attached",
        ownership={
            "container": "attached",
            "network": "attached",
            "data_volume": "attached",
        },
    )
    runtime.ready = False

    with pytest.raises(HostError) as caught:
        controller.reset(config, dry_run=True)

    assert caught.value.code == "attached_runtime_unhealthy"
    assert runtime.restarts == 0


def test_replacement_preview_inspects_different_target_network(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    original = _config(tmp_path, paths=paths)
    runtime.record = _record(original)
    changed = _config(
        tmp_path,
        paths=paths,
        network_name="localcloud-target-network",
    )

    plan = controller.start(changed, dry_run=True)

    # Renaming the network is the one case where it genuinely needs to be
    # torn down and recreated under the new name.
    assert runtime.preview_remove_network == [True]
    assert isinstance(plan, str)
    assert runtime.preview_network_exists[-1] is None


def test_restart_stops_running_managed_container_after_preflight_and_before_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, state="running")
    observer = _RuntimeObserver()
    order: list[str] = []

    def record_call(name: str) -> None:
        original = getattr(runtime, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            order.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(runtime, name, call)

    for name in ("preflight_create", "stop", "remove", "create"):
        record_call(name)

    result = controller.restart(config, observer=observer)

    assert result["status"] == "restarted"
    assert len(observer.stopping_calls) == 1
    assert observer.stopping_calls[0][0] == config
    assert observer.stopping_calls[0][1].container_id == "container-existing"
    assert config in observer.starting_calls
    assert order == ["preflight_create", "stop", "remove", "create"]
    assert runtime.stops == 1
    assert runtime.creates == 1


def test_restart_does_not_stop_already_stopped_container(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, state="exited")
    observer = _RuntimeObserver()

    result = controller.restart(config, observer=observer)

    assert result["status"] == "restarted"
    assert observer.stopping_calls == []
    assert runtime.stops == 0
    assert runtime.creates == 1


def test_start_replaces_stopped_managed_container_when_network_is_missing(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        state="exited",
        ownership={
            "container": "managed",
            "network": "missing",
            "data_volume": "managed",
        },
    )
    result = controller.start(config)

    assert result["status"] == "started"
    assert runtime.removes == [False]
    assert runtime.creates == 1


def test_start_missing_network_dry_run_plans_replacement_and_recreation(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(
        config,
        state="exited",
        ownership={
            "container": "managed",
            "network": "missing",
            "data_volume": "managed",
        },
    )
    plan = controller.start(config, dry_run=True)

    assert isinstance(plan, str)
    assert runtime.preview_remove_network == [False]
    assert runtime.preview_network_exists[-1] is None


def test_doctor_reports_the_docker_host_and_setup_findings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import localcloud_cli.host_checks as host_checks

    controller, runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    runtime.client = SimpleNamespace(info=lambda: {"Name": "colima"})
    probe_home = tmp_path / "probe"
    (probe_home / ".colima" / "default").mkdir(parents=True)
    (probe_home / ".colima" / "default" / "colima.yaml").write_text(
        "vmType: qemu\nrosetta: false\n"
    )

    def run(argv: Any, _timeout: float) -> Any:
        asks_version = list(argv) == ["colima", "--version"]
        stdout = "colima version 0.10.1\n" if asks_version else "1\n"
        return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr(
        host_checks,
        "default_probe",
        lambda: host_checks.HostProbe(
            environ={}, home=probe_home, system="Darwin", run=run,
            which=lambda _name: None, applications=(),
        ),
    )

    result = controller.doctor()

    assert result["docker_host"] == "Colima 0.10.1 (QEMU)"
    assert [finding["id"] for finding in result["setup_findings"]] == ["qemu_vm"]
    assert result["setup_findings"][0]["fix"]["deletes_data"] is True


def test_doctor_without_findings_reports_an_unknown_host(tmp_path: Path) -> None:
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)

    result = controller.doctor()

    assert result["docker_host"] == "unknown"
    assert result["setup_findings"] == []


# --- lc env --identity -----------------------------------------------------------------------------

_CAPABILITY = identity_fixtures.CAPABILITY


class _IdentityRuntime(FakeRuntime):
    """FakeRuntime plus the identity relay operations, tracking relays as labeled containers."""

    def __init__(self) -> None:
        super().__init__()
        self.relays: dict[str, Any] = {}
        self.started: list[dict[str, Any]] = []
        self.relay_state = "running"
        self.removed_relays: list[str] = []

    def identity_relays(self, data_volume: str, *, project=None, account_key=None) -> list[Any]:
        return [
            relay
            for relay in self.relays.values()
            if relay.labels["com.localcloud.volume-name"] == data_volume
            and (project is None or relay.labels["com.localcloud.identity-project"] == project)
            and (account_key is None or relay.labels["com.localcloud.identity-account"] == account_key)
        ]

    def start_identity_relay(self, runtime, *, session_id, capability, project, account_key,
                             relay_profile=None, preferred_host_port=None,
                             endpoint_variables=()) -> dict[str, Any]:
        self.started.append({
            "runtime": runtime.name, "session_id": session_id, "capability": capability,
            "project": project, "account_key": account_key, "relay_profile": relay_profile,
            "preferred_host_port": preferred_host_port, "endpoint_variables": list(endpoint_variables),
        })
        name = f"lc-identity-{len(self.started)}"
        port = preferred_host_port or 49100 + len(self.started)
        self.relays[name] = SimpleNamespace(
            name=name,
            id=f"id-{name}",
            port=port,
            labels={
                "com.localcloud.volume-name": runtime.data_volume,
                "com.localcloud.identity-session": session_id,
                "com.localcloud.identity-project": project,
                "com.localcloud.identity-account": account_key,
                "com.localcloud.identity-variables": ",".join(endpoint_variables),
            },
        )
        return {"container": name, "container_id": f"id-{name}", "host_port": port,
                "image": runtime.image_id, "network": runtime.network_name}

    def identity_relay_state(self, name: str) -> tuple[str, str]:
        return (self.relay_state if name in self.relays else "removed"), "relay log"

    def identity_relay_host_port(self, relay: Any) -> int | None:
        return relay.port

    def remove_identity_relay(self, relay: Any) -> None:
        self.removed_relays.append(relay.name)
        self.relays.pop(relay.name, None)


class _IdentityJava(FakeJavaClient):
    """LocalCloud's session API, answering with the contract-validated identity fixtures."""

    sessions: dict[str, dict[str, Any]] = {}
    created: list[tuple[str, str, str | None]] = []
    deleted: list[str] = []
    activate = True
    adjust: Any = None
    session_failures: list[Exception] = []
    session_timeouts: list[float | None] = []
    delete_timeouts: list[float | None] = []

    def create_identity_session(self, service_account: str | None = None) -> dict[str, Any]:
        session_id = f"wib-{len(type(self).created) + 1}"
        type(self).created.append((self.project, self.user, service_account))
        session = identity_fixtures.created_session(self.project, service_account, session_id)
        if type(self).adjust is not None:
            type(self).adjust(session)
        type(self).sessions[session_id] = {
            key: value for key, value in session.items() if key not in {"capability", "relay", "profile"}
        }
        return session

    def identity_session(
        self, session_id: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        type(self).session_timeouts.append(timeout)
        if type(self).session_failures:
            raise type(self).session_failures.pop(0)
        session = type(self).sessions[session_id]
        if type(self).activate and session["state"] == "PENDING":
            session["state"] = "ACTIVE"
        return dict(session)

    def delete_identity_session(
        self, session_id: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        type(self).delete_timeouts.append(timeout)
        type(self).deleted.append(session_id)
        type(self).sessions[session_id]["state"] = "REVOKED"
        return dict(type(self).sessions[session_id])


@pytest.fixture
def identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _IdentityJava.sessions = {}
    _IdentityJava.created = []
    _IdentityJava.deleted = []
    _IdentityJava.activate = True
    _IdentityJava.adjust = None
    _IdentityJava.session_failures = []
    _IdentityJava.session_timeouts = []
    _IdentityJava.delete_timeouts = []
    monkeypatch.setattr(controller_module, "JavaMcpClient", _IdentityJava)
    monkeypatch.setattr(controller_module, "_IDENTITY_POLL_INTERVAL", 0.0)
    probes: list[str] = []

    def metadata(url: str, **kwargs: Any) -> Any:
        probes.append(url)
        assert kwargs["headers"] == {"Metadata-Flavor": "Google"}
        assert kwargs["trust_env"] is False, "the loopback relay is never reached through a proxy"
        return SimpleNamespace(status_code=200, text="local-gcp-project")

    import httpx

    monkeypatch.setattr(httpx, "get", metadata)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "no-gcloud"))
    for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(variable, raising=False)
        monkeypatch.delenv(variable.lower(), raising=False)
    paths = _paths(tmp_path)
    runtime = _IdentityRuntime()
    controller = Controller(runtime=cast(Any, runtime), paths=paths)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    return controller, runtime, config, probes


def test_identity_env_starts_a_relay_for_a_session_and_keeps_the_capability_out_of_results(
    identity, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    controller, runtime, config, probes = identity
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "real-key.json"))

    result = controller.identity_env(config, account="runner@local-gcp-project.iam.gserviceaccount.com")

    assert _IdentityJava.created == [
        ("local-gcp-project", "local-developer", "runner@local-gcp-project.iam.gserviceaccount.com")
    ]
    started = runtime.started[0]
    assert started["capability"] == _CAPABILITY, "only the relay receives the capability"
    assert started["session_id"] == "wib-1"
    assert started["account_key"] == "runner@local-gcp-project.iam.gserviceaccount.com"
    assert started["relay_profile"] == identity_fixtures.created_session(
        account="runner@local-gcp-project.iam.gserviceaccount.com", session_id="wib-1")["relay"]
    assert started["endpoint_variables"] == ["GCE_METADATA_HOST", "GCE_METADATA_IP"]
    assert result["environment"] == {
        "GCE_METADATA_HOST": "127.0.0.1:49101",
        "GCE_METADATA_IP": "127.0.0.1:49101",
        "GOOGLE_CLOUD_PROJECT": "local-gcp-project",
    }
    assert result["endpoint_variables"] == ["GCE_METADATA_HOST", "GCE_METADATA_IP"]
    assert result["session"]["id"] == "wib-1"
    assert result["session"]["state"] == "ACTIVE"
    assert probes == ["http://127.0.0.1:49101/computeMetadata/v1/project/project-id"]
    assert any("GOOGLE_APPLICATION_CREDENTIALS" in warning for warning in result["warnings"])
    assert _CAPABILITY not in json.dumps(result)


def test_identity_env_replaces_the_previous_relay_and_reuses_its_port(identity) -> None:
    controller, runtime, config, _probes = identity
    first = controller.identity_env(config)
    second = controller.identity_env(config)

    assert runtime.removed_relays == ["lc-identity-1"]
    assert _IdentityJava.deleted == ["wib-1"]
    assert second["replaced_sessions"] == ["wib-1"]
    assert runtime.started[1]["preferred_host_port"] == 49101
    assert second["environment"]["GCE_METADATA_HOST"] == first["environment"]["GCE_METADATA_HOST"]
    assert list(runtime.relays) == ["lc-identity-2"]


def test_identity_env_cleans_up_when_the_relay_never_becomes_ready(identity) -> None:
    controller, runtime, config, _probes = identity
    runtime.relay_state = "exited"

    with pytest.raises(HostError) as caught:
        controller.identity_env(config)

    assert caught.value.code == "identity_relay_failed"
    assert runtime.relays == {}, "the relay is removed"
    assert _IdentityJava.deleted == ["wib-1"], "the session is ended"
    assert _CAPABILITY not in json.dumps(caught.value.to_dict())


def test_identity_env_times_out_without_the_handshake(identity) -> None:
    controller, runtime, config, _probes = identity
    _IdentityJava.activate = False

    with pytest.raises(HostError) as caught:
        controller.identity_env(config, timeout=0.05)

    assert caught.value.code == "identity_relay_timeout"
    assert runtime.relays == {} and _IdentityJava.deleted == ["wib-1"]


def _identity_gateway_error(*, retryable: bool = True) -> HostError:
    return HostError(
        "java_identity_api_unavailable",
        "LocalCloud identity session API request failed",
        {"cause": "timed out", "retryable": retryable},
    )


def test_identity_relay_wait_keeps_a_stalled_gateway_inside_its_budget(
    identity, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, config, _probes = identity
    clock = FakeClock()
    monkeypatch.setattr(controller_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller_module.time, "sleep", clock.sleep)
    monkeypatch.setattr(controller_module, "_IDENTITY_POLL_INTERVAL", 0.25)
    timeouts: list[float | None] = []

    def stalled(
        _client: Any, _session_id: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        # The gateway holds every request until the client gives up on it.
        timeouts.append(timeout)
        clock.now += 60.0 if timeout is None else timeout
        raise _identity_gateway_error()

    monkeypatch.setattr(_IdentityJava, "identity_session", stalled)

    with pytest.raises(HostError) as caught:
        controller.identity_env(config)

    assert caught.value.code == "identity_relay_timeout"
    assert "LocalCloud identity session API request failed" in caught.value.message
    assert all(timeout is not None and timeout <= 5.0 for timeout in timeouts)
    assert 45.0 <= clock.now < 46.0
    assert runtime.relays == {} and _IdentityJava.deleted == ["wib-1"]
    assert _IdentityJava.delete_timeouts == [controller_module._IDENTITY_CLEANUP_TIMEOUT]


def test_identity_relay_wait_outlasts_a_gateway_error_that_passes(identity) -> None:
    controller, _runtime, config, _probes = identity
    _IdentityJava.session_failures = [_identity_gateway_error(), _identity_gateway_error()]

    result = controller.identity_env(config)

    assert result["session"]["state"] == "ACTIVE"
    assert len(_IdentityJava.session_timeouts) == 3
    assert _IdentityJava.deleted == []


def test_identity_relay_wait_ends_on_a_gateway_error_that_will_not_pass(identity) -> None:
    controller, runtime, config, _probes = identity
    _IdentityJava.session_failures = [_identity_gateway_error(retryable=False)]

    with pytest.raises(HostError) as caught:
        controller.identity_env(config)

    assert caught.value.code == "java_identity_api_unavailable"
    assert len(_IdentityJava.session_timeouts) == 1
    assert runtime.relays == {} and _IdentityJava.deleted == ["wib-1"]


def test_identity_stop_removes_relays_and_ends_sessions(identity) -> None:
    controller, runtime, config, _probes = identity
    controller.identity_env(config)
    controller.identity_env(config, account="other@local-gcp-project.iam.gserviceaccount.com")

    only = controller.stop_identity(config, account="other@local-gcp-project.iam.gserviceaccount.com")
    assert only["sessions_ended"] == ["wib-2"] and list(runtime.relays) == ["lc-identity-1"]

    everything = controller.stop_identity(config)
    assert everything["status"] == "stopped"
    assert everything["relays_removed"] == ["lc-identity-1"]
    assert everything["sessions_ended"] == ["wib-1"]
    assert everything["unset_variables"] == ["GCE_METADATA_HOST", "GCE_METADATA_IP"], (
        "stop unsets what the session profile set"
    )
    assert controller.stop_identity(config)["status"] == "not_running"


def test_identity_stop_removes_relays_while_localcloud_is_stopped(identity) -> None:
    controller, runtime, config, _probes = identity
    controller.identity_env(config)
    runtime.record = replace(runtime.record, state="exited")

    result = controller.stop_identity(config)

    assert result["relays_removed"] == ["lc-identity-1"]
    assert result["sessions_ended"] == []
    assert result["failures"] == [
        {"session": "wib-1", "cause": "LocalCloud is not running; the session ends when it expires"}
    ]


def test_identity_stop_reports_a_relay_it_could_not_remove(
    identity, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, config, _probes = identity
    controller.identity_env(config)
    controller.identity_env(config, account="other@local-gcp-project.iam.gserviceaccount.com")
    remove = runtime.remove_identity_relay
    stuck = {"lc-identity-1", "lc-identity-2"}

    def remove_unless_stuck(relay: Any) -> None:
        if relay.name in stuck:
            raise HostError(
                "identity_relay_remove_failed", "Could not remove the LocalCloud identity relay"
            )
        remove(relay)

    monkeypatch.setattr(runtime, "remove_identity_relay", remove_unless_stuck)

    nothing = controller.stop_identity(config)
    assert nothing["status"] == "partial", "relays that are still there were not stopped"
    assert nothing["relays_removed"] == [] and nothing["unset_variables"] == []
    assert _IdentityJava.deleted == [], "a relay that is still there keeps its session"

    stuck.discard("lc-identity-2")
    some = controller.stop_identity(config)
    assert some["status"] == "partial"
    assert some["relays_removed"] == ["lc-identity-2"]
    assert some["sessions_ended"] == ["wib-2"]
    assert some["failures"] == [
        {"container": "lc-identity-1", "cause": "Could not remove the LocalCloud identity relay"}
    ]
    assert list(runtime.relays) == ["lc-identity-1"]


def test_identity_env_rollback_leaves_the_relay_that_replaced_its_own(
    identity, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, config, _probes = identity
    poll = _IdentityJava.identity_session
    second: dict[str, Any] = {}

    def replaced_while_waiting(
        self: Any, session_id: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        if session_id == "wib-1" and not second:
            # Another `lc env --identity` replaces this one while it waits for its relay.
            other = threading.Thread(
                target=lambda: second.update(controller.identity_env(config))
            )
            other.start()
            other.join(5.0)
        return poll(self, session_id, timeout=timeout)

    monkeypatch.setattr(_IdentityJava, "identity_session", replaced_while_waiting)

    with pytest.raises(HostError) as caught:
        controller.identity_env(config)

    assert caught.value.code == "identity_session_failed"
    assert second["session"]["id"] == "wib-2"
    assert list(runtime.relays) == ["lc-identity-2"], "only its own relay is rolled back"
    assert _IdentityJava.sessions["wib-2"]["state"] == "ACTIVE"


def test_identity_relay_changes_hold_the_data_volume_lock_and_the_readiness_wait_does_not(
    identity, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, config, _probes = identity
    lock = controller_module.data_volume_lock
    held: list[str] = []
    seen: list[tuple[str, bool]] = []

    @contextmanager
    def tracked(paths: HostPaths, data_volume: str) -> Any:
        with lock(paths, data_volume):
            held.append(data_volume)
            try:
                yield
            finally:
                held.remove(data_volume)

    def watch(step: str) -> None:
        call = getattr(runtime, step)

        def watched(*args: Any, **kwargs: Any) -> Any:
            seen.append((step, held == [config.data_volume]))
            return call(*args, **kwargs)

        monkeypatch.setattr(runtime, step, watched)

    monkeypatch.setattr(controller_module, "data_volume_lock", tracked)
    for step in ("start_identity_relay", "remove_identity_relay", "identity_relay_state"):
        watch(step)

    controller.identity_env(config)
    controller.identity_env(config)
    controller.stop_identity(config)

    # start, stop, restart and reset hold the same lock, so none of them runs while a relay
    # is replaced or removed; the wait for a relay's readiness leaves the lock to them.
    assert seen == [
        ("start_identity_relay", True),
        ("identity_relay_state", False),
        ("remove_identity_relay", True),
        ("start_identity_relay", True),
        ("identity_relay_state", False),
        ("remove_identity_relay", True),
    ]


def test_identity_env_applies_the_session_profile_at_the_published_port(identity) -> None:
    controller, runtime, config, _probes = identity

    def profile_with_more(session: dict[str, Any]) -> None:
        # Whatever the profile names is applied; only its endpoint variables move with the port.
        session["profile"]["environment"]["GOOGLE_CLOUD_QUOTA_PROJECT"] = "local-gcp-project"

    _IdentityJava.adjust = profile_with_more
    result = controller.identity_env(config)

    assert result["environment"] == {
        "GCE_METADATA_HOST": "127.0.0.1:49101",
        "GCE_METADATA_IP": "127.0.0.1:49101",
        "GOOGLE_CLOUD_PROJECT": "local-gcp-project",
        "GOOGLE_CLOUD_QUOTA_PROJECT": "local-gcp-project",
    }
    assert runtime.relays["lc-identity-1"].labels["com.localcloud.identity-variables"] == (
        "GCE_METADATA_HOST,GCE_METADATA_IP"
    )


@pytest.mark.parametrize(
    ("adjust", "code"),
    [
        (lambda session: session.pop("profile"), "identity_sessions_unsupported"),
        (lambda session: session["profile"].update(kind="other"), "identity_profile_invalid"),
        (lambda session: session["profile"]["environment"].update(GCE_METADATA_HOST="10.0.0.1:8081"),
         "identity_profile_invalid"),
    ],
)
def test_identity_env_refuses_a_session_it_cannot_apply_before_starting_a_relay(
    identity, adjust: Any, code: str
) -> None:
    controller, runtime, config, _probes = identity
    _IdentityJava.adjust = adjust

    with pytest.raises(HostError) as caught:
        controller.identity_env(config)

    assert caught.value.code == code
    assert runtime.started == [], "no relay starts for a session the CLI cannot apply"
    assert _IdentityJava.deleted == ["wib-1"], "the session is ended"


def test_identity_env_keeps_the_relay_out_of_a_configured_proxy(
    identity, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, _runtime, config, _probes = identity
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.example:3128")
    monkeypatch.setenv("no_proxy", "corp.example,localhost")

    result = controller.identity_env(config)

    assert result["environment"]["NO_PROXY"] == "corp.example,localhost,127.0.0.1"
    assert result["environment"]["no_proxy"] == "corp.example,localhost,127.0.0.1"


def test_identity_env_reports_planted_adc_and_leaves_both_files_byte_identical(
    identity, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import hashlib

    controller, _runtime, config, _probes = identity
    key = tmp_path / "keys" / "real-service-account.json"
    key.parent.mkdir()
    key.write_text(json.dumps({"type": "service_account", "client_email": "real@example.iam.gserviceaccount.com",
                               "private_key": "-----BEGIN PRIVATE KEY-----\nplanted\n-----END PRIVATE KEY-----\n"}))
    gcloud = tmp_path / "gcloud-config"
    gcloud.mkdir()
    adc = gcloud / "application_default_credentials.json"
    adc.write_text(json.dumps({"type": "authorized_user", "client_id": "planted", "client_secret": "planted",
                               "refresh_token": "planted"}))
    digests = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (key, adc)}
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(gcloud))

    result = controller.identity_env(config)

    assert len(result["warnings"]) == 2
    assert "unset GOOGLE_APPLICATION_CREDENTIALS" in result["warnings"][0]
    assert str(adc) in result["warnings"][1] and "CLOUDSDK_CONFIG" in result["warnings"][1]
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (key, adc)} == digests
    assert not {"GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG"} & set(result["environment"]), (
        "the session environment reports ambient credentials and never changes them"
    )
    assert key.exists() and adc.exists()


def test_relay_readiness_probe_never_goes_through_an_environment_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from recording_http import recording_server

    paths = _paths(tmp_path)
    controller = Controller(runtime=cast(Any, _IdentityRuntime()), paths=paths)

    class Active:
        def identity_session(
            self, session_id: str, *, timeout: float | None = None
        ) -> dict[str, Any]:
            return identity_fixtures.active_session(session_id=session_id)

    def relay(method: str, target: str, headers: dict[str, str]) -> tuple[int, Any]:
        assert headers.get("metadata-flavor") == "Google"
        return 200, "local-gcp-project"

    with recording_server() as (proxy_port, proxied), recording_server(relay) as (relay_port, served):
        for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
            monkeypatch.setenv(variable, f"http://127.0.0.1:{proxy_port}")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        runtime = cast(Any, controller.runtime)
        runtime.relays["lc-identity-probe"] = SimpleNamespace(name="lc-identity-probe")
        session = controller._await_identity_relay(
            cast(Any, Active()), "wib-0123456789abcdef01234567",
            {"container": "lc-identity-probe", "host_port": relay_port}, "local-gcp-project", timeout=10,
        )

    assert session["state"] == "ACTIVE"
    assert [hit["target"] for hit in served] == ["/computeMetadata/v1/project/project-id"]
    assert proxied == [], "the proxy saw the relay probe"


_BIGQUERY_FAILED = {
    "id": "bigquery",
    "display_name": "BigQuery",
    "phase": "running",
    "failure_code": "engine_port_unpublished",
    "failure_reason": "port 5388 could not be bound.",
    "remediation_hint": "Free port 5388, then restart.",
}


def test_start_warns_about_a_service_that_failed_for_good(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.service_failures_list = [_BIGQUERY_FAILED]
    config = _config(tmp_path, paths=paths)

    result = controller.start(config)

    # The gateway and the other services serve: the start succeeds and says
    # what is missing, with the runtime's reason and remedy.
    assert result["status"] == "started"
    assert result["warning"] == (
        "BigQuery is not available (port 5388 could not be bound). "
        "Free port 5388, then restart."
    )
    assert runtime.service_failure_urls == [runtime.record.url]
    assert controller.status(config)["warning"] == result["warning"]
    assert (paths.home / "active-runtime.json").exists()


def test_service_failure_warning_falls_back_to_the_code_without_a_reason(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.service_failures_list = [{"id": "spanner", "failure_code": "boot_failed"}]

    result = controller.restart(_config(tmp_path, paths=paths))

    assert result["warning"] == "spanner is not available (boot_failed)."


def test_start_records_a_runtime_whose_services_were_not_ready_in_time(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    runtime.create_error = HostError(
        "services_not_ready",
        "LocalCloud started, but some services were not ready in time: bigquery",
    )

    with pytest.raises(HostError) as raised:
        controller.start(_config(tmp_path, paths=paths))

    assert raised.value.code == "services_not_ready"
    # The container runs: status, logs and stop must find it.
    assert (paths.home / "active-runtime.json").exists()
    assert controller.status(_config(tmp_path, paths=paths))["status"] == "running"


def test_restart_keeps_a_new_image_whose_services_lag(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config, image_id="sha256:old")
    runtime.create_error = HostError(
        "services_not_ready",
        "LocalCloud started, but some services were not ready in time: bigquery",
    )

    with pytest.raises(HostError) as raised:
        controller.restart(config)

    assert raised.value.code == "services_not_ready"
    # The new image started; only its services lag: no rollback.
    assert runtime.restore_calls == []
    assert "rolled_back_to_image" not in raised.value.details
    assert runtime.record is not None and runtime.record.state == "running"
    assert (paths.home / "active-runtime.json").exists()


def test_start_reports_unpublished_services_instead_of_failing_on_their_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, services=["gcs"])
    runtime.record = _record(config)
    runtime.service_state_list = [
        {"id": "gcs", "enabled": True, "source": "profile-env"},
        {"id": "bigquery", "enabled": True, "source": "persisted"},
    ]

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise HostError(
            "stale_endpoint",
            "LocalCloud returned an endpoint on a port this runtime does not publish",
            {"canonical_port": "5388"},
        )

    monkeypatch.setattr("localcloud_cli.endpoints.environment_config", refuse)

    result = controller.restart(config)

    assert result["sdk_env"] == {}
    assert "Enabled but not published by this runtime: bigquery" in result["warning"]
    assert "SDK environment is not exported" in result["warning"]


def test_start_reports_unpublished_services_on_fallback_ports_without_explicit_services(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    assert config.services is None
    runtime.record = replace(
        _record(config),
        published_ports={"5380/tcp": (("127.0.0.1", 6000),)},
    )
    assert not runtime.has_canonical_ports(config, runtime.record)
    runtime.service_state_list = [
        {"id": "gcs", "enabled": True, "source": "persisted"},
        {"id": "cloudrun", "enabled": True, "source": "console"},
    ]

    result = controller.status(config)

    assert "warning" in result
    assert "Enabled but not published by this runtime: cloudrun" in result["warning"]


def test_a_stale_endpoint_with_nothing_unpublished_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise HostError("stale_endpoint", "unpublished", {"canonical_port": "5388"})

    monkeypatch.setattr("localcloud_cli.endpoints.environment_config", refuse)

    with pytest.raises(HostError) as raised:
        controller.restart(config)

    assert raised.value.code == "stale_endpoint"


def test_a_selection_run_reports_an_endpoint_outside_the_published_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Data a wider run created (a Cloud SQL instance) is described by the
    environment, but a --services run publishes only its own ports."""
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, services=["gcs"])
    runtime.record = _record(config)
    runtime.service_state_list = [
        {"id": "gcs", "enabled": True, "source": "profile-env"},
    ]

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise HostError(
            "stale_endpoint",
            "LocalCloud returned an endpoint on a port this runtime does not publish",
            {"canonical_port": "5406"},
        )

    monkeypatch.setattr("localcloud_cli.endpoints.environment_config", refuse)

    result = controller.restart(config)

    assert result["sdk_env"] == {}
    assert "endpoint on port 5406 that this runtime does not publish" in result["warning"]
    assert "SDK environment is not exported" in result["warning"]


# --- Image-change rollback ---------------------------------------------------

_PINNED = "agentcloud/localcloud:0.1.8-lite"
_OFFERED = "agentcloud/localcloud:0.1.11-lite"


def test_restart_restores_the_previous_runtime_when_an_image_change_fails(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, image=_PINNED)
    runtime.record = _record(config, image_id="sha256:old")
    runtime.create_error = HostError(
        "environment_create_failed", "the new image refused to start"
    )

    with pytest.raises(HostError) as raised:
        controller.restart(replace(config, image=_OFFERED))

    assert [record.image_id for record in runtime.restore_calls] == ["sha256:old"]
    assert runtime.record is not None
    assert runtime.record.configured_image == _PINNED
    assert raised.value.details["previous_runtime_restored"] is True
    active = load_active_runtime(paths)
    assert active is None or active.image != _OFFERED


def test_a_failed_image_change_with_other_changes_is_not_restored(tmp_path: Path) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths, image=_PINNED)
    runtime.record = _record(config, image_id="sha256:old")
    runtime.create_error = HostError("environment_create_failed", "new settings failed")

    with pytest.raises(HostError):
        controller.restart(replace(config, image=_OFFERED, memory="8g"))

    assert runtime.restore_calls == []


def test_start_succeeds_over_a_stale_state_file_and_says_it_replaced_it(tmp_path: Path) -> None:
    # The container is up by the time the state is written: a state file this CLI cannot
    # read must not fail the start.
    controller, _runtime, paths = _controller(tmp_path)
    paths.home.mkdir(parents=True)
    paths.active_runtime.write_text('{"schema_version": 3, "stray": true}', encoding="utf-8")
    config = _config(tmp_path, paths=paths)

    result = controller.start(config)

    assert result["status"] == "started"
    assert "Replaced the unreadable runtime state" in result["warning"]
    active = load_active_runtime(paths)
    assert active is not None and active.container_id == "container-1"


def test_replacement_keeps_the_runtime_when_docker_cannot_see_the_config(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)
    checked: list[LocalCloudConfig] = []

    def verify(selected: LocalCloudConfig, _image: Any) -> None:
        checked.append(selected)
        raise HostError("config_mount_not_visible", "Docker cannot see the config")

    runtime.verify_config_mounts = verify  # type: ignore[attr-defined]

    with pytest.raises(HostError) as caught:
        controller.restart(config)

    assert caught.value.code == "config_mount_not_visible"
    assert checked == [config]
    # Nothing was removed: the running runtime is left as it was.
    assert runtime.removes == []
    assert runtime.creates == 0


def test_start_refuses_to_attach_to_a_runtime_without_its_config(
    tmp_path: Path,
) -> None:
    controller, runtime, paths = _controller(tmp_path)
    config = _config(tmp_path, paths=paths)
    runtime.record = _record(config)

    def check(_config: LocalCloudConfig, _runtime: RuntimeRecord) -> None:
        raise HostError("config_mount_not_visible", "runs with default settings")

    runtime.require_visible_config_mount = check  # type: ignore[attr-defined]

    with pytest.raises(HostError) as caught:
        controller.start(config)

    assert caught.value.code == "config_mount_not_visible"


class _RelocatingRuntime(FakeRuntime):
    def __init__(self, unmovable: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.events: list[str] = []
        self.unmovable = list(unmovable or [])

    def plan_child_relocation(self, config: LocalCloudConfig, current: RuntimeRecord) -> Any:
        return ["kept-child"], list(self.unmovable)

    def preview_child_relocation(self, config: LocalCloudConfig, current: RuntimeRecord) -> tuple[str, ...]:
        return (f"docker network connect {config.network_name} kept-child",)

    def remove_unmovable_children(self, current: RuntimeRecord, containers: list[str]) -> None:
        self.events.append("remove-unmovable:" + ",".join(containers))

    def remove(self, config: LocalCloudConfig, current: RuntimeRecord, **kwargs: Any) -> None:
        self.events.append(f"remove(network={kwargs.get('remove_network')})")
        super().remove(config, current, **kwargs)

    def relocate_children(self, config: LocalCloudConfig, current: RuntimeRecord, **_kwargs: Any) -> list[str]:
        self.events.append(f"relocate:{current.network_name}->{config.network_name}")
        return ["kept-child"]

    def create(self, config: LocalCloudConfig, **kwargs: Any) -> RuntimeRecord:
        self.events.append("create")
        return super().create(config, **kwargs)


def _network_move(tmp_path: Path, runtime: FakeRuntime) -> tuple[Controller, LocalCloudConfig]:
    paths = _paths(tmp_path)
    controller = Controller(runtime=cast(Any, runtime), paths=paths)
    config = _config(tmp_path, paths=paths)
    runtime.record = replace(_record(config), network_name="lc-old-network")
    return controller, config


def test_network_move_keeps_children_and_reconnects_them(tmp_path: Path) -> None:
    runtime = _RelocatingRuntime()
    controller, config = _network_move(tmp_path, runtime)

    preview = controller.restart(config, dry_run=True)
    controller.restart(config)

    assert f"docker network connect {config.network_name} kept-child" in str(preview)
    assert runtime.events == [
        "remove(network=False)",
        f"relocate:lc-old-network->{config.network_name}",
        "create",
    ]


def test_network_move_asks_before_removing_a_child_that_cannot_move(tmp_path: Path) -> None:
    lost = [{"container": "lc-sidecar", "service": "dataproc", "volumes": ["anon"], "reason": "shares"}]
    runtime = _RelocatingRuntime(lost)
    controller, config = _network_move(tmp_path, runtime)
    asked: list[list[dict[str, Any]]] = []

    with pytest.raises(HostError) as declined:
        controller.restart(config, confirm_child_removal=lambda children: asked.append(children) or False)
    assert declined.value.code == "child_removal_declined"
    assert runtime.events == [] and asked == [lost]

    with pytest.raises(HostError) as unattended:
        controller.restart(config)
    assert unattended.value.code == "child_removal_requires_confirmation"
    assert "lc-sidecar" in unattended.value.message
    assert runtime.events == []

    controller.restart(config, confirm_child_removal=lambda _children: True)
    assert runtime.events == [
        "remove-unmovable:lc-sidecar",
        "remove(network=False)",
        f"relocate:lc-old-network->{config.network_name}",
        "create",
    ]
