from __future__ import annotations

import json
import os
import random
import re
import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO

from . import __version__
from .constants import DEFAULT_CONFIG_NAME
from .errors import HostError

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MISSING = object()
_BUILT_IN_DEFAULTS = "built-in defaults"
# A localcloud.yaml in the working directory is read before the defaults.
_CONFIG_OVERRIDE_HINT = f"(overridable by ./{DEFAULT_CONFIG_NAME})"
_DOCKER_HOST_SEPARATOR = " · "
_SPINNERS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_CLOUD = (
    "     ╭────╮     ",
    "  ╭──╯    ╰──╮  ",
    " ╭─╯        ╰─╮ ",
    "╭╯            ╰╮",
    "╰──────────────╯",
)
_CLOUD_PERIMETER_COORDS = (
    # Top arch, center to right
    (8, 0), (9, 0), (10, 0),
    # Right shoulder and curve
    (10, 1), (11, 1), (12, 1), (13, 1),
    (12, 2), (13, 2), (14, 2),
    (14, 3), (15, 3),
    # Bottom, right to left
    (15, 4), (14, 4), (13, 4), (12, 4), (11, 4), (10, 4), (9, 4), (8, 4),
    (7, 4), (6, 4), (5, 4), (4, 4), (3, 4), (2, 4), (1, 4), (0, 4),
    # Left curve and shoulder
    (0, 3), (1, 3),
    (1, 2), (2, 2), (3, 2),
    (2, 1), (3, 1), (4, 1), (5, 1),
    # Top arch, left to center
    (5, 0), (6, 0), (7, 0),
)
_CLOUD_COORD_INDEX = {coord: idx for idx, coord in enumerate(_CLOUD_PERIMETER_COORDS)}
_GRADIENT_STOPS = (
    (66, 133, 244),
    (234, 67, 53),
    (251, 188, 4),
    (52, 168, 83),
    (66, 133, 244),
)
_PHASES = (0.0, 0.25, 0.5, 0.75)
_ANSI_256_RAMP = (33, 196, 220, 34, 33)
_ANSI_16_RAMP = (94, 91, 93, 92, 94)
_TRUECOLOR_SEMANTICS = {
    "processing": (34, 211, 238),
    "success": (52, 211, 153),
    "error": (248, 113, 113),
    "warning": (251, 191, 36),
    "label": (96, 165, 250),
    "url": (34, 211, 238),
    "muted": (107, 114, 128),
    "primary": (243, 244, 246),
    "g_blue": (66, 133, 244),
    "g_red": (234, 67, 53),
    "g_yellow": (251, 188, 4),
    "g_green": (52, 168, 83),
    "welcome": (255, 255, 255),
    "section_header": (34, 211, 238),
    "cmd_desc": (209, 213, 219),
    "ctx_config": (192, 132, 252),
}
_ANSI256_SEMANTICS = {
    "processing": 45,
    "success": 48,
    "error": 203,
    "warning": 220,
    "label": 75,
    "url": 45,
    "muted": 245,
    "primary": 255,
    "g_blue": 33,
    "g_red": 196,
    "g_yellow": 220,
    "g_green": 34,
    "welcome": 255,
    "section_header": 45,
    "cmd_desc": 250,
    "ctx_config": 141,
}
_ANSI16_SEMANTICS = {
    "processing": 96,
    "success": 92,
    "error": 91,
    "warning": 93,
    "label": 94,
    "url": 96,
    "muted": 90,
    "primary": 97,
    "g_blue": 94,
    "g_red": 91,
    "g_yellow": 93,
    "g_green": 92,
    "welcome": 97,
    "section_header": 96,
    "cmd_desc": 97,
    "ctx_config": 95,
}

class ColorMode(Enum):
    NONE = "none"
    ANSI16 = "ansi16"
    ANSI256 = "ansi256"
    TRUECOLOR = "truecolor"


@dataclass(frozen=True)
class TerminalCapabilities:
    interactive: bool
    color: ColorMode
    cursor: bool


@dataclass(frozen=True)
class FieldSpec:
    path: str
    label: str
    style: str = "primary"


@dataclass(frozen=True)
class PanelContext:
    data_volume: str
    project: str
    user: str
    services: str | Sequence[str]
    data: str
    config: str | None
    heading: str = "LocalCloud overview"


# The closing [OK] or [FAIL] line reports the outcome, so the status is a row
# only when --fields asks for it.
_STATUS_FIELD = FieldSpec("status", "Status", "status")
_COMMON_FIELDS = (
    FieldSpec("config", "Config", "muted"),
    FieldSpec("data_volume", "Data volume"),
    FieldSpec("origin", "Origin"),
    FieldSpec("project", "Project"),
    FieldSpec("user", "User"),
    FieldSpec("container.configured_image", "Image", "muted"),
    FieldSpec("container.image_status", "Image status", "status"),
    FieldSpec("container.url", "URL", "url"),
    FieldSpec("console", "Console"),
    FieldSpec("services", "Services"),
    FieldSpec("service_sources", "Service sources", "muted"),
    FieldSpec("saved_settings", "Saved settings", "warning"),
    FieldSpec("changed_fields", "Changed", "warning"),
    FieldSpec("reset_scope", "Reset scope", "warning"),
    FieldSpec("warning", "Warning", "warning"),
)
_DOCTOR_FIELDS = (
    # The Docker row also names the Docker host.
    FieldSpec("docker", "Docker", "docker"),
    FieldSpec("default_image", "Image", "image"),
    FieldSpec("ports", "Ports", "ports"),
    FieldSpec("legacy_resources", "Legacy resources", "warning"),
    FieldSpec("legacy_host_state", "Legacy host state", "warning"),
    FieldSpec("legacy_locks", "Legacy locks", "warning"),
    FieldSpec("setup_findings", "Setup", "warning"),
    FieldSpec("fixes", "Fixes"),
    FieldSpec("warning", "Warning", "warning"),
)
_DOCTOR_EXTRA_FIELDS = (
    FieldSpec("docker_host", "Docker host"),
    FieldSpec("cli_version", "CLI version", "muted"),
    FieldSpec("docker_command_path", "Docker command path", "muted"),
    FieldSpec("docker_path", "Docker path"),
    FieldSpec("docker_command", "Docker command"),
    FieldSpec("ports", "Ports", "ports"),
    FieldSpec("port_availability", "Port availability", "muted"),
    FieldSpec("active_runtime", "Active runtime", "muted"),
    FieldSpec("active_runtime_diagnostics", "Active diagnostics", "warning"),
    FieldSpec("image_details", "Image details", "muted"),
    FieldSpec("volume_collisions", "Volume collisions", "warning"),
    FieldSpec("invalid_ownership", "Invalid ownership", "warning"),
    FieldSpec("orphaned_children", "Orphaned containers", "warning"),
)
_CLEANUP_FIELDS = (
    FieldSpec("dry_run", "Dry run", "muted"),
    FieldSpec("docker_resources", "Docker resources", "warning"),
    FieldSpec("orphaned_children", "Orphaned containers", "warning"),
    FieldSpec("active_runtime_stale", "Active runtime stale", "warning"),
    FieldSpec("legacy_host_state", "Legacy host state", "warning"),
    FieldSpec("legacy_locks", "Legacy locks", "warning"),
    FieldSpec("failures", "Failures", "error"),
)
_CONSOLE_FIELDS = (
    FieldSpec("data_volume", "Data volume"),
    FieldSpec("project", "Project"),
    FieldSpec("user", "User"),
    FieldSpec("url", "URL", "url"),
)
_EXTRA_COMMON = (
    FieldSpec("config", "Config", "muted"),
    FieldSpec("container.name", "Container", "muted"),
    FieldSpec("container.id", "Container ID", "muted"),
    FieldSpec("container.state", "State", "status"),
    FieldSpec("container.image_status", "Image status", "status"),
    FieldSpec("container.actual_image", "Actual image", "muted"),
    FieldSpec("ports", "Ports", "ports"),
    FieldSpec("port_availability", "Port availability", "muted"),
    FieldSpec("port_mappings", "Port mappings", "muted"),
    FieldSpec("data", "Data", "muted"),
    FieldSpec("network.name", "Network", "muted"),
    FieldSpec("mount.source", "Mounted volume", "muted"),
    FieldSpec("ownership", "Ownership", "muted"),
    FieldSpec("drift", "Drift", "warning"),
    FieldSpec("sdk_env", "SDK environment", "muted"),
    FieldSpec("mcp.command", "MCP command", "muted"),
    FieldSpec("mcp.args", "MCP arguments", "muted"),
    FieldSpec("mcp.direct_url", "MCP URL", "url"),
    FieldSpec("mcp.headers", "MCP headers", "muted"),
    FieldSpec("logs", "Logs", "muted"),
)

