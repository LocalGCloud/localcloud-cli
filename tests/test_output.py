from __future__ import annotations

import io
import json
from typing import Any

import pytest  # pyright: ignore[reportMissingImports]

from localcloud_cli.errors import HostError
from localcloud_cli.output import (
    DEFAULT_FIELDS,
    ColorMode,
    LifecycleReporter,
    PanelContext,
    parse_fields,
    render_cloud,
    render_error,
    render_json,
    render_panel,
    render_summary,
    strip_ansi,
    terminal_capabilities,
    visible_width,
)


class TtyBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


PAYLOAD: dict[str, Any] = {
    "status": "started",
    "config": "localcloud.yaml",
    "data_volume": "localcloud-data",
    "origin": "managed",
    "project": "local-gcp-project",
    "user": "local-developer",
    "container": {
        "name": "localcloud",
        "state": "running",
        "url": "http://127.0.0.1:49080",
    },
    "services": "default",
    "data": "persistent",
    "network": {"name": "localcloud"},
    "mount": {"source": "localcloud-data"},
    "mcp": {"direct_url": "http://127.0.0.1:49080/mcp"},
}


def test_summary_uses_relevant_fields_in_stable_order() -> None:
    assert render_summary("start", PAYLOAD).splitlines() == [
        "Config       localcloud.yaml",
        "Data volume  localcloud-data",
        "Origin       managed",
        "Project      local-gcp-project",
        "User         local-developer",
        "URL          http://127.0.0.1:49080",
        "Services     default",
    ]


@pytest.mark.parametrize(
    ("command", "status", "expected"),
    [
        ("status", "not_running", "Not running"),
        ("status", "not_created", "Not created"),
        ("status", "unhealthy", "Unhealthy"),
        ("console", "opened", "Opened"),
        ("reset", "reset", "Reset"),
        ("doctor", "ok", "OK"),
        ("cleanup", "partial", "Partial"),
    ],
)
def test_summary_uses_precise_human_status_values(
    command: str,
    status: str,
    expected: str,
) -> None:
    # The closing line reports the outcome; the row is there on request.
    assert render_summary(command, {"status": status}) == ""
    lines = render_summary(command, {"status": status}, ["status"]).splitlines()
    assert lines == [f"Status  {expected}"]


@pytest.mark.parametrize(
    ("formatted", "expected"),
    [
        (
            "(ID: qualified)",
            "Image        agentcloud/localcloud:latest (ID: qualified)",
        ),
        (
            "(not available locally)",
            "Image        agentcloud/localcloud:latest (not available locally)",
        ),
    ],
)
def test_status_summary_shows_doctor_image_details_next_to_image(
    formatted: str, expected: str
) -> None:
    payload = {
        "status": "not_created",
        "data_volume": "localcloud-data",
        "container": {
            "configured_image": "agentcloud/localcloud:latest",
            "image_status": "not available locally",
            "image_details": {"formatted": formatted},
        },
    }

    lines = render_summary("status", payload).splitlines()

    assert expected in lines
    assert not any(line.startswith("Image status") for line in lines)


def test_status_summary_shows_the_actual_image_of_an_existing_container() -> None:
    payload = {
        "status": "running",
        "container": {
            "configured_image": "agentcloud/localcloud:lite",
            "actual_image": "localcloud-go:example-full-arm64",
        },
    }

    assert "Image  localcloud-go:example-full-arm64" in render_summary("status", payload)


def test_stop_summary_includes_stopped_container_identity() -> None:
    payload = {
        "status": "stopped",
        "data_volume": "localcloud-data",
        "container": {
            "name": "localcloud",
            "id": "a1b2c3d4e5f6",
            "state": "exited",
        },
    }

    lines = render_summary("stop", payload).splitlines()

    assert "Container     localcloud" in lines
    assert "Container ID  a1b2c3d4e5f6" in lines


def test_stop_summary_omits_container_identity_when_nothing_was_stopped() -> None:
    payload = {
        "status": "not_running",
        "data_volume": "localcloud-data",
        "container": {
            "name": "localcloud",
            "id": "a1b2c3d4e5f6",
            "state": "exited",
        },
    }

    lines = render_summary("stop", payload).splitlines()

    assert not any(line.startswith("Container ") for line in lines)
    assert not any(line.startswith("Container ID") for line in lines)


def test_summary_adds_nested_fields_in_requested_order_and_deduplicates() -> None:
    requested = parse_fields(["container.name,mcp.direct_url", "container.name"])
    lines = render_summary("start", PAYLOAD, requested).splitlines()
    assert lines[-2:] == [
        "Container    localcloud",
        "MCP URL      http://127.0.0.1:49080/mcp",
    ]


def test_start_summary_omits_streamed_logs_unless_requested() -> None:
    payload = {**PAYLOAD, "logs": "boot line 1\nboot line 2"}

    assert not any(
        line.startswith("Logs") for line in render_summary("start", payload).splitlines()
    )

    lines = render_summary("start", payload, ["logs"]).splitlines()
    assert lines[-2].endswith("boot line 1")
    assert lines[-1] == " " * 13 + "boot line 2"


def test_doctor_allows_additional_diagnostic_fields() -> None:
    lines = render_summary(
        "doctor",
        {"status": "ok", "active_runtime": {"state": "current"}},
        ["active_runtime"],
    ).splitlines()

    assert lines[-1] == 'Active runtime  {"state":"current"}'


