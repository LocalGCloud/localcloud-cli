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

    cp = parser.parse_args(["data", "copy", "ldc_commerce.spanner.main.orders_group", "--database", "orders"])
    assert cp.data_subcommand == "copy"
    assert cp.database == "orders"
    assert parser.parse_args(["data", "copies"]).copy_id is None
    assert parser.parse_args(["data", "copies", "cp-1"]).copy_id == "cp-1"
    assert parser.parse_args(["data", "cancel", "cp-1"]).copy_id == "cp-1"
    upd = parser.parse_args(["data", "update", "cp-1", "--mode", "alongside"])
    assert (upd.data_subcommand, upd.copy_id, upd.mode) == ("update", "cp-1", "alongside")
    with pytest.raises(SystemExit):
        parser.parse_args(["data", "update", "cp-1", "--mode", "merge"])
    # The old copy path is gone: copies are jobs, and sync only refreshes the catalog.
    for old in (["data", "mount", "x", "--engine", "spanner"], ["data", "reset", "x"], ["data", "unmount", "x"],
                ["data", "sync", "x"]):
        with pytest.raises(SystemExit):
            parser.parse_args(old)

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
    mock_client.data_central_refresh.return_value = {"enabled": True, "datasets": []}
    mock_client.data_central_copy_update.return_value = {"id": "cp-2", "state": "queued"}
    monkeypatch.setattr("localcloud_cli.java_client.JavaMcpClient", lambda **kwargs: mock_client)

    parser = _parser()
    target = {"url": "http://127.0.0.1:5380"}
    cfg = SimpleNamespace(project="local-gcp-project", user=None)
    res = _execute_data_command(parser.parse_args(["data", "sync"]), target, cfg)
    assert res["enabled"] is True
    mock_client.data_central_refresh.assert_called_once_with()
    res = _execute_data_command(parser.parse_args(["data", "update", "cp-1", "--mode", "replace"]), target, cfg)
    assert res["state"] == "queued"
    mock_client.data_central_copy_update.assert_called_once_with("cp-1", "replace")
    _execute_data_command(parser.parse_args(["data", "copies", "cp-1"]), target, cfg)
    mock_client.data_central_copy_get.assert_called_once_with("cp-1")
    _execute_data_command(parser.parse_args(["data", "cancel", "cp-1"]), target, cfg)
    mock_client.data_central_copy_cancel.assert_called_once_with("cp-1")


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


def test_data_copy_sends_only_given_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    mock_client = MagicMock()
    mock_client.data_central_copy.return_value = {"id": "cp-1"}
    monkeypatch.setattr("localcloud_cli.java_client.JavaMcpClient", lambda **kwargs: mock_client)
    target = {"url": "http://127.0.0.1:1"}
    cfg = SimpleNamespace(project="local-gcp-project", user=None)
    args = _parser().parse_args(["data", "copy", "ldc.spanner.main.orders", "--instance", "i1"])
    _execute_data_command(args, target, cfg)
    # No project: the gateway copies into data_central.copy_project.
    mock_client.data_central_copy.assert_called_once_with({"dataset_id": "ldc.spanner.main.orders", "instance": "i1"})

    mock_client.reset_mock()
    args = _parser().parse_args(["data", "copy", "ldc.bigquery.x.orders", "--dataset", "orders_local", "--version", "v2"])
    _execute_data_command(args, target, cfg)
    mock_client.data_central_copy.assert_called_once_with(
        {"dataset_id": "ldc.bigquery.x.orders", "version": "v2", "dataset": "orders_local"}
    )