# start and restart also say when a newer version of the runtime's image
# exists, or that they switched to it (image_updates.py), beside the image.
_LIFECYCLE_FIELDS = tuple(
    row
    for field in _COMMON_FIELDS
    for row in (
        (field, FieldSpec("image_update.summary", "Image update", "warning"))
        if field.path == "container.image_status"
        else (field,)
    )
)

DEFAULT_FIELDS: Mapping[str, tuple[FieldSpec, ...]] = {
    "start": _LIFECYCLE_FIELDS,
    "restart": _LIFECYCLE_FIELDS,
    "reset": _COMMON_FIELDS,
    "stop": (
        *tuple(
            field
            for field in _COMMON_FIELDS
            if field.path
            not in {"project", "user", "changed_fields", "reset_scope"}
        ),
        FieldSpec("container.name", "Container", "muted"),
        FieldSpec("container.id", "Container ID", "muted"),
    ),
    "status": tuple(
        FieldSpec(field.path, field.label, "image")
        if field.path == "container.configured_image"
        else field
        for field in (
            *_COMMON_FIELDS[:7],
            FieldSpec("ports", "Ports", "ports"),
            *_COMMON_FIELDS[7:],
            FieldSpec("image_update.summary", "Image update", "warning"),
        )
        if field.path
        not in {
            "project",
            "user",
            "container.image_status",
            "changed_fields",
            "reset_scope",
        }
    ),
    "doctor": _DOCTOR_FIELDS,
    "cleanup": _CLEANUP_FIELDS,
    "console": _CONSOLE_FIELDS,
}
ALLOWED_FIELDS: Mapping[str, tuple[FieldSpec, ...]] = {
    command: (
        tuple(dict.fromkeys((*defaults, _STATUS_FIELD, *_DOCTOR_EXTRA_FIELDS)))
        if command == "doctor"
        else (*defaults, _STATUS_FIELD)
        if command == "cleanup"
        else tuple(dict.fromkeys((*defaults, _STATUS_FIELD, *_EXTRA_COMMON)))
    )
    for command, defaults in DEFAULT_FIELDS.items()
}


def strip_ansi(value: str) -> str:
    if "\x1b" not in value:
        return value
    return _ANSI.sub("", value)


def visible_width(value: str) -> int:
    return sum(_character_width(char) for char in strip_ansi(value))


def _character_width(char: str) -> int:
    if char in {"\n", "\r"} or unicodedata.combining(char):
        return 0
    if unicodedata.category(char) in {"Cf", "Cc"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1


def _centered(text: str, width: int) -> str:
    """Pad `text` with spaces to center it within `width` visible columns.
    ANSI styling on `text` doesn't affect the padding math since
    `visible_width` already strips it."""
    slack = width - visible_width(text)
    pad = slack // 2
    return " " * pad + text + " " * (slack - pad)


def truncate_visible(value: str, width: int) -> str:
    plain = strip_ansi(value)
    if width <= 0:
        return ""
    total = sum(_character_width(char) for char in plain)
    if total <= width:
        return plain
    if width == 1:
        return "…"
    budget = width - 1
    used = 0
    result: list[str] = []
    for char in plain:
        char_width = _character_width(char)
        if used + char_width > budget:
            break
        result.append(char)
        used += char_width
    return "".join(result) + "…"



def terminal_capabilities(stream: TextIO, environ: Mapping[str, str] | None = None) -> TerminalCapabilities:
    selected = os.environ if environ is None else environ
    interactive = bool(getattr(stream, "isatty", lambda: False)())
    dumb = selected.get("TERM", "").lower() == "dumb"
    cursor = interactive and not dumb
    if not interactive or dumb or selected.get("NO_COLOR") is not None:
        color = ColorMode.NONE
    elif "truecolor" in selected.get("COLORTERM", "").lower() or "24bit" in selected.get("COLORTERM", "").lower():
        color = ColorMode.TRUECOLOR
    elif "256color" in selected.get("TERM", "").lower():
        color = ColorMode.ANSI256
    else:
        color = ColorMode.ANSI16
    return TerminalCapabilities(interactive=interactive, color=color, cursor=cursor)


def _terminal_width(stream: TextIO) -> int:
    try:
        return os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, OSError, ValueError):
        return shutil.get_terminal_size((80, 24)).columns


def terminal_width(stream: TextIO) -> int:
    return _terminal_width(stream)


def style_text(value: str, role: str, color: ColorMode, *, bold: bool = False) -> str:
    if color is ColorMode.NONE:
        return value
    code = _semantic_code(role, color)
    prefix = "\x1b[1m" if bold else ""
    return f"{prefix}{code}{value}\x1b[0m"


def _semantic_code(role: str, color: ColorMode) -> str:
    role = role.lower()
    if color is ColorMode.TRUECOLOR:
        rgb = _TRUECOLOR_SEMANTICS.get(role, _TRUECOLOR_SEMANTICS["primary"])
        return f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"
    if color is ColorMode.ANSI256:
        code = _ANSI256_SEMANTICS.get(role, _ANSI256_SEMANTICS["primary"])
        return f"\x1b[38;5;{code}m"
    code = _ANSI16_SEMANTICS.get(role, _ANSI16_SEMANTICS["primary"])
    return f"\x1b[{code}m"


def parse_fields(values: Sequence[str] | None) -> list[str]:
    paths: list[str] = []
    for value in values or ():
        for item in value.split(","):
            path = item.strip()
            if not path:
                raise ValueError("Field paths must not be empty")
            if path not in paths:
                paths.append(path)
    return paths


def valid_field_paths(command: str) -> tuple[str, ...]:
    return tuple(field.path for field in ALLOWED_FIELDS.get(command, ()))


def validate_fields(command: str, requested: Sequence[str]) -> None:
    valid = set(valid_field_paths(command))
    invalid = [path for path in requested if path not in valid]
    if invalid:
        raise HostError(
            "invalid_output_field",
            f"Unsupported summary field for {command}: {', '.join(invalid)}",
            {"fields": invalid, "valid_fields": sorted(valid)},
        )


def _wrap_visible(value: str, width: int) -> list[str]:
    if not value:
        return [""]
    lines: list[str] = []
    remaining = value
    while True:
        used = 0
        cut = 0
        overflow = False
        for index, char in enumerate(remaining):
            char_width = _character_width(char)
            if index and used + char_width > width:
                overflow = True
                break
            used += char_width
            cut = index + 1
        if not overflow:
            lines.append(remaining)
            break
        candidate = remaining[:cut]
        comma_break = candidate.rfind(", ")
        space_break = candidate.rfind(" ")
        if comma_break > 0:
            split = comma_break + 1
        elif space_break > 0:
            split = space_break
        else:
            split = cut
        lines.append(remaining[:split].rstrip())
        remaining = remaining[split:].lstrip()
    return lines