def test_summary_rejects_unknown_field_with_valid_choices() -> None:
    with pytest.raises(HostError) as caught:
        render_summary("start", PAYLOAD, ["container.missing"])
    assert caught.value.code == "invalid_output_field"
    assert "container.name" in caught.value.details["valid_fields"]


def test_parse_fields_rejects_empty_path() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        parse_fields(["network,"])


def test_colored_summary_preserves_visible_text() -> None:
    plain = render_summary("start", PAYLOAD)
    colored = render_summary("start", PAYLOAD, color=ColorMode.TRUECOLOR)
    assert "\x1b[" in colored
    assert strip_ansi(colored) == plain


def test_summary_wraps_values_with_hanging_indent_at_visible_width() -> None:
    payload = {
        "status": "not_created",
        "data_volume": "localcloud-data",
        "container": {
            "configured_image": "agentcloud/localcloud:latest",
            "image_details": {
                "formatted": "(ID: abcdef123456)"
            },
        },
        "services": [
            "alloydb",
            "bigquery",
            "cloudfunctions",
            "memorystore",
            "monitoring",
        ],
    }

    plain = render_summary("status", payload, width=40)
    colored = render_summary(
        "status", payload, color=ColorMode.TRUECOLOR, width=40
    )

    assert all(visible_width(line) <= 40 for line in plain.splitlines())
    assert any(line.startswith(" " * 13) for line in plain.splitlines())
    assert strip_ansi(colored) == plain
    assert "monitoring" in plain
    assert "mon\n" not in plain


def test_interactive_summary_wrapping_strips_embedded_ansi_sequences() -> None:
    payload = {**PAYLOAD, "logs": "\x1b[31mcolored container log output\x1b[0m"}

    plain = render_summary("start", payload, ["logs"], width=20)
    colored = render_summary(
        "start",
        payload,
        ["logs"],
        color=ColorMode.TRUECOLOR,
        width=20,
    )

    assert "\x1b[" not in plain
    assert "\x1b[31m" not in colored
    assert strip_ansi(colored) == plain
    assert all(visible_width(line) <= 20 for line in colored.splitlines())


def test_json_color_preserves_parseable_payload_after_stripping() -> None:
    colored = render_json(PAYLOAD, color=ColorMode.TRUECOLOR)
    assert json.loads(strip_ansi(colored)) == PAYLOAD
    assert json.loads(render_json(PAYLOAD)) == PAYLOAD


def test_error_is_concise_and_keeps_scalar_details() -> None:
    rendered = render_error(
        HostError("runtime_not_running", "Start it first", {"data_volume": "team-data"})
    )
    assert rendered == "Error [runtime_not_running] Start it first\nData Volume: team-data"


def test_error_lists_valid_field_choices_for_recovery() -> None:
    rendered = render_error(
        HostError(
            "invalid_output_field",
            "Unsupported summary field for status: nope",
            {
                "fields": ["nope"],
                "valid_fields": ["status", "data_volume", "container.state"],
            },
        )
    )

    assert rendered.splitlines() == [
        "Error [invalid_output_field] Unsupported summary field for status: nope",
        "Fields: nope",
        "Valid Fields: status, data_volume, container.state",
    ]


def test_error_wraps_complete_valid_field_list_without_truncation() -> None:
    valid_fields = [f"field.{index:02d}" for index in range(30)]
    rendered = render_error(
        HostError(
            "invalid_output_field",
            "Unsupported summary field",
            {"valid_fields": valid_fields},
        )
    )

    assert all(field in rendered for field in valid_fields)
    assert "…" not in rendered


def test_error_omits_verbose_logs_and_nested_diagnostics() -> None:
    rendered = render_error(
        HostError(
            "container_start_failed",
            "Container failed",
            {
                "data_volume": "team-data",
                "logs": "very long\ncontainer logs",
                "rollback_failures": [{"resource": "volume"}],
            },
        )
    )
    assert rendered == "Error [container_start_failed] Container failed\nData Volume: team-data"


def test_error_shows_the_actionable_cause() -> None:
    rendered = render_error(
        HostError(
            "project_reset_failed",
            "LocalCloud project could not be reset",
            {
                "data_volume": "team-data",
                "cause": "Tool localcloud_reset_project requires LOCALCLOUD_MCP_DESTRUCTIVE=true",
            },
        )
    )
    assert rendered.splitlines() == [
        "Error [project_reset_failed] LocalCloud project could not be reset",
        "Data Volume: team-data",
        "Cause: Tool localcloud_reset_project requires LOCALCLOUD_MCP_DESTRUCTIVE=true",
    ]


def test_error_lists_manual_steps_one_command_per_line() -> None:
    rendered = render_error(
        HostError(
            "manual_volume_removal_required",
            "Run the listed steps yourself",
            {
                "data_volume": "team-data",
                "steps": [
                    "localcloud stop --data-volume team-data",
                    "# deletes ALL projects and data on this volume:",
                    "docker rm -f -v localcloud",
                    "docker volume rm -f team-data",
                ],
            },
        )
    )
    assert rendered.splitlines() == [
        "Error [manual_volume_removal_required] Run the listed steps yourself",
        "Data Volume: team-data",
        "Steps: localcloud stop --data-volume team-data",
        "       # deletes ALL projects and data on this volume:",
        "       docker rm -f -v localcloud",
        "       docker volume rm -f team-data",
    ]


