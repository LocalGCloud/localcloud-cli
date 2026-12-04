from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

import localcloud_cli.config as config_module
from localcloud_cli.config import (
    ACTIVE_RUNTIME_SCHEMA_VERSION,
    ActiveRuntime,
    HostPaths,
    data_volume_lock,
    default_resource_names,
    load_active_runtime,
    load_config,
    resolve_docker_socket,
    runtime_settings,
    save_active_runtime,
    validate_data_volume,
)
from localcloud_cli.constants import (
    DEFAULT_DATA_VOLUME,
    DEFAULT_IMAGE,
    DEFAULT_PROJECT,
    DEFAULT_USER,
)
from localcloud_cli.errors import ConfigError, HostError


def _paths(tmp_path: Path) -> HostPaths:
    home = tmp_path / "home"
    return HostPaths(home, home / "locks")


def _active(
    data_volume: str = "localcloud-data-active",
    image: str = "registry.example/localcloud:active",
    container_id: str = "container-active",
    container_name: str | None = None,
    network_name: str | None = None,
) -> ActiveRuntime:
    names = default_resource_names(data_volume)
    return ActiveRuntime(
        schema_version=ACTIVE_RUNTIME_SCHEMA_VERSION,
        data_volume=data_volume,
        image=image,
        container_id=container_id,
        container_name=container_name or names["container"],
        network_name=network_name or names["network"],
    )


def test_zero_config_uses_shared_data_volume_defaults(tmp_path: Path) -> None:
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert selected.data_volume == DEFAULT_DATA_VOLUME
    assert selected.project == DEFAULT_PROJECT
    assert selected.user == DEFAULT_USER
    assert selected.container_name == "localcloud"
    assert selected.network_name == "localcloud"
    assert selected.config_path is None
    assert selected.diagnostics == ()


@pytest.mark.parametrize("service", ["compute", "cloudrun", "gke", "dataproc"])
def test_auto_mounts_socket_for_docker_backed_service(
    tmp_path: Path,
    service: str,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        f"host:\n  docker_socket: auto\nservices:\n  enabled: [{service}]\n",
        encoding="utf-8",
    )

    selected = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert selected.docker_socket_mode == "auto"
    assert selected.docker_socket is True
    assert selected.effective_services == (service,)


def test_auto_does_not_mount_socket_without_docker_backed_services(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        "host:\n  docker_socket: auto\nservices:\n  enabled: [gcs, pubsub]\n",
        encoding="utf-8",
    )

    selected = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert selected.docker_socket_mode == "auto"
    assert selected.docker_socket is False
    assert selected.effective_services == ("gcs", "pubsub")


@pytest.mark.parametrize(
    ("mode", "service", "expected"),
    (("false", "dataproc", False), ("true", "gcs", True)),
)
def test_explicit_docker_access_mode_controls_socket_mount(
    tmp_path: Path,
    mode: str,
    service: str,
    expected: bool,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        f"host:\n  docker_socket: {mode}\nservices:\n  enabled: [{service}]\n",
        encoding="utf-8",
    )

    selected = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert selected.docker_socket_mode == mode
    assert selected.docker_socket is expected


def test_default_services_and_catalog_override_drive_auto_socket_mount(
    tmp_path: Path,
) -> None:
    defaulted = load_config(
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )
    assert defaulted.services is None
    assert "dataproc" in defaulted.effective_services
    assert defaulted.docker_socket is True

    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        "services:\n"
        "  catalog:\n"
        "    dataproc:\n"
        "      defaultEnabled: false\n"
        # Compute Engine runs instances on the Docker daemon too, and is on by default.
        "    compute:\n"
        "      defaultEnabled: false\n",
        encoding="utf-8",
    )
    overridden = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert "dataproc" not in overridden.effective_services
    assert "compute" not in overridden.effective_services
    assert overridden.docker_socket is False


def test_docker_access_environment_override_has_highest_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        "host:\n  docker_socket: true\nservices:\n  enabled: [dataproc]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCALCLOUD_DOCKER_ACCESS", "false")

    selected = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert selected.docker_socket_mode == "false"
    assert selected.docker_socket is False


@pytest.mark.parametrize("source", ["sometimes", "1", "AUTO", '" TRUE "'])
def test_invalid_docker_access_mode_is_rejected(
    tmp_path: Path,
    source: str,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        f"host:\n  docker_socket: {source}\n", encoding="utf-8"
    )

    with pytest.raises(HostError) as caught:
        load_config(
            explicit=config_path,
            directory=tmp_path,
            paths=_paths(tmp_path),
            active_runtime=None,
        )

    assert caught.value.code == "invalid_config"
    assert caught.value.details["field"] == "host.docker_socket"


def test_invalid_docker_access_environment_override_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCALCLOUD_DOCKER_ACCESS", "sometimes")

    with pytest.raises(HostError) as caught:
        load_config(
            directory=tmp_path,
            paths=_paths(tmp_path),
            active_runtime=None,
        )

    assert caught.value.code == "invalid_config"
    assert caught.value.details["field"] == "LOCALCLOUD_DOCKER_ACCESS"


def test_quoted_boolean_docker_access_mode_is_accepted(tmp_path: Path) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        'host:\n  docker_socket: "true"\n', encoding="utf-8"
    )

    selected = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert selected.docker_socket_mode == "true"
    assert selected.docker_socket is True


def test_docker_runtime_dependency_cannot_be_changed_by_user_catalog(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        "services:\n"
        "  catalog:\n"
        "    dataproc:\n"
        "      runtimeDependencies: []\n",
        encoding="utf-8",
    )

    with pytest.raises(HostError) as caught:
        load_config(
            explicit=config_path,
            directory=tmp_path,
            paths=_paths(tmp_path),
            active_runtime=None,
        )

    assert caught.value.code == "invalid_config"
    assert caught.value.details["field"] == (
        "services.catalog.dataproc.runtimeDependencies"
    )


