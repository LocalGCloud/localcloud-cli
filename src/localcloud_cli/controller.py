from __future__ import annotations

from contextlib import nullcontext
import shlex
import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Literal, Mapping

from . import __version__
from .config import (
    ACTIVE_RUNTIME_SCHEMA_VERSION,
    CONSOLE_ENVIRONMENT,
    ActiveRuntime,
    HostPaths,
    LEGACY_HOST_FILES,
    LEGACY_LOCK_PATTERN,
    LocalCloudConfig,
    _port_range as _parse_port_range,
    clear_active_runtime,
    clear_legacy_host_state,
    data_volume_lock,
    load_active_runtime,
    load_config,
    runtime_settings,
    save_active_runtime,
    with_console_environment,
)
from .constants import DEFAULTS_CONFIG_LABEL, DEFAULT_DATA_VOLUME, DEFAULT_IMAGE
from .docker_runtime import (
    IDENTITY_SESSION_LABEL,
    REFUSED_DATA_NEWER_THAN_IMAGE,
    identity_relay_variables,
    STOP_TIMEOUT_SECONDS,
    DockerRunPlan,
    DockerRuntime,
    RuntimeRecord,
)
from .errors import HostError
from .redaction import redacted_log_tail
from .state import forget_volume_image, load_volume_image, record_volume_image
from .service_sources import describe_service_sources, unpublished_services
from .java_client import JavaMcpClient, is_retryable_java_error
from .output import describe_port_owners

_START_READINESS_TIMEOUT = 60.0
_OCI_VERSION_LABEL = "org.opencontainers.image.version"
_OCI_REVISION_LABEL = "org.opencontainers.image.revision"
_READINESS_REQUEST_TIMEOUT = 5.0
_READINESS_POLL_INTERVAL = 1.0
_IDENTITY_RELAY_TIMEOUT = 45.0
_IDENTITY_POLL_INTERVAL = 0.25
# Ending the session of a failed `lc env --identity` is best effort.
_IDENTITY_CLEANUP_TIMEOUT = 10.0
# What /health says about the Console: "predates" when the image reports
# nothing (it always serves it), "unreadable" when /health did not answer.
_ConsoleState = Literal["on", "off", "predates", "unreadable"]


@dataclass(frozen=True)
class _LifecyclePlan:
    action: str
    reason: str
    commands: tuple[str, ...]
    current: RuntimeRecord | None = None
    run_plan: DockerRunPlan | None = None
    prepared_image: tuple[Any, bool] | None = None

    def render(self) -> str:
        lines = [
            f"# action: {self.action}",
            f"# reason: {self.reason}",
        ]
        lines.extend(self.commands or ("# no mutations planned",))
        return "\n".join(lines)