def test_cloud_has_equal_visible_width_and_animation_changes_color() -> None:
    from localcloud_cli.output import _CLOUD_PERIMETER_COORDS

    expected = (
        "     ╭────╮     ",
        "  ╭──╯    ╰──╮  ",
        " ╭─╯        ╰─╮ ",
        "╭╯            ╰╮",
        "╰──────────────╯",
    )
    glyph_coordinates = {
        (x, y)
        for y, line in enumerate(expected)
        for x, character in enumerate(line)
        if character != " "
    }
    resting = render_cloud(phase=0.0, progress=1.0, color=ColorMode.TRUECOLOR)
    moving = render_cloud(phase=0.0, progress=0.25, color=ColorMode.TRUECOLOR)
    assert render_cloud(color=ColorMode.NONE) == expected
    assert {visible_width(line) for line in resting} == {16}
    assert len(_CLOUD_PERIMETER_COORDS) == len(set(_CLOUD_PERIMETER_COORDS))
    assert set(_CLOUD_PERIMETER_COORDS) == glyph_coordinates
    assert tuple(strip_ansi(line) for line in resting) == expected
    assert tuple(strip_ansi(line) for line in moving) == expected
    assert resting != moving


@pytest.mark.parametrize("width", [40, 42, 49, 50, 60, 79, 80, 100])
def test_panel_rows_are_aligned_at_all_breakpoints(width: int) -> None:
    context = PanelContext(
        data_volume="volume-with-a-name-that-must-be-truncated",
        project="local-gcp-project-with-extra-content",
        user="local-developer",
        services=("storage", "bigquery", "pubsub"),
        data="persistent",
        config="/tmp/localcloud.yaml",
    )
    lines = render_panel(context, width, color=ColorMode.TRUECOLOR)
    assert len({visible_width(line) for line in lines}) == 1
    assert visible_width(lines[0]) == max(28, min(100, width - 2))


def test_unicode_width_and_truncation_keep_panel_aligned() -> None:
    context = PanelContext(
        data_volume="团队-data-volume",
        project="本地-cloud-project-with-extra-content",
        user="local-developer",
        services="default",
        data="persistent",
        config=None,
    )
    lines = render_panel(context, 60, color=ColorMode.ANSI256)
    assert len({visible_width(line) for line in lines}) == 1
    assert visible_width(lines[0]) == 58


def test_panel_stays_within_very_narrow_terminal() -> None:
    context = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services="default",
        data="persistent",
        config=None,
    )
    lines = render_panel(context, 20, color=ColorMode.ANSI256)
    assert {visible_width(line) for line in lines} == {18}


def test_40_column_panel_preserves_full_artwork_and_context() -> None:
    context = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services=("storage", "pubsub", "cloudsql"),
        data="persistent",
        config=None,
        heading="Checking LocalCloud status",
    )

    lines = render_panel(context, 40, color=ColorMode.NONE)
    plain_text = "\n".join(lines)

    for artwork_line in render_cloud(color=ColorMode.NONE):
        assert artwork_line.strip() in plain_text
    for label in ("Data Volume:", "Project:", "User:", "Config:", "Featured:"):
        assert label in plain_text
    assert "Data:" not in plain_text
    assert "(overridable by ./localcloud.yaml)" in plain_text
    assert "● 3 selected · ○ 24 off" in plain_text
    assert {visible_width(line) for line in lines} == {38}


def test_narrow_lifecycle_lines_do_not_wrap() -> None:
    stream = TtyBuffer()
    reporter = LifecycleReporter(
        stream=stream,
        environ={"TERM": "xterm-256color"},
        clock=lambda: 0.0,
        width=20,
        fps=1,
    )
    frame = reporter._frame(1.0, 0.0)
    assert all(visible_width(line) <= 20 for line in frame)
    assert visible_width(
        reporter._status_line("[OK]", "LocalCloud is ready", "success", 0.0)
    ) <= 20


def test_no_color_keeps_static_panel_without_ansi() -> None:
    context = PanelContext("default", "local-gcp-project", "local-developer", "default", "persistent", None)
    panel = render_panel(context, 100, color=ColorMode.NONE)
    assert all("\x1b[" not in line for line in panel)
    assert any("LocalCloud" in line for line in panel)


def test_terminal_capabilities_respect_no_color_and_redirects() -> None:
    tty = TtyBuffer()
    assert terminal_capabilities(tty, {"TERM": "xterm-256color"}).color is ColorMode.ANSI256
    no_color = terminal_capabilities(tty, {"TERM": "xterm-256color", "NO_COLOR": "1"})
    assert no_color.interactive
    assert no_color.cursor
    assert no_color.color is ColorMode.NONE
    redirected = terminal_capabilities(io.StringIO(), {"TERM": "xterm-256color"})
    assert not redirected.interactive
    assert not redirected.cursor
    assert redirected.color is ColorMode.NONE


def test_non_tty_reporter_emits_stable_lifecycle_lines() -> None:
    stream = io.StringIO()
    times = iter([10.0, 12.5])
    reporter = LifecycleReporter(stream=stream, clock=lambda: next(times))
    reporter.start("Inspecting data volume 'localcloud-data'…")
    reporter.succeed("LocalCloud runtime is running")
    assert stream.getvalue().splitlines() == [
        "Processing   Inspecting data volume 'localcloud-data'…",
        "[OK] LocalCloud runtime is running  2.5s",
    ]


