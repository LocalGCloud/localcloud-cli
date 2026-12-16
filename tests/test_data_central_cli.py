from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from localcloud_cli.cli import _execute_data_command, _parser
from localcloud_cli.config import LocalCloudConfig
from localcloud_cli.docker_runtime import (
    _container_environment,
    _data_central_host_files,
    _data_central_token_envs,
)


def test_data_cli_parser_accepts_all_subcommands() -> None:
    parser = _parser()
    assert parser.parse_args(["data", "status"]).data_subcommand == "status"
    conn = parser.parse_args(
        ["data", "connect", "http://127.0.0.1:8080", "--auth", "bearer_token", "--token-env", "LDC_TOKEN"]
    )
    assert conn.data_subcommand == "connect"
    assert conn.endpoint == "http://127.0.0.1:8080"
    assert conn.token_env == "LDC_TOKEN"

    mnt = parser.parse_args(
        ["data", "mount", "ldc_commerce.spanner.main.orders_group", "--engine", "spanner", "--database", "orders"]
    )
    assert mnt.data_subcommand == "mount"
    assert mnt.engine == "spanner"
    assert mnt.database == "orders"
    # BigQuery datasets are mounted in the LDC project by the gateway; there is nothing to copy.
    with pytest.raises(SystemExit):
        parser.parse_args(["data", "mount", "ldc.bigquery.x.orders", "--engine", "bigquery"])

    rst = parser.parse_args(["data", "reset", "orders", "--table", "line_items"])
    assert rst.data_subcommand == "reset"
    assert rst.table == "line_items"

    cache_clear = parser.parse_args(["data", "cache", "clear"])
    assert cache_clear.data_subcommand == "cache"
    assert cache_clear.cache_action == "clear"


def test_docker_runtime_forwards_data_central_token_and_certs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pub_key = tmp_path / "ldc-pub.pem"
    pub_key.write_text("-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----\n", encoding="utf-8")
    cfg_file = tmp_path / "localcloud.yaml"
    cfg_file.write_text(
        f"""version: 1
data_central:
  enabled: true
  endpoint: http://127.0.0.1:8080
  auth:
    mode: bearer_token
    token_env: LDC_DEV_TOKEN
  verification:
    public_key_path: {pub_key}
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("LDC_DEV_TOKEN", "dev-secret-123")
    assert _data_central_token_envs(cfg_file) == ["LDC_DEV_TOKEN"]
    assert _data_central_host_files(cfg_file) == [str(pub_key)]

    from types import SimpleNamespace

    cfg = SimpleNamespace(
        config_path=cfg_file,
        environment={},
        services=None,
        services_source="default",
        data_volume="localcloud-data",
        docker_socket_mode="auto",
        mysql_port=None,
    )
    env = _container_environment(cfg, "localcloud")
    assert env["LDC_DEV_TOKEN"] == "dev-secret-123"


def test_execute_data_command_routes_to_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    mock_client = MagicMock()
    mock_client.data_central_status.return_value = {"enabled": True, "datasets": []}
    mock_client.data_central_reset.return_value = {"enabled": True, "datasets": []}
    monkeypatch.setattr("localcloud_cli.java_client.JavaMcpClient", lambda **kwargs: mock_client)

    parser = _parser()
    args = parser.parse_args(["data", "reset", "orders_group", "--table", "orders"])
    res = _execute_data_command(
        args,
        {"url": "http://127.0.0.1:5380"},
        SimpleNamespace(project="local-gcp-project", user=None),
    )
    assert res["enabled"] is True
    mock_client.data_central_reset.assert_called_once_with("orders_group", table="orders")


def test_doctor_inspects_data_central_token_and_cert_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from localcloud_cli.controller import _inspect_data_central_config

    cfg_file = tmp_path / "localcloud.yaml"
    cfg_file.write_text(
        """version: 1
data_central:
  enabled: true
  endpoint: http://127.0.0.1:8080
  auth:
    mode: bearer_token
    token_env: MISSING_LDC_TOKEN
  verification:
    public_key_path: /nonexistent/ldc-pub.pem
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("MISSING_LDC_TOKEN", raising=False)
    diag = _inspect_data_central_config(cfg_file)
    assert diag is not None
    assert diag["status"] == "warning"
    assert any("MISSING_LDC_TOKEN" in w for w in diag["warnings"])
    assert any("public_key_path" in w for w in diag["warnings"])

    pub = tmp_path / "pub.pem"
    pub.write_text("KEY", encoding="utf-8")
    cfg_file.write_text(
        f"""version: 1
data_central:
  enabled: true
  endpoint: http://127.0.0.1:8080
  auth:
    mode: bearer_token
    token_env: SET_LDC_TOKEN
  verification:
    public_key_path: {pub}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("SET_LDC_TOKEN", "tok-123")
    ok_diag = _inspect_data_central_config(cfg_file)
    assert ok_diag is not None
    assert ok_diag["status"] == "ok"
    assert ok_diag["warnings"] == []


def test_data_mount_sends_only_copy_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    mock_client = MagicMock()
    mock_client.data_central_mount.return_value = {"dataset": {}}
    monkeypatch.setattr("localcloud_cli.java_client.JavaMcpClient", lambda **kwargs: mock_client)
    args = _parser().parse_args(["data", "mount", "ldc.spanner.main.orders", "--engine", "spanner", "--instance", "i1"])
    _execute_data_command(args, {"url": "http://127.0.0.1:1"}, SimpleNamespace(project="local-gcp-project", user=None))
    # No project: the gateway copies into data_central.copy_project.
    mock_client.data_central_mount.assert_called_once_with(
        {
            "dataset_id": "ldc.spanner.main.orders",
            "engine": "spanner",
            "version": "latest",
            "local_target": {"instance": "i1"},
            "persist": True,
        }
    )