class Controller:
    def __init__(
        self,
        runtime: DockerRuntime | None = None,
        paths: HostPaths | None = None,
    ):
        self.runtime = runtime if runtime is not None else DockerRuntime()
        self.paths = paths if paths is not None else HostPaths.from_environment()
        # Config selection already resolves Docker. Keep that exact result for
        # one immediate, matching read-only command instead of inspecting twice.
        self._remembered_resolution: (
            tuple[LocalCloudConfig, RuntimeRecord | None] | None
        ) = None

    def remembered_config(self, config: LocalCloudConfig) -> str | None:
        current = self.runtime.resolve(
            config, preferred_container_id=self._preferred_container_id(config)
        )
        self._remembered_resolution = (config, current)
        if current is None:
            return None
        value = current.config_path
        return (
            DEFAULTS_CONFIG_LABEL
            if value in {None, DEFAULTS_CONFIG_LABEL}
            else str(value)
        )

    def _resolve_runtime(
        self,
        config: LocalCloudConfig,
        *,
        require: bool = False,
        reuse_remembered: bool = False,
    ) -> RuntimeRecord | None:
        remembered = self._remembered_resolution
        self._remembered_resolution = None
        if (
            reuse_remembered
            and remembered is not None
            and remembered[0] == config
            and (remembered[1] is not None or not require)
        ):
            return remembered[1]
        return self.runtime.resolve(
            config,
            preferred_container_id=self._preferred_container_id(config),
            require=require,
        )

    def require_visible_config(self, config: LocalCloudConfig) -> None:
        """Fail when the data volume's running runtime could not see its config file."""
        check = getattr(self.runtime, "require_visible_config_mount", None)
        current = self._resolve_runtime(config)
        if callable(check) and current is not None and current.state == "running":
            check(config, current)

    def _plan_replacement(
        self,
        current: RuntimeRecord,
        config: LocalCloudConfig,
        image_name: str,
    ) -> tuple[DockerRunPlan, tuple[str, ...]]:
        run_plan = self.runtime.plan_run(
            config,
            image_name,
            replacing=current,
        )
        preserve_volume = (
            current.data == "persistent"
            or current.ownership["data_volume"] == "attached"
        )
        preserve_network = (
            current.network_name == config.network_name
            and current.ownership.get("network") == "managed"
        )
        remove_network = (
            not preserve_network
            and current.ownership.get("network") == "managed"
        )
        relocate = self._relocates_children(current, config, preserve_volume)
        commands = (
            *self.runtime.preview_remove_commands(
                config,
                current,
                remove_volume=not preserve_volume,
                remove_network=remove_network and not relocate,
            ),
            *(
                self.runtime.preview_child_relocation(config, current)
                if relocate
                else ()
            ),
            *self.runtime.preview_create_commands(
                config,
                run_plan,
                volume_exists=preserve_volume,
                network_exists=True if preserve_network or relocate else None,
            ),
        )
        return run_plan, commands

    def _relocates_children(
        self,
        current: RuntimeRecord,
        config: LocalCloudConfig,
        preserve_volume: bool,
    ) -> bool:
        """Whether a replacement moves the runtime's children to a new network.

        Only when the data volume stays: a removed volume takes its children
        with it. A runtime whose network is not the CLI's keeps it as it is."""
        return bool(
            preserve_volume
            and current.network_name
            and current.network_name != config.network_name
            and current.ownership.get("network") == "managed"
            and callable(getattr(self.runtime, "relocate_children", None))
        )

    def _preview_start(self, target: str) -> tuple[str, ...]:
        fn = getattr(self.runtime, "preview_start_commands", None)
        if callable(fn):
            return fn(target)
        return (shlex.join(["docker", "start", target]),)

    def _preview_restart(
        self, target: str, timeout: int = STOP_TIMEOUT_SECONDS
    ) -> tuple[str, ...]:
        fn = getattr(self.runtime, "preview_restart_commands", None)
        if callable(fn):
            return fn(target, timeout=timeout)
        return (shlex.join(["docker", "restart", "-t", str(timeout), target]),)

    def _preview_stop(
        self, target: str, timeout: int = STOP_TIMEOUT_SECONDS
    ) -> tuple[str, ...]:
        fn = getattr(self.runtime, "preview_stop_commands", None)
        if callable(fn):
            return fn(target, timeout=timeout)
        return (shlex.join(["docker", "stop", "-t", str(timeout), target]),)

    def start(
        self,
        config: LocalCloudConfig,
        *,
        pull: bool = False,
        ensure_project: bool = False,
        observer: Any | None = None,
        tail: float | None = 0.0,
        dry_run: bool = False,
        confirm_port_mapping: Callable[[DockerRunPlan], bool] | None = None,
        confirm_child_removal: Callable[[list[dict[str, Any]]], bool] | None = None,
        allow_replace: bool = True,
    ) -> dict[str, Any] | str:
        if dry_run and pull:
            raise HostError(
                "dry_run_pull_conflict",
                "Dry-run cannot be combined with --pull because previews are strictly read-only",
                {"image": config.image},
            )
        effective_pull = False if dry_run else pull
        start_time = time.monotonic()
        deadline = start_time + _START_READINESS_TIMEOUT
        with (
            nullcontext()
            if dry_run
            else data_volume_lock(self.paths, config.data_volume)
        ):
            requested = config
            current, config = self._resolve_with_console_settings(config)
            changed_fields: list[str] = []
            prepared_image: tuple[Any, bool] | None = None
            run_plan: DockerRunPlan | None = None
            commands: tuple[str, ...] = ()

            if current is None:
                action = "create"
                reason = "no container uses the selected data volume"
                if (
                    not dry_run
                    and observer is not None
                    and hasattr(observer, "starting")
                ):
                    observer.starting(config)
                prepared_image = self.runtime.preflight_create(
                    config,
                    pull=effective_pull,
                    observer=observer,
                    local_only=dry_run,
                )
                run_plan = self.runtime.plan_run(config, prepared_image[0])
                commands = self.runtime.preview_create_commands(config, run_plan)
                status = "started"
            else:
                requires_reconfig = (
                    self._requires_managed_replacement(current, config)
                    if allow_replace
                    else False
                )
                if allow_replace and (effective_pull or requires_reconfig):
                    prepared_image = self.runtime.preflight_create(
                        config,
                        current,
                        pull=effective_pull,
                        observer=observer,
                        local_only=dry_run,
                    )
                was_pulled = (
                    prepared_image[1] if prepared_image is not None else False
                )
                new_image_id = (
                    getattr(prepared_image[0], "id", None)
                    if prepared_image is not None
                    else None
                )
                image_id_changed = bool(
                    current.ownership.get("container") == "managed"
                    and current.image_id
                    and new_image_id
                    and current.image_id != new_image_id
                )
                is_managed = current.ownership.get("container") == "managed"
                if allow_replace and is_managed and (requires_reconfig or was_pulled or image_id_changed):
                    action = "replace"
                    reason = (
                        "managed runtime network is missing"
                        if current.ownership.get("network") == "missing"
                        else "managed runtime configuration changed"
                        if requires_reconfig
                        else "a newer image was pulled from registry"
                        if was_pulled
                        else "the configured image changed"
                    )
                    _validate_replacement(current, config)
                    if (
                        not dry_run
                        and observer is not None
                        and hasattr(observer, "starting")
                    ):
                        observer.starting(config)
                    changed_fields = _changed_fields(current, config)
                    run_plan, commands = self._plan_replacement(
                        current, config, prepared_image[0]
                    )

                    status = (
                        "reconfigured"
                        if (requires_reconfig and current.ownership.get("network") != "missing")
                        else "started"
                    )
                elif current.state != "running":
                    action = "start"
                    reason = "the selected container is stopped"
                    target = current.name or current.container_id or config.container_name
                    commands = self._preview_start(target)
                    status = "started"
                elif not self.runtime.is_ready(current):
                    action = "wait"
                    reason = "the selected container is running but not ready"
                    status = "already_running"
                else:
                    action = "reuse"
                    reason = "the selected container is already running and ready"
                    status = "already_running"

            commands = (
                *commands,
                *(
                    (
                        f"[LocalCloud API] ensure explicitly selected "
                        f"project={config.project!r} user={config.user!r}",
                    )
                    if ensure_project
                    else ()
                ),
                "[host state] record active runtime",
            )
            plan = _LifecyclePlan(
                action=action,
                reason=reason,
                commands=commands,
                current=current,
                run_plan=run_plan,
                prepared_image=prepared_image,
            )
            _debug_plan(observer, plan, self.runtime, config)
            if dry_run:
                return plan.render()
            _confirm_alternative_port_mapping(run_plan, confirm_port_mapping, config)

            try:
                if action == "create":
                    deadline = time.monotonic() + _START_READINESS_TIMEOUT
                    environment = self.runtime.create(
                        config,
                        readiness_deadline=deadline,
                        observer=observer,
                        prepared_image=prepared_image,
                        run_plan=run_plan,
                    )
                    self._emit_runtime_logs(observer, config, environment)
                elif action == "replace":
                    environment = self._replace(
                        current,
                        config,
                        pull=effective_pull,
                        readiness_timeout=_START_READINESS_TIMEOUT,
                        observer=observer,
                        prepared_image=prepared_image,
                        run_plan=run_plan,
                        confirm_child_removal=confirm_child_removal,
                    )
                    deadline = time.monotonic() + _START_READINESS_TIMEOUT
                elif action in {"start", "wait"}:
                    if observer is not None and hasattr(observer, "starting"):
                        observer.starting(config)
                    # The budget covers the start itself, not a registry check
                    # for --pull that found no newer image.
                    deadline = time.monotonic() + _START_READINESS_TIMEOUT
                    environment = self.runtime.start(
                        config,
                        current,
                        readiness_deadline=deadline,
                        observer=observer,
                    )
                    self._emit_runtime_logs(observer, config, environment)
                else:
                    assert current is not None
                    # A runtime started from a config file Docker could not
                    # see runs with default settings; say so instead of
                    # attaching to it.
                    check = getattr(self.runtime, "require_visible_config_mount", None)
                    if callable(check):
                        check(config, current)
                    environment = current
            except HostError as error:
                self._record_runtime_whose_services_lag(error, config)
                self._explain_start_failure(error, config)
                raise

            if ensure_project:
                self._ensure_project(
                    environment,
                    config,
                    # Services get their own readiness budget, which can run
                    # past the start's.
                    deadline=max(
                        deadline, time.monotonic() + _READINESS_REQUEST_TIMEOUT
                    ),
                )
            console_check, console_state = self._check_console(environment, config)
            console_warning = self._join_warnings(
                self._service_warning(environment),
                console_check,
                _console_inheritance_warning(requested, config),
                self._companion_warning(config),
                self._record_active(environment, config),
            )

            def payload() -> dict[str, Any]:
                return _with_console_warning(
                    self._payload(
                        status,
                        environment,
                        config,
                        include_sdk=True,
                        changed_fields=changed_fields,
                        logs=(
                            self._runtime_logs(config, environment)
                            if status != "already_running"
                            else None
                        ),
                        console_state=console_state,
                    ),
                    console_warning,
                )

            if status == "already_running" or not self._tails_logs(observer, tail):
                return payload()
        # Tailing can last as long as the user likes, so it runs without the
        # data-volume lock: stop, restart and reset stay usable meanwhile.
        self._tail_runtime_logs(
            observer, config, environment, tail=tail, start_time=start_time
        )
        self._require_followed_runtime(config, environment)
        return payload()

    def restart(
        self,
        config: LocalCloudConfig,
        *,
        pull: bool = False,
        ensure_project: bool = False,
        observer: Any | None = None,
        tail: float | None = 0.0,
        dry_run: bool = False,
        confirm_port_mapping: Callable[[DockerRunPlan], bool] | None = None,
        confirm_child_removal: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> dict[str, Any] | str:
        if dry_run and pull:
            raise HostError(
                "dry_run_pull_conflict",
                "Dry-run cannot be combined with --pull because previews are strictly read-only",
                {"image": config.image},
            )
        effective_pull = False if dry_run else pull
        start_time = time.monotonic()
        with (
            nullcontext()
            if dry_run
            else data_volume_lock(self.paths, config.data_volume)
        ):
            requested = config
            current, config = self._resolve_with_console_settings(config)
            config = _keep_port_range(current, config)
            is_managed = (
                current is not None
                and current.ownership.get("container") == "managed"
            )
            changed_fields: list[str] = []
            prepared_image: tuple[Any, bool] | None = None
            run_plan: DockerRunPlan | None = None
            image_changed = bool(
                is_managed
                and current.configured_image_id
                and current.image_id
                and current.configured_image_id != current.image_id
            )
            port_layout_changed = bool(
                is_managed
                and not self.runtime.has_canonical_ports(config, current)
            )
            if current is None:
                action = "create"
                reason = "no container uses the selected data volume"
                prepared_image = self.runtime.preflight_create(
                    config,
                    pull=effective_pull,
                    observer=observer,
                    local_only=dry_run,
                )
                run_plan = self.runtime.plan_run(config, prepared_image[0])
                commands = self.runtime.preview_create_commands(config, run_plan)
                status = "restarted"
            else:
                requires_reconfig = self._requires_managed_replacement(current, config)
                is_managed = current.ownership.get("container") == "managed"
                if is_managed:
                    prepared_image = self.runtime.preflight_create(
                        config,
                        current,
                        pull=effective_pull,
                        observer=observer,
                        local_only=dry_run,
                    )
                    was_pulled = (
                        prepared_image[1] if prepared_image is not None else False
                    )
                    new_image_id = (
                        getattr(prepared_image[0], "id", None)
                        if prepared_image is not None
                        else None
                    )
                    image_id_differs = image_changed or bool(
                        current.image_id
                        and new_image_id
                        and current.image_id != new_image_id
                    )
                    action = "replace"
                    reason = (
                        "managed runtime network is missing"
                        if current.ownership.get("network") == "missing"
                        else "managed runtime configuration changed"
                        if requires_reconfig
                        else "the configured image changed"
                        if image_id_differs and not was_pulled
                        else "a newer image was pulled from registry"
                        if was_pulled
                        else "the managed runtime uses noncanonical host ports"
                        if port_layout_changed
                        else "restart recreates the managed runtime with the current image"
                    )
                    _validate_replacement(current, config)
                    changed_fields = _changed_fields(current, config)
                    if port_layout_changed:
                        changed_fields = sorted({*changed_fields, "ports"})
                    if image_id_differs:
                        changed_fields = sorted({*changed_fields, "image"})
                    run_plan, commands = self._plan_replacement(
                        current, config, prepared_image[0]
                    )


                    status = (
                        "reconfigured"
                        if requires_reconfig
                        or image_id_differs
                        or port_layout_changed
                        else "restarted"
                    )
                else:
                    action = "restart"
                    reason = "the selected container is attached and cannot be replaced"
                    target = current.name or current.container_id or config.container_name
                    commands = self._preview_restart(target)

                    status = "restarted"


            commands = (
                *commands,
                *(
                    (
                        f"[LocalCloud API] ensure explicitly selected "
                        f"project={config.project!r} user={config.user!r}",
                    )
                    if ensure_project
                    else ()
                ),
                "[host state] record active runtime",
            )
            plan = _LifecyclePlan(
                action=action,
                reason=reason,
                commands=commands,
                current=current,
                run_plan=run_plan,
                prepared_image=prepared_image,
            )
            _debug_plan(observer, plan, self.runtime, config)
            if dry_run:
                return plan.render()
            _confirm_alternative_port_mapping(run_plan, confirm_port_mapping, config)
            # Stop only now that nothing above can still fail: a rejected image
            # or a declined port mapping leaves the running runtime running.
            if is_managed and current is not None and current.state == "running":
                if observer is not None and hasattr(observer, "stopping"):
                    observer.stopping(config, current)
                current = self.runtime.stop(config, current, observer=observer)
                if observer is not None and hasattr(observer, "starting"):
                    observer.starting(config)

            try:
                if action == "create":
                    environment = self.runtime.create(
                        config,
                        observer=observer,
                        prepared_image=prepared_image,
                        run_plan=run_plan,
                    )
                elif action == "replace":
                    environment = self._replace(
                        current,
                        config,
                        pull=effective_pull,
                        observer=observer,
                        prepared_image=prepared_image,
                        run_plan=run_plan,
                        confirm_child_removal=confirm_child_removal,
                    )
                else:
                    assert current is not None
                    environment = self.runtime.restart(
                        config, current, observer=observer
                    )
            except HostError as error:
                self._record_runtime_whose_services_lag(error, config)
                self._explain_start_failure(error, config)
                raise
            if action != "replace":
                self._emit_runtime_logs(observer, config, environment)
            if ensure_project:
                self._ensure_project(
                    environment,
                    config,
                    deadline=time.monotonic() + _START_READINESS_TIMEOUT,
                )
            console_check, console_state = self._check_console(environment, config)
            console_warning = self._join_warnings(
                self._service_warning(environment),
                console_check,
                _console_inheritance_warning(requested, config),
                self._companion_warning(config),
                self._record_active(environment, config),
            )

            def payload() -> dict[str, Any]:
                return _with_console_warning(
                    self._payload(
                        status,
                        environment,
                        config,
                        include_sdk=True,
                        changed_fields=changed_fields,
                        logs=self._runtime_logs(config, environment),
                        console_state=console_state,
                    ),
                    console_warning,
                )

            if not self._tails_logs(observer, tail):
                return payload()
        # Tailing can last as long as the user likes, so it runs without the
        # data-volume lock: stop, restart and reset stay usable meanwhile.
        self._tail_runtime_logs(
            observer, config, environment, tail=tail, start_time=start_time
        )
        self._require_followed_runtime(config, environment)
        return payload()

    def reset(
        self,
        config: LocalCloudConfig,
        *,
        all_projects: bool = False,
        observer: Any | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any] | str:
        with (
            nullcontext()
            if dry_run
            else data_volume_lock(self.paths, config.data_volume)
        ):
            current, config = self._resolve_with_console_settings(config)
            if current is not None and config.image_source == "default":
                # Reset operates on an existing runtime's data. Image changes
                # belong to start and restart or explicit host configuration.
                existing = _with_previous_image(current, config)
                if existing.image != config.image:
                    current = self._resolve_runtime(existing)
                    config = existing
            if all_projects:
                ownership = self.runtime.recreation_ownership(config)
                if any(value != "managed" for value in ownership.values()):
                    raise HostError(
                        "ownership_forbidden",
                        "Resetting all projects requires fully managed runtime resources",
                        {
                            "data_volume": config.data_volume,
                            "ownership": ownership,
                        },
                    )
                manual_steps = self._manual_purge_steps(config, current)
                plan = _LifecyclePlan(
                    action="reset-all",
                    reason=(
                        "recreating all managed data requires deleting the "
                        "Docker data volume, which localcloud never does for you"
                    ),
                    commands=manual_steps,
                    current=current,
                )
                if dry_run:
                    return plan.render()
                raise HostError(
                    "manual_volume_removal_required",
                    (
                        "Recreating all managed runtime data means deleting the "
                        "Docker data volume. localcloud does not remove data "
                        "volumes; run the listed steps yourself, then start again."
                    ),
                    {
                        "data_volume": config.data_volume,
                        "steps": list(manual_steps),
                    },
                )

            prepared_image: tuple[Any, bool] | None = None
            run_plan: DockerRunPlan | None = None
            if current is None:
                action = "create"
                reason = "no container uses the selected data volume"
                # reset has no --pull: like restart, it uses the local image.
                prepared_image = self.runtime.preflight_create(
                    config,
                    pull=False,
                    observer=observer,
                    local_only=dry_run,
                )
                run_plan = self.runtime.plan_run(config, prepared_image[0])
                commands = self.runtime.preview_create_commands(config, run_plan)
            elif self._requires_managed_replacement(current, config):
                action = "replace"
                reason = "managed runtime configuration changed"
                _validate_replacement(current, config)
                prepared_image = self.runtime.preflight_create(
                    config,
                    current,
                    pull=False,
                    observer=observer,
                    local_only=dry_run,
                )
                run_plan, commands = self._plan_replacement(
                    current, config, prepared_image[0]
                )

            elif current.state != "running":
                action = "start"
                reason = "the selected container is stopped"
                target = current.name or current.container_id or config.container_name
                commands = self._preview_start(target)
            elif not self.runtime.is_ready(current):
                _validate_unready_recovery(current, config)
                action = "recover"
                reason = "the managed container is running but not ready"
                target = current.name or current.container_id or config.container_name
                commands = self._preview_restart(target)


            else:
                action = "no-op"
                reason = "the selected container is already running and ready"
                commands = ()

            runtime_action = action
            commands = (
                *commands,
                f"[LocalCloud API] reset project={config.project!r} user={config.user!r}",
            )
            plan = _LifecyclePlan(
                action="reset-project",
                reason=reason,
                commands=commands,
                current=current,
                run_plan=run_plan,
                prepared_image=prepared_image,
            )
            _debug_plan(observer, plan, self.runtime, config)
            if dry_run:
                return plan.render()

            if runtime_action == "create":
                environment = self.runtime.create(
                    config,
                    observer=observer,
                    prepared_image=prepared_image,
                    run_plan=run_plan,
                )
            elif runtime_action == "replace":
                environment = self._replace(
                    current,
                    config,
                    observer=observer,
                    prepared_image=prepared_image,
                    run_plan=run_plan,
                )
            elif runtime_action == "start":
                environment = self.runtime.start(
                    config, current, observer=observer
                )
            elif runtime_action == "recover":
                environment = self._recover_unready(
                    config, current, observer=observer
                )
            else:
                assert current is not None
                environment = current

            self._require_project(environment, config.project, config.user)
            client = JavaMcpClient(
                _runtime_url(environment), config.project, config.user
            )
            try:
                client.reset_project()
            except Exception as error:
                inner = error.details if isinstance(error, HostError) else {}
                details: dict[str, Any] = {
                    "data_volume": config.data_volume,
                    "project": config.project,
                    "cause": inner.get("cause") or str(error),
                }
                if inner.get("failures"):
                    details["failures"] = inner["failures"]
                raise HostError(
                    "project_reset_failed",
                    "LocalCloud project could not be reset",
                    details,
                ) from error
            return self._payload(
                "reset",
                environment,
                config,
                include_sdk=True,
                reset_scope="project",
            )

    def stop(
        self,
        config: LocalCloudConfig,
        *,
        observer: Any | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any] | str:
        with (
            nullcontext()
            if dry_run
            else data_volume_lock(self.paths, config.data_volume)
        ):
            current = self._resolve_runtime(config)
            if current is None:
                plan = _LifecyclePlan(
                    action="no-op",
                    reason="no container uses the selected data volume",
                    commands=(),
                )
            elif current.state != "running":
                plan = _LifecyclePlan(
                    action="no-op",
                    reason="the selected container is already stopped",
                    commands=(),
                    current=current,
                )
            elif current.data == "ephemeral" and current.origin == "managed":
                plan = _LifecyclePlan(
                    action="remove",
                    reason="managed ephemeral runtimes are removed when stopped",
                    commands=self.runtime.preview_remove_commands(
                        config,
                        current,
                        remove_volume=True,
                    ),
                    current=current,
                )
            else:
                target = current.name or current.container_id or config.container_name
                plan = _LifecyclePlan(
                    action="stop",
                    reason="the selected container is running",
                    commands=self._preview_stop(target),

                    current=current,
                )

            _debug_plan(observer, plan, self.runtime, config)
            if dry_run:
                return plan.render()
            if current is None:
                return self._absent_payload("not_running", config)
            if current.state != "running":
                return self._payload(
                    "not_running", current, config, include_sdk=False
                )
            if plan.action == "remove":
                self.runtime.remove(
                    config,
                    current,
                    remove_volume=True,
                    observer=observer,
                )
                clear_active_runtime(self.paths, data_volume=config.data_volume)
                self._forget_volume_image(config.data_volume)
                removed = replace(
                    current,
                    state="removed",
                    health=None,
                    url=None,
                    endpoint_map={},
                    published_ports={},
                )
                return self._payload(
                    "stopped", removed, config, include_sdk=False
                )
            stopped = self.runtime.stop(
                config, current, observer=observer
            )
            return self._payload("stopped", stopped, config, include_sdk=False)

    def status(self, config: LocalCloudConfig) -> dict[str, Any]:
        current = self._resolve_runtime(config, reuse_remembered=True)
        if current is None:
            status = "not_created"
        elif current.state != "running":
            status = "stopped"
        elif not self.runtime.is_ready(current):
            status = "unhealthy"
        else:
            status = "running"

        image_name = (
            current.actual_image or current.configured_image
            if current is not None
            else config.image
        )
        if (
            current is not None
            and current.image_id
            and current.image_id != current.configured_image_id
        ):
            # The tag has moved since the container was created (a pull or a
            # local build); describe the image the container actually runs.
            image_name = current.image_id
        image_details = self.runtime.image_details(image_name)
        image_status = (
            "available locally"
            if image_details["location"] == "Local"
            else "not available locally"
        )
        result = (
            self._absent_payload(status, config, image_status=image_status)
            if current is None
            else self._payload(
                status,
                current,
                config,
                include_sdk=False,
                image_status=image_status,
            )
        )
        result["container"]["image_details"] = image_details
        if current is not None and current.state == "running":
            result = _with_console_warning(
                result,
                self._join_warnings(
                    self._service_warning(current),
                    _console_inheritance_warning(
                        config, _inherit_console(current, config)
                    ),
                    self._companion_warning(config),
                ),
            )
        return result

    def logs(self, config: LocalCloudConfig, tail: int = 200) -> dict[str, Any]:
        current = self._resolve_runtime(
            config, require=True, reuse_remembered=True
        )
        assert current is not None
        result = self._payload("logs", current, config, include_sdk=False)
        result["logs"] = self.runtime.logs(config, current, tail=tail)
        return result

    def target(
        self,
        config: LocalCloudConfig,
        *,
        readiness_timeout: float | None = None,
        on_url_resolved: Callable[[str], None] | None = None,
        ensure_project: bool = False,
    ) -> dict[str, Any]:
        if readiness_timeout is not None and readiness_timeout <= 0:
            raise ValueError("readiness_timeout must be positive")

        current = self._resolve_runtime(config, reuse_remembered=True)
        recovery = (
            f"Run localcloud start --data-volume {config.data_volume} "
            f"--project-id {config.project} --user {config.user} before connecting."
        )
        if current is None or current.state != "running" or not current.url:
            raise HostError(
                "runtime_not_running",
                recovery,
                {
                    "data_volume": config.data_volume,
                    "project": config.project,
                    "user": config.user,
                },
            )

        url = current.url.rstrip("/")
        target = {
            "url": url,
            "connect_url": current.connect_url or url,
            "endpoint_map": dict(current.endpoint_map),
        }
        if on_url_resolved is not None:
            on_url_resolved(url)

        if readiness_timeout is None:
            if not self.runtime.is_ready(current):
                raise HostError(
                    "runtime_not_running",
                    recovery,
                    {
                        "data_volume": config.data_volume,
                        "project": config.project,
                        "user": config.user,
                    },
                )
            if not self._project_exists(current, config.project, config.user):
                if ensure_project:
                    deadline = time.monotonic() + _READINESS_REQUEST_TIMEOUT
                    self._ensure_project(current, config, deadline=deadline)
                    return target
                raise HostError(
                    "unknown_project",
                    (
                        f"Project {config.project!r} does not exist; run localcloud start "
                        f"--data-volume {config.data_volume} --project-id {config.project}."
                    ),
                    {
                        "data_volume": config.data_volume,
                        "project": config.project,
                    },
                )
            return target

        deadline = time.monotonic() + readiness_timeout
        last_error: HostError | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                details: dict[str, Any] = {
                    "data_volume": config.data_volume,
                    "project": config.project,
                    "url": url,
                    "timeout_seconds": readiness_timeout,
                    "phase": "target",
                }
                if last_error is not None:
                    details["last_error"] = last_error.to_dict()
                raise HostError(
                    "runtime_readiness_timeout",
                    "LocalCloud did not become operational before the connection deadline",
                    details,
                )

            if self.runtime.is_ready(current, timeout=min(3.0, remaining)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    continue
                try:
                    project_exists = self._project_exists(
                        current,
                        config.project,
                        config.user,
                        timeout=min(_READINESS_REQUEST_TIMEOUT, remaining),
                    )
                except HostError as error:
                    cause = error.__cause__
                    if (
                        not isinstance(cause, HostError)
                        or not is_retryable_java_error(cause)
                    ):
                        raise
                    last_error = error
                else:
                    if not project_exists:
                        if ensure_project:
                            self._ensure_project(current, config, deadline=deadline)
                            return target
                        raise HostError(
                            "unknown_project",
                            (
                                f"Project {config.project!r} does not exist; "
                                "run localcloud start "
                                f"--data-volume {config.data_volume} "
                                f"--project-id {config.project}."
                            ),
                            {
                                "data_volume": config.data_volume,
                                "project": config.project,
                            },
                        )
                    return target

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(_READINESS_POLL_INTERVAL, remaining))


    def identity_env(
        self,
        config: LocalCloudConfig,
        *,
        account: str | None = None,
        observer: Any | None = None,
        timeout: float = _IDENTITY_RELAY_TIMEOUT,
    ) -> dict[str, Any]:
        """Start a host identity relay (`lc env --identity`) and return its environment.

        Creates a guarded LocalCloud identity session, starts its relay from the running
        LocalCloud image with the metadata port published on 127.0.0.1, waits for the relay's
        handshake and for the host port to answer, and returns the variables that point
        Application Default Credentials at it: the session's typed SDK profile with its endpoint
        variables moved to the published port. The session's capability goes only to the relay
        container: it is not returned, printed, logged or stored. Re-running replaces this
        project and account's relay, keeping its host port when it is free.
        """
        from .endpoints import ambient_adc_warnings, identity_environment

        with data_volume_lock(self.paths, config.data_volume):
            current = self._resolve_runtime(config)
            target = self.target(config)
            if current is None or current.state != "running":
                current = self._resolve_runtime(config, require=True)
            assert current is not None
            account_key = identity_account_key(account)
            client = JavaMcpClient(target["url"], project=config.project, user=config.user)

            replaced: list[str] = []
            preferred_port: int | None = None
            for relay in self.runtime.identity_relays(
                config.data_volume, project=config.project, account_key=account_key
            ):
                preferred_port = preferred_port or self.runtime.identity_relay_host_port(relay)
                replaced.extend(self._end_identity_relay(relay, client, failures=[]))

            session = client.create_identity_session(account)
            capability = session.pop("capability", None)
            session_id = str(session.get("id") or "")
            if not isinstance(capability, str) or not capability or not session_id:
                raise HostError(
                    "identity_session_failed",
                    "LocalCloud did not return an identity session capability",
                    {"project": config.project},
                )
            relay: dict[str, Any] | None = None
            try:
                profile = session.get("profile")
                # Validates the profile before anything starts; the port is remapped once known.
                _, endpoint_variables = identity_environment(profile, 1, {})
                if observer is not None and hasattr(observer, "debug"):
                    observer.debug(
                        f"Starting identity relay for session {session_id} "
                        f"({session.get('serviceAccount')})"
                    )
                relay = self.runtime.start_identity_relay(
                    current,
                    session_id=session_id,
                    capability=capability,
                    project=config.project,
                    account_key=account_key,
                    relay_profile=session.get("relay")
                    if isinstance(session.get("relay"), dict)
                    else None,
                    preferred_host_port=preferred_port,
                    endpoint_variables=endpoint_variables,
                )
                capability = None
            except BaseException:
                capability = None
                self._discard_identity_session(config, account_key, client, session_id, relay)
                raise
        # The relay can take the whole timeout to become ready, so the wait runs without the
        # data-volume lock: start, stop, restart, reset and `--stop` stay usable meanwhile.
        try:
            session = self._await_identity_relay(
                client, session_id, relay, config.project, timeout=timeout
            )
            environment, endpoint_variables = identity_environment(
                profile, int(relay["host_port"])
            )
        except BaseException:
            self._discard_identity_session(config, account_key, client, session_id, relay)
            raise
        return {
            "status": "started",
            "data_volume": config.data_volume,
            "project": config.project,
            "session": {
                "id": session_id,
                "service_account": session.get("serviceAccount"),
                "state": session.get("state"),
                "expires_at": session.get("expiresAt"),
                "issuer": session.get("issuer"),
            },
            "relay": relay,
            "environment": environment,
            "endpoint_variables": endpoint_variables,
            "replaced_sessions": replaced,
            "warnings": ambient_adc_warnings(),
        }

    def stop_identity(
        self,
        config: LocalCloudConfig,
        *,
        account: str | None = None,
    ) -> dict[str, Any]:
        """Remove identity relays (`lc env --identity --stop`) and end their sessions.

        Without `account` every relay of the selected data volume and project is removed. A
        session whose LocalCloud is not running ends at its expiry. The status is "partial"
        when a relay could not be removed: it may still be running.
        """
        with data_volume_lock(self.paths, config.data_volume):
            current = self._resolve_runtime(config)
            relays = self.runtime.identity_relays(
                config.data_volume,
                project=config.project,
                account_key=identity_account_key(account) if account else None,
            )
            client = (
                JavaMcpClient(current.url, project=config.project, user=config.user)
                if current is not None and current.state == "running" and current.url
                else None
            )
            failures: list[dict[str, Any]] = []
            ended: list[str] = []
            removed: list[str] = []
            unset: list[str] = []
            for relay in relays:
                name = getattr(relay, "name", None) or getattr(relay, "id", "")
                ended.extend(self._end_identity_relay(relay, client, failures=failures))
                if not any(failure.get("container") == name for failure in failures):
                    removed.append(str(name))
                    for variable in identity_relay_variables(relay):
                        if variable not in unset:
                            unset.append(variable)
        return {
            "status": (
                "not_running"
                if not relays
                else "stopped"
                if len(removed) == len(relays)
                else "partial"
            ),
            "data_volume": config.data_volume,
            "project": config.project,
            "relays_removed": removed,
            "sessions_ended": ended,
            "unset_variables": unset,
            "failures": failures,
        }

    def _end_identity_relay(
        self,
        relay: Any,
        client: JavaMcpClient | None,
        *,
        failures: list[dict[str, Any]],
    ) -> list[str]:
        labels = dict(getattr(relay, "labels", None) or {})
        session_id = labels.get(IDENTITY_SESSION_LABEL)
        name = getattr(relay, "name", None) or getattr(relay, "id", "")
        try:
            self.runtime.remove_identity_relay(relay)
        except HostError as error:
            failures.append({"container": name, "cause": error.message})
            return []
        if not session_id:
            return []
        if client is None:
            failures.append(
                {
                    "session": session_id,
                    "cause": "LocalCloud is not running; the session ends when it expires",
                }
            )
            return []
        try:
            client.delete_identity_session(session_id)
        except HostError as error:
            failures.append({"session": session_id, "cause": error.message})
            return []
        return [session_id]

    def _discard_identity_session(
        self,
        config: LocalCloudConfig,
        account_key: str,
        client: JavaMcpClient,
        session_id: str,
        relay: dict[str, Any] | None,
    ) -> None:
        """Undo a failed `identity_env`: remove the relay it started and end its session."""
        if relay is not None:
            for container in self.runtime.identity_relays(
                config.data_volume,
                project=config.project,
                account_key=account_key,
            ):
                # Another `lc env --identity` may have replaced this relay meanwhile; only
                # the relay of the session this call created is its own to remove.
                labels = dict(getattr(container, "labels", None) or {})
                if labels.get(IDENTITY_SESSION_LABEL) != session_id:
                    continue
                try:
                    self.runtime.remove_identity_relay(container)
                except HostError:
                    pass
        try:
            client.delete_identity_session(
                session_id, timeout=_IDENTITY_CLEANUP_TIMEOUT
            )
        except HostError:
            pass

    def _await_identity_relay(
        self,
        client: JavaMcpClient,
        session_id: str,
        relay: dict[str, Any],
        project: str,
        *,
        timeout: float,
    ) -> dict[str, Any]:
        """Wait until the relay's handshake activated the session and its host port answers."""
        import httpx

        deadline = time.monotonic() + timeout
        session: dict[str, Any] = {}
        metadata = (
            f"http://127.0.0.1:{relay['host_port']}"
            "/computeMetadata/v1/project/project-id"
        )
        last_problem = "the relay has not completed its readiness handshake"
        while time.monotonic() < deadline:
            state, logs = self.runtime.identity_relay_state(relay["container"])
            if state not in {"running", "created", "restarting"}:
                raise HostError(
                    "identity_relay_failed",
                    f"The identity relay is {state} before it became ready",
                    {"container": relay["container"], "logs": redacted_log_tail(logs)},
                )
            try:
                # Each request stays inside the wait's own budget.
                session = client.identity_session(
                    session_id,
                    timeout=min(_READINESS_REQUEST_TIMEOUT, max(0.1, deadline - time.monotonic())),
                )
            except HostError as error:
                if not is_retryable_java_error(error):
                    raise
                # A gateway that is slow or restarting is waited out like the relay.
                last_problem = f"LocalCloud did not answer ({error.message})"
                time.sleep(_IDENTITY_POLL_INTERVAL)
                continue
            if session.get("state") == "REVOKED":
                raise HostError(
                    "identity_session_failed",
                    "The identity session was revoked while its relay started",
                    {"session": session_id},
                )
            if session.get("state") == "ACTIVE":
                try:
                    # The relay is on this machine's loopback: never through HTTP(S)_PROXY.
                    answer = httpx.get(
                        metadata,
                        headers={"Metadata-Flavor": "Google"},
                        timeout=min(_READINESS_REQUEST_TIMEOUT, max(0.1, deadline - time.monotonic())),
                        trust_env=False,
                    )
                    if answer.status_code == 200 and answer.text.strip() == project:
                        return session
                    last_problem = f"the host port answered HTTP {answer.status_code}"
                except httpx.HTTPError as error:
                    last_problem = f"the host port is not reachable yet ({error})"
            time.sleep(_IDENTITY_POLL_INTERVAL)
        _, logs = self.runtime.identity_relay_state(relay["container"])
        raise HostError(
            "identity_relay_timeout",
            f"The identity relay did not become ready within {int(timeout)}s: {last_problem}",
            {
                "container": relay["container"],
                "host_port": relay["host_port"],
                "logs": redacted_log_tail(logs),
            },
        )

    def setup_report(self) -> tuple[Any, list[Any]]:
        """The Docker host and the setup findings for it (host_checks)."""
        from .host_checks import inspect

        # The runtime already holds the Docker connection; never open another.
        return inspect(getattr(self.runtime, "client", None), connect=False)

    def doctor(self, setup: tuple[Any, list[Any]] | None = None) -> dict[str, Any]:
        from .host_checks import host_version

        result = self.runtime.doctor()
        host, findings = setup if setup is not None else self.setup_report()
        version = host_version(host, client=getattr(self.runtime, "client", None))
        result["docker_host"] = replace(host, version=version).summary()
        result["setup_findings"] = [finding.to_dict() for finding in findings]
        active_status, active_diagnostics = self._active_runtime_info()
        result["active_runtime"] = active_status
        result["active_runtime_diagnostics"] = active_diagnostics
        legacy_host_state, legacy_locks = self._legacy_host_state()
        result["legacy_host_state"] = legacy_host_state
        result["cli_version"] = __version__
        if "docker_command_path" not in result or result["docker_command_path"] is None:
            docker_cmd = shutil.which("docker")
            result["docker_command_path"] = docker_cmd
            result["docker_path"] = docker_cmd
            result["docker_command"] = docker_cmd
        result["legacy_locks"] = legacy_locks
        local_config: LocalCloudConfig | None
        try:
            local_config = load_config(directory=Path.cwd(), paths=self.paths)
        except (HostError, Exception):
            local_config = None
        # The image `start` would use (host.image, LOCALCLOUD_IMAGE, or the
        # active runtime's), not only the built-in default.
        image = local_config.image if local_config is not None else DEFAULT_IMAGE
        image_details = self.runtime.image_details(image)
        result["default_image"] = f"{image} {image_details['formatted']}"
        result["image_details"] = image_details
        # Port availability diagnostics.
        port_diag = (
            self.runtime.port_diagnostics(config=local_config)
            if local_config is not None
            else self.runtime.port_diagnostics()
        )
        result["port_availability"] = port_diag
        warnings = [result.get("warning", "")]
        if active_diagnostics:
            warnings.append(
                "Active runtime state is malformed and was ignored; start a runtime to replace it."
            )
        if active_status is not None and active_status["state"] != "current":
            warnings.append(
                f"Last active container info is stale at {self.paths.active_runtime}"
                + _stale_runtime_hint(active_status)
            )
        if legacy_host_state or legacy_locks:
            warnings.append(
                "Legacy host state and locks are present; run 'localcloud cleanup' (or 'lc cleanup') to remove them."
            )
        owners = describe_port_owners(port_diag.get("occupied_ports", ()))
        in_use = f" (in use: {owners})" if owners else ""
        if port_diag["status"] == "conflict" and port_diag.get("configured_range"):
            start, end = port_diag["configured_range"]
            warnings.append(
                f"The configured port range {start}-{end} has no free block for "
                "LocalCloud's ports; widen host.port_range or free ports in it."
            )
        elif port_diag["status"] == "conflict":
            canonical = port_diag["canonical_ports"]
            warnings.append(
                f"Canonical LocalCloud ports are unavailable{in_use} and no alternative port range was found; "
                f"free ports in the range {min(canonical)}-{max(canonical)} "
                "or one of the fallback ranges before starting."
            )
        elif port_diag["status"] == "conflict_with_alternative":
            alt = port_diag["alternative_range"]
            warnings.append(
                f"Canonical LocalCloud ports are unavailable{in_use}; an alternative range "
                f"{alt[0]}-{alt[-1]} will be used when starting."
            )
        dc_diag = _inspect_data_central_config(
            local_config.config_path if local_config is not None else None
        )
        if dc_diag is not None:
            result["data_central"] = dc_diag
            warnings.extend(dc_diag.get("warnings", ()))
        warning = " ".join(item for item in warnings if item).strip()
        if warning:
            result["warning"] = warning
        return result

    def _active_runtime_info(
        self,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        active_diagnostics: list[dict[str, Any]] = []
        active = load_active_runtime(self.paths, active_diagnostics)
        active_status: dict[str, Any] | None = None
        if active is not None:
            try:
                selected = load_config(
                    directory=self.paths.home,
                    data_volume=active.data_volume,
                    paths=self.paths,
                )
                current = self.runtime.resolve(
                    selected, preferred_container_id=active.container_id
                )
                active_status = {
                    "data_volume": active.data_volume,
                    "configured_image": active.image,
                    "container_id": active.container_id,
                    "state": "current"
                    if current is not None
                    and current.container_id == active.container_id
                    else "stale",
                    "resolved_container_id": current.container_id
                    if current is not None
                    else None,
                }
            except HostError as error:
                active_status = {
                    "data_volume": active.data_volume,
                    "configured_image": active.image,
                    "container_id": active.container_id,
                    "state": "invalid",
                    "error": error.to_dict(),
                }
        return active_status, active_diagnostics

    def _legacy_host_state(self) -> tuple[list[str], list[str]]:
        legacy_host_files = [
            name
            for name in LEGACY_HOST_FILES
            if (self.paths.home / name).exists()
        ]
        legacy_locks: list[str] = []
        if self.paths.locks.is_dir():
            legacy_locks = sorted(
                path.name
                for path in self.paths.locks.iterdir()
                if path.is_file() and LEGACY_LOCK_PATTERN.fullmatch(path.name)
            )
        return legacy_host_files, legacy_locks

    def cleanup(
        self,
        *,
        confirm: bool | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        is_dry_run = not confirm if confirm is not None else dry_run
        docker_report = self.runtime.doctor()
        invalid_ownership = docker_report.get("invalid_ownership", [])
        orphaned_children = docker_report.get("orphaned_children", [])
        active_status, active_diagnostics = self._active_runtime_info()
        active_stale = bool(active_diagnostics) or (
            active_status is not None and active_status["state"] != "current"
        )
        legacy_host_state, legacy_locks = self._legacy_host_state()
        result: dict[str, Any] = {
            "status": "ok",
            "dry_run": is_dry_run,
            "docker_resources": invalid_ownership,
            "orphaned_children": orphaned_children,
            "active_runtime_stale": active_stale,
            "legacy_host_state": legacy_host_state,
            "legacy_locks": legacy_locks,
            "failures": [],
        }
        if is_dry_run:
            return result
        docker_cleanup = self.runtime.cleanup_resources(invalid_ownership)
        result["docker_resources"] = docker_cleanup["removed"]
        result["failures"].extend(docker_cleanup["failures"])
        if orphaned_children:
            orphan_cleanup = self.runtime.remove_orphaned_children(orphaned_children)
            result["orphaned_children"] = orphan_cleanup["removed"]
            result["failures"].extend(orphan_cleanup["failures"])
        if active_stale:
            stale_volume = (
                active_status.get("data_volume")
                if active_status and not active_diagnostics
                else None
            )
            clear_active_runtime(self.paths, data_volume=stale_volume)
        cleared = clear_legacy_host_state(self.paths)
        result["legacy_host_state"] = cleared["files"]
        result["legacy_locks"] = cleared["locks"]
        if result["failures"]:
            result["status"] = "partial"
        return result

    def _ensure_running(self, config: LocalCloudConfig) -> RuntimeRecord:
        current = self.runtime.resolve(
            config, preferred_container_id=self._preferred_container_id(config)
        )
        if current is None:
            return self.runtime.create(config)
        if self._requires_managed_replacement(current, config):
            return self._replace(current, config)
        if current.state != "running":
            return self.runtime.start(config, current)
        if not self.runtime.is_ready(current):
            return self._recover_unready(config, current)
        return current

    def _emit_runtime_logs(
        self,
        observer: Any | None,
        config: LocalCloudConfig,
        environment: RuntimeRecord,
    ) -> bool:
        """Hand the runtime's new log lines to the observer; False if it had none."""
        if observer is None or not hasattr(observer, "runtime_logs"):
            return False
        # Continues the readiness wait's log cursor, so every line reaches
        # the terminal and startup-error telemetry exactly once.
        try:
            logs = self.runtime.follow_logs(config, environment)
        except Exception:
            return False
        if logs:
            observer.runtime_logs(logs)
        return bool(logs)

    def _follows_running_runtime(
        self, config: LocalCloudConfig, environment: RuntimeRecord
    ) -> bool | None:
        """Whether the followed container is still the running runtime; None
        when Docker cannot say."""
        try:
            current = self.runtime.resolve(
                config, preferred_container_id=environment.container_id
            )
        except Exception:
            return None
        return (
            current is not None
            and current.container_id == environment.container_id
            and current.state == "running"
        )

    def _require_followed_runtime(
        self, config: LocalCloudConfig, environment: RuntimeRecord
    ) -> None:
        # Tailing holds no lock, so another command may have stopped, replaced
        # or removed the runtime: say that, not that its API stopped answering.
        if self._follows_running_runtime(config, environment) is False:
            raise HostError(
                "runtime_not_running",
                "LocalCloud stopped while its logs were being followed; run "
                "'localcloud start' to start it again.",
                {
                    "data_volume": config.data_volume,
                    "project": config.project,
                    "user": config.user,
                },
            )

    @staticmethod
    def _tails_logs(observer: Any | None, tail: float | None) -> bool:
        """Whether `_tail_runtime_logs` follows the logs at all."""
        return (
            observer is not None
            and hasattr(observer, "runtime_logs")
            and (tail is None or tail != 0)
        )

    def _tail_runtime_logs(
        self,
        observer: Any | None,
        config: LocalCloudConfig,
        environment: RuntimeRecord,
        *,
        tail: float | None = 0.0,
        start_time: float | None = None,
    ) -> None:
        if not self._tails_logs(observer, tail):
            return
        if tail is None or tail < 0:
            try:
                while True:
                    # Tailing holds no lock, so another command may stop,
                    # replace or remove this container: a quiet poll checks
                    # that there is still a running runtime to follow.
                    if not self._emit_runtime_logs(
                        observer, config, environment
                    ) and not self._follows_running_runtime(config, environment):
                        break
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
            return
        effective_start = start_time if start_time is not None else time.monotonic()
        while True:
            self._emit_runtime_logs(observer, config, environment)
            elapsed = time.monotonic() - effective_start
            remaining = tail - elapsed
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))
        self._emit_runtime_logs(observer, config, environment)

    def _runtime_logs(
        self, config: LocalCloudConfig, environment: RuntimeRecord, *, tail: int = 20
    ) -> str:
        try:
            return self.runtime.logs(config, environment, tail=tail)
        except Exception:
            return ""

    def _recover_unready(
        self,
        config: LocalCloudConfig,
        current: RuntimeRecord,
        *,
        readiness_deadline: float | None = None,
        observer: Any | None = None,
    ) -> RuntimeRecord:
        _validate_unready_recovery(current, config)
        return self.runtime.restart(
            config,
            current,
            readiness_deadline=readiness_deadline,
            observer=observer,
        )

    def console_enabled(self, url: str) -> bool | None:
        """Whether the runtime at `url` serves the Console; None when its image
        predates headless mode (it always serves it) or /health is unreadable."""
        state = self._console_state(url)
        return {"on": True, "off": False}.get(state)

    def _console_state(self, url: str) -> _ConsoleState:
        """What /health at `url` says about the Console: "predates" when the
        image reports nothing (it always serves it)."""
        health = self.runtime.health(url)
        if health is None:
            return "unreadable"
        console = health.get("console")
        enabled = console.get("enabled") if isinstance(console, dict) else None
        if not isinstance(enabled, bool):
            return "predates"
        return "on" if enabled else "off"

    def _console_row(
        self, environment: RuntimeRecord, state: _ConsoleState | None = None
    ) -> str:
        """The Console row of a runtime started without the Console. `state`
        is what /health said when the caller already read it."""
        if environment.state != "running" or environment.url is None:
            return "disabled"
        if state is None:
            state = self._console_state(environment.url)
        return {
            "on": "served",
            "off": "disabled",
            "predates": "served (the image predates headless mode)",
            "unreadable": "unknown (/health did not answer)",
        }[state]

    def _resolve_with_console_settings(
        self, config: LocalCloudConfig
    ) -> tuple[RuntimeRecord | None, LocalCloudConfig]:
        """Resolve the runtime and inherit its Console preference."""
        current = self._resolve_runtime(config)
        return current, _inherit_console(current, config)

    def _service_warning(self, environment: RuntimeRecord) -> str | None:
        """Name the services that failed for good, with the runtime's reason
        and remedy. The runtime itself runs and serves the others, so this is
        a warning, not a failure."""
        failures = getattr(self.runtime, "service_failures", None)
        if environment.url is None or not callable(failures):
            return None
        try:
            failed = failures(environment.url)
        except Exception:
            return None
        return self._join_warnings(
            *(_service_failure_warning(service) for service in failed)
        )

    def _record_runtime_whose_services_lag(
        self, error: HostError, config: LocalCloudConfig
    ) -> None:
        """A runtime whose services were not ready in time is up and serving
        the gateway: record it before the error is raised, so status, logs
        and stop find it."""
        if error.code != "services_not_ready":
            return
        try:
            current = self._resolve_runtime(config)
        except Exception:
            return
        if current is not None and current.state == "running":
            self._record_active(current, config)

    def _service_states(self, environment: RuntimeRecord) -> list[dict[str, Any]] | None:
        """Each service's state and source as the runtime reports them, or None
        when it cannot say (for example a runtime double without the call)."""
        fn = getattr(self.runtime, "service_states", None)
        if not callable(fn):
            return None
        try:
            return fn(environment)
        except Exception:
            return None

    def _companion_warning(self, config: LocalCloudConfig) -> str | None:
        """Warn when the runtime's Cloud SQL MySQL companion cannot start."""
        fn = getattr(self.runtime, "companion_warnings", None)
        if not callable(fn):
            return None
        try:
            return self._join_warnings(*fn(config))
        except Exception:
            return None

    @staticmethod
    def _join_warnings(*warnings: str | None) -> str | None:
        return " ".join(filter(None, warnings)) or None

    def _check_console(
        self, environment: RuntimeRecord, config: LocalCloudConfig
    ) -> tuple[str | None, _ConsoleState | None]:
        """Confirm the runtime serves the Console as asked.

        Returns a warning when the image predates headless mode or /health does
        not say, with the Console state /health reported (None when it was not
        consulted) so the caller does not read it again. Fails when a runtime
        started with the Console off serves it anyway, and when --ui/--no-ui
        asks for a mode that a container lc did not create (and so cannot
        reconfigure) does not run in."""
        if environment.url is None:
            return None, None
        managed = environment.ownership.get("container") == "managed"
        if managed and config.console is not False:
            return None, None
        if not managed and config.console_source != "flag":
            return None, None
        state = self._console_state(environment.url)
        image = environment.actual_image or config.image
        if state == "unreadable":
            return (
                "Could not confirm the Console setting: "
                f"{environment.url}/health did not answer."
            ), state
        if state == "predates":
            if config.console is not False:
                return None, state
            return (
                f"Image {image} predates headless mode, so it still serves the "
                "Console; use a newer image to run without it."
            ), state
        if not managed and (state == "on") != config.console:
            flag = "--ui" if config.console else "--no-ui"
            raise HostError(
                "console_mode_unmanaged",
                f"{flag} cannot change this LocalCloud container: lc did not "
                "create it, so it keeps the Console setting it was started "
                f"with ({'off' if state == 'off' else 'on'}). Recreate it with "
                f"LOCALCLOUD_CONSOLE={'true' if config.console else 'false'}, "
                f"or remove it and run lc start {flag}.",
                {
                    "data_volume": config.data_volume,
                    "container_id": environment.container_id,
                    "ownership": environment.ownership,
                    "image": image,
                },
            )
        if state == "on" and config.console is False:
            raise HostError(
                "console_not_disabled",
                "LocalCloud still serves the Console although it was started "
                "without it (LOCALCLOUD_CONSOLE=false); check the image",
                {
                    "data_volume": config.data_volume,
                    "container_id": environment.container_id,
                    "image": environment.actual_image or config.image,
                },
            )
        return None, state

    @staticmethod
    def _requires_managed_replacement(
        current: RuntimeRecord, config: LocalCloudConfig
    ) -> bool:
        return (
            current.ownership["container"] == "managed"
            and (
                current.config_hash != config.config_hash
                or current.legacy_seed_mount
                or current.ownership.get("network") == "missing"
            )
        )

    def _manual_purge_steps(
        self, config: LocalCloudConfig, current: RuntimeRecord | None
    ) -> tuple[str, ...]:
        """Steps a user runs by hand to recreate all data on a volume.

        `reset --all-projects` used to shell out `docker volume rm`; deleting a
        data volume is now always the user's explicit action, so the command
        prints these instead of executing anything."""
        steps: list[str] = []
        removal: tuple[str, ...] = (
            shlex.join(["docker", "volume", "rm", "-f", config.data_volume]),
        )
        if current is not None:
            steps.append(
                shlex.join(
                    ["localcloud", "stop", "--data-volume", config.data_volume]
                )
            )
            if not (
                current.state == "running"
                and current.data == "ephemeral"
                and current.origin == "managed"
            ):
                # `stop` keeps this container, and Docker will not delete a
                # volume that a container, running or not, still mounts: list
                # what remove() runs, minus the stop already given above.
                stopped = self._preview_stop(
                    current.name or current.container_id or config.container_name
                )
                removal = tuple(
                    command
                    for command in self.runtime.preview_remove_commands(
                        config, current, remove_volume=True, remove_network=False
                    )
                    if command not in stopped
                )
        steps.append("# deletes ALL projects and data on this volume:")
        steps.extend(removal)
        steps.append(
            shlex.join(
                [
                    "localcloud",
                    "start",
                    "--data-volume",
                    config.data_volume,
                    "--project-id",
                    config.project,
                    "--user",
                    config.user,
                    *(["--local-only"] if config.local_only else []),
                ]
            )
        )
        return tuple(steps)
    def _replace(
        self,
        current: RuntimeRecord,
        config: LocalCloudConfig,
        *,
        pull: bool = False,
        readiness_timeout: float | None = None,
        observer: Any | None = None,
        prepared_image: tuple[Any, bool] | None = None,
        run_plan: DockerRunPlan | None = None,
        confirm_child_removal: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> RuntimeRecord:
        _validate_replacement(current, config)
        # Never discard a volume that currently holds persistent data as a side
        # effect of an implicit reconfigure (a `start`/`restart` after a config
        # change): `remove()` runs before `create()` can prove the new
        # container will actually come up, so a target that changes `data`
        # away from "persistent" must not be treated as license to delete data
        # that already exists. Deleting on-disk data is reserved for an
        # explicit purge/reset; here we key only off whether the *existing*
        # volume was ever persistent, not the new target setting.
        preserve_volume = (
            current.data == "persistent"
            or current.ownership["data_volume"] == "attached"
        )
        # A managed network never varies by config beyond its name (it's
        # always `docker network create --driver bridge <name>`), so there's
        # no need to tear it down and recreate it on every reconfigure -
        # only when the target network name actually changes.
        preserve_network = (
            current.network_name == config.network_name
            and current.ownership.get("network") == "managed"
        )
        remove_network = (
            not preserve_network
            and current.ownership.get("network") == "managed"
        )
        # A runtime that moves to another network keeps its children and their
        # volumes: they join the new network instead of being removed.
        relocate = self._relocates_children(current, config, preserve_volume)
        unmovable: list[dict[str, Any]] = []
        if relocate:
            _movable, unmovable = self.runtime.plan_child_relocation(config, current)
            _confirm_child_removal(unmovable, confirm_child_removal, config)
        prepared_image = (
            prepared_image
            if prepared_image is not None
            else self.runtime.preflight_create(
                config,
                current,
                pull=pull,
                observer=observer,
            )
        )
        _, was_pulled = prepared_image
        # Before anything is removed: a config file Docker cannot see would
        # leave the replacement running with default settings.
        verify = getattr(self.runtime, "verify_config_mounts", None)
        if callable(verify):
            verify(config, prepared_image[0])
        if (
            was_pulled
            and observer is not None
            and hasattr(observer, "starting")
        ):
            observer.starting(config)
        if unmovable:
            self.runtime.remove_unmovable_children(
                current, [item["container"] for item in unmovable]
            )
        self.runtime.remove(
            config,
            current,
            remove_volume=not preserve_volume,
            remove_network=remove_network and not relocate,
            observer=observer,
        )
        if relocate:
            self.runtime.relocate_children(config, current, observer=observer)
        if not preserve_volume:
            self._forget_volume_image(config.data_volume)
        # The graceful stop inside remove() can take up to its timeout, so the
        # new container's readiness budget starts only once it is gone.
        readiness_deadline = (
            None
            if readiness_timeout is None
            else time.monotonic() + readiness_timeout
        )
        try:
            environment = self.runtime.create(
                config,
                readiness_deadline=readiness_deadline,
                observer=observer,
                prepared_image=prepared_image,
                run_plan=run_plan,
            )
        except Exception as error:
            if isinstance(error, HostError):
                error.details["previous_runtime_removed"] = True
                error.details["data_volume_removed"] = not preserve_volume
                self._restore_previous_runtime(
                    error,
                    current,
                    config,
                    new_image=prepared_image[0],
                    preserve_volume=preserve_volume,
                    observer=observer,
                )
            raise
        self._emit_runtime_logs(observer, config, environment)
        return environment

    def _restore_previous_runtime(
        self,
        error: HostError,
        previous: RuntimeRecord,
        config: LocalCloudConfig,
        *,
        new_image: Any,
        preserve_volume: bool,
        observer: Any | None,
    ) -> None:
        """Bring the runtime back on its old image when only the image changed.

        A moved image tag can make a restart replace the runtime with an engine
        that refuses the existing data. The data volume is kept, so the old
        image still runs it. Any other change (settings, ports) has no previous
        configuration to restore, and the failure is reported as it was.
        Compare settings using the previous image to detect image-only changes."""
        restore = getattr(self.runtime, "restore_previous_runtime", None)
        new_image_id = getattr(new_image, "id", None)
        previous_config = _with_previous_image(previous, config)
        if (
            # The new image started and is running; only its services lag.
            error.code == "services_not_ready"
            or not callable(restore)
            or not preserve_volume
            or self._requires_managed_replacement(previous, previous_config)
            or not previous.image_id
            or previous.image_id == new_image_id
        ):
            return
        try:
            restored = restore(previous_config, previous, observer=observer)
        except Exception as restore_error:  # noqa: BLE001
            error.details["rollback_error"] = str(restore_error)
            return
        # The runtime that was removed is back, so the details must not say
        # that no runtime exists.
        error.details["previous_runtime_removed"] = False
        error.details["previous_runtime_restored"] = True
        error.details["rolled_back_to_image"] = restored.image_id or previous.image_id
        error.message = (
            f"{error.message}. The previous runtime was restored on its "
            f"previous image ({_short_image_id(previous.image_id)}); the "
            "image the restart selected could not start."
        )

    @staticmethod
    def _project_exists(
        environment: RuntimeRecord,
        project: str,
        user: str,
        *,
        timeout: float = 60.0,
    ) -> bool:
        try:
            return JavaMcpClient(
                _runtime_url(environment),
                project,
                user,
                timeout=timeout,
            ).project_exists()
        except Exception as error:
            raise HostError(
                "project_lookup_failed",
                "LocalCloud project catalog could not be read",
                {
                    "data_volume": environment.data_volume,
                    "project": project,
                    "cause": str(error),
                },
            ) from error

    @staticmethod
    def _error_details(error: Exception) -> dict[str, Any]:
        if isinstance(error, HostError):
            return error.to_dict()
        return {
            "type": type(error).__name__,
            "message": str(error),
        }

    def _remaining_readiness(
        self,
        deadline: float,
        config: LocalCloudConfig,
        environment: RuntimeRecord | None,
        phase: str,
        last_error: Exception | None = None,
    ) -> float:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            return remaining
        details: dict[str, Any] = {
            "data_volume": config.data_volume,
            "container_id": (
                environment.container_id
                if environment is not None
                else None
            ),
            "project": config.project,
            "timeout_seconds": _START_READINESS_TIMEOUT,
            "phase": phase,
        }
        if last_error is not None:
            details["last_error"] = self._error_details(last_error)
        raise HostError(
            "runtime_readiness_timeout",
            "LocalCloud did not become operational before the readiness deadline",
            details,
        )

    def _readiness_client(
        self,
        environment: RuntimeRecord,
        project: str,
        user: str,
        *,
        deadline: float,
        config: LocalCloudConfig,
        phase: str,
        last_error: Exception | None = None,
    ) -> JavaMcpClient:
        remaining = self._remaining_readiness(
            deadline,
            config,
            environment,
            phase,
            last_error,
        )
        return JavaMcpClient(
            _runtime_url(environment),
            project,
            user,
            timeout=min(_READINESS_REQUEST_TIMEOUT, remaining),
        )

    def _wait_for_readiness_retry(
        self,
        deadline: float,
        config: LocalCloudConfig,
        environment: RuntimeRecord,
        phase: str,
        last_error: Exception,
    ) -> None:
        remaining = self._remaining_readiness(
            deadline,
            config,
            environment,
            phase,
            last_error,
        )
        time.sleep(min(_READINESS_POLL_INTERVAL, remaining))

    def _ensure_project(
        self,
        environment: RuntimeRecord,
        config: LocalCloudConfig,
        *,
        deadline: float,
    ) -> bool:
        project = config.project
        user = config.user
        last_error: Exception | None = None
        while True:
            client = self._readiness_client(
                environment,
                project,
                user,
                deadline=deadline,
                config=config,
                phase="project_catalog",
                last_error=last_error,
            )
            try:
                projects = client.list_projects()
                break
            except Exception as error:
                if not is_retryable_java_error(error):
                    raise HostError(
                        "project_create_failed",
                        "LocalCloud project could not be ensured",
                        {
                            "data_volume": environment.data_volume,
                            "project": project,
                            "cause": self._error_details(error),
                        },
                    ) from error
                last_error = error
                self._wait_for_readiness_retry(
                    deadline,
                    config,
                    environment,
                    "project_catalog",
                    error,
                )

        if any(item.get("project_id") == project for item in projects):
            return False

        creation_error: Exception | None = None
        while True:
            client = self._readiness_client(
                environment,
                project,
                user,
                deadline=deadline,
                config=config,
                phase="project_create",
                last_error=creation_error,
            )
            try:
                client.create_project()
                creation_error = None
                break
            except Exception as error:
                if not is_retryable_java_error(error):
                    raise HostError(
                        "project_create_failed",
                        "LocalCloud project could not be ensured",
                        {
                            "data_volume": environment.data_volume,
                            "project": project,
                            "cause": self._error_details(error),
                        },
                    ) from error
                creation_error = error
                if not (
                    isinstance(error, HostError)
                    and error.details.get("connect_failed")
                ):
                    # The request may have reached LocalCloud: look for the
                    # project below instead of creating it twice.
                    break
                # Nothing reached LocalCloud, so sending again is safe.
                self._wait_for_readiness_retry(
                    deadline,
                    config,
                    environment,
                    "project_create",
                    error,
                )

        last_transport_error = creation_error
        last_error: Exception | None = creation_error
        while True:
            client = self._readiness_client(
                environment,
                project,
                user,
                deadline=deadline,
                config=config,
                phase="project_visibility",
                last_error=last_error,
            )
            visibility_error: Exception = RuntimeError(
                "project was not readable after creation"
            )
            try:
                if client.project_exists():
                    return True
            except Exception as error:
                if not is_retryable_java_error(error):
                    raise HostError(
                        "project_create_failed",
                        "LocalCloud project could not be ensured",
                        {
                            "data_volume": environment.data_volume,
                            "project": project,
                            "cause": self._error_details(error),
                        },
                    ) from error
                last_transport_error = error
                visibility_error = error
            last_error = last_transport_error or visibility_error
            self._wait_for_readiness_retry(
                deadline,
                config,
                environment,
                "project_visibility",
                last_error,
            )

    def _require_project(
        self, environment: RuntimeRecord, project: str, user: str
    ) -> None:
        if self._project_exists(environment, project, user):
            return
        raise HostError(
            "unknown_project",
            (
                f"Project {project!r} does not exist; run localcloud start "
                f"--data-volume {environment.data_volume} --project-id {project}."
            ),
            {"data_volume": environment.data_volume, "project": project},
        )

    def _record_active(
        self, environment: RuntimeRecord, config: LocalCloudConfig
    ) -> str | None:
        """Record the runtime; a notice when a stale state file was replaced."""
        if environment.image_id:
            try:
                record_volume_image(
                    self.paths,
                    config.data_volume,
                    image=environment.actual_image or config.image,
                    image_id=environment.image_id,
                    version=environment.labels.get(_OCI_VERSION_LABEL),
                    revision=environment.labels.get(_OCI_REVISION_LABEL),
                )
            except (HostError, OSError):
                pass  # Only error messages read it; never fail a start over it.
        return save_active_runtime(
            self.paths,
            ActiveRuntime(
                schema_version=ACTIVE_RUNTIME_SCHEMA_VERSION,
                data_volume=config.data_volume,
                image=config.image,
                container_id=_active_container_id(environment),
                container_name=environment.name,
                network_name=environment.network_name,
            ),
        )

    def _forget_volume_image(self, data_volume: str) -> None:
        try:
            forget_volume_image(self.paths, data_volume)
        except (HostError, OSError):
            pass

    def _explain_start_failure(
        self, error: HostError, config: LocalCloudConfig
    ) -> None:
        """Name the image the data volume last ran when a different one exited.

        A LocalCloud image refuses data that a newer image wrote, and the
        container then exits while starting. The CLI cannot tell that refusal
        from another crash, but it knows which image the volume last became
        ready on: when that is not the image that just exited, the error says
        so and gives the command that starts the runtime on it again. Nothing
        is changed: the container selection and the data stay as they are."""
        diagnostics = error.details.get("diagnostics")
        if (
            error.code != "container_start_failed"
            or not isinstance(diagnostics, dict)
            or error.details.get("previous_runtime_restored")
        ):
            return
        started_id = diagnostics.get("image_id")
        volume = (
            ""
            if config.data_volume == DEFAULT_DATA_VOLUME
            else f" --data-volume {config.data_volume}"
        )
        refused = diagnostics.get("start_refused")
        try:
            last = load_volume_image(self.paths, config.data_volume)
        except Exception:  # noqa: BLE001 - an explanation must not hide the error
            last = None
        other_image = (
            last is not None and bool(started_id) and last["image_id"] != started_id
        )
        if refused == REFUSED_DATA_NEWER_THAN_IMAGE:
            # The container itself said why: no guess from the log is needed.
            error.details["start_refused"] = refused
            if other_image:
                assert last is not None
                error.details["data_last_ready_on"] = dict(last)
            use_recorded = (
                other_image
                and last is not None
                and last["image"] != diagnostics.get("image")
            )
            error.details["steps"] = [
                f"lc restart{volume} --image {last['image']}"
                if use_recorded and last is not None
                else f"lc restart{volume} --pull"
            ]
            ready_on = ""
            if other_image and last is not None:
                version = f", version {last['version']}" if last.get("version") else ""
                ready_on = (
                    f" It last became ready on {last['image']} "
                    f"({_short_image_id(last['image_id'])}{version})."
                )
            error.message = (
                "The LocalCloud image that started is older than the data on this "
                "volume: a newer image wrote it, and this one will not run it."
                f"{ready_on} Start the runtime on the newer image again; the data "
                "is left as it is"
            )
            return
        if not other_image or last is None:
            return
        error.details["data_last_ready_on"] = dict(last)
        error.details["steps"] = [
            f"lc restart{volume} --image {last['image']}"
            if last["image"] != diagnostics.get("image")
            else f"lc restart{volume} --pull"
        ]
        version = f", version {last['version']}" if last.get("version") else ""
        error.message = (
            f"{error.message}. This data volume last became ready on another image, "
            f"{last['image']} ({_short_image_id(last['image_id'])}{version}); if the "
            "log says this image does not know the data, an image newer than this "
            "one wrote it: start the runtime on that image again"
        )

    def _preferred_container_id(self, config: LocalCloudConfig) -> str | None:
        active = load_active_runtime(
            self.paths, data_volume=config.data_volume
        )
        if active is None or active.data_volume != config.data_volume:
            return None
        return active.container_id

    def _payload(
        self,
        status: str,
        environment: RuntimeRecord | None,
        config: LocalCloudConfig,
        *,
        include_sdk: bool,
        changed_fields: list[str] | None = None,
        reset_scope: str | None = None,
        logs: str | None = None,
        image_status: str | None = None,
        console_state: _ConsoleState | None = None,
    ) -> dict[str, Any]:
        states: list[dict[str, Any]] | None = None
        if environment is None:
            data_volume = config.data_volume
            origin = None
            ownership = {
                "container": "absent",
                "network": "absent",
                "data_volume": "absent",
            }
            url = None
            endpoint_map: dict[str, int] = {}
            services: str | tuple[str, ...] = "unavailable"
            data = config.data
            container = {
                "name": config.container_name,
                "id": None,
                "state": "absent",
                "health": None,
                "url": None,
                "configured_image": config.image,
                "actual_image": None,
                "image_id": None,
                "image_status": image_status or self.runtime.image_status(config.image),
            }
            network = {
                "name": config.network_name,
                "ownership": "absent",
            }
            mount = {
                "type": "volume",
                "source": config.data_volume,
                "destination": "/var/lib/localcloud",
                "mode": "rw",
                "read_write": True,
            }
            drift: dict[str, dict[str, Any]] = {}
            recorded_config_path = None
        else:
            data_volume = environment.data_volume
            origin = environment.origin
            ownership = dict(environment.ownership)
            url = environment.url
            endpoint_map = environment.endpoint_map
            states = self._service_states(environment)
            effective_services = (
                tuple(sorted(state["id"] for state in states if state["enabled"]))
                if states is not None
                else self.runtime.effective_services(environment)
            )
            services = (
                "unavailable" if effective_services is None else effective_services
            )
            data = environment.data
            container = {
                "name": environment.name,
                "id": environment.container_id,
                "state": environment.state,
                "health": environment.health,
                "url": environment.connect_url or url,
                "configured_image": environment.configured_image,
                "actual_image": environment.actual_image,
                "image_id": environment.image_id,
                "image_status": (
                    environment.image_status
                    or image_status
                    or self.runtime.image_status(environment.configured_image)
                ),
            }
            network = {
                "name": environment.network_name,
                "ownership": ownership.get("network"),
            }
            mount = dict(environment.mount)
            drift = dict(environment.drift)
            recorded_config_path = environment.config_path

        needs_unpublished_check = (
            config.services is not None
            or (
                environment is not None
                and not self.runtime.has_canonical_ports(config, environment)
            )
        )
        unpublished = (
            unpublished_services(
                states,
                config.effective_services,
                data_volume=data_volume,
                config_path=recorded_config_path,
            )
            if environment is not None and states and needs_unpublished_check
            else None
        )
        sdk_env: Any = {}
        if include_sdk and url:
            from .endpoints import environment_config

            try:
                sdk_env = environment_config(
                    {"url": url, "endpoint_map": endpoint_map},
                    config.project,
                    config.user,
                    output_format="json",
                )
            except HostError as error:
                # A service enabled beyond the published set has an endpoint
                # the host cannot reach; the runtime is up, so say that
                # instead of failing the command with an endpoint error.
                if error.code != "stale_endpoint":
                    raise
                if unpublished is None:
                    # A runtime started with --services publishes only those
                    # services' ports, while the environment also describes
                    # data a wider run created (a Cloud SQL instance, say).
                    # Without a selection the runtime publishes every port,
                    # so an endpoint outside the map is a real defect.
                    if config.services is None:
                        raise
                    port = error.details.get("canonical_port")
                    unpublished = (
                        "The SDK environment names an endpoint"
                        + (f" on port {port}" if port else "")
                        + " that this runtime does not publish, usually data"
                        " of a service outside the services this runtime was started with."
                    )
                sdk_env = {}
                unpublished += " Its SDK environment is not exported."
            if not isinstance(sdk_env, dict):
                raise HostError(
                    "invalid_environment",
                    "Java MCP JSON environment configuration must be an object",
                )
        result: dict[str, Any] = {
            "status": status,
            "data_volume": data_volume,
            "origin": origin,
            "ownership": ownership,
            "config": _public_config(
                recorded_config_path
                or (str(config.config_path) if config.config_path else None)
            ),
            "services": _public_services(services),
            "data": data,
            "container": container,
            "network": network,
            "mount": mount,
            "drift": drift,
            "sdk_env": sdk_env,
        }
        if environment is not None and states:
            result.update(
                describe_service_sources(
                    states,
                    data_volume=data_volume,
                    config_path=recorded_config_path,
                )
            )
            if unpublished:
                result["warning"] = " ".join(
                    filter(None, (result.get("warning"), unpublished))
                )
        if config.diagnostics:
            result["diagnostics"] = list(config.diagnostics)
        if include_sdk:
            result["project"] = config.project
            result["user"] = config.user
            result["mcp"] = {
                "command": "localcloud",
                "args": [
                    "mcp",
                    "--data-volume",
                    data_volume,
                    "--project-id",
                    config.project,
                    "--user",
                    config.user,
                ],
                "direct_url": f"{url}/mcp" if url else None,
                "headers": {
                    "X-LocalCloud-Project": config.project,
                    "X-LocalCloud-User": config.user,
                },
            }
        if environment is not None and _inherit_console(environment, config).console is False:
            result["console"] = self._console_row(environment, console_state)
        if changed_fields:
            result["changed_fields"] = changed_fields
        if reset_scope is not None:
            result["reset_scope"] = reset_scope
        if logs is not None:
            result["logs"] = logs
        # Port information: show active mappings for running containers,
        # or port availability diagnostics for absent/stopped containers.
        if environment is not None and environment.state == "running":
            mappings: list[dict[str, Any]] = []
            for port_spec, bindings in sorted(
                environment.published_ports.items()
            ):
                port_text, _, protocol = port_spec.partition("/")
                for host_ip, host_port in bindings:
                    if host_port is not None:
                        mappings.append({
                            "host_ip": host_ip or "0.0.0.0",
                            "host_port": host_port,
                            "container_port": port_text,
                            "protocol": protocol or "tcp",
                        })
            if config.mysql_port is not None and environment.mysql_port is not None:
                # The server publishes this from its own companion container
                # (started on demand), so its address is read, not planned.
                mysql_host_ip = self.runtime.mysql_companion_host_ip(config)
                mappings.append({
                    "host_ip": mysql_host_ip,
                    "host_port": environment.mysql_port,
                    "container_port": str(config.mysql_port),
                    "protocol": "tcp",
                    "service": "cloudsql-mysql",
                })
                if config.local_only and mysql_host_ip not in {
                    None,
                    "127.0.0.1",
                    "::1",
                }:
                    result["warning"] = (
                        f"Cloud SQL MySQL is published on {mysql_host_ip}:"
                        f"{environment.mysql_port}, not only on this machine. This "
                        "LocalCloud image does not follow --local-only for it; "
                        "update the image."
                    )
            result["port_mappings"] = mappings
        elif environment is None or environment.state != "running":
            result["port_availability"] = self.runtime.port_diagnostics(
                config=config
            )
        return result

    def _absent_payload(
        self,
        status: str,
        config: LocalCloudConfig,
        *,
        image_status: str | None = None,
    ) -> dict[str, Any]:
        return self._payload(
            status,
            None,
            config,
            include_sdk=False,
            image_status=image_status,
        )


def _debug_plan(
    observer: Any | None,
    plan: _LifecyclePlan,
    runtime: DockerRuntime,
    config: LocalCloudConfig,
) -> None:
    if observer is None or not hasattr(observer, "debug"):
        return
    if hasattr(observer, "debug_enabled") and not observer.debug_enabled:
        return
    run_plan = plan.run_plan
    if run_plan is None and plan.current is not None:
        run_plan = runtime.inspect_run_plan(config, plan.current)
    if run_plan is not None:
        observer.debug(run_plan.command())


def _confirm_child_removal(
    children: list[dict[str, Any]],
    confirm: Callable[[list[dict[str, Any]]], bool] | None,
    config: LocalCloudConfig,
) -> None:
    """Removing a child that cannot move to the new network needs the user's yes."""
    if not children:
        return
    names = ", ".join(item["container"] for item in children)
    details = {"data_volume": config.data_volume, "network": config.network_name, "children": children}
    if confirm is None:
        raise HostError(
            "child_removal_requires_confirmation",
            "Moving this runtime to Docker network "
            f"{config.network_name!r} would remove child containers that cannot move, "
            f"with their volumes: {names}. Run the command interactively to confirm, "
            "or keep the previous network name",
            details,
        )
    if not confirm(children):
        raise HostError(
            "child_removal_declined",
            "The LocalCloud runtime change was cancelled before anything was removed",
            details,
        )


def _confirm_alternative_port_mapping(
    run_plan: DockerRunPlan | None,
    confirm: Callable[[DockerRunPlan], bool] | None,
    config: LocalCloudConfig,
) -> None:
    # A configured port range is the user's own choice; only a mapping the CLI
    # picked because the canonical ports were taken needs confirming.
    if run_plan is None or config.port_range is not None:
        return
    mappings = run_plan.alternative_port_mappings()
    if not mappings:
        return
    details = {
        "mappings": [
            {
                "host_ip": host_ip,
                "host_port": host_port,
                "container_port": container_port,
                "protocol": protocol,
            }
            for host_ip, host_port, container_port, protocol
            in mappings
        ],
        "occupied_ports": list(run_plan.occupied_ports),
        "override": "--accept-dynamic-ports",
    }
    if confirm is None:
        in_use = describe_port_owners(run_plan.occupied_ports)
        raise HostError(
            "port_mapping_confirmation_required",
            "Canonical LocalCloud host ports are unavailable"
            + (f" (in use: {in_use})" if in_use else "")
            + "; confirm the proposed alternative mapping",
            details,
        )
    if not confirm(run_plan):
        raise HostError(
            "port_mapping_declined",
            "The LocalCloud runtime change was cancelled before replacing the container",
            details,
        )


def _validate_unready_recovery(
    current: RuntimeRecord,
    config: LocalCloudConfig,
) -> None:
    if current.ownership["container"] == "managed":
        return
    raise HostError(
        "attached_runtime_unhealthy",
        "The attached LocalCloud runtime is not ready; inspect it or run localcloud restart explicitly",
        {
            "data_volume": config.data_volume,
            "container_id": current.container_id,
            "url": current.url,
            "state": current.state,
        },
    )


def _validate_replacement(
    current: RuntimeRecord,
    config: LocalCloudConfig,
) -> None:
    if current.ownership["container"] != "managed":
        raise HostError(
            "ownership_forbidden",
            "Attached LocalCloud containers cannot be reconfigured",
            {
                "data_volume": config.data_volume,
                "ownership": current.ownership,
            },
        )
    if current.ownership["network"] not in {"managed", "missing"}:
        raise HostError(
            "ownership_forbidden",
            "Reconfiguration requires a managed runtime network",
            {
                "data_volume": config.data_volume,
                "ownership": current.ownership,
            },
        )


def _keep_port_range(
    current: RuntimeRecord | None, config: LocalCloudConfig
) -> LocalCloudConfig:
    """`config` with the host port range the container `current` was started
    with, when this run names none: `restart` keeps the runtime on the ports it
    runs on rather than moving it back to the canonical ports (and asking to
    confirm a mapping when they are taken). --port-range or host.port_range
    still choose another range."""
    if config.port_range is not None or current is None or not current.runtime_settings:
        return config
    recorded = current.runtime_settings.get("port_range")
    if not isinstance(recorded, str) or not recorded:
        return config
    try:
        port_range = _parse_port_range("runtime port_range", recorded)
    except HostError:
        return config
    return replace(config, port_range=port_range)


def _with_previous_image(
    previous: RuntimeRecord, config: LocalCloudConfig
) -> LocalCloudConfig:
    """Use the previous image when comparing settings for rollback."""
    if not previous.runtime_settings:
        return config
    image = previous.runtime_settings.get("image")
    if not isinstance(image, str) or not image or image == config.image:
        return config
    return replace(config, image=image)


def _inherit_console(
    current: RuntimeRecord | None, config: LocalCloudConfig
) -> LocalCloudConfig:
    """Keep a runtime started with --no-ui (or --ui) in that mode unless this
    run's flags or host.environment set it; server.console.enabled does not
    override it (see _console_inheritance_warning)."""
    if (
        current is None
        or config.console_source in {"flag", "environment"}
        or not current.runtime_settings
    ):
        return config
    recorded = current.runtime_settings.get("environment")
    value = recorded.get(CONSOLE_ENVIRONMENT) if isinstance(recorded, dict) else None
    return with_console_environment(config, value) if isinstance(value, str) else config


def _console_inheritance_warning(
    requested: LocalCloudConfig, kept: LocalCloudConfig
) -> str | None:
    """Say so when localcloud.yaml asks for a Console mode the runtime does not
    run in because an earlier --ui/--no-ui chose the other one: the CLI cannot
    tell a later config edit from a config that always said so, so the runtime
    keeps its mode and the user is told how to change it."""
    if (
        requested.console_source != "config"
        or kept.console_source != "runtime"
        or requested.console is None
        or kept.console is None
        or requested.console == kept.console
    ):
        return None
    flag = "--ui" if requested.console else "--no-ui"
    return (
        f"localcloud.yaml sets server.console.enabled: "
        f"{'true' if requested.console else 'false'}, but this runtime keeps the "
        f"Console {'off' if kept.console is False else 'on'} as it was started "
        f"({'--no-ui' if kept.console is False else '--ui'}); run lc restart "
        f"{flag} to apply the configuration."
    )


def _stale_runtime_hint(active_status: dict[str, Any]) -> str:
    """What a stale active-runtime record means, and that `lc start` fixes it."""
    if active_status["state"] != "stale":
        return "."
    volume = active_status["data_volume"]
    if active_status.get("resolved_container_id") is None:
        return (
            f": its container no longer exists; the next 'lc start' on {volume} "
            "creates one and updates the record."
        )
    return f": another container now uses {volume}; the next 'lc start' records it."


def _short_image_id(image_id: str) -> str:
    return image_id.removeprefix("sha256:")[:12]


def _service_failure_warning(service: Mapping[str, Any]) -> str:
    """One sentence on a service /readiness reports as failed for good."""
    name = service.get("display_name") or service.get("id")
    reason = (
        service.get("failure_reason")
        or service.get("failure_code")
        or "it reported a failure"
    )
    text = f"{name} is not available ({str(reason).rstrip('.')})."
    hint = service.get("remediation_hint")
    return f"{text} {hint}" if hint else text


def _with_console_warning(result: dict[str, Any], warning: str | None) -> dict[str, Any]:
    if warning:
        result["warning"] = " ".join(filter(None, (result.get("warning"), warning)))
    return result


def _changed_fields(
    current: RuntimeRecord, config: LocalCloudConfig
) -> list[str]:
    previous = current.runtime_settings
    selected = runtime_settings(config)
    if previous is None:
        return ["configuration"]
    changed = set(
        key
        for key in set(previous) | set(selected)
        if previous.get(key) != selected.get(key)
    )
    if current.ownership.get("network") == "missing":
        changed.add("network")
    if (
        current.configured_image_id
        and current.image_id
        and current.configured_image_id != current.image_id
    ):
        changed.add("image")
    return sorted(changed)


def identity_account_key(account: str | None) -> str:
    """The relay label of a requested session account: the value as given, or `default`."""
    value = (account or "").strip()
    return value or "default"


def _public_config(value: str | None) -> str:
    if value is None or value == DEFAULTS_CONFIG_LABEL:
        return "built-in defaults"
    return str(Path(value).resolve())



def _runtime_url(environment: RuntimeRecord) -> str:
    if environment.url is None:
        raise HostError(
            "runtime_url_missing",
            "LocalCloud runtime URL is unavailable",
            {
                "data_volume": environment.data_volume,
                "container_id": environment.container_id,
            },
        )
    return environment.url


def _active_container_id(environment: RuntimeRecord) -> str:
    if environment.container_id is None:
        raise HostError(
            "runtime_identity_missing",
            "LocalCloud runtime container id is unavailable",
            {
                "data_volume": environment.data_volume,
                "url": environment.url,
            },
        )
    return environment.container_id


def _public_services(value: str | list[str] | tuple[str, ...]) -> str | list[str]:
    if value in ("unavailable", "<default>"):
        return "default" if value == "<default>" else "unavailable"
    if isinstance(value, str):
        return value.split(",") if value else "default"
    return list(value)


def _inspect_data_central_config(config_path: Path | None) -> dict[str, Any] | None:
    import os

    if config_path is None or not config_path.is_file():
        return None
    try:
        import yaml

        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("data_central"), dict):
        return None
    dc = raw["data_central"]
    if not dc.get("enabled"):
        return {"enabled": False, "status": "disabled", "warnings": []}

    issues: list[str] = []
    endpoint = str(dc.get("endpoint") or "").strip()
    if not endpoint:
        issues.append("data_central.enabled is true, but data_central.endpoint is empty.")

    auth = dc.get("auth") if isinstance(dc.get("auth"), dict) else {}
    auth_mode = str(auth.get("mode") or "none").strip().lower()
    token_env = str(auth.get("token_env") or "").strip()
    if auth_mode in ("bearer_token", "oidc"):
        if not token_env:
            issues.append(f"data_central.auth.mode={auth_mode} requires data_central.auth.token_env.")
        elif not os.environ.get(token_env, "").strip():
            issues.append(
                f"Data Central auth env var {token_env} is not set in the current shell; export it before starting LocalCloud."
            )

    file_checks: list[tuple[str, str]] = []
    if auth_mode == "mtls":
        for key in ("client_cert_path", "client_key_path"):
            val = str(auth.get(key) or "").strip()
            if not val:
                issues.append(f"data_central.auth.mode=mtls requires data_central.auth.{key}.")
            else:
                file_checks.append((f"auth.{key}", val))
    ca_path = str(auth.get("ca_cert_path") or "").strip()
    if ca_path:
        file_checks.append(("auth.ca_cert_path", ca_path))

    verification = dc.get("verification") if isinstance(dc.get("verification"), dict) else {}
    pub_path = str(verification.get("public_key_path") or "").strip()
    if pub_path:
        file_checks.append(("verification.public_key_path", pub_path))

    for field, raw_p in file_checks:
        expanded = Path(raw_p).expanduser()
        if not expanded.is_file():
            issues.append(f"data_central.{field} file not found on host: {raw_p}")

    return {
        "enabled": True,
        "endpoint": endpoint,
        "auth_mode": auth_mode,
        "status": "warning" if issues else "ok",
        "warnings": issues,
    }