def test_verbose_non_tty_reporter_is_silent_for_json_errors() -> None:
    stream = io.StringIO()
    reporter = LifecycleReporter(stream=stream, verbose=True)
    reporter.start("Inspecting runtime…")
    reporter.fail("not running")
    assert stream.getvalue() == ""


def test_interactive_reporter_draws_panel_and_restores_cursor() -> None:
    stream = TtyBuffer()
    times = iter([0.0, 0.2, 0.3])
    reporter = LifecycleReporter(
        stream=stream,
        environ={"TERM": "xterm-256color"},
        clock=lambda: next(times),
        phase_selector=lambda values: values[1],
        width=100,
        fps=1,
    )
    reporter.start("Preparing LocalCloud start…")
    reporter.update(
        "Starting instance 'default' and preparing project 'local-gcp-project'…",
        PanelContext("default", "local-gcp-project", "local-developer", "default", "persistent", None),
    )
    reporter.succeed("LocalCloud is ready")
    output = stream.getvalue()
    assert "\x1b[?25l" in output
    assert "LocalCloud" in strip_ansi(output)
    assert strip_ansi(output).splitlines()[-1].startswith("[OK] LocalCloud is ready")
    assert output.count("\x1b[?25l") == output.count("\x1b[?25h") == 1


def test_no_color_reporter_keeps_panel_static() -> None:
    stream = TtyBuffer()
    times = iter([0.0, 0.2, 0.3])
    reporter = LifecycleReporter(
        stream=stream,
        environ={"TERM": "xterm-256color", "NO_COLOR": "1"},
        clock=lambda: next(times),
        phase_selector=lambda values: values[0],
        width=100,
        fps=1,
    )
    reporter.start("Preparing LocalCloud start…")
    reporter.update(
        "Starting instance 'default' and preparing project 'local-gcp-project'…",
        PanelContext(
            "default",
            "local-gcp-project",
            "local-developer",
            "default",
            "persistent",
            None,
        ),
    )
    reporter.succeed("LocalCloud is ready")
    output = stream.getvalue()
    assert "\x1b[38;" not in output
    assert strip_ansi(output).count("LocalCloud v") == 1


def test_wide_panel_structure_and_color_coding() -> None:
    context = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services="default",
        data="persistent",
        config=None,
    )
    lines = render_panel(context, 100, color=ColorMode.TRUECOLOR)
    plain_text = "\n".join(strip_ansi(line) for line in lines)
    assert "LocalCloud overview" in plain_text
    assert "Top commands" in plain_text
    assert "localcloud (or lc)" in plain_text
    assert "status | start | stop | restart" in plain_text
    assert "eval $(lc env)" in plain_text
    assert "Supported Services (● 23 enabled · ○ 4 disabled)" in plain_text
    assert "GCP Services" not in plain_text
    # Check default enabled services
    assert "● Storage" in plain_text
    assert "● Pub/Sub" in plain_text
    assert "● BigQuery" in plain_text
    assert "● Secrets" in plain_text
    assert "● Cloud SQL" in plain_text
    assert "● AlloyDB" in plain_text
    assert "● Memorystore" in plain_text
    assert "● Dataproc" in plain_text
    assert "● Spanner" in plain_text
    assert "● Workflows" in plain_text
    assert "● Sheets" in plain_text
    assert "● KMS" in plain_text
    assert "● IAM" in plain_text
    assert "● Logging" in plain_text
    assert "● Monitoring" in plain_text
    assert "● Resource Mgr" in plain_text
    assert "● Service Usage" in plain_text
    assert "● Billing" in plain_text
    assert "● Compute" in plain_text
    # Check default disabled services
    assert "○ Firestore" in plain_text
    assert "○ Cloud Run" in plain_text
    assert "○ GKE" in plain_text
    assert "○ Vertex AI" in plain_text
    # Check Context fields
    assert "Config" in plain_text
    assert "Data Volume:" in plain_text
    assert "localcloud-data" in plain_text
    assert "Project:" in plain_text
    assert "local-gcp-project" in plain_text
    assert "User:" in plain_text
    assert "local-developer" in plain_text
    # Verify that project, volume, and developer are NOT in the left setup pane
    split_lines = [strip_ansi(line) for line in lines if line.count("│") >= 2]
    left_columns = [line.split("│")[1] for line in split_lines if len(line.split("│")) > 2]
    assert not any("local-gcp-project" in col for col in left_columns)
    assert not any("localcloud-data" in col for col in left_columns)
    assert not any("local-developer" in col for col in left_columns)

    assert "Tip: Run localcloud guide" in plain_text
    assert all(visible_width(line) == 98 for line in lines)


def test_custom_services_rendering_in_panel() -> None:
    context = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services=("gcs", "secretmanager", "cloudtasks"),
        data="persistent",
        config=None,
    )
    lines = render_panel(context, 100, color=ColorMode.TRUECOLOR)
    plain_text = "\n".join(strip_ansi(line) for line in lines)
    assert "● Storage" in plain_text
    assert "● Secrets" in plain_text
    assert "● Tasks" in plain_text
    assert "○ Firestore" in plain_text
    assert "○ BigQuery" in plain_text
    assert all(visible_width(line) == 98 for line in lines)