def render_summary(
    command: str,
    payload: Mapping[str, Any],
    requested: Sequence[str] = (),
    *,
    color: ColorMode = ColorMode.NONE,
    width: int | None = None,
) -> str:
    validate_fields(command, requested)
    allowed = {field.path: field for field in ALLOWED_FIELDS.get(command, ())}
    fields = [
        field
        for field in DEFAULT_FIELDS.get(command, ())
        if not (
            command == "stop"
            and payload.get("status") != "stopped"
            and field.path in {"container.name", "container.id"}
        )
    ]
    present = {field.path for field in fields}
    fields.extend(allowed[path] for path in requested if path not in present)
    resolved: list[tuple[FieldSpec, Any]] = []
    for field in fields:
        value = _resolve_path(payload, field.path)
        if value is _MISSING and field.path == "ports":
            port_avail = _resolve_path(payload, "port_availability")
            port_maps = _resolve_path(payload, "port_mappings")
            if port_avail is not _MISSING and isinstance(port_avail, Mapping):
                value = _format_port_availability(port_avail)
            elif port_maps is not _MISSING and isinstance(port_maps, (list, tuple)):
                value = _format_port_mappings(port_maps)
        if value is _MISSING or value is None or value == [] or value == {}:
            continue
        if field.path == "ports":
            if isinstance(value, Mapping):
                value = _format_port_availability(value)
            elif isinstance(value, (list, tuple)):
                value = _format_port_mappings(value)
        if command == "status" and field.path == "container.configured_image":
            actual = _resolve_path(payload, "container.actual_image")
            if actual is not _MISSING and actual:
                value = actual
            formatted = _resolve_path(payload, "container.image_details.formatted")
            if formatted is not _MISSING and formatted:
                value = f"{value} {formatted}"
        if field.path == "setup_findings" and isinstance(value, (list, tuple)):
            value = "\n".join(
                line for finding in value for line in finding_lines(finding)
            )
        if field.path == "fixes" and isinstance(value, (list, tuple)):
            value = "\n".join(fix_outcome_lines(value))
        if command == "doctor" and field.path == "docker":
            docker_cmd_path = _resolve_path(payload, "docker_command_path")
            if docker_cmd_path is not _MISSING and docker_cmd_path:
                value = f"{value} ({docker_cmd_path})"
            docker_host = _resolve_path(payload, "docker_host")
            if docker_host is not _MISSING and docker_host and docker_host != "unknown":
                value = f"{value}{_DOCKER_HOST_SEPARATOR}{docker_host}"
        if field.path == "config" and value == _BUILT_IN_DEFAULTS:
            value = f"{value} {_CONFIG_OVERRIDE_HINT}"
        if field.style == "status":
            value = _human_status(value)
        resolved.append((field, value))
    if not resolved:
        return ""
    natural_label_width = max(len(field.label) for field, _ in resolved)
    label_width = (
        natural_label_width
        if width is None
        else min(natural_label_width, max(1, width - 4))
    )
    value_width = None if width is None else max(2, width - label_width - 2)
    lines: list[str] = []
    for field, value in resolved:
        label_text = truncate_visible(field.label, label_width).ljust(label_width)
        label = style_text(label_text, "label", color, bold=True)
        value_text = _format_value(value)
        role = _value_role(field, value)
        first_line = True
        for logical_line in value_text.splitlines() or [""]:
            value_lines = (
                [logical_line]
                if value_width is None
                else _wrap_visible(strip_ansi(logical_line), value_width)
            )
            for value_line in value_lines:
                if field.style == "image":
                    rendered_value = _render_image_value(value_line, color)
                elif field.style == "docker":
                    rendered_value = _render_docker_value(value_line, color)
                elif field.style == "ports":
                    rendered_value = _render_ports_value(value_line, color)
                else:
                    rendered_value = style_text(value_line, role, color)
                rendered_label = label if first_line else " " * label_width
                lines.append(f"{rendered_label}  {rendered_value}")
                first_line = False
    return "\n".join(lines)


def _format_port_numbers(ports: Sequence[int]) -> str:
    if not ports:
        return ""
    sorted_ports = sorted(set(ports))
    ranges: list[str] = []
    start = sorted_ports[0]
    prev = start
    for p in sorted_ports[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append(f"{start}-{prev}" if prev > start else str(start))
            start = p
            prev = p
    ranges.append(f"{start}-{prev}" if prev > start else str(start))
    return ", ".join(ranges)


def _format_port_availability(diag: Mapping[str, Any]) -> str:
    status = diag.get("status", "available")
    canonical = diag.get("canonical_ports", ())
    canon_str = _format_port_numbers(canonical) or "5380-5405"
    if status == "in_use_by_localcloud":
        lc_ports = diag.get("localcloud_ports", ())
        containers = sorted(
            {
                p.get("container")
                for p in lc_ports
                if isinstance(p, Mapping) and p.get("container")
            }
        )
        c_desc = f"in use by {', '.join(containers)}" if containers else "in use by LocalCloud"
        return f"{canon_str} ({c_desc})"
    if status == "available":
        return f"{canon_str} (available)"
    if status == "conflict_with_alternative":
        alt = diag.get("alternative_range", ())
        alt_str = _format_port_numbers(alt)
        occupied = describe_port_owners(diag.get("occupied_ports", ()))
        occ_str = f" occupied: {occupied};" if occupied else ""
        return f"{canon_str} (conflict;{occ_str} fallback {alt_str} available)"
    if status == "conflict":
        occupied = describe_port_owners(diag.get("occupied_ports", ()))
        occ_str = f" ({occupied} in use)" if occupied else ""
        return f"{canon_str} (conflict{occ_str}; no fallback range available)"
    return canon_str


def describe_port_owners(occupied: Sequence[Mapping[str, Any]]) -> str:
    """Busy ports and who holds them, such as "5380 (ssh, pid 63006), 5381"."""
    return ", ".join(
        f"{item['port']} ({item['owner']})" if item.get("owner") else str(item["port"])
        for item in occupied
        if isinstance(item, Mapping) and "port" in item
    )


def _format_port_mappings(mappings: Sequence[Mapping[str, Any]]) -> str:
    if not mappings:
        return ""
    host_ports: list[int] = []
    container_ports: list[int] = []
    same = True
    for m in mappings:
        hp = m.get("host_port")
        cp_str = m.get("container_port")
        try:
            cp = int(cp_str) if cp_str is not None else None
        except (ValueError, TypeError):
            cp = None
        if hp is not None:
            host_ports.append(hp)
        if cp is not None:
            container_ports.append(cp)
        if hp != cp:
            same = False

    if not host_ports:
        return ""

    host_str = _format_port_numbers(host_ports)
    if same:
        return host_str
    container_str = _format_port_numbers(container_ports)
    if container_str and container_str != host_str:
        return f"{host_str} -> {container_str}"
    return host_str


def _render_ports_value(value: str, color: ColorMode) -> str:
    if "conflict" in value.lower():
        return style_text(value, "warning", color)
    split = value.find(" (")
    if split == -1:
        return style_text(value, "primary", color)
    name, suffix = value[:split], value[split:]
    if "available" in suffix:
        return style_text(name, "primary", color) + style_text(suffix, "success", color)
    return style_text(name, "primary", color) + style_text(suffix, "muted", color)


def _render_image_value(value: str, color: ColorMode) -> str:
    split = value.find(" (")
    if split == -1:
        return style_text(value, "primary", color)
    name, suffix = value[:split], value[split:]
    return style_text(name, "primary", color) + style_text(suffix, "muted", color)


def _render_docker_value(value: str, color: ColorMode) -> str:
    """The Docker engine and, after the separator, the Docker host."""
    return style_text(_DOCKER_HOST_SEPARATOR, "muted", color).join(
        _render_image_value(part, color)
        for part in value.split(_DOCKER_HOST_SEPARATOR)
    )


def _resolve_path(payload: Mapping[str, Any], path: str) -> Any:
    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        if all(not isinstance(item, (Mapping, list, tuple)) for item in value):
            return ", ".join(_format_value(item) for item in value)
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return str(value)


_HUMAN_STATUSES = {
    "running": "Running",
    "ready": "Ready",
    "started": "Running",
    "already running": "Running",
    "restarted": "Running",
    "reconfigured": "Running",
    "opened": "Opened",
    "stopped": "Stopped",
    "not running": "Not running",
    "not created": "Not created",
    "unhealthy": "Unhealthy",
    "absent": "Absent",
    "reset": "Reset",
    "ok": "OK",
    "partial": "Partial",
}


def _human_status(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    normalized = value.strip().lower().replace("_", " ")
    return _HUMAN_STATUSES.get(normalized, normalized.capitalize())


def _value_role(field: FieldSpec, value: Any) -> str:
    if field.style != "status":
        return field.style
    normalized = str(value).strip().lower().replace("_", " ")
    if normalized in {
        "running",
        "ready",
        "started",
        "already running",
        "restarted",
        "reconfigured",
        "opened",
        "ok",
        "reset",
        "available locally",
    }:
        return "success"
    if normalized in {
        "stopped",
        "not running",
        "not created",
        "absent",
        "partial",
        "not available locally",
    }:
        return "warning"
    if normalized in {"error", "failed", "unhealthy", "dead"}:
        return "error"
    return "primary"


def _usd(value: Any) -> str:
    return f"${float(value):,.2f}" if isinstance(value, (int, float)) else "-"


def _number(value: Any) -> str:
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.4g}"
    return f"{int(value):,}" if isinstance(value, (int, float)) else str(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]], right: Sequence[int] = ()) -> list[str]:
    widths = [max(len(str(row[i])) for row in [headers, *rows]) for i in range(len(headers))]

    def line(row: Sequence[str]) -> str:
        cells = [
            str(cell).rjust(widths[i]) if i in right else str(cell).ljust(widths[i])
            for i, cell in enumerate(row)
        ]
        return ("  " + "  ".join(cells)).rstrip()

    return [line(headers), *(line(row) for row in rows)]


