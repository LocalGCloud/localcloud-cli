"""Tests for data_central configuration schema validation in localcloud-cli."""

from __future__ import annotations

from pathlib import Path

import pytest

from localcloud_cli.config import load_config
from localcloud_cli.errors import HostError


def test_data_central_valid_config(tmp_path: Path) -> None:
    cfg_file = tmp_path / "localcloud.yaml"
    cfg_file.write_text(
        """version: 1
context:
  project: local-dev
data_central:
  enabled: true
  endpoint: https://data-central.dev.internal
  project: local-data-cloud
  copy_project: ldc-copies
  spanner_copy_max_bytes: 1073741824
  catalog_poll_seconds: 300
  auth:
    mode: bearer_token
    token_env: LDC_DEV_TOKEN
  verification:
    verify_manifest_signature: true
    verify_chunk_sha256: true
    public_key_path: /etc/localcloud/ldc-pub.pem
  cache:
    dir: /var/lib/localcloud/data-central-cache
    max_disk_bytes: 1073741824
  datasets:
    - id: ldc_analytics.bigquery.prod.orders
    - id: ldc_commerce.spanner.main.ledger
      version: "2026-12-06"
""",
        encoding="utf-8",
    )
    loaded = load_config(cfg_file)
    assert loaded.project == "local-dev"
    assert loaded.diagnostics == ()


def test_data_central_rejects_unknown_fields(tmp_path: Path) -> None:
    cfg_file = tmp_path / "localcloud.yaml"
    cfg_file.write_text(
        """version: 1
data_central:
  enabled: true
  bogus_field: 123
""",
        encoding="utf-8",
    )
    with pytest.raises(HostError, match="Unknown data_central fields"):
        load_config(cfg_file)


def test_data_central_dataset_entries_take_only_id_and_version(tmp_path: Path) -> None:
    cfg_file = tmp_path / "localcloud.yaml"
    cfg_file.write_text(
        """version: 1
data_central:
  datasets:
    - id: ldc_analytics.bigquery.prod.orders
      engine: bigquery
      local_target:
        project: local-dev
""",
        encoding="utf-8",
    )
    with pytest.raises(HostError, match=r"Unknown data_central.datasets\[0\] fields"):
        load_config(cfg_file)