def test_80_column_wide_panel_structure() -> None:
    context = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services="default",
        data="persistent",
        config=None,
    )
    lines = render_panel(context, 80, color=ColorMode.NONE)
    plain_text = "\n".join(lines)
    assert "GCP Services" not in plain_text
    assert "Supported Services (● 23 enabled · ○ 4 disabled)" in plain_text
    assert "● Storage" in plain_text
    assert "○ Firestore" in plain_text
    assert "○ Cloud Run" in plain_text
    assert "○ Vertex AI" in plain_text
    assert all(visible_width(line) == 78 for line in lines)


def test_cloud_color_modes_emit_appropriate_escape_codes() -> None:
    tc = render_cloud(color=ColorMode.TRUECOLOR)
    ansi256 = render_cloud(color=ColorMode.ANSI256)
    ansi16 = render_cloud(color=ColorMode.ANSI16)
    none = render_cloud(color=ColorMode.NONE)

    assert all("\x1b[38;2;" in line for line in tc)
    assert all("\x1b[38;5;" in line for line in ansi256)
    assert all("\x1b[" in line for line in ansi16)
    assert all("\x1b[" not in line for line in none)

    assert tuple(strip_ansi(line) for line in tc) == none
    assert tuple(strip_ansi(line) for line in ansi256) == none
    assert tuple(strip_ansi(line) for line in ansi16) == none


@pytest.mark.parametrize("width", [120, 100, 80, 79, 70, 50, 49, 42, 40, 20])
def test_all_breakpoints_have_uniform_line_widths(width: int) -> None:
    context = PanelContext(
        data_volume="my-volume-data",
        project="my-gcp-project",
        user="developer",
        services="default",
        data="persistent",
        config="/tmp/localcloud.yaml",
    )
    for mode in (ColorMode.NONE, ColorMode.TRUECOLOR, ColorMode.ANSI256, ColorMode.ANSI16):
        lines = render_panel(context, width, color=mode)
        widths = {visible_width(line) for line in lines}
        assert len(widths) == 1
        expected_box_width = min(100, max(4, width - 2))
        assert next(iter(widths)) == expected_box_width

def test_reporter_write_line_emits_lines_in_plain_and_interactive_mode() -> None:
    plain_stream = io.StringIO()
    plain_reporter = LifecycleReporter(stream=plain_stream, environ={"TERM": "dumb"})
    plain_reporter.start("Starting LocalCloud…")
    plain_reporter.write_line("2026-08-18T10:00:00Z [INFO] Service starting")
    plain_reporter.write_line("2026-08-18T10:00:01Z [INFO] Ready")
    plain_reporter.succeed("LocalCloud is ready")
    plain_output = plain_stream.getvalue()
    assert "2026-08-18T10:00:00Z [INFO] Service starting\n" in plain_output
    assert "2026-08-18T10:00:01Z [INFO] Ready\n" in plain_output
    assert plain_output.splitlines()[-1].startswith("[OK] LocalCloud is ready")

    interactive_stream = TtyBuffer()
    times = iter([0.0, 0.1, 0.2, 0.3])
    interactive_reporter = LifecycleReporter(
        stream=interactive_stream,
        environ={"TERM": "xterm-256color"},
        clock=lambda: next(times),
        width=80,
        fps=1,
    )
    interactive_reporter.start("Starting LocalCloud…")
    interactive_reporter.write_line("Log line 1")
    interactive_reporter.write_line("Log line 2")
    interactive_reporter.succeed("LocalCloud is ready")
    interactive_output = interactive_stream.getvalue()
    assert "Log line 1" in interactive_output
    assert "Log line 2" in interactive_output
    assert strip_ansi(interactive_output).splitlines()[-1].startswith("[OK]")
    assert interactive_output.count("\x1b[?25h") == 1


def test_reporter_panel_settles_above_log_stream() -> None:
    stream = TtyBuffer()
    times = iter([0.0, 0.1, 0.2, 0.3, 0.4])
    reporter = LifecycleReporter(
        stream=stream,
        environ={"TERM": "xterm-256color"},
        clock=lambda: next(times),
        width=80,
        fps=1,
    )
    panel = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services="default",
        data="persistent",
        config=None,
    )
    reporter.start("Starting LocalCloud…")
    reporter.update("Starting…", panel)
    reporter.write_line("2026-08-18T14:30:01Z [INFO] Service starting")
    reporter.write_line("2026-08-18T14:30:02Z [INFO] Ready")
    reporter.succeed("LocalCloud is ready")
    output = stream.getvalue()
    plain = strip_ansi(output)

    assert "LocalCloud v" in plain
    # Panel is printed exactly once
    assert plain.count("LocalCloud v") == 1
    # Log lines appear after the panel
    panel_pos = plain.find("LocalCloud v")
    log1_pos = plain.find("2026-08-18T14:30:01Z [INFO] Service starting")
    log2_pos = plain.find("2026-08-18T14:30:02Z [INFO] Ready")
    done_pos = plain.find("[OK]")

    assert panel_pos < log1_pos < log2_pos < done_pos