def test_docker_access_mode_and_effective_services_define_runtime_identity(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        "host:\n  docker_socket: auto\nservices:\n  enabled: [gcs]\n",
        encoding="utf-8",
    )
    automatic = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )
    config_path.write_text(
        "host:\n  docker_socket: false\nservices:\n  enabled: [gcs]\n",
        encoding="utf-8",
    )
    disabled = load_config(
        explicit=config_path,
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert automatic.docker_socket is disabled.docker_socket is False
    assert automatic.config_hash != disabled.config_hash
    assert runtime_settings(automatic)["docker_socket_mode"] == "auto"
    assert runtime_settings(automatic)["effective_services"] == ["gcs"]


def test_resolve_docker_socket_uses_catalog_dependency_declaration() -> None:
    catalog = {
        "plain": {"defaultEnabled": True},
        "nested": {
            "defaultEnabled": False,
            "runtimeDependencies": ["docker"],
        },
    }

    assert resolve_docker_socket("auto", None, catalog) is False
    assert resolve_docker_socket("auto", ("nested",), catalog) is True
    assert resolve_docker_socket("false", ("nested",), catalog) is False
    assert resolve_docker_socket("true", ("plain",), catalog) is True


def test_embedded_docker_runtime_requires_effective_docker_access(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        "host:\n"
        "  docker_socket: false\n"
        "  environment:\n"
        "    LOCALCLOUD_RUNTIME_EMBEDDED_DOCKER: true\n",
        encoding="utf-8",
    )

    with pytest.raises(HostError) as caught:
        load_config(
            explicit=config_path,
            directory=tmp_path,
            paths=_paths(tmp_path),
            active_runtime=None,
        )

    assert caught.value.code == "invalid_config"
    assert caught.value.details == {
        "field": "host.environment.LOCALCLOUD_RUNTIME_EMBEDDED_DOCKER",
        "docker_access": "false",
    }


def test_default_image_uses_public_lite_channel(tmp_path: Path) -> None:
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert DEFAULT_IMAGE == "agentcloud/localcloud:lite"
    assert selected.image == DEFAULT_IMAGE


@pytest.mark.parametrize(
    ("source", "flag", "expected"),
    [
        ("", None, None),
        ("host:\n  port_range: 6000-6099\n", None, (6000, 6099)),
        ("host:\n  port_range: 6000-6099\n", "7000-7050", (7000, 7050)),
    ],
)
def test_port_range_comes_from_flag_or_config(
    tmp_path: Path,
    source: str,
    flag: str | None,
    expected: tuple[int, int] | None,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(f"version: 1\n{source}", encoding="utf-8")

    selected = load_config(directory=tmp_path, paths=_paths(tmp_path), port_range=flag)

    assert selected.port_range == expected
    assert ("port_range" in runtime_settings(selected)) is (expected is not None)


@pytest.mark.parametrize("value", ["6000", "6100-6000", "80-90", "a-b"])
def test_invalid_port_range_is_rejected(tmp_path: Path, value: str) -> None:
    with pytest.raises(HostError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path), port_range=value)

    assert caught.value.code == "invalid_config"


@pytest.mark.parametrize(
    ("source", "services", "expected"),
    [
        ("", None, 5406),
        ("", ["gcs", "pubsub"], None),
        (
            (
                "services:\n  catalog:\n    cloudsql:\n      config:\n"
                "        mysql_enabled: false\n"
            ),
            None,
            None,
        ),
        ("host:\n  environment:\n    LOCALCLOUD_MYSQL_PORT: '6000'\n", None, 6000),
        ("host:\n  environment:\n    LOCALCLOUD_MYSQL_PORT: '0'\n", None, None),
    ],
)
def test_mysql_port_follows_cloud_sql_mysql(
    tmp_path: Path,
    source: str,
    services: list[str] | None,
    expected: int | None,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(f"version: 1\n{source}", encoding="utf-8")

    selected = load_config(
        directory=tmp_path, paths=_paths(tmp_path), services=services
    )

    assert selected.mysql_port == expected


def test_data_volume_naming_is_stable_and_collision_resistant() -> None:
    assert default_resource_names(DEFAULT_DATA_VOLUME) == {
        "container": "localcloud",
        "network": "localcloud",
    }
    assert default_resource_names("localcloud-data-team-a") == {
        "container": "localcloud-team-a",
        "network": "localcloud-team-a",
    }

    custom = "customer-state"
    digest = hashlib.sha256(custom.encode()).hexdigest()[:12]
    assert default_resource_names(custom) == {
        "container": f"localcloud-volume-{digest}",
        "network": f"localcloud-volume-{digest}",
    }

    long_volume = f"localcloud-data-{'a' * 150}"
    long_digest = hashlib.sha256(long_volume.encode()).hexdigest()[:12]
    assert default_resource_names(long_volume)["container"] == (
        f"localcloud-volume-{long_digest}"
    )


def test_resource_creation_overrides_do_not_change_data_volume(
    tmp_path: Path,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n"
        "  data_volume: localcloud-data-team-a\n"
        "  container_name: custom-container\n"
        "  network_name: custom-network\n",
        encoding="utf-8",
    )

    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert selected.data_volume == "localcloud-data-team-a"
    assert selected.container_name == "custom-container"
    assert selected.network_name == "custom-network"



def test_active_runtime_restores_managed_resource_names(tmp_path: Path) -> None:
    active = ActiveRuntime(
        schema_version=ACTIVE_RUNTIME_SCHEMA_VERSION,
        data_volume="lc-pr-run-c0-data",
        image="registry.example/localcloud@sha256:" + "a" * 64,
        container_id="container-id",
        container_name="lc-pr-run-c0",
        network_name="lc-pr-run-c0",
    )

    selected = load_config(
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=active,
    )

    assert selected.container_name == "lc-pr-run-c0"
    assert selected.network_name == "lc-pr-run-c0"
def test_data_volume_precedence_is_cli_yaml_active_then_default(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    save_active_runtime(paths, _active())

    assert load_config(directory=tmp_path, paths=paths).data_volume == (
        "localcloud-data-active"
    )

    config = tmp_path / "localcloud.yaml"
    config.write_text(
        "host:\n  data_volume: localcloud-data-yaml\n", encoding="utf-8"
    )
    assert load_config(directory=tmp_path, paths=paths).data_volume == (
        "localcloud-data-yaml"
    )
    assert load_config(
        directory=tmp_path,
        paths=paths,
        data_volume="localcloud-data-cli",
    ).data_volume == "localcloud-data-cli"

    config.unlink()
    paths.active_runtime.unlink()
    assert load_config(directory=tmp_path, paths=paths).data_volume == (
        DEFAULT_DATA_VOLUME
    )


def test_image_precedence_is_yaml_environment_scoped_active_then_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _paths(tmp_path)
    save_active_runtime(paths, _active())

    selected = load_config(directory=tmp_path, paths=paths)
    assert selected.image == "registry.example/localcloud:active"

    selected = load_config(
        directory=tmp_path,
        paths=paths,
        data_volume="localcloud-data-other",
    )
    assert selected.image == DEFAULT_IMAGE

    monkeypatch.setenv("LOCALCLOUD_IMAGE", "registry.example/localcloud:env")
    assert load_config(directory=tmp_path, paths=paths).image == (
        "registry.example/localcloud:env"
    )

    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  image: registry.example/localcloud:yaml\n",
        encoding="utf-8",
    )
    assert load_config(directory=tmp_path, paths=paths).image == (
        "registry.example/localcloud:yaml"
    )


def test_config_path_precedence_is_explicit_local_remembered_then_home(
    tmp_path: Path,
) -> None:
    explicit = tmp_path / "explicit.yaml"
    local = tmp_path / "localcloud.yaml"
    remembered = tmp_path / "remembered.yaml"
    explicit.write_text(
        "context:\n  project: explicit-project-1\n", encoding="utf-8"
    )
    local.write_text(
        "context:\n  project: current-project-1\n", encoding="utf-8"
    )
    remembered.write_text(
        "context:\n  project: remembered-project-1\n", encoding="utf-8"
    )
    paths = _paths(tmp_path)
    paths.home.mkdir(parents=True)
    home = paths.home / "localcloud.yaml"
    home.write_text(
        "context:\n  project: home-project-1\n", encoding="utf-8"
    )

    selected = load_config(
        explicit=explicit,
        remembered=str(remembered),
        directory=tmp_path,
        paths=paths,
    )
    assert selected.project == "explicit-project-1"
    assert selected.config_path == explicit.resolve()

    selected = load_config(
        remembered=str(remembered), directory=tmp_path, paths=paths
    )
    assert selected.project == "current-project-1"
    assert selected.config_path == local.resolve()

    local.unlink()
    selected = load_config(
        remembered=str(remembered), directory=tmp_path, paths=paths
    )
    assert selected.project == "remembered-project-1"
    assert selected.config_path == remembered.resolve()

    remembered.unlink()
    selected = load_config(directory=tmp_path, paths=paths)
    assert selected.project == "home-project-1"
    assert selected.config_path == home.resolve()


def test_localcloud_tls_and_mcp_sections_pass_through_validation(
    tmp_path: Path,
) -> None:
    config = tmp_path / "localcloud.yaml"
    config.write_text(
        "tls:\n"
        "  enabled: false\n"
        "mcp:\n"
        "  write: false\n"
        "  destructive: false\n"
        "  allow_remote: false\n",
        encoding="utf-8",
    )

    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert selected.config_path == config.resolve()


def test_mcp_permission_values_must_be_boolean(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "mcp:\n  write: \"false\"\n",
        encoding="utf-8",
    )

    with pytest.raises(HostError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert caught.value.code == "invalid_config"


def test_request_context_and_seed_do_not_change_runtime_hash(
    tmp_path: Path,
) -> None:
    path = tmp_path / "localcloud.yaml"
    path.write_text(
        "context:\n"
        "  project: yaml-project-1\n"
        "  user: yaml-user\n"
        "host:\n"
        "  seed: seed.yaml\n",
        encoding="utf-8",
    )
    seed = tmp_path / "seed.yaml"
    seed.write_text("projects: []\n", encoding="utf-8")
    paths = _paths(tmp_path)
    yaml_selected = load_config(directory=tmp_path, paths=paths)
    cli_selected = load_config(
        directory=tmp_path,
        paths=paths,
        project="other-project-1",
        user="other-user",
    )
    seed.write_text("projects:\n  - id: changed-project-1\n", encoding="utf-8")
    changed_seed = load_config(directory=tmp_path, paths=paths)

    assert yaml_selected.project == "yaml-project-1"
    assert yaml_selected.user == "yaml-user"
    assert cli_selected.project == "other-project-1"
    assert cli_selected.user == "other-user"
    assert yaml_selected.config_hash == cli_selected.config_hash
    assert yaml_selected.config_hash == changed_seed.config_hash


def test_runtime_settings_change_hash(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    first = load_config(directory=tmp_path, paths=paths)
    named = load_config(
        directory=tmp_path,
        paths=paths,
        data_volume="localcloud-data-team-a",
    )
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  memory: 8g\n", encoding="utf-8"
    )
    memory = load_config(directory=tmp_path, paths=paths)

    services = load_config(directory=tmp_path, paths=paths, services=["gcs"])

    assert first.config_hash != named.config_hash
    assert first.config_hash != memory.config_hash
    assert first.config_hash != services.config_hash


@pytest.mark.parametrize("legacy_seed", ["auto", "disabled", "missing.yaml"])
def test_seed_files_are_not_loaded_by_cli(tmp_path: Path, legacy_seed: str) -> None:
    (tmp_path / "seed.yaml").write_bytes(b"\xff")
    config = tmp_path / "localcloud.yaml"
    config.write_text(f"host:\n  seed: {legacy_seed}\n", encoding="utf-8")
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert not hasattr(selected, "seed_path")
    assert not hasattr(selected, "seed_yaml")
    config.unlink()
    load_config(directory=tmp_path, paths=_paths(tmp_path))


@pytest.mark.parametrize("value", ["", "-bad", "bad/name", "has space", "a" * 256])
def test_invalid_data_volume_fails_before_use(value: str) -> None:
    with pytest.raises(HostError) as caught:
        validate_data_volume(value)
    assert caught.value.code == "invalid_data_volume"


def test_invalid_project_user_and_docker_name_are_rejected(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    for kwargs in (
        {"project": "short"},
        {"user": "has space"},
        {"container_name": "bad/name"},
        {"network_name": "bad/name"},
    ):
        with pytest.raises(HostError) as caught:
            load_config(directory=tmp_path, paths=paths, **kwargs)
        assert caught.value.code == "invalid_config"


def test_data_volume_lock_uses_digest_and_serializes(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    entered: list[str] = []
    first_holds = threading.Event()

    def first() -> None:
        with data_volume_lock(paths, "localcloud-data-team-a"):
            entered.append("first")
            first_holds.set()
            time.sleep(0.05)

    def second() -> None:
        first_holds.wait()
        with data_volume_lock(paths, "localcloud-data-team-a"):
            entered.append("second")

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    other = "localcloud-data-team-b"
    with data_volume_lock(paths, other):
        pass

    first_name = (
        f"runtime-{hashlib.sha256('localcloud-data-team-a'.encode()).hexdigest()}.lock"
    )
    other_name = f"runtime-{hashlib.sha256(other.encode()).hexdigest()}.lock"
    assert entered == ["first", "second"]
    assert first_name != other_name
    assert {path.name for path in paths.locks.iterdir()} == {
        first_name,
        other_name,
    }


def test_data_volume_lock_wraps_filesystem_errors_as_host_error(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.write_text("occupies the path LocalCloud wants as its home directory")
    paths = HostPaths(home=home, locks=home / "locks")

    with pytest.raises(HostError) as caught:
        with data_volume_lock(paths, "localcloud-data-team-a"):
            pass

    assert caught.value.code == "host_lock_failed"


def test_save_active_runtime_wraps_filesystem_errors_as_host_error(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.write_text("occupies the path LocalCloud wants as its home directory")
    paths = HostPaths(home=home, locks=tmp_path / "locks")

    with pytest.raises(HostError) as caught:
        save_active_runtime(paths, _active())

    assert caught.value.code in {"host_lock_failed", "active_runtime_write_failed"}


def test_active_runtime_missing_round_trip_and_atomic_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _paths(tmp_path)
    assert load_active_runtime(paths) is None
    replacements: list[tuple[Path, Path]] = []
    replace = os.replace

    def capture_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        source_path = Path(source)
        target_path = Path(target)
        assert source_path.exists()
        assert source_path != target_path
        replacements.append((source_path, target_path))
        replace(source, target)

    monkeypatch.setattr(config_module.os, "replace", capture_replace)
    runtime = _active()
    save_active_runtime(paths, runtime)

    assert load_active_runtime(paths) == runtime
    assert len(replacements) == 1
    assert replacements[0][1] == paths.active_runtime
    assert json.loads(paths.active_runtime.read_text(encoding="utf-8")) == {
        "schema_version": ACTIVE_RUNTIME_SCHEMA_VERSION,
        "last_active": runtime.data_volume,
        "runtimes": {
            runtime.data_volume: {
                "data_volume": runtime.data_volume,
                "image": runtime.image,
                "container_id": runtime.container_id,
                "container_name": runtime.container_name,
                "network_name": runtime.network_name,
            }
        },
    }


def test_active_runtime_names_are_persisted_per_data_volume(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    first = _active(
        data_volume="lc-pr-run-a-data",
        container_id="container-a",
        container_name="lc-pr-run-a",
        network_name="lc-pr-run-a",
    )
    second = _active(
        data_volume="lc-pr-run-b-data",
        container_id="container-b",
        container_name="lc-pr-run-b",
        network_name="lc-pr-run-b",
    )
    save_active_runtime(paths, first)
    save_active_runtime(paths, second)
    assert load_active_runtime(
        paths, data_volume=first.data_volume
    ) == first
    assert load_active_runtime(
        paths, data_volume=second.data_volume
    ) == second
    assert load_config(
        directory=tmp_path,
        paths=paths,
        data_volume=first.data_volume,
    ).container_name == first.container_name


@pytest.mark.parametrize(
    "contents",
    [
        "{not-json",
        '{"schema_version":99,"data_volume":"localcloud-data","image":"x","container_id":"y"}',
        '{"schema_version":1,"data_volume":"bad/name","image":"x","container_id":"y"}',
    ],
)
def test_invalid_active_state_is_diagnostic_and_falls_back(
    tmp_path: Path,
    contents: str,
) -> None:
    paths = _paths(tmp_path)
    paths.home.mkdir(parents=True)
    paths.active_runtime.write_text(contents, encoding="utf-8")

    selected = load_config(directory=tmp_path, paths=paths)

    assert selected.data_volume == DEFAULT_DATA_VOLUME
    assert selected.image == DEFAULT_IMAGE
    assert selected.diagnostics[0]["code"] == "invalid_active_runtime"


@pytest.mark.parametrize(
    ("source", "replacement"),
    [
        ("instance: team-a\n", "localcloud-data-team-a"),
        ("volume_name: customer-volume\n", "customer-volume"),
        (
            "instance: team-a\nvolume_name: explicit-volume\n",
            "explicit-volume",
        ),
    ],
)
def test_legacy_runtime_selectors_have_exact_migration_guidance(
    tmp_path: Path,
    source: str,
    replacement: str,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(source, encoding="utf-8")

    with pytest.raises(HostError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert caught.value.code == "legacy_runtime_selector"
    assert caught.value.details["replacement"] == {
        "host.data_volume": replacement
    }
    assert set(caught.value.details["fields"]).issubset(
        {"instance", "volume_name"}
    )


def test_removed_flat_schema_returns_exact_namespace_migration_map(
    tmp_path: Path,
) -> None:
    source = (
        "project: project-flat-1\n"
        "user: flat-user\n"
        "services: [gcs]\n"
        "data_volume: flat-data\n"
        "seed: null\n"
        "memory: 8g\n"
    )
    (tmp_path / "localcloud.yaml").write_text(source, encoding="utf-8")

    with pytest.raises(HostError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert caught.value.code == "removed_flat_config"
    assert caught.value.details["replacement"] == {
        "data_volume": "host.data_volume",
        "memory": "host.memory",
        "project": "context.project",
        "seed": "host.seed",
        "services": "services.enabled",
        "user": "context.user",
    }
    assert caught.value.details["seed_null_migration"] == {
        "from": "seed: null",
        "replacement": "server.auto_seed: false",
    }


def test_namespaced_schema_preserves_host_model_and_context_precedence(
    tmp_path: Path,
) -> None:
    config = tmp_path / "localcloud.yaml"
    config.write_text(
        "version: 1\n"
        "context:\n"
        "  project: namespaced-project-1\n"
        "  user: namespaced-user\n"
        "host:\n"
        "  data_volume: namespaced-data\n"
        "  seed: disabled\n"
        "  data: ephemeral\n"
        "  memory: 6g\n"
        "  docker_socket: true\n"
        "  transparent_network: true\n"
        "tls:\n"
        "  enabled: true\n"
        "services:\n"
        "  enabled: [PUBSUB, gcs, pubsub]\n"
        "server:\n"
        "  auto_seed: false\n"
        "infrastructure: {}\n",
        encoding="utf-8",
    )

    selected = load_config(
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
    )

    assert selected.project == "namespaced-project-1"
    assert selected.user == "namespaced-user"
    assert selected.data_volume == "namespaced-data"
    assert selected.services == ("pubsub", "gcs")
    assert selected.data == "ephemeral"
    assert selected.memory == "6g"
    assert selected.docker_socket is True
    assert selected.transparent_network is True
    assert selected.tls_enabled is True
    assert selected.tls_port == 5381

    overridden = load_config(
        directory=tmp_path,
        paths=_paths(tmp_path),
        active_runtime=None,
        project="cli-project-1",
        user="cli-user",
    )
    assert overridden.project == "cli-project-1"
    assert overridden.user == "cli-user"


def test_null_host_and_members_fall_back_to_cli_defaults(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    seed = tmp_path / "seed.yaml"
    seed.write_text("services: {}\n", encoding="utf-8")
    (tmp_path / "localcloud.yaml").write_text("host: null\n", encoding="utf-8")
    selected = load_config(
        directory=tmp_path, paths=paths, active_runtime=None
    )
    assert selected.data_volume == DEFAULT_DATA_VOLUME
    assert selected.memory == "4g"

    (tmp_path / "localcloud.yaml").write_text(
        "host:\n"
        "  data_volume: null\n"
        "  seed: null\n"
        "  image: null\n"
        "  memory: null\n"
        "  environment: null\n",
        encoding="utf-8",
    )
    selected = load_config(
        directory=tmp_path, paths=paths, active_runtime=None
    )
    assert selected.data_volume == DEFAULT_DATA_VOLUME
    assert selected.image == DEFAULT_IMAGE
    assert selected.memory == "4g"
    assert selected.docker_socket is True
    assert selected.environment == {}


def test_null_docker_socket_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  docker_socket: null\n", encoding="utf-8"
    )

    with pytest.raises(HostError) as caught:
        load_config(
            directory=tmp_path,
            paths=_paths(tmp_path),
            active_runtime=None,
        )

    assert caught.value.code == "invalid_config"


@pytest.mark.parametrize(
    "data", ["[persistent]", "{mode: persistent}", "5", "sometimes"]
)
def test_host_data_of_any_other_shape_is_rejected(tmp_path: Path, data: str) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        f"host:\n  data: {data}\n", encoding="utf-8"
    )

    # A list or map is an invalid config like any other value, never a TypeError.
    with pytest.raises(HostError) as caught:
        load_config(
            directory=tmp_path,
            paths=_paths(tmp_path),
            active_runtime=None,
        )

    assert caught.value.code == "invalid_config"
    assert caught.value.message == "host.data must be 'persistent' or 'ephemeral'"


def test_non_null_empty_owned_values_are_rejected(tmp_path: Path) -> None:
    invalid = (
        'context:\n  user: ""\n',
        'host:\n  container_name: ""\n',
        'host:\n  network_name: ""\n',
    )
    for source in invalid:
        (tmp_path / "localcloud.yaml").write_text(source, encoding="utf-8")
        with pytest.raises(HostError):
            load_config(
                directory=tmp_path,
                paths=_paths(tmp_path),
                active_runtime=None,
            )


def test_null_services_enabled_and_invalid_passthrough_shapes_are_rejected(
    tmp_path: Path,
) -> None:
    invalid = (
        "services:\n  enabled: null\n",
        "server: null\n",
        "services:\n  catalog: null\n",
        "infrastructure: null\n",
    )
    for source in invalid:
        (tmp_path / "localcloud.yaml").write_text(source, encoding="utf-8")
        with pytest.raises(HostError):
            load_config(directory=tmp_path, paths=_paths(tmp_path))


@pytest.mark.parametrize(
    "name",
    [
        "LOCALCLOUD_CONFIG",
        "LOCALCLOUD_DOCKER_ACCESS",
        "LOCALCLOUD_PROJECT",
        "LOCALCLOUD_DATA_DIR",
        "LOCALCLOUD_SERVICES",
        "LOCALCLOUD_RUNTIME_NETWORK",
        "LOCALCLOUD_DATA_VOLUME",
    ],
)
def test_host_environment_rejects_controller_owned_config_keys(
    tmp_path: Path, name: str
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        f"host:\n  environment:\n    {name}: forbidden\n",
        encoding="utf-8",
    )
    with pytest.raises(HostError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert name in caught.value.message


def test_tls_disabled_by_default_without_config_or_override(tmp_path: Path) -> None:
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.environment == {}
    assert selected.tls_enabled is False
    assert selected.tls_port == 5381


def test_tls_override_false_disables_regardless_of_config(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  environment:\n    LOCALCLOUD_TLS_ENABLED: \"true\"\n",
        encoding="utf-8",
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path), tls=False)
    assert selected.environment == {"LOCALCLOUD_TLS_ENABLED": "false"}
    assert selected.tls_enabled is False


def test_tls_override_true_wins_over_config_disabling_it(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  environment:\n    LOCALCLOUD_TLS_ENABLED: \"false\"\n",
        encoding="utf-8",
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path), tls=True)
    assert selected.environment == {"LOCALCLOUD_TLS_ENABLED": "true"}
    assert selected.tls_enabled is True


def test_tls_config_value_respected_without_cli_override(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  environment:\n    LOCALCLOUD_TLS_ENABLED: \"false\"\n",
        encoding="utf-8",
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.environment == {"LOCALCLOUD_TLS_ENABLED": "false"}
    assert selected.tls_enabled is False
    assert selected.tls_port == 5381


def test_console_is_unset_by_default(tmp_path: Path) -> None:
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.console is None
    assert "LOCALCLOUD_CONSOLE" not in selected.environment


@pytest.mark.parametrize("console", [False, True])
def test_console_flag_sets_the_environment_over_the_config(
    tmp_path: Path, console: bool
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  environment:\n    LOCALCLOUD_CONSOLE: \"yes\"\n"
        "server:\n  console:\n    enabled: true\n",
        encoding="utf-8",
    )
    selected = load_config(
        directory=tmp_path, paths=_paths(tmp_path), console=console
    )
    assert selected.environment == {"LOCALCLOUD_CONSOLE": str(console).lower()}
    assert selected.console is console


@pytest.mark.parametrize(
    ("value", "expected"), [("off", False), ("NO", False), ("0", False), ("On", True)]
)
def test_console_environment_takes_the_gateway_values(
    tmp_path: Path, value: str, expected: bool
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        f"host:\n  environment:\n    LOCALCLOUD_CONSOLE: \"{value}\"\n"
        "server:\n  console:\n    enabled: true\n",
        encoding="utf-8",
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.console is expected


def test_console_environment_ignores_values_the_gateway_ignores(
    tmp_path: Path,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  environment:\n    LOCALCLOUD_CONSOLE: \"disabled\"\n",
        encoding="utf-8",
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.console is None
    assert [item["code"] for item in selected.diagnostics] == [
        "console_environment_ignored"
    ]

    # Like the gateway, fall back to server.console.enabled.
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  environment:\n    LOCALCLOUD_CONSOLE: \"\"\n"
        "server:\n  console:\n    enabled: false\n",
        encoding="utf-8",
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert (selected.console, selected.console_source) == (False, "config")


@pytest.mark.parametrize(
    ("yaml", "console", "expected"),
    [
        ("", None, (None, "default")),
        ("server:\n  console:\n    enabled: true\n", None, (True, "config")),
        (
            "host:\n  environment:\n    LOCALCLOUD_CONSOLE: \"off\"\n",
            None,
            (False, "environment"),
        ),
        ("server:\n  console:\n    enabled: true\n", False, (False, "flag")),
    ],
)
def test_console_records_what_set_it(
    tmp_path: Path, yaml: str, console: bool | None, expected: tuple[object, str]
) -> None:
    (tmp_path / "localcloud.yaml").write_text(yaml, encoding="utf-8")
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path), console=console)
    assert (selected.console, selected.console_source) == expected


def test_server_console_enabled_sets_console_without_environment(
    tmp_path: Path,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "server:\n  console:\n    enabled: false\n", encoding="utf-8"
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.console is False
    assert selected.environment == {}

    (tmp_path / "localcloud.yaml").write_text(
        "server:\n  console:\n    enabled: \"no\"\n", encoding="utf-8"
    )
    with pytest.raises(HostError, match="server.console.enabled must be a boolean"):
        load_config(directory=tmp_path, paths=_paths(tmp_path))


def test_top_level_tls_and_environment_port_resolve_effective_bindings(
    tmp_path: Path,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "tls:\n"
        "  enabled: true\n"
        "  port: 25443\n"
        "host:\n"
        "  environment:\n"
        "    LOCALCLOUD_TLS_PORT: \"26443\"\n",
        encoding="utf-8",
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.tls_enabled is True
    assert selected.tls_port == 26443


@pytest.mark.parametrize(
    "reserved_port",
    [5380, *range(5382, 5407), *range(5410, 5415), 5443],
)
def test_tls_port_rejects_public_child_dns_and_private_listener_collisions(
    tmp_path: Path,
    reserved_port: int,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        f"tls:\n  enabled: true\n  port: {reserved_port}\n",
        encoding="utf-8",
    )

    with pytest.raises(HostError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert caught.value.code == "invalid_config"
    assert caught.value.details["field"] == "tls.port"
    assert caught.value.details["port"] == reserved_port


def test_enabled_tls_values_affect_runtime_identity(tmp_path: Path) -> None:
    config_path = tmp_path / "localcloud.yaml"
    config_path.write_text(
        "tls:\n  enabled: true\n  port: 25443\n",
        encoding="utf-8",
    )
    first = load_config(directory=tmp_path, paths=_paths(tmp_path))
    config_path.write_text(
        "tls:\n  enabled: true\n  port: 26443\n",
        encoding="utf-8",
    )
    second = load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert second.config_hash != first.config_hash


def test_transparent_network_requires_effective_tls(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  transparent_network: true\n",
        encoding="utf-8",
    )
    with pytest.raises(HostError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert "requires TLS" in caught.value.message


def test_strict_port_validation_is_not_runtime_identity(tmp_path: Path) -> None:
    normal = load_config(directory=tmp_path, paths=_paths(tmp_path))
    strict = load_config(
        directory=tmp_path,
        paths=_paths(tmp_path),
        strict_port_validation=True,
    )
    assert strict.strict_port_validation is True
    assert strict.config_hash == normal.config_hash


def test_memory_override_wins_over_config(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  memory: 2g\n", encoding="utf-8"
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path), memory="8g")
    assert selected.memory == "8g"


def test_memory_defaults_to_config_without_cli_override(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  memory: 2g\n", encoding="utf-8"
    )
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert selected.memory == "2g"


@pytest.mark.parametrize("memory", ["4g", "512m", "1.5g", "8GB", "4096"])
def test_memory_accepts_docker_sizes(tmp_path: Path, memory: str) -> None:
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path), memory=memory)
    assert selected.memory == memory


def test_memory_override_rejects_a_value_docker_cannot_parse(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path), memory="nonsense")
    assert caught.value.code == "invalid_config"
    assert caught.value.message == "--memory must be a size such as 4g or 512m"


def test_memory_config_rejects_a_value_docker_cannot_parse(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  memory: 4 gigs\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError) as caught:
        load_config(directory=tmp_path, paths=_paths(tmp_path))
    assert caught.value.message == "host.memory must be a size such as 4g or 512m"


def test_image_override_wins_over_config(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  image: yamlrepo/localcloud:yaml\n", encoding="utf-8"
    )
    selected = load_config(
        directory=tmp_path, paths=_paths(tmp_path), image="clirepo/localcloud:dev"
    )
    assert selected.image == "clirepo/localcloud:dev"


@pytest.mark.parametrize(
    ("image", "lite", "selected"),
    [
        ("agentcloud/localcloud:lite", False, "agentcloud/localcloud:latest"),
        ("agentcloud/localcloud:latest", True, "agentcloud/localcloud:lite"),
        ("agentcloud/localcloud", True, "agentcloud/localcloud:lite"),
        ("agentcloud/localcloud:0.2.0", True, "agentcloud/localcloud:0.2.0-lite"),
        ("agentcloud/localcloud:0.2.0-lite", False, "agentcloud/localcloud:0.2.0"),
        ("agentcloud/localcloud:lite", True, "agentcloud/localcloud:lite"),
        ("agentcloud/localcloud:latest", None, "agentcloud/localcloud:latest"),
    ],
)
def test_lite_selects_the_lite_or_full_build_of_the_image(
    tmp_path: Path, image: str, lite: bool | None, selected: str
) -> None:
    config = load_config(
        directory=tmp_path, paths=_paths(tmp_path), image=image, lite=lite
    )

    assert config.image == selected


_DIGEST = "@sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("image", "lite"),
    [
        (f"registry.example/localcloud:0.2.0-lite{_DIGEST}", True),
        (f"registry.example/localcloud:lite{_DIGEST}", True),
        (f"registry.example/localcloud:0.2.0{_DIGEST}", False),
    ],
)
def test_lite_keeps_a_pinned_image_that_already_is_that_build(
    tmp_path: Path, image: str, lite: bool
) -> None:
    config = load_config(
        directory=tmp_path, paths=_paths(tmp_path), image=image, lite=lite
    )

    assert config.image == image


@pytest.mark.parametrize(
    ("image", "lite"),
    [
        (f"registry.example/localcloud:lite{_DIGEST}", False),
        (f"registry.example/localcloud:latest{_DIGEST}", True),
        (f"registry.example/localcloud{_DIGEST}", True),
        (f"localhost:5000/localcloud{_DIGEST}", True),
        ("sha256:" + "a" * 64, True),
    ],
)
def test_lite_refuses_to_switch_a_pinned_image(
    tmp_path: Path, image: str, lite: bool
) -> None:
    flag = "--lite" if lite else "--full"
    with pytest.raises(ConfigError, match=f"{flag} cannot switch an image pinned"):
        load_config(
            directory=tmp_path, paths=_paths(tmp_path), image=image, lite=lite
        )


def test_image_records_where_it_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    assert load_config(directory=tmp_path, paths=paths).image_source == "default"
    assert load_config(directory=tmp_path, paths=paths, lite=False).image_source == (
        "flag"
    )
    save_active_runtime(
        paths,
        _active(data_volume=DEFAULT_DATA_VOLUME, image="agentcloud/localcloud:latest"),
    )
    assert load_config(directory=tmp_path, paths=paths).image_source == "runtime"
    monkeypatch.setenv("LOCALCLOUD_IMAGE", "registry.example/localcloud:env")
    assert load_config(directory=tmp_path, paths=paths).image_source == "environment"
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  image: yamlrepo/localcloud:yaml\n", encoding="utf-8"
    )
    assert load_config(directory=tmp_path, paths=paths).image_source == "config"


def test_a_runtime_started_full_stays_full(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    save_active_runtime(
        paths,
        _active(data_volume=DEFAULT_DATA_VOLUME, image="agentcloud/localcloud:latest"),
    )

    assert load_config(directory=tmp_path, paths=paths).image == (
        "agentcloud/localcloud:latest"
    )
    assert load_config(directory=tmp_path, paths=paths, lite=True).image == (
        "agentcloud/localcloud:lite"
    )


def test_services_override_wins_over_config(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "services:\n  enabled:\n    - firestore\n", encoding="utf-8"
    )
    selected = load_config(
        directory=tmp_path, paths=_paths(tmp_path), services=["gcs", "pubsub"]
    )
    assert selected.services == ("gcs", "pubsub")


def test_services_override_default_resets_config_list(tmp_path: Path) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "services:\n  enabled:\n    - firestore\n", encoding="utf-8"
    )
    selected = load_config(
        directory=tmp_path, paths=_paths(tmp_path), services="default"
    )
    assert selected.services is None


def test_host_localcloud_config_selector_precedes_local_and_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit.yaml"
    configured = tmp_path / "configured.yaml"
    local = tmp_path / "localcloud.yaml"
    remembered = tmp_path / "remembered.yaml"
    for path, project in (
        (explicit, "explicit-project-1"),
        (configured, "configured-project-1"),
        (local, "local-project-1"),
        (remembered, "remembered-project-1"),
    ):
        path.write_text(
            f"context:\n  project: {project}\n", encoding="utf-8"
        )
    monkeypatch.setenv("LOCALCLOUD_CONFIG", str(configured))

    assert load_config(
        explicit=explicit,
        remembered=str(remembered),
        directory=tmp_path,
        paths=_paths(tmp_path),
    ).project == "explicit-project-1"
    selected = load_config(
        remembered=str(remembered),
        directory=tmp_path,
        paths=_paths(tmp_path),
    )
    assert selected.project == "configured-project-1"
    assert selected.config_path == configured.resolve()


def test_config_path_presence_and_identity_change_runtime_hash(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    defaults = load_config(
        directory=tmp_path, paths=paths, active_runtime=None
    )
    local = tmp_path / "localcloud.yaml"
    local.write_text("# empty overlay\n", encoding="utf-8")
    selected = load_config(
        directory=tmp_path, paths=paths, active_runtime=None
    )
    other = tmp_path / "other.yaml"
    other.write_text("# same empty overlay\n", encoding="utf-8")
    other_selected = load_config(
        explicit=other,
        directory=tmp_path,
        paths=paths,
        active_runtime=None,
    )

    assert defaults.config_hash != selected.config_hash
    assert selected.config_hash != other_selected.config_hash


def test_strict_yaml_rejects_duplicates_merge_keys_and_ambiguous_scalars(
    tmp_path: Path,
) -> None:
    invalid = (
        "context:\n  project: first-project\n  project: second-project\n",
        "context:\n  <<: {project: inherited-project}\n",
        "context:\n  project: on\n",
        "context:\n  1: value\n",
        "host: &host\n  environment: *host\n",
    )
    for source in invalid:
        (tmp_path / "localcloud.yaml").write_text(source, encoding="utf-8")
        with pytest.raises(HostError):
            load_config(directory=tmp_path, paths=_paths(tmp_path))


def test_skip_validation_bypasses_unknown_top_level_fields_with_diagnostic(
    tmp_path: Path,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "version: 1\nfuture_top_level_section:\n  new_thing: true\n",
        encoding="utf-8",
    )

    with pytest.raises(HostError):
        load_config(directory=tmp_path, paths=_paths(tmp_path))

    selected = load_config(
        directory=tmp_path, paths=_paths(tmp_path), skip_validation=True
    )

    assert any(
        entry["code"] == "config_validation_skipped"
        and entry["bypassed_code"] == "invalid_config"
        for entry in selected.diagnostics
    )


def test_skip_validation_bypasses_removed_flat_schema_with_diagnostic(
    tmp_path: Path,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "project: project-flat-1\n", encoding="utf-8"
    )

    selected = load_config(
        directory=tmp_path, paths=_paths(tmp_path), skip_validation=True
    )

    assert selected.project == DEFAULT_PROJECT
    assert any(
        entry["code"] == "config_validation_skipped"
        and entry["bypassed_code"] == "removed_flat_config"
        for entry in selected.diagnostics
    )


def test_skip_config_validation_env_var_enables_bypass_without_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  unknown_future_field: true\n", encoding="utf-8"
    )
    monkeypatch.setenv("LOCALCLOUD_SKIP_CONFIG_VALIDATION", "1")

    selected = load_config(directory=tmp_path, paths=_paths(tmp_path))

    assert any(
        entry["code"] == "config_validation_skipped"
        for entry in selected.diagnostics
    )


def test_skip_validation_never_bypasses_yaml_syntax_or_host_value_shape(
    tmp_path: Path,
) -> None:
    (tmp_path / "localcloud.yaml").write_text(
        "context:\n  project: dup\n  project: dup2\n", encoding="utf-8"
    )
    with pytest.raises(HostError):
        load_config(
            directory=tmp_path, paths=_paths(tmp_path), skip_validation=True
        )

    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  data: not-a-real-mode\n", encoding="utf-8"
    )
    with pytest.raises(HostError):
        load_config(
            directory=tmp_path, paths=_paths(tmp_path), skip_validation=True
        )


def test_cli_runtime_modules_embed_no_java_owned_service_catalog() -> None:
    java_catalog_schema_markers = (
        "gatewayObservable",
        "minTier",
        "envValuePrefix",
        "terraformEnvVar",
        "gcloudApiName",
        "healthCheck",
        "gatewayApiName",
    )
    src_root = Path(config_module.__file__).parent
    for module_name in ("config.py", "docker_runtime.py", "controller.py"):
        source = (src_root / module_name).read_text(encoding="utf-8")
        for marker in java_catalog_schema_markers:
            assert marker not in source, (
                f"{module_name} embeds Java-owned catalog schema field {marker!r}; "
                "the CLI must not carry a copy of LocalCloud's service catalog"
            )


def test_cli_package_has_no_java_or_image_execution_dependency() -> None:
    project_root = Path(config_module.__file__).parent.parent.parent
    pyproject = (project_root / "pyproject.toml").read_text(encoding="utf-8")
    for forbidden in ("jdk", "jre", "openjdk", "jpype", "py4j"):
        assert forbidden not in pyproject.lower(), (
            f"pyproject.toml declares a Java runtime dependency ({forbidden!r}); "
            "the CLI must remain installable and usable without a local JVM"
        )

    docker_runtime_source = (
        Path(config_module.__file__).parent / "docker_runtime.py"
    ).read_text(encoding="utf-8")
    assert "subprocess" not in docker_runtime_source, (
        "docker_runtime.py must not shell out to run the LocalCloud image "
        "before container creation to resolve configuration"
    )


# Project selection ----------------------------------------------------------


def _git(*args: str, cwd: Path) -> None:
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _repository(path: Path) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", cwd=path)
    return path


@pytest.mark.usefixtures("real_git")
def test_a_git_repository_selects_its_own_project(tmp_path: Path) -> None:
    repository = _repository(tmp_path / "Payments_API.v2")
    (repository / "src" / "handlers").mkdir(parents=True)

    for directory in (repository, repository / "src" / "handlers"):
        selected = load_config(
            directory=directory,
            paths=_paths(tmp_path),
            active_runtime=None,
            project_from_git=True,
        )
        assert (selected.project, selected.project_source) == ("payments-api-v2", "git")


@pytest.mark.usefixtures("real_git")
def test_without_project_from_git_a_repository_keeps_the_configured_or_default_project(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path / "payments-api")
    paths = _paths(tmp_path)

    selected = load_config(directory=repository, paths=paths, active_runtime=None)
    assert (selected.project, selected.project_source) == (DEFAULT_PROJECT, "default")

    shared = paths.home / "localcloud.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text("context:\n  project: shared-project\n", encoding="utf-8")
    selected = load_config(directory=repository, paths=paths, active_runtime=None)
    assert selected.project == "shared-project"


@pytest.mark.usefixtures("real_git")
def test_every_worktree_of_a_repository_shares_its_project(tmp_path: Path) -> None:
    repository = _repository(tmp_path / "orders-service")
    _git("commit", "-q", "--allow-empty", "-m", "init", cwd=repository)
    worktree = tmp_path / "agent-7f3a"
    _git("worktree", "add", "-q", str(worktree), cwd=repository)

    selected = load_config(
        directory=worktree,
        paths=_paths(tmp_path),
        active_runtime=None,
        project_from_git=True,
    )

    assert selected.project == "orders-service"


@pytest.mark.usefixtures("real_git")
def test_worktree_project_without_a_git_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository(tmp_path / "orders-service")
    _git("commit", "-q", "--allow-empty", "-m", "init", cwd=repository)
    worktree = tmp_path / "agent-7f3a"
    _git("worktree", "add", "-q", str(worktree), cwd=repository)

    def no_git(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(config_module.subprocess, "run", no_git)

    assert config_module.detect_git_project(worktree) == "orders-service"
    assert config_module.detect_git_project(tmp_path) is None


@pytest.mark.usefixtures("real_git")
def test_project_precedence(tmp_path: Path) -> None:
    repository = _repository(tmp_path / "inventory")
    paths = _paths(tmp_path)
    shared = paths.home / "localcloud.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text("context:\n  project: shared-project\n", encoding="utf-8")

    def select(directory: Path, **kwargs: object) -> tuple[str, str]:
        config = load_config(
            directory=directory,
            paths=paths,
            active_runtime=None,
            project_from_git=True,
            **kwargs,
        )
        return config.project, config.project_source

    # A shared (home) config's project does not override the repository's.
    assert select(repository) == ("inventory", "git")
    # Outside a repository it is the default.
    assert select(tmp_path) == ("shared-project", "default")
    # The repository's own config pins its project.
    (repository / "localcloud.yaml").write_text(
        "context:\n  project: inventory-dev\n", encoding="utf-8"
    )
    assert select(repository) == ("inventory-dev", "config")
    # --project-id wins over everything.
    assert select(repository, project="explicit-project") == ("explicit-project", "flag")


def test_without_a_repository_or_config_the_default_project_is_used(tmp_path: Path) -> None:
    selected = load_config(directory=tmp_path, paths=_paths(tmp_path), active_runtime=None)

    assert (selected.project, selected.project_source) == (DEFAULT_PROJECT, "default")


@pytest.mark.usefixtures("real_git")
def test_a_repository_at_the_home_directory_is_not_a_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _repository(tmp_path / "jdoe")
    (home / "scratch").mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    assert config_module.detect_git_project(home / "scratch") is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("api", "proj-api"),
        ("123", "proj-123"),
        ("Ünïcödé Tools", "unicode-tools"),
        ("x" * 40, "x" * 30),
        ("my-app-", "my-app"),
        ("---", None),
    ],
)
def test_repository_names_become_valid_project_ids(name: str, expected: str | None) -> None:
    assert config_module.slugify_project_name(name) == expected


@pytest.mark.usefixtures("real_git")
def test_workspace_project_reads_the_workspace_config_then_git(tmp_path: Path) -> None:
    repository = _repository(tmp_path / "ledger")

    assert config_module.workspace_project(repository) == ("ledger", "git")
    (repository / "localcloud.yaml").write_text(
        "context:\n  project: ledger-local\n", encoding="utf-8"
    )
    assert config_module.workspace_project(repository) == ("ledger-local", "config")
    assert config_module.workspace_project(tmp_path) is None


# A schema 3 state file without last_active, as found on a machine where `lc start` then failed
# with invalid_active_runtime after the container was already up.
_STATE_WITHOUT_LAST_ACTIVE = {
    "runtimes": {
        "localcloud-data": {
            "container_id": "...",
            "container_name": "localcloud",
            "data_volume": "localcloud-data",
            "image": "agentcloud/localcloud:0.1.8-lite",
            "network_name": "localcloud",
        }
    },
    "schema_version": 3,
}


def test_a_state_file_without_last_active_is_read_as_its_only_runtime(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.home.mkdir(parents=True)
    paths.active_runtime.write_text(json.dumps(_STATE_WITHOUT_LAST_ACTIVE), encoding="utf-8")
    diagnostics: list[dict[str, object]] = []

    active = load_active_runtime(paths, diagnostics)

    assert diagnostics == []
    assert active is not None
    assert (active.data_volume, active.image) == ("localcloud-data", "agentcloud/localcloud:0.1.8-lite")


def test_saving_over_a_state_file_without_last_active_keeps_its_runtimes(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.home.mkdir(parents=True)
    paths.active_runtime.write_text(json.dumps(_STATE_WITHOUT_LAST_ACTIVE), encoding="utf-8")
    runtime = _active(data_volume="localcloud-data", image="agentcloud/localcloud:0.1.17-lite")

    assert save_active_runtime(paths, runtime) is None

    saved = json.loads(paths.active_runtime.read_text(encoding="utf-8"))
    assert saved["last_active"] == "localcloud-data"
    assert saved["runtimes"]["localcloud-data"]["image"] == "agentcloud/localcloud:0.1.17-lite"


def test_a_state_file_without_last_active_and_several_runtimes_selects_none(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.home.mkdir(parents=True)
    state = json.loads(json.dumps(_STATE_WITHOUT_LAST_ACTIVE))
    state["runtimes"]["other"] = {**state["runtimes"]["localcloud-data"], "data_volume": "other"}
    paths.active_runtime.write_text(json.dumps(state), encoding="utf-8")

    assert load_active_runtime(paths) is None
    assert load_active_runtime(paths, data_volume="other") is not None


@pytest.mark.parametrize(
    "contents",
    ["{not-json", '{"schema_version":3,"runtimes":{},"stray":1}', '{"schema_version":99}'],
)
def test_saving_over_an_unreadable_state_file_replaces_it_with_a_notice(
    tmp_path: Path, contents: str
) -> None:
    paths = _paths(tmp_path)
    paths.home.mkdir(parents=True)
    paths.active_runtime.write_text(contents, encoding="utf-8")
    runtime = _active()

    notice = save_active_runtime(paths, runtime)

    assert notice is not None and "Replaced the unreadable runtime state" in notice
    assert load_active_runtime(paths) == runtime


def test_empty_yaml_mapping_values_parse_as_null(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "localcloud.yaml").write_text(
        "version: 1\nhost:\nservices:\n  enabled: default\n", encoding="utf-8"
    )

    selected = load_config(directory=tmp_path, paths=paths, active_runtime=None)

    assert selected.data_volume == DEFAULT_DATA_VOLUME
    assert selected.services is None


def test_lite_and_full_flags_mark_switched_image_source_as_flag(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "localcloud.yaml").write_text(
        "host:\n  image: agentcloud/localcloud:0.1.8-lite\n", encoding="utf-8"
    )

    selected = load_config(
        directory=tmp_path, paths=paths, lite=False, active_runtime=None
    )

    assert selected.image == "agentcloud/localcloud:0.1.8"
    assert selected.image_source == "flag"
