from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from localcloud_cli.cli import _execute_usage_command, _parser, _print_result
from localcloud_cli.errors import HostError
from localcloud_cli.java_client import JavaMcpClient
from localcloud_cli.output import render_usage_estimate
from recording_http import recording_server

ESTIMATE: dict[str, Any] = {
    "label": "Estimated at Google Cloud public list prices. Not an invoice: nobody was charged.",
    "currency": "USD",
    "region": "us-central1",
    "scope": "project",
    "project_id": "my-project",
    "period": {"since": "2026-12-01T10:00:00Z", "until": "2026-12-20T10:00:00Z", "billing_months": 1},
    "total_usd": 7.27,
    "list_price_usd": 7.32,
    "free_tier_usd": 0.05,
    "free_tiers_applied": True,
    "priced_meters": 1,
    "unpriced_meters": 1,
    "catalog": {"version": "2026.12.20", "retrieved_at": "2026-12-20", "age_days": 0, "source": "built-in",
                "price_basis": "list", "overrides": []},
    "services": [
        {"id": "kms", "name": "Cloud KMS", "total_usd": 0.27, "since": "2026-12-01T10:00:00Z",
         "not_estimated": [{"item": "HSM keys", "unit": "key version"}],
         "meters": [
             {"name": "cryptographic_operations", "unit": "operation", "status": "priced", "priced": True,
              "quantity": 90000, "free_quantity": 0, "cost_usd": 0.27},
             {"name": "requests", "unit": "request", "status": "not_billed", "priced": False, "quantity": 12,
              "reason": "not billed"},
         ]},
        {"id": "vertexai", "name": "Vertex AI", "total_usd": 0, "since": None, "not_estimated": [],
         "meters": [{"name": "input_tokens", "unit": "token", "status": "unpriced", "priced": False,
                     "quantity": 5, "reason": "Google prices tokens per model"}]},
    ],
    "assumptions": ["us-central1 prices"],
    "not_modelled": ["Network egress and inter-region data transfer."],
}


def _args(argv: list[str]) -> Any:
    return _parser().parse_args(["usage", "estimate", *argv])


def _run(argv: list[str], port: int) -> dict[str, Any]:
    target = {"url": f"http://127.0.0.1:{port}"}
    config = SimpleNamespace(project="p1", user="u1")
    return _execute_usage_command(_args(argv), target, config)  # type: ignore[arg-type]


def test_parser_flags() -> None:
    args = _args(["--project", "x", "--service", "gcs", "--json"])
    assert (args.project, args.all_projects, args.service, args.json) == ("x", False, "gcs", True)
    assert _args(["--all-projects"]).all_projects is True
    assert _args([]).project is None


def test_default_request_uses_header_project_and_no_params() -> None:
    with recording_server(lambda *_: (200, ESTIMATE)) as (port, hits):
        result = _run([], port)
    assert result == ESTIMATE
    assert urlsplit(hits[0]["target"]).path == "/usage/estimate"
    assert urlsplit(hits[0]["target"]).query == ""
    assert hits[0]["method"] == "GET"
    assert hits[0]["headers"]["x-localcloud-project"] == "p1"


def test_project_all_projects_and_service_query() -> None:
    with recording_server(lambda *_: (200, ESTIMATE)) as (port, hits):
        _run(["--project", "other", "--service", "kms"], port)
        _run(["--all-projects"], port)
    first = parse_qs(urlsplit(hits[0]["target"]).query)
    assert first == {"project": ["other"], "service": ["kms"]}
    assert parse_qs(urlsplit(hits[1]["target"]).query) == {"all_projects": ["true"]}


def test_project_and_all_projects_conflict() -> None:
    with pytest.raises(HostError) as error:
        _run(["--project", "a", "--all-projects"], 1)
    assert error.value.code == "invalid_arguments"


def _not_found(message: str) -> Any:
    return lambda *_: (404, {"error": {"code": 404, "message": message, "status": "NOT_FOUND"}})


def test_turned_off_is_a_clear_error() -> None:
    message = "the savings estimate is turned off (server.usage.estimate.enabled: false)"
    with recording_server(_not_found(message)) as (port, _):
        with pytest.raises(HostError) as error:
            _run([], port)
    assert error.value.code == "usage_estimate_disabled"
    assert "server.usage.estimate.enabled" in error.value.message


def test_estimate_disabled_status_does_not_depend_on_the_message() -> None:
    answer = (404, {"error": {"code": 404, "message": "off", "status": "ESTIMATE_DISABLED"}})
    with recording_server(lambda *_: answer) as (port, _):
        with pytest.raises(HostError) as error:
            _run([], port)
    assert error.value.code == "usage_estimate_disabled"


def test_unknown_service_is_a_plain_api_error() -> None:
    with recording_server(_not_found('unknown service "nope"')) as (port, _):
        with pytest.raises(HostError) as error:
            _run(["--service", "nope"], port)
    assert error.value.code == "usage_api_error"
    assert 'unknown service "nope"' in error.value.message


def test_bad_request_error_message() -> None:
    answer = (400, {"error": {"code": 400, "message": "all_projects must be true or false", "status": "INVALID_ARGUMENT"}})
    with recording_server(lambda *_: answer) as (port, _):
        with pytest.raises(HostError) as error:
            JavaMcpClient(f"http://127.0.0.1:{port}").usage_estimate()
    assert error.value.code == "usage_api_error"
    assert error.value.details["status"] == 400


def test_json_passthrough_prints_the_answer_unchanged(capsys: pytest.CaptureFixture[str]) -> None:
    args = _parser().parse_args(["usage", "estimate", "--json"])
    _print_result(args, ESTIMATE, [])
    assert json.loads(capsys.readouterr().out) == ESTIMATE


def test_human_output_covers_the_contract(capsys: pytest.CaptureFixture[str]) -> None:
    args = _parser().parse_args(["usage", "estimate"])
    _print_result(args, ESTIMATE, [])
    text = capsys.readouterr().out
    assert text == render_usage_estimate(ESTIMATE) + "\n"
    for needle in (
        "list price, not an invoice",
        "us-central1",
        "2026.12.20",
        "2026-12-01T10:00:00Z",
        "$7.27",
        "$7.32",
        "-$0.05",
        "Cloud KMS",
        "kms/cryptographic_operations",
        "vertexai/input_tokens: Google prices tokens per model",
        "kms: HSM keys (key version)",
        "Network egress",
    ):
        assert needle in text, needle


def test_all_projects_output_lists_projects() -> None:
    answer = {**ESTIMATE, "scope": "all_projects", "projects": ["a", "b"]}
    answer.pop("project_id")
    assert "all projects (a, b)" in render_usage_estimate(answer)


def test_empty_estimate_renders() -> None:
    empty = {**ESTIMATE, "period": {"since": None, "until": "2026-12-20T10:00:00Z"}, "services": [],
             "total_usd": 0, "list_price_usd": 0, "free_tier_usd": 0}
    text = render_usage_estimate(empty)
    assert "nothing measured yet" in text
    assert "$0.00" in text