def test_doctor_summary_shows_docker_command_path_and_omits_cli_version() -> None:
    payload = {
        "status": "ok",
        "docker": "29.7.2",
        "docker_command_path": "/opt/homebrew/bin/docker",
        "cli_version": "0.1.2",
    }
    summary = render_summary("doctor", payload)
    assert "Docker  29.7.2 (/opt/homebrew/bin/docker)" in summary
    assert "Docker command path" not in summary
    assert "CLI version" not in summary

    colored = render_summary("doctor", payload, color=ColorMode.ANSI16)
    assert "\x1b[97m29.7.2\x1b[0m\x1b[90m (/opt/homebrew/bin/docker)\x1b[0m" in colored


def test_doctor_summary_allows_explicit_cli_version_field() -> None:
    payload = {
        "status": "ok",
        "docker": "29.7.2",
        "docker_command_path": "/opt/homebrew/bin/docker",
        "cli_version": "0.1.2",
    }
    summary = render_summary("doctor", payload, ["cli_version"])
    assert "CLI version  0.1.2" in summary


def test_panel_shows_config_path_when_present_and_built_in_defaults_when_absent() -> None:
    context_with_config = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services="default",
        data="persistent",
        config="/custom/path/localcloud.yaml",
    )
    lines_with = render_panel(context_with_config, 100, color=ColorMode.NONE)
    text_with = "\n".join(lines_with)
    assert "/custom/path/localcloud.yaml" in text_with
    assert "built-in defaults" not in text_with

    context_without_config = PanelContext(
        data_volume="localcloud-data",
        project="local-gcp-project",
        user="local-developer",
        services="default",
        data="persistent",
        config=None,
    )
    lines_without = render_panel(context_without_config, 100, color=ColorMode.NONE)
    text_without = "\n".join(lines_without)
    assert "built-in defaults" in text_without


def test_doctor_summary_renders_port_availability_available() -> None:
    payload = {
        "status": "ok",
        "docker": "29.7.2",
        "port_availability": {
            "canonical_ports": list(range(5380, 5406)),
            "all_canonical_available": True,
            "occupied_ports": [],
            "localcloud_ports": [],
            "alternative_range": None,
            "status": "available",
        },
    }
    summary = render_summary("doctor", payload)
    assert "Ports   5380-5405 (available)" in summary


def test_doctor_summary_renders_port_availability_in_use_by_localcloud() -> None:
    payload = {
        "status": "ok",
        "docker": "29.7.2",
        "port_availability": {
            "canonical_ports": list(range(5380, 5406)),
            "all_canonical_available": True,
            "occupied_ports": [],
            "localcloud_ports": [{"port": 5380, "container": "localcloud-default"}],
            "alternative_range": None,
            "status": "in_use_by_localcloud",
        },
    }
    summary = render_summary("doctor", payload)
    assert "Ports   5380-5405 (in use by localcloud-default)" in summary


def test_doctor_summary_renders_port_availability_conflict_with_alternative() -> None:
    payload = {
        "status": "ok",
        "docker": "29.7.2",
        "port_availability": {
            "canonical_ports": list(range(5380, 5406)),
            "all_canonical_available": False,
            "occupied_ports": [{"port": 5380, "owner": "ssh, pid 7"}, {"port": 5381}],
            "localcloud_ports": [],
            "alternative_range": list(range(5508, 5534)),
            "status": "conflict_with_alternative",
        },
    }
    summary = render_summary("doctor", payload)
    assert (
        "Ports   5380-5405 (conflict; occupied: 5380 (ssh, pid 7), 5381; "
        "fallback 5508-5533 available)"
    ) in summary


def test_status_summary_renders_port_mappings_when_running() -> None:
    payload = {
        "status": "running",
        "data_volume": "localcloud-data",
        "container": {
            "configured_image": "agentcloud/localcloud:latest",
        },
        "port_mappings": [
            {"host_ip": "127.0.0.1", "host_port": p, "container_port": str(p), "protocol": "tcp"}
            for p in range(5380, 5406)
        ],
    }
    summary = render_summary("status", payload)
    assert "Ports        5380-5405" in summary


def test_status_summary_renders_port_availability_when_stopped() -> None:
    payload = {
        "status": "stopped",
        "data_volume": "localcloud-data",
        "container": {
            "configured_image": "agentcloud/localcloud:latest",
        },
        "port_availability": {
            "canonical_ports": list(range(5380, 5406)),
            "all_canonical_available": True,
            "occupied_ports": [],
            "localcloud_ports": [],
            "alternative_range": None,
            "status": "available",
        },
    }
    summary = render_summary("status", payload)
    assert "Ports        5380-5405 (available)" in summary



QEMU_FINDING = {
    "id": "qemu_vm",
    "severity": "warning",
    "message": "Colima runs a QEMU virtual machine.",
    "fix": {
        "summary": "Recreate Colima on VZ with Rosetta",
        "commands": ["colima delete --force"],
        "notes": [],
        "deletes_data": True,
    },
    "steps": [],
}