def render_usage_estimate(estimate: Mapping[str, Any]) -> str:
    """The savings estimate (GET /usage/estimate) as plain text.

    Reads only the documented answer fields; a missing one is left out."""
    lines: list[str] = []
    label = estimate.get("label")
    lines.append("Savings estimate: list price, not an invoice (nobody was charged)")
    if label:
        lines.append(str(label))
    lines.append("")
    scope = estimate.get("scope")
    if scope == "all_projects":
        projects = estimate.get("projects") or []
        lines.append(f"Scope:    all projects ({', '.join(map(str, projects)) or 'none'})")
    elif estimate.get("project_id"):
        lines.append(f"Scope:    project {estimate['project_id']}")
    lines.append(f"Region:   {estimate.get('region', '-')}")
    catalog = estimate.get("catalog") or {}
    if catalog:
        age = catalog.get("age_days")
        lines.append(
            f"Catalog:  {catalog.get('version', '-')} (prices retrieved {catalog.get('retrieved_at', '-')}"
            + (f", {age} days old" if age is not None else "")
            + f", {catalog.get('source', '-')})"
        )
        for name in catalog.get("overrides") or []:
            lines.append(f"          price overridden: {name}")
    period = estimate.get("period") or {}
    since = period.get("since")
    lines.append(
        f"Period:   since {since} until {period.get('until', '-')}"
        if since
        else "Period:   nothing measured yet"
    )
    lines.append("")
    lines.append(f"Estimated total:  {_usd(estimate.get('total_usd'))}")
    lines.append(f"  List price:     {_usd(estimate.get('list_price_usd'))}")
    free = _usd(estimate.get("free_tier_usd"))
    lines.append(
        f"  Free tiers:     -{free}"
        if estimate.get("free_tiers_applied", True)
        else f"  Free tiers:     not applied ({free})"
    )
    lines.append(
        f"  Priced meters: {estimate.get('priced_meters', 0)}, unpriced: {estimate.get('unpriced_meters', 0)}"
    )

    services = [s for s in estimate.get("services") or [] if isinstance(s, Mapping)]
    if services:
        lines += ["", "Services"]
        lines += _table(
            ["Service", "Cost", "Priced meters", "Since"],
            [
                [
                    str(svc.get("name") or svc.get("id", "")),
                    _usd(svc.get("total_usd")),
                    str(sum(1 for m in svc.get("meters") or [] if m.get("priced"))),
                    str(svc.get("since") or "-"),
                ]
                for svc in services
            ],
            right=(1, 2),
        )
        detail_rows = [
            [
                str(svc.get("id", "")) + "/" + str(m.get("name", "")),
                _number(m.get("quantity", 0)) + (f" {m['unit']}" if m.get("unit") else ""),
                _number(m["free_quantity"]) if m.get("free_quantity") is not None else "-",
                _usd(m.get("cost_usd")),
            ]
            for svc in services
            for m in svc.get("meters") or []
            if m.get("priced") and m.get("quantity")
        ]
        if detail_rows:
            lines += ["", "Priced meters with usage (quantity; free amount in the billing unit)"]
            lines += _table(["Meter", "Quantity", "Free", "Cost"], detail_rows, right=(3,))

    unpriced = [
        (svc.get("id", ""), m)
        for svc in services
        for m in svc.get("meters") or []
        if not m.get("priced") and m.get("status") == "unpriced"
    ]
    if unpriced:
        lines += ["", "Unpriced meters (Google bills these, the estimate cannot price them)"]
        for service_id, m in unpriced:
            lines.append(f"  {service_id}/{m.get('name', '')}: {m.get('reason', 'no reason given')}")

    not_estimated = [
        (svc.get("id", ""), item)
        for svc in services
        for item in svc.get("not_estimated") or []
    ]
    if not_estimated:
        lines += ["", "Not measured by LocalCloud, so not estimated"]
        for service_id, item in not_estimated:
            unit = f" ({item['unit']})" if item.get("unit") else ""
            lines.append(f"  {service_id}: {item.get('item', '')}{unit}")

    modelled = estimate.get("not_modelled") or []
    if modelled:
        lines += ["", "Not modelled"]
        lines += [f"  {item}" for item in modelled]
    assumptions = estimate.get("assumptions") or []
    if assumptions:
        lines += ["", "Assumptions"]
        lines += [f"  {item}" for item in assumptions]
    lines += ["", "Use --json for every field, including each meter's price, SKU and pricing page."]
    return "\n".join(lines)


def render_json(value: Any, *, color: ColorMode = ColorMode.NONE) -> str:
    plain = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)
    if color is ColorMode.NONE:
        return plain
    token = re.compile(r'("(?:\\.|[^"\\])*")(?=\s*:)|("(?:\\.|[^"\\])*")|\b(true|false)\b|\b(null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')

    def replace(match: re.Match[str]) -> str:
        value_text = match.group(0)
        if match.group(1) is not None:
            role = "label"
        elif match.group(2) is not None:
            role = "success"
        elif match.group(3) is not None:
            role = "warning"
        elif match.group(4) is not None:
            role = "muted"
        else:
            role = "processing"
        return style_text(value_text, role, color)

    return token.sub(replace, plain)


_CONCISE_ERROR_FIELDS = {
    "cause",
    "command",
    "config",
    "container",
    "container_id",
    "data",
    "data_volume",
    "docker_host",
    "exit_code",
    "field",
    "fields",
    "image",
    "last_error",
    "network",
    "project",
    "resource",
    "state",
    "steps",
    "timeout_seconds",
    "url",
    "user",
    "valid_fields",
    "value",
}