def test_doctor_summary_shows_docker_host_setup_and_fixes() -> None:
    payload = {
        "status": "ok",
        "docker": "29.8.1",
        "docker_host": "Colima (QEMU)",
        "setup_findings": [
            QEMU_FINDING,
            {
                "id": "rosetta_off",
                "severity": "warning",
                "message": "Docker Desktop has Rosetta turned off.",
                "fix": None,
                "steps": ["In Docker Desktop, open Settings > General"],
            },
        ],
        "fixes": [
            {"id": "qemu_vm", "summary": "Recreate Colima", "status": "declined"},
            {
                "id": "docker_not_running",
                "summary": "Start Colima",
                "status": "failed",
                "command": "colima start",
                "exit_code": 1,
            },
            {"id": "y", "summary": "Turn on Rosetta", "status": "applied"},
        ],
    }

    lines = render_summary("doctor", payload).splitlines()

    assert lines[0] == "Docker  29.8.1 · Colima (QEMU)"
    assert not any(line.startswith(("Status", "Docker host")) for line in lines)
    assert "Setup   Colima runs a QEMU virtual machine." in lines
    assert "        Fix: Recreate Colima on VZ with Rosetta; run 'lc doctor --fix'" in lines
    assert "        Step: In Docker Desktop, open Settings > General" in lines
    assert "Fixes   Declined: Recreate Colima" in lines
    assert "        Failed: Start Colima ('colima start' exited with 1)" in lines
    assert "        Applied: Turn on Rosetta" in lines


def test_doctor_summary_omits_setup_when_there_are_no_findings() -> None:
    payload = {
        "status": "ok",
        "docker": "29.8.1",
        "docker_host": "unknown",
        "setup_findings": [],
    }

    # A host no Docker app could be named for adds nothing to the Docker row.
    assert render_summary("doctor", payload) == "Docker  29.8.1"
    assert render_summary("doctor", payload, ["docker_host"]).splitlines() == [
        "Docker       29.8.1",
        "Docker host  unknown",
    ]


def test_render_findings_skips_a_message_the_error_already_printed() -> None:
    from localcloud_cli.output import render_findings

    findings = [
        {
            "id": "docker_not_running",
            "severity": "error",
            "message": "Colima is installed but not running.",
            "fix": {"summary": "Start Colima"},
            "steps": [],
        },
        QEMU_FINDING,
    ]

    rendered = render_findings(findings, skip_message="Colima is installed but not running.")

    assert rendered.splitlines() == [
        "Setup  Fix: Start Colima; run 'lc doctor --fix'",
        "Setup  Colima runs a QEMU virtual machine.",
        "       Fix: Recreate Colima on VZ with Rosetta; run 'lc doctor --fix'",
    ]
    unreachable = {
        "id": "docker_unreachable",
        "severity": "error",
        "message": "Docker is not reachable at tcp://ci:2376.",
        "fix": None,
        "steps": ["Check DOCKER_HOST"],
    }
    message = "Docker is not reachable at tcp://ci:2376. Check DOCKER_HOST."
    assert render_findings([unreachable], skip_message=message) == ""
    colored = render_findings(findings[1:], color=ColorMode.ANSI16)
    assert strip_ansi(colored).startswith("Setup  Colima runs")


# --- Closing [OK]/[FAIL] line, the doctor's Docker row, the config hint, panel context ---


def _context(**overrides: Any) -> PanelContext:
    values: dict[str, Any] = {
        "data_volume": "localcloud-data",
        "project": "local-gcp-project",
        "user": "local-developer",
        "services": "default",
        "data": "persistent",
        "config": None,
    }
    return PanelContext(**{**values, **overrides})


def _panes(lines: list[str]) -> list[str]:
    """Each boxed row's right-hand (or only) pane."""
    return [line.split("│")[-2].rstrip() for line in lines if "│" in line]


def test_summary_names_the_file_that_overrides_built_in_defaults() -> None:
    defaults = render_summary("start", {**PAYLOAD, "config": "built-in defaults"})

    assert (
        "Config       built-in defaults (overridable by ./localcloud.yaml)"
        in defaults.splitlines()
    )
    assert "overridable" not in render_summary("start", PAYLOAD)


def test_doctor_docker_row_names_the_docker_host() -> None:
    payload = {
        "status": "ok",
        "docker": "29.8.1",
        "docker_command_path": "/opt/homebrew/bin/docker",
        "docker_host": "Colima 0.10.1 (VZ, Rosetta on)",
    }

    plain = render_summary("doctor", payload)
    colored = render_summary("doctor", payload, color=ColorMode.ANSI16)

    assert plain == (
        "Docker  29.8.1 (/opt/homebrew/bin/docker) · Colima 0.10.1 (VZ, Rosetta on)"
    )
    assert "\x1b[97mColima 0.10.1\x1b[0m\x1b[90m (VZ, Rosetta on)\x1b[0m" in colored
    assert strip_ansi(colored) == plain


def test_wide_panel_has_only_the_heading_and_logo_on_the_left() -> None:
    lines = render_panel(_context(), 100, color=ColorMode.NONE)

    left = [line.split("│")[1].strip() for line in lines if line.count("│") == 3]

    assert [cell for cell in left if cell] == [
        "LocalCloud overview",
        *(row.strip() for row in render_cloud(color=ColorMode.NONE)),
    ]


@pytest.mark.parametrize(
    ("width", "expected"),
    [
        (100, ["  Config: built-in defaults (overridable by ./localcloud.yaml)"]),
        (80, ["  Config: built-in defaults", "          (overridable by ./localcloud.yaml)"]),
        (60, ["  Config: built-in defaults", "          (overridable by ./localcloud.yaml)"]),
        (40, ["  Config: built-in defaults", "  (overridable by ./localcloud.yaml)"]),
    ],
)
def test_panel_config_names_the_file_that_overrides_built_in_defaults(
    width: int, expected: list[str]
) -> None:
    panes = _panes(render_panel(_context(), width, color=ColorMode.NONE))
    start = panes.index(expected[0])

    assert panes[start : start + len(expected)] == expected
    with_file = render_panel(_context(config="/tmp/localcloud.yaml"), width)
    assert "overridable" not in "\n".join(with_file)