def _wrap_scalar_sequence(value: Sequence[Any], width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for item in value:
        rendered = _format_value(item)
        candidate = rendered if not current else f"{current}, {rendered}"
        if current and visible_width(candidate) > width:
            lines.append(current + ",")
            current = rendered
        else:
            current = candidate
    if current or not lines:
        lines.append(current)
    return lines


def finding_lines(finding: Mapping[str, Any]) -> list[str]:
    """A setup finding (host_checks.Finding.to_dict()) as display lines."""
    lines = [str(finding.get("message") or finding.get("id") or "")]
    fix = finding.get("fix")
    if isinstance(fix, Mapping):
        lines.append(f"Fix: {fix.get('summary')}; run 'lc doctor --fix'")
    lines.extend(f"Step: {step}" for step in finding.get("steps") or ())
    return lines


def fix_outcome_lines(outcomes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Setup fix outcomes (applied, declined or failed) as display lines."""
    lines: list[str] = []
    for outcome in outcomes:
        line = f"{str(outcome.get('status')).capitalize()}: {outcome.get('summary')}"
        if outcome.get("status") == "failed":
            line += f" ('{outcome.get('command')}' exited with {outcome.get('exit_code')})"
        lines.append(line)
    return lines


def render_findings(
    findings: Sequence[Mapping[str, Any]],
    *,
    color: ColorMode = ColorMode.NONE,
    skip_message: str | None = None,
) -> str:
    """Setup findings printed under a failed or erroring command's output.

    ``skip_message`` is the error printed above: a finding's message and steps
    it already contains are dropped, keeping the fix.
    """
    label_text = "Setup"
    indent = " " * (len(label_text) + 2)
    lines: list[str] = []
    for finding in findings:
        role = "error" if finding.get("severity") == "error" else "warning"
        first, *rest = finding_lines(finding)
        if skip_message and skip_message.startswith(first):
            rest = [line for line in rest if line.removeprefix("Step: ") not in skip_message]
            first, rest = (rest[0], rest[1:]) if rest else ("", [])
        if not first:
            continue
        label = style_text(label_text, role, color, bold=True)
        lines.append(f"{label}  {style_text(first, role, color)}")
        lines.extend(f"{indent}{style_text(line, 'muted', color)}" for line in rest)
    return "\n".join(lines)


def render_error(error: HostError, *, color: ColorMode = ColorMode.NONE) -> str:
    heading = style_text(f"Error [{error.code}]", "error", color, bold=True)
    lines = [f"{heading} {error.message}"]
    for key, value in error.details.items():
        scalar = isinstance(value, (str, int, float, bool))
        scalar_sequence = isinstance(value, (list, tuple)) and all(
            isinstance(item, (str, int, float, bool)) for item in value
        )
        if key not in _CONCISE_ERROR_FIELDS or not (scalar or scalar_sequence):
            continue
        label_text = key.replace("_", " ").title()
        label = style_text(label_text, "label", color, bold=True)
        formatted = _format_value(value).replace("\n", " ")
        if scalar_sequence:
            # Steps are commands to copy: one per line, never joined or wrapped.
            wrapped = (
                [_format_value(item) for item in value] or [""]
                if key == "steps"
                else _wrap_scalar_sequence(value, 160)
            )
            lines.append(f"{label}: {style_text(wrapped[0], 'muted', color)}")
            indent = " " * (visible_width(label_text) + 2)
            lines.extend(
                f"{indent}{style_text(part, 'muted', color)}"
                for part in wrapped[1:]
            )
        else:
            rendered = truncate_visible(formatted, 160)
            lines.append(f"{label}: {style_text(rendered, 'muted', color)}")
    diagnostics = error.details.get("diagnostics")
    if isinstance(diagnostics, Mapping):
        lines.extend(_render_start_diagnostics(error.details, diagnostics, color))
    return "\n".join(lines)


# Diagnostics of a runtime container that failed to start, in the order shown.
_DIAGNOSTIC_FIELDS = (
    ("exit_code", "Exit Code"),
    ("start_refused", "Start Refused"),
    ("oom_killed", "OOM Killed"),
    ("docker_error", "Docker Error"),
    ("image", "Image"),
    ("image_id", "Image Id"),
    ("image_digest", "Image Digest"),
    ("cli_version", "CLI Version"),
)
_DIAGNOSTIC_LOG_LINES = 10


def _render_start_diagnostics(
    details: Mapping[str, Any], diagnostics: Mapping[str, Any], color: ColorMode
) -> list[str]:
    """The diagnostics fields the details did not already show, then the
    newest log lines (`--verbose` prints the whole redacted tail)."""
    lines: list[str] = []
    for key, label_text in _DIAGNOSTIC_FIELDS:
        value = diagnostics.get(key)
        if value is None or value == "" or details.get(key) == value:
            continue
        label = style_text(label_text, "label", color, bold=True)
        rendered = truncate_visible(_format_value(value).replace("\n", " "), 160)
        lines.append(f"{label}: {style_text(rendered, 'muted', color)}")
    tail = diagnostics.get("logs_tail")
    if isinstance(tail, str) and tail.strip():
        newest = tail.splitlines()[-_DIAGNOSTIC_LOG_LINES:]
        label = style_text("Last Log Lines", "label", color, bold=True)
        lines.append(f"{label}:")
        lines.extend(
            f"  {style_text(truncate_visible(line, 200), 'muted', color)}"
            for line in newest
        )
    return lines


def render_cloud(
    *,
    phase: float = 0.0,
    progress: float = 1.0,
    color: ColorMode = ColorMode.NONE,
) -> tuple[str, ...]:
    if color is ColorMode.NONE:
        return _CLOUD
    total_coords = len(_CLOUD_PERIMETER_COORDS)
    eased = 1 - (1 - min(1.0, max(0.0, progress))) ** 3
    sweep = (1 - eased) * 2.5
    shine_pos = (progress * 2.0) % 1.0
    shine_strength = (1 - eased) ** 1.5
    rendered: list[str] = []
    for y, line in enumerate(_CLOUD):
        pieces: list[str] = []
        for x, char in enumerate(line):
            if char == " ":
                pieces.append(char)
                continue
            idx = _CLOUD_COORD_INDEX.get((x, y), 0)
            base = idx / max(1, total_coords)
            position = (base + phase + sweep) % 1.0
            rgb = _gradient_rgb(position)
            distance = abs(position - shine_pos)
            distance = min(distance, 1 - distance)
            intensity = max(0.0, 1 - distance / 0.16) * shine_strength
            if intensity:
                rgb = tuple(round(channel + (255 - channel) * intensity) for channel in rgb)
            pieces.append(_gradient_escape(position, rgb, color) + char + "\x1b[0m")
        rendered.append("".join(pieces))
    return tuple(rendered)


def _gradient_rgb(position: float) -> tuple[int, int, int]:
    if not _GRADIENT_STOPS:
        return (0, 0, 0)
    last_index = max(0, len(_GRADIENT_STOPS) - 2)
    try:
        scaled = (position % 1.0) * (len(_GRADIENT_STOPS) - 1)
        index = min(last_index, int(scaled))
    except (TypeError, OverflowError, ValueError):
        index = 0
        fraction = 0.0
        left = _GRADIENT_STOPS[index]
        right = _GRADIENT_STOPS[index + 1]
        return (
            round((left[0] + right[0]) / 2),
            round((left[1] + right[1]) / 2),
            round((left[2] + right[2]) / 2),
        )
    fraction = scaled - index
    left = _GRADIENT_STOPS[index]
    right = _GRADIENT_STOPS[index + 1]
    return (
        round(left[0] + (right[0] - left[0]) * fraction),
        round(left[1] + (right[1] - left[1]) * fraction),
        round(left[2] + (right[2] - left[2]) * fraction),
    )


def _gradient_escape(position: float, rgb: tuple[int, int, int], color: ColorMode) -> str:
    if color is ColorMode.TRUECOLOR:
        return f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"
    ramp = _ANSI_256_RAMP if color is ColorMode.ANSI256 else _ANSI_16_RAMP
    index = min(len(ramp) - 1, round((position % 1.0) * (len(ramp) - 1)))
    return f"\x1b[38;5;{ramp[index]}m" if color is ColorMode.ANSI256 else f"\x1b[{ramp[index]}m"


_ALL_SUPPORTED_SERVICES = (
    ("storage", "Storage", "g_blue", True),
    ("pubsub", "Pub/Sub", "g_red", True),
    ("firestore", "Firestore", "g_blue", False),
    ("bigtable", "Bigtable", "g_blue", True),
    ("spanner", "Spanner", "g_blue", True),
    ("bigquery", "BigQuery", "g_yellow", True),
    ("cloudsql", "Cloud SQL", "g_blue", True),
    ("alloydb", "AlloyDB", "g_blue", True),
    ("memorystore", "Memorystore", "g_red", True),
    ("dataproc", "Dataproc", "g_yellow", True),
    ("tasks", "Tasks", "g_red", True),
    ("scheduler", "Scheduler", "g_blue", True),
    ("functions", "Functions", "g_yellow", True),
    ("cloudrun", "Cloud Run", "g_blue", False),
    ("compute", "Compute", "g_blue", True),
    ("gke", "GKE", "g_blue", False),
    ("workflows", "Workflows", "g_blue", True),
    ("vertexai", "Vertex AI", "g_yellow", False),
    ("sheets", "Sheets", "g_green", True),
    ("kms", "KMS", "g_yellow", True),
    ("secrets", "Secrets", "g_green", True),
    ("iam", "IAM", "g_yellow", True),
    ("logging", "Logging", "g_green", True),
    ("monitoring", "Monitoring", "g_green", True),
    ("resourcemanager", "Resource Mgr", "g_blue", True),
    ("serviceusage", "Service Usage", "g_blue", True),
    ("billing", "Billing", "g_green", True),
)
_ALL_SERVICES_ROW1 = _ALL_SUPPORTED_SERVICES[:14]
_ALL_SERVICES_ROW2 = _ALL_SUPPORTED_SERVICES[14:]
_SERVICE_ALIASES = {
    "gcs": "storage",
    "secretmanager": "secrets",
    "cloudtasks": "tasks",
    "cloudscheduler": "scheduler",
    "cloudfunctions": "functions",
    "cloudrun": "cloudrun",
    "run": "cloudrun",
    "computeengine": "compute",
    "gce": "compute",
    "cloudiam": "iam",
    "cloudresourcemanager": "resourcemanager",
    "crm": "resourcemanager",
    "cloudbilling": "billing",
    "cloudlogging": "logging",
    "cloudmonitoring": "monitoring",
    "redis": "memorystore",
    "valkey": "memorystore",
    "cloudworkflows": "workflows",
    "vertex": "vertexai",
    "cloudkms": "kms",
    "sql": "cloudsql",
}


def _normalize_service(value: str) -> str:
    normalized = value.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    return _SERVICE_ALIASES.get(normalized, normalized)


def _resolve_all_services(
    services: str | Sequence[str],
) -> list[tuple[str, str, bool]]:
    enabled: set[str] | None
    if isinstance(services, str):
        service_list = [
            _normalize_service(service)
            for service in services.split(",")
            if service.strip()
        ]
    else:
        service_list = [_normalize_service(service) for service in services]
    if not service_list or service_list == ["default"]:
        enabled = None
    elif service_list == ["all"]:
        enabled = {key for key, _, _, _ in _ALL_SUPPORTED_SERVICES}
    else:
        enabled = set(service_list)

    return [
        (name, role, default_enabled if enabled is None else key in enabled)
        for key, name, role, default_enabled in _ALL_SUPPORTED_SERVICES
    ]


def _resolve_services_rows(
    services: str | Sequence[str],
) -> tuple[list[tuple[str, str, bool]], list[tuple[str, str, bool]]]:
    all_resolved = _resolve_all_services(services)
    mid = (len(all_resolved) + 1) // 2
    return all_resolved[:mid], all_resolved[mid:]


def _format_services_row(
    services: Sequence[tuple[str, str, bool]],
    width: int,
    color: ColorMode,
) -> str:
    if not services:
        return " " * width
    items_plain = [
        f"{'●' if enabled else '○'} {name}" for name, _, enabled in services
    ]
    items_styled = [
        f"{style_text('●' if enabled else '○', role if enabled else 'muted', color)} "
        f"{name if enabled else style_text(name, 'muted', color)}"
        for name, role, enabled in services
    ]
    total_plain_len = sum(len(item) for item in items_plain)
    num_items = len(services)
    prefix = "  "
    available = width - len(prefix)
    if available >= total_plain_len + (num_items - 1) * 2:
        gap_size = (
            (available - total_plain_len) // (num_items - 1)
            if num_items > 1
            else 1
        )
        remainder = (
            (available - total_plain_len) % (num_items - 1)
            if num_items > 1
            else 0
        )
        row_styled = prefix
        row_plain = prefix
        for index, (plain, styled) in enumerate(zip(items_plain, items_styled)):
            row_styled += styled
            row_plain += plain
            if index < num_items - 1:
                gap = " " * (gap_size + (1 if index < remainder else 0))
                row_styled += gap
                row_plain += gap
        return row_styled + " " * max(0, width - visible_width(row_plain))
    if available >= total_plain_len + (num_items - 1):
        row_styled = prefix
        row_plain = prefix
        for index, (plain, styled) in enumerate(zip(items_plain, items_styled)):
            row_styled += styled
            row_plain += plain
            if index < num_items - 1:
                row_styled += " "
                row_plain += " "
        return row_styled + " " * max(0, width - visible_width(row_plain))
    fit_plain: list[str] = []
    fit_styled: list[str] = []
    current_width = len(prefix)
    for plain, styled in zip(items_plain, items_styled):
        needed = len(plain) + (1 if fit_plain else 0)
        if current_width + needed > width:
            break
        fit_plain.append(plain)
        fit_styled.append(styled)
        current_width += needed
    row_styled = prefix + " ".join(fit_styled)
    row_plain = prefix + " ".join(fit_plain)
    return row_styled + " " * max(0, width - visible_width(row_plain))


def _format_context_line(
    label: str,
    value: str,
    role: str,
    width: int,
    color: ColorMode,
) -> str:
    prefix = f"  {label}: "
    value_budget = max(1, width - visible_width(prefix))
    rendered_value = truncate_visible(value, value_budget)
    plain = prefix + rendered_value
    padding = " " * max(0, width - visible_width(plain))
    return (
        style_text(prefix, "muted", color)
        + style_text(rendered_value, role, color)
        + padding
    )

def _format_services_summary(
    services: str | Sequence[str],
    width: int,
    color: ColorMode,
) -> str:
    all_svcs = _resolve_all_services(services)
    selected = sum(1 for _, _, enabled in all_svcs if enabled)
    off = len(all_svcs) - selected
    prefix = "  Featured: "
    selected_text = f"● {selected} selected"
    off_text = f"○ {off} off"
    plain = f"{prefix}{selected_text} · {off_text}"
    if visible_width(plain) > width:
        truncated = truncate_visible(plain, width)
        return style_text(truncated, "primary", color) + " " * max(
            0, width - visible_width(truncated)
        )
    padding = " " * (width - visible_width(plain))
    return (
        style_text(prefix, "muted", color)
        + style_text(selected_text, "success", color)
        + style_text(" · ", "muted", color)
        + style_text(off_text, "muted", color)
        + padding
    )


def _format_config_value(config_path: str | Path | None) -> str:
    if not config_path:
        return _BUILT_IN_DEFAULTS
    raw_str = str(config_path).strip()
    if not raw_str or raw_str == _BUILT_IN_DEFAULTS:
        return _BUILT_IN_DEFAULTS
    path = Path(config_path)
    try:
        resolved = path.resolve()
        cwd = Path.cwd().resolve()
        if resolved.is_relative_to(cwd):
            rel = resolved.relative_to(cwd)
            return f"./{rel}" if str(rel) != "." else str(rel)
    except Exception:
        pass
    try:
        resolved = path.resolve()
        home = Path.home().resolve()
        if resolved.is_relative_to(home):
            return f"~/{resolved.relative_to(home)}"
    except Exception:
        pass
    return raw_str


def _config_context_rows(
    config: str | Path | None,
    width: int,
    color: ColorMode,
) -> list[str]:
    """The Config line and, for the built-in defaults, the file that overrides them."""
    name = _format_config_value(config)
    if name != _BUILT_IN_DEFAULTS:
        return [_format_context_line("Config", name, "ctx_config", width, color)]
    prefix = "  Config: "
    plain = f"{prefix}{name} {_CONFIG_OVERRIDE_HINT}"
    if visible_width(plain) <= width:
        return [
            style_text(prefix, "muted", color)
            + style_text(name, "ctx_config", color)
            + style_text(f" {_CONFIG_OVERRIDE_HINT}", "muted", color)
            + " " * (width - visible_width(plain))
        ]
    # Too narrow for one line, so the hint goes under the value, or at the
    # margin when it would not fit there either.
    hint = " " * len(prefix) + _CONFIG_OVERRIDE_HINT
    if visible_width(hint) > width:
        hint = truncate_visible(f"  {_CONFIG_OVERRIDE_HINT}", width)
    return [
        _format_context_line("Config", name, "ctx_config", width, color),
        style_text(hint, "muted", color) + " " * max(0, width - visible_width(hint)),
    ]


def _shows_data_mode(context: PanelContext) -> bool:
    # The data volume already says the data is kept; only another mode is news.
    return context.data != "persistent"


def _panel_context_rows(
    context: PanelContext,
    width: int,
    color: ColorMode,
) -> list[str]:
    rows = [
        _format_context_line(
            "Data Volume", context.data_volume, "g_yellow", width, color
        ),
        _format_context_line("Project", context.project, "g_blue", width, color),
        _format_context_line("User", context.user, "g_green", width, color),
    ]
    if _shows_data_mode(context):
        rows.append(_format_context_line("Data", context.data, "primary", width, color))
    rows.extend(_config_context_rows(context.config, width, color))
    rows.append(_format_services_summary(context.services, width, color))
    return rows


def _format_context_pair(
    label1: str,
    val1: str,
    role1: str,
    label2: str,
    val2: str,
    role2: str,
    width: int,
    color: ColorMode,
) -> str:
    part1_lbl = f"  {label1}: "
    part2_lbl = f" {label2}: "
    full_needed = visible_width(part1_lbl) + visible_width(val1) + visible_width(part2_lbl) + visible_width(val2)
    if width >= full_needed:
        gap = " " * (width - full_needed)
        return (
            style_text(part1_lbl, "muted", color)
            + style_text(val1, role1, color)
            + gap
            + style_text(part2_lbl, "muted", color)
            + style_text(val2, role2, color)
        )
    half1 = (width - 1) // 2
    half2 = width - half1
    v1_budget = max(1, half1 - visible_width(part1_lbl))
    v1_trunc = truncate_visible(val1, v1_budget)
    p1_plain = part1_lbl + v1_trunc
    p1_pad = " " * max(0, half1 - visible_width(p1_plain))
    p1_styled = style_text(part1_lbl, "muted", color) + style_text(v1_trunc, role1, color) + p1_pad
    v2_budget = max(1, half2 - visible_width(part2_lbl))
    v2_trunc = truncate_visible(val2, v2_budget)
    p2_plain = part2_lbl + v2_trunc
    p2_pad = " " * max(0, half2 - visible_width(p2_plain))
    p2_styled = style_text(part2_lbl, "muted", color) + style_text(v2_trunc, role2, color) + p2_pad
    return p1_styled + p2_styled


def _footer_tip(box_width: int, color: ColorMode) -> str:
    full_plain = " Tip: Run localcloud guide for AI agent workflows, or lc for the fast alias."
    if box_width >= visible_width(full_plain):
        pad = " " * (box_width - visible_width(full_plain))
        tip_lbl = style_text("Tip:", "section_header", color, bold=True)
        cmd1 = style_text("localcloud guide", "g_blue", color)
        cmd2 = style_text("lc", "g_yellow", color)
        return f" {tip_lbl} Run {cmd1} for AI agent workflows, or {cmd2} for the fast alias.{pad}"
    short_plain = " Tip: Run localcloud guide or lc"
    if box_width >= visible_width(short_plain):
        pad = " " * (box_width - visible_width(short_plain))
        tip_lbl = style_text("Tip:", "section_header", color, bold=True)
        cmd1 = style_text("localcloud guide", "g_blue", color)
        cmd2 = style_text("lc", "g_yellow", color)
        return f" {tip_lbl} Run {cmd1} or {cmd2}{pad}"
    tip_lbl = style_text("Tip:", "section_header", color, bold=True)
    body = truncate_visible("Run localcloud guide or lc", max(1, box_width - 6))
    pad = " " * max(0, box_width - 6 - visible_width(body))
    return f" {tip_lbl} {body}{pad}"


def render_panel(
    context: PanelContext,
    width: int,
    *,
    phase: float = 0.0,
    progress: float = 1.0,
    color: ColorMode = ColorMode.NONE,
) -> list[str]:
    box_width = min(100, max(4, width - 2))
    if width < 40 or box_width < visible_width(_CLOUD[0]) + 2:
        return _minimal_panel(context, box_width, color)
    if width >= 80:
        return _wide_panel(context, box_width, phase, progress, color)
    if width >= 50:
        return _stacked_panel(context, box_width, phase, progress, color)
    return _compact_panel(context, box_width, phase, progress, color)


def _border_title(box_width: int, color: ColorMode) -> str:
    title = f"── LocalCloud v{__version__} "
    inside = truncate_visible(title, box_width - 2)
    plain = "╭" + inside + "─" * max(0, box_width - 2 - visible_width(inside)) + "╮"
    return style_text(plain, "muted", color)


def _border_bottom(box_width: int, color: ColorMode, split: int | None = None) -> str:
    if split is None:
        plain = "╰" + "─" * max(0, box_width - 2) + "╯"
    else:
        plain = "╰" + "─" * split + "┴" + "─" * max(0, box_width - split - 3) + "╯"
    return style_text(plain, "muted", color)


def _wide_panel(
    context: PanelContext,
    box_width: int,
    phase: float,
    progress: float,
    color: ColorMode,
) -> list[str]:
    split_width = 28
    right_width = box_width - split_width - 3
    inside_width = box_width - 2

    heading = truncate_visible(context.heading, split_width - 2)
    left_rows = [
        " " * split_width,
        _centered(style_text(heading, "welcome", color, bold=True), split_width),
        " " * split_width,
    ]
    for line in render_cloud(phase=phase, progress=progress, color=color):
        left_rows.append(_centered(line, split_width))
    left_rows.append(" " * split_width)

    all_services = _resolve_all_services(context.services)
    enabled_count = sum(1 for _, _, enabled in all_services if enabled)
    disabled_count = len(all_services) - enabled_count

    right_rows: list[str] = []
    tips_header = " Top commands"
    right_rows.append(
        style_text(tips_header, "section_header", color, bold=True)
        + " " * max(0, right_width - visible_width(tips_header))
    )
    commands = (
        ("localcloud (or lc)", "g_blue", "status | start | stop | restart"),
        (
            "eval $(lc env)",
            "g_yellow",
            "Exports env vars that redirect cloud service calls to localcloud.",
        ),
    )
    command_column_width = 22 if right_width < 60 else 24
    for command, role, description in commands:
        command_budget = max(1, command_column_width - 2)
        rendered_command = truncate_visible(command, command_budget)
        command_prefix = f"  {rendered_command}"
        command_padding = max(
            1, command_column_width - visible_width(command_prefix)
        )
        command_plain = command_prefix + " " * command_padding
        description_budget = max(1, right_width - visible_width(command_plain))
        rendered_description = truncate_visible(description, description_budget)
        row_plain = command_plain + rendered_description
        right_rows.append(
            f"  {style_text(rendered_command, role, color)}"
            + " " * command_padding
            + style_text(rendered_description, "cmd_desc", color)
            + " " * max(0, right_width - visible_width(row_plain))
        )
    right_rows.append(style_text("─" * right_width, "muted", color))
    context_header = " Context"
    right_rows.append(
        style_text(context_header, "section_header", color, bold=True)
        + " " * max(0, right_width - visible_width(context_header))
    )
    if right_width >= 60:
        right_rows.append(
            _format_context_pair(
                "Data Volume",
                context.data_volume,
                "g_yellow",
                "Project",
                context.project,
                "g_blue",
                right_width,
                color,
            )
        )
        if _shows_data_mode(context):
            right_rows.append(
                _format_context_pair(
                    "User",
                    context.user,
                    "g_green",
                    "Data",
                    context.data,
                    "primary",
                    right_width,
                    color,
                )
            )
        else:
            right_rows.append(
                _format_context_line("User", context.user, "g_green", right_width, color)
            )
    else:
        right_rows.append(
            _format_context_line("Project", context.project, "g_blue", right_width, color)
        )
        right_rows.append(
            _format_context_line("Data Volume", context.data_volume, "g_yellow", right_width, color)
        )
        right_rows.append(
            _format_context_line("User", context.user, "g_green", right_width, color)
        )
        if _shows_data_mode(context):
            right_rows.append(
                _format_context_line("Data", context.data, "primary", right_width, color)
            )
    right_rows.extend(_config_context_rows(context.config, right_width, color))

    row_count = max(len(left_rows), len(right_rows))
    left_rows.extend([" " * split_width] * (row_count - len(left_rows)))
    right_rows.extend([" " * right_width] * (row_count - len(right_rows)))
    border = style_text("│", "muted", color)
    lines = [_border_title(box_width, color)]
    for left, right in zip(left_rows, right_rows):
        lines.append(f"{border}{left}{border}{right}{border}")

    # Mid junction divider between top tier and bottom tier
    mid_sep = style_text(
        "├" + "─" * split_width + "┴" + "─" * right_width + "┤",
        "muted",
        color,
    )
    lines.append(mid_sep)

    # Bottom Tier: Supported Services (Full Width)
    svc_hdr_plain = f" Supported Services (● {enabled_count} enabled · ○ {disabled_count} disabled)"
    svc_hdr = (
        style_text(" Supported Services", "section_header", color, bold=True)
        + style_text(" (", "muted", color)
        + style_text("●", "success", color)
        + style_text(f" {enabled_count} enabled", "cmd_desc", color)
        + style_text(" · ", "muted", color)
        + style_text("○", "muted", color)
        + style_text(f" {disabled_count} disabled)", "muted", color)
    )
    svc_hdr += " " * max(0, inside_width - visible_width(svc_hdr_plain))
    lines.append(f"{border}{svc_hdr}{border}")

    num_cols = 6 if inside_width >= 90 else (5 if inside_width >= 72 else 4)
    prefix = "  "
    avail = inside_width - len(prefix)
    col_w = avail // num_cols
    for i in range(0, len(all_services), num_cols):
        chunk = all_services[i:i + num_cols]
        line_styled = prefix
        line_plain = prefix
        for j, (name, role, enabled) in enumerate(chunk):
            bullet = "●" if enabled else "○"
            item_plain = f"{bullet} {name}"
            st_b = style_text(bullet, role if enabled else "muted", color)
            st_n = name if enabled else style_text(name, "muted", color)
            item_styled = f"{st_b} {st_n}"
            if j < len(chunk) - 1:
                pad = " " * max(1, col_w - len(item_plain))
                item_plain += pad
                item_styled += pad
            line_plain += item_plain
            line_styled += item_styled
        pad_end = " " * max(0, inside_width - visible_width(line_plain))
        lines.append(f"{border}{line_styled}{pad_end}{border}")

    lines.append(_border_bottom(box_width, color))
    lines.append(_footer_tip(box_width, color))
    return lines


def _stacked_panel(
    context: PanelContext,
    box_width: int,
    phase: float,
    progress: float,
    color: ColorMode,
) -> list[str]:
    inside = box_width - 2
    border = style_text("│", "muted", color)
    heading = truncate_visible(context.heading, inside)
    lines = [_border_title(box_width, color)]
    lines.append(
        f"{border}{_centered(style_text(heading, 'welcome', color, bold=True), inside)}{border}"
    )
    for line in render_cloud(phase=phase, progress=progress, color=color):
        lines.append(f"{border}{_centered(line, inside)}{border}")
    lines.append(f"{border}{style_text('─' * inside, 'muted', color)}{border}")
    lines.extend(
        f"{border}{row}{border}"
        for row in _panel_context_rows(context, inside, color)
    )
    lines.append(_border_bottom(box_width, color))
    lines.append(_footer_tip(box_width, color))
    return lines


def _compact_panel(
    context: PanelContext,
    box_width: int,
    phase: float,
    progress: float,
    color: ColorMode,
) -> list[str]:
    return _stacked_panel(context, box_width, phase, progress, color)


def _minimal_panel(
    context: PanelContext,
    box_width: int,
    color: ColorMode,
) -> list[str]:
    inside = max(1, box_width - 2)
    border = style_text("│", "muted", color)
    title = style_text(
        truncate_visible(f"LocalCloud v{__version__}", inside),
        "label",
        color,
        bold=True,
    )
    title += " " * max(0, inside - visible_width(title))
    data_volume = truncate_visible(context.data_volume, inside)
    data_volume = style_text(data_volume, "g_yellow", color)
    data_volume += " " * max(0, inside - visible_width(data_volume))
    return [
        _border_title(box_width, color),
        f"{border}{title}{border}",
        f"{border}{data_volume}{border}",
        _border_bottom(box_width, color),
    ]

class LifecycleReporter:
    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        verbose: bool = False,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        phase_selector: Callable[[Sequence[float]], float] | None = None,
        width: int | None = None,
        fps: float = 20.0,
        intro_seconds: float = 1.5,
    ) -> None:
        self.stream = sys.stderr if stream is None else stream
        self.verbose = verbose
        self.environ = os.environ if environ is None else environ
        self.capabilities = terminal_capabilities(self.stream, self.environ)
        self.clock = clock
        self.phase_selector = phase_selector or random.SystemRandom().choice
        self.width = width or _terminal_width(self.stream)
        self.fps = fps
        self.intro_seconds = intro_seconds
        self._message = ""
        self._panel: PanelContext | None = None
        self._phase = 0.0
        self._started: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._rows = 0
        self._finished = False
        self._panel_settled = False
        self._cursor_hidden = False

    @property
    def enabled(self) -> bool:
        return not (self.verbose and not self.capabilities.interactive)

    def start(self, message: str) -> None:
        if not self.enabled or self._started is not None:
            return
        self._started = self.clock()
        self._message = message
        if self.capabilities.cursor:
            self._cursor_hidden = True
            self.stream.write("\x1b[?25l")
            self.stream.flush()
            self._thread = threading.Thread(target=self._animate, name="localcloud-output", daemon=True)
            self._thread.start()
        else:
            self._write_plain("Processing", message)

    def update(self, message: str, panel: PanelContext | None = None) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._message = message
            if panel is not None:
                self._panel = panel
                self._phase = self.phase_selector(_PHASES)
                if self.capabilities.cursor and not self._panel_settled:
                    if self._rows:
                        self._clear_frame()
                    for line in render_panel(
                        self._panel,
                        self.width,
                        phase=self._phase,
                        progress=1.0,
                        color=self.capabilities.color,
                    ):
                        self.stream.write(line + "\n")
                    self._panel_settled = True
                    self.stream.flush()
        if not self.capabilities.cursor:
            self._write_plain("Processing", message)

    def write_line(self, line: str) -> None:
        if not self.enabled:
            return
        trimmed = line.rstrip("\r\n")
        with self._lock:
            if self.capabilities.cursor and self._rows:
                self._clear_frame()
            if self.capabilities.cursor and self._panel is not None and not self._panel_settled:
                for p_line in render_panel(
                    self._panel,
                    self.width,
                    phase=self._phase,
                    progress=1.0,
                    color=self.capabilities.color,
                ):
                    self.stream.write(p_line + "\n")
                self._panel_settled = True
            self.stream.write(f"{trimmed}\n")
            self.stream.flush()

    def prompt(
        self,
        lines: Sequence[str],
        question: str,
        *,
        input_stream: TextIO,
    ) -> str:
        """Pause lifecycle animation and read one interactive response."""
        self._stop_worker()
        with self._lock:
            if self.capabilities.cursor and self._rows:
                self._clear_frame()
            self._restore_cursor()
            for line in lines:
                self.stream.write(f"{line.rstrip()}\n")
            self.stream.write(question)
            self.stream.flush()
        return input_stream.readline().strip()

    def resume(self) -> None:
        """Restart the animation a prompt paused, below the prompt's lines."""
        if (
            not self.enabled
            or self._finished
            or self._started is None
            or not self.capabilities.cursor
            or self._thread is not None
        ):
            return
        self._stop.clear()
        self._cursor_hidden = True
        self.stream.write("\x1b[?25l")
        self.stream.flush()
        self._thread = threading.Thread(target=self._animate, name="localcloud-output", daemon=True)
        self._thread.start()

    def settle(self) -> None:
        """Stop the animation and clear its frame, so the command's output can
        be printed before the closing line."""
        if self._finished or not self.enabled:
            return
        self._stop_worker()
        if self.capabilities.cursor:
            with self._lock:
                self._clear_frame()
                if self._panel is not None and not self._panel_settled:
                    for line in render_panel(
                        self._panel,
                        self.width,
                        phase=self._phase,
                        progress=1.0,
                        color=self.capabilities.color,
                    ):
                        self.stream.write(line + "\n")
                    self._panel_settled = True
                self.stream.flush()
        self._restore_cursor()

    def succeed(self, message: str) -> None:
        self._finish("[OK]", message, "success")

    def fail(self, message: str) -> None:
        self._finish("[FAIL]", message, "error")

    def close(self) -> None:
        if self._finished:
            return
        self._stop_worker()
        self._restore_cursor()
        self._finished = True

    def _finish(self, status: str, message: str, role: str) -> None:
        if self._finished:
            return
        if not self.enabled:
            self._finished = True
            return
        self.settle()
        elapsed = self._elapsed()
        if self.capabilities.cursor:
            line = self._status_line(status, message, role, elapsed)
        else:
            label = style_text(status, role, self.capabilities.color, bold=True)
            line = f"{label} {message}  {elapsed:.1f}s"
        with self._lock:
            self.stream.write(line + "\n")
            self.stream.flush()
        self._finished = True

    def _animate(self) -> None:
        interval = 1.0 / self.fps
        while not self._stop.is_set():
            with self._lock:
                lines = self._frame()
                self._draw_frame(lines)
            self._stop.wait(interval)

    def _frame(
        self,
        progress: float = 1.0,
        elapsed: float | None = None,
        *,
        include_panel: bool = False,
    ) -> list[str]:
        effective_elapsed = self._elapsed() if elapsed is None else elapsed
        lines: list[str] = []
        if include_panel and self._panel is not None:
            lines.extend(
                render_panel(
                    self._panel,
                    self.width,
                    phase=self._phase,
                    progress=progress,
                    color=self.capabilities.color,
                )
            )
        spinner = ""
        if _SPINNERS:
            try:
                spinner_index = int(effective_elapsed * 10) % len(_SPINNERS)
            except (TypeError, OverflowError, ValueError, ZeroDivisionError):
                spinner_index = 0
            if spinner_index < len(_SPINNERS):
                spinner = _SPINNERS[spinner_index]
        processing = style_text("Processing", "processing", self.capabilities.color, bold=True)
        spinner = style_text(spinner, "processing", self.capabilities.color)
        elapsed_text = style_text(f"{effective_elapsed:.1f}s", "muted", self.capabilities.color)
        overhead = (
            visible_width(spinner)
            + visible_width(processing)
            + visible_width(elapsed_text)
            + 6
        )
        available = max(1, self.width - overhead)
        message = truncate_visible(self._message, available)
        lines.append(f"{spinner} {processing}  {message}  {elapsed_text}")
        return lines

    def _draw_frame(self, lines: Sequence[str]) -> None:
        if self._rows:
            self.stream.write(f"\x1b[{self._rows}A")
        for line in lines:
            self.stream.write("\r\x1b[2K" + line + "\n")
        for _ in range(max(0, self._rows - len(lines))):
            self.stream.write("\r\x1b[2K\n")
        self._rows = len(lines)
        self.stream.flush()

    def _clear_frame(self) -> None:
        if not self._rows:
            return
        self.stream.write(f"\x1b[{self._rows}A")
        for _ in range(self._rows):
            self.stream.write("\r\x1b[2K")
            self.stream.write("\n")
        self.stream.write(f"\x1b[{self._rows}A")
        self._rows = 0

    def _stop_worker(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
            self._thread = None

    def _restore_cursor(self) -> None:
        if self._cursor_hidden:
            self.stream.write("\x1b[?25h")
            self.stream.flush()
            self._cursor_hidden = False

    def _elapsed(self) -> float:
        return 0.0 if self._started is None else max(0.0, self.clock() - self._started)

    def _status_line(self, status: str, message: str, role: str, elapsed: float) -> str:
        styled = style_text(status, role, self.capabilities.color, bold=True)
        elapsed_text = style_text(f"{elapsed:.1f}s", "muted", self.capabilities.color)
        overhead = visible_width(styled) + visible_width(elapsed_text) + 3
        available = max(0, self.width - overhead)
        if available > 0:
            truncated = truncate_visible(message, available)
            return f"{styled} {truncated}  {elapsed_text}"
        if self.width > visible_width(styled) + visible_width(elapsed_text):
            gap = " " * (self.width - visible_width(styled) - visible_width(elapsed_text))
            return f"{styled}{gap}{elapsed_text}"
        return truncate_visible(styled, self.width)

    def _write_plain(self, status: str, message: str) -> None:
        role = "processing" if status == "Processing" else "primary"
        label = style_text(status.ljust(13), role, self.capabilities.color, bold=True)
        self.stream.write(f"{label}{message}\n")
        self.stream.flush()