@pytest.mark.parametrize("width", [100, 80, 60])
def test_panel_shows_the_data_mode_only_when_it_is_not_persistent(width: int) -> None:
    persistent = "\n".join(render_panel(_context(), width, color=ColorMode.NONE))
    ephemeral = "\n".join(
        render_panel(_context(data="ephemeral"), width, color=ColorMode.NONE)
    )

    assert "Data:" not in persistent
    assert "Data: ephemeral" in ephemeral


def test_reporter_writes_the_outcome_after_output_that_follows_settle() -> None:
    stream = TtyBuffer()
    times = iter([0.0, 0.1, 0.2])
    reporter = LifecycleReporter(
        stream=stream,
        environ={"TERM": "xterm-256color"},
        clock=lambda: next(times),
        width=80,
        fps=1,
    )
    reporter.start("Checking Docker…")
    reporter.settle()
    settled = stream.getvalue()
    stream.write("Docker  29.8.1\n")
    reporter.fail("A setup fix failed; see Fixes")

    # The animation is over once settled: its frame is cleared and the cursor is back.
    assert settled.endswith("\x1b[?25h")
    lines = strip_ansi(stream.getvalue()).splitlines()
    assert lines[-2] == "Docker  29.8.1"
    assert lines[-1].startswith("[FAIL] A setup fix failed; see Fixes  ")


def test_non_tty_reporter_marks_a_failure() -> None:
    stream = io.StringIO()
    times = iter([10.0, 10.5])
    reporter = LifecycleReporter(stream=stream, clock=lambda: next(times))
    reporter.start("Checking Docker…")
    reporter.settle()
    reporter.fail("Docker is not running")

    assert stream.getvalue().splitlines() == [
        "Processing   Checking Docker…",
        "[FAIL] Docker is not running  0.5s",
    ]


def test_closing_line_keeps_the_label_and_time_apart_when_narrow() -> None:
    reporter = LifecycleReporter(
        stream=TtyBuffer(),
        environ={"TERM": "xterm-256color", "NO_COLOR": "1"},
        clock=lambda: 0.0,
        width=10,
        fps=1,
    )

    assert reporter._status_line("[OK]", "LocalCloud is ready", "success", 0.0) == "[OK]  0.0s"


def test_resume_restarts_the_animation_a_prompt_paused() -> None:
    stream = TtyBuffer()
    reporter = LifecycleReporter(stream=stream, environ={"TERM": "xterm-256color"}, fps=50)
    reporter.start("Starting…")
    answer = reporter.prompt(["Question context"], "Continue? ", input_stream=io.StringIO("y\n"))
    assert answer == "y"
    assert reporter._thread is None
    reporter.resume()
    assert reporter._thread is not None and reporter._thread.is_alive()
    reporter.resume()  # Already running: nothing changes.
    reporter.close()
    assert reporter._thread is None or not reporter._thread.is_alive()


def test_resume_is_a_no_op_without_a_cursor_or_before_start() -> None:
    plain = LifecycleReporter(stream=io.StringIO())
    plain.start("Starting…")
    plain.resume()
    assert plain._thread is None
    unstarted = LifecycleReporter(stream=TtyBuffer(), environ={"TERM": "xterm-256color"})
    unstarted.resume()
    assert unstarted._thread is None


@pytest.mark.parametrize("command", ["start", "restart"])
def test_lifecycle_summary_shows_the_image_update_beside_the_image(command: str) -> None:
    payload = {
        **PAYLOAD,
        "container": {
            **PAYLOAD.get("container", {}),
            "configured_image": "agentcloud/localcloud:0.1.8-lite",
            "image_status": "available locally",
        },
        "image_update": {
            "action": "reported",
            "summary": "0.1.11-lite is available (this runtime runs 0.1.8-lite); "
            "switch with: lc restart --image agentcloud/localcloud:0.1.11-lite",
        },
    }
    lines = render_summary(command, payload).splitlines()
    labels = [line.split("  ")[0] for line in lines]
    assert labels.index("Image update") == labels.index("Image status") + 1
    row = lines[labels.index("Image update")]
    assert row.startswith("Image update  0.1.11-lite is available (this runtime runs 0.1.8-lite)")


def test_image_update_row_is_absent_without_an_offer() -> None:
    assert "Image update" not in render_summary("start", PAYLOAD)


@pytest.mark.parametrize("command", ["stop", "reset"])
def test_other_commands_keep_their_rows(command: str) -> None:
    assert all(field.path != "image_update.summary" for field in DEFAULT_FIELDS[command])


def test_status_says_when_the_local_floating_tag_is_behind() -> None:
    payload = {
        **PAYLOAD,
        "image_update": {
            "action": "stale",
            "summary": "the local lite image is 0.1.16, Docker Hub's is 0.1.17-lite; "
            "add --pull to refresh it",
        },
    }
    assert "Image update  the local lite image is 0.1.16" in render_summary("status", payload)
