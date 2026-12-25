"""Tool implementations for Beebit's built-in agent.

The tool surface mirrors what a coding/pentest agent needs: bash, read, write,
edit, grep, find and ls. Large command output is written to
``<workspace>/.beebit/outputs`` and only a tail is returned to the model, so a
full port scan does not blow up the context window.
"""

from __future__ import annotations

import base64
import codecs
import difflib
import fnmatch
import io
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageOps, UnidentifiedImageError

from beebit.agent.graph import load_snapshot, query_graph


# Decide activity = the read-only graph tool plus the graph write tools below.
DECIDE_TOOL_NAMES = (
    "graph",
    "add_step",
    "update_step",
    "abandon_step",
    "add_subgoal",
    "delete_subgoal",
    "complete_goal",
)
DECIDE_WORKER_HEADER = "X-Beebit-Decide-Worker"


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    timeout: float = 20.0,
) -> tuple[int, Any]:
    """Minimal JSON HTTP helper used by Decide's graph tools.

    Returns ``(status_code, parsed_body_or_text)``.  Non-2xx responses are
    returned instead of raised so the agent can read the server's explanation.
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            return response.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed: Any = json.loads(body) if body else None
        except ValueError:
            parsed = body
        return exc.code, parsed


MAX_OUTPUT_BYTES = 50 * 1024
MAX_OUTPUT_LINES = 2000
MAX_READ_BYTES = 50 * 1024
MAX_READ_LINES = 2000
MAX_GREP_LINE = 500
MAX_WRITE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_INPUT_BYTES = 20 * 1024 * 1024
MAX_IMAGE_OUTPUT_BYTES = 3 * 1024 * 1024
MAX_IMAGE_DIMENSION = 2048
IMAGE_FORMATS = {"PNG", "JPEG", "GIF", "WEBP", "BMP"}
Image.MAX_IMAGE_PIXELS = 50_000_000
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".beebit", "venv", "dist", "build"}


@dataclass(slots=True)
class ToolResult:
    content: str
    is_error: bool = False
    images: list[dict[str, Any]] = field(default_factory=list)
    stop: bool = False


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], ToolResult]
    parallel_safe: bool = False

    def schema(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


def _obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _error(message: str) -> ToolResult:
    return ToolResult(f"ERROR: {message}", is_error=True)


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _truncate_tail(text: str, max_bytes: int = MAX_OUTPUT_BYTES, max_lines: int = MAX_OUTPUT_LINES) -> tuple[str, bool]:
    lines = text.splitlines()
    truncated = len(lines) > max_lines or len(text.encode("utf-8", "replace")) > max_bytes
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    result = "\n".join(lines)
    encoded = result.encode("utf-8", "replace")
    if len(encoded) > max_bytes:
        result = encoded[-max_bytes:].decode("utf-8", "ignore")
        truncated = True
    return result, truncated


def _detect_image_mime(probe: bytes) -> str | None:
    if probe.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if probe.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if probe.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(probe) >= 12 and probe[:4] == b"RIFF" and probe[8:12] == b"WEBP":
        return "image/webp"
    if probe.startswith(b"BM"):
        return "image/bmp"
    return None


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA") or "transparency" in image.info


def _flatten_image(image: Image.Image) -> Image.Image:
    if _has_alpha(image):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return image.convert("RGB")


def _encode_image(image: Image.Image, format_name: str, quality: int = 88) -> bytes:
    buffer = io.BytesIO()
    if format_name == "JPEG":
        image.save(buffer, "JPEG", quality=quality, optimize=True)
    else:
        image.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def _image_result(
    path: Path,
    mime: str,
    encoded: bytes,
    image: Image.Image,
    original_mime: str,
    original_width: int,
    original_height: int,
) -> dict[str, Any]:
    return {
        "mime": mime,
        "data": base64.b64encode(encoded).decode("ascii"),
        "path": str(path),
        "bytes": len(encoded),
        "width": image.width,
        "height": image.height,
        "original_mime": original_mime,
        "original_width": original_width,
        "original_height": original_height,
        "resized": image.width != original_width or image.height != original_height,
    }


def _process_image(data: bytes, path: Path, original_mime: str) -> dict[str, Any]:
    try:
        with Image.open(io.BytesIO(data)) as opened:
            source_format = str(opened.format or "").upper()
            if source_format not in IMAGE_FORMATS:
                raise ValueError(f"unsupported image format: {source_format or 'unknown'}")
            image = ImageOps.exif_transpose(opened)
            if getattr(image, "is_animated", False):
                try:
                    image.seek(0)
                except EOFError:
                    pass
            original_width, original_height = image.size
            if max(original_width, original_height) > MAX_IMAGE_DIMENSION:
                image.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), Image.Resampling.LANCZOS)
            preferred = "JPEG" if source_format == "JPEG" else "PNG"

            for scale in (1.0, 0.8, 0.6, 0.45):
                if scale == 1.0:
                    candidate = image
                else:
                    candidate = image.resize(
                        (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                        Image.Resampling.LANCZOS,
                    )
                if preferred == "PNG":
                    png = candidate if candidate.mode in ("RGB", "RGBA") else candidate.convert(
                        "RGBA" if _has_alpha(candidate) else "RGB"
                    )
                    encoded = _encode_image(png, "PNG")
                    if len(encoded) <= MAX_IMAGE_OUTPUT_BYTES:
                        return _image_result(path, "image/png", encoded, png, original_mime, original_width, original_height)
                flat = _flatten_image(candidate)
                for quality in (88, 75, 60):
                    encoded = _encode_image(flat, "JPEG", quality)
                    if len(encoded) <= MAX_IMAGE_OUTPUT_BYTES:
                        return _image_result(path, "image/jpeg", encoded, flat, original_mime, original_width, original_height)
            raise ValueError("image is still too large after resizing")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"cannot process image: {exc}") from exc


class Toolbox:
    def __init__(
        self,
        workspace: Path,
        *,
        cancel_event: threading.Event | None = None,
        include_graph: bool = False,
        include_submit: bool = False,
        include_decide_tools: bool = False,
        server_url: str | None = None,
        project_id: str | None = None,
        worker_name: str | None = None,
    ):
        self.workspace = workspace.resolve()
        self.output_dir = self.workspace / ".beebit" / "outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.cancel_event = cancel_event or threading.Event()
        self.submission: dict[str, Any] | None = None
        self.server_url = (server_url or "").rstrip("/")
        self.project_id = project_id
        self.worker_name = worker_name
        self.decision_mutations: list[dict[str, Any]] = []
        self.completed_goals: list[str] = []
        self._specs: dict[str, ToolSpec] = {}
        if include_decide_tools:
            include_graph = True
        specs = [
            self._bash_spec(),
            self._read_spec(),
            self._write_spec(),
            self._edit_spec(),
            self._grep_spec(),
            self._find_spec(),
            self._ls_spec(),
        ]
        if include_graph:
            specs.append(self._graph_spec())
        if include_submit:
            specs.append(self._submit_fact_spec())
        if include_decide_tools:
            specs.extend(self._decide_tool_specs())
        for spec in specs:
            self._specs[spec.name] = spec

    def decision_summary(self) -> dict[str, Any]:
        """What this Decide run changed through its graph tools."""
        return {
            "used_tools": bool(self.decision_mutations),
            "mutations": list(self.decision_mutations),
            "completed_goals": list(self.completed_goals),
        }

    def specs(self) -> list[dict[str, Any]]:
        return [spec.schema() for spec in self._specs.values()]

    def is_parallel_safe(self, name: str) -> bool:
        spec = self._specs.get(name)
        return bool(spec and spec.parallel_safe)

    def execute(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        spec = self._specs.get(name)
        if spec is None:
            return _error(f"unknown tool: {name}")
        if not isinstance(arguments, dict):
            return _error("tool arguments must be a JSON object")
        try:
            return spec.handler(arguments)
        except Exception as exc:  # tools never crash the loop
            return _error(f"{name} failed: {exc}")

    # ------------------------------------------------------------------ paths

    def _resolve(self, value: str) -> Path:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = self.workspace / path
        return path.resolve()

    def _relative(self, path: Path) -> str:
        try:
            return path.relative_to(self.workspace).as_posix()
        except ValueError:
            return path.as_posix()

    # ------------------------------------------------------------------ bash

    def _graph_spec(self) -> ToolSpec:
        return ToolSpec(
            name="graph",
            description=(
                "Read-only query over the current project FGS graph (Fact/Goal/Step/Finding/Hint). "
                "Call overview first, then use frontier/get/search/neighbors for details. "
                "Node ids: facts f*, goals g*, steps s*, findings v*, hints h*, plus origin. "
                "This tool does not modify the graph."
            ),
            parameters=_obj(
                {
                    "query": {
                        "type": "string",
                        "enum": ["overview", "frontier", "get", "search", "neighbors"],
                        "description": "Graph query to run.",
                    },
                    "id": {
                        "type": "string",
                        "description": "Node id for get/neighbors (e.g. f001, g001, s002, v001, origin).",
                    },
                    "text": {"type": "string", "description": "Search text for search."},
                    "depth": {
                        "type": "integer",
                        "description": "Neighbor depth, 1 or 2 (default 1).",
                        "minimum": 1,
                        "maximum": 2,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results (default 20, max 50).",
                        "minimum": 1,
                        "maximum": 50,
                    },
                },
                ["query"],
            ),
            handler=self._graph,
            parallel_safe=True,
        )

    def _graph(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query") or "")
        try:
            snapshot = load_snapshot(self.workspace)
            result = query_graph(
                snapshot,
                query,
                node_id=str(args.get("id") or "") or None,
                text=str(args.get("text") or "") or None,
                depth=_as_int(args.get("depth"), 1, 1, 2),
                limit=_as_int(args.get("limit"), 20, 1, 50),
            )
        except ValueError as exc:
            return _error(str(exc))
        return ToolResult(json.dumps(result, ensure_ascii=False, separators=(",", ":")))

    def _submit_fact_spec(self) -> ToolSpec:
        return ToolSpec(
            name="submit_fact",
            description=(
                "Submit the confirmed result of the current Step. Provide `description` (the new Fact) "
                "and, only when the Step uncovered valuable discoveries (for example vulnerabilities, "
                "an exploit primitive, credentials, or a flag), an optional `findings` array — each "
                "item is {title, description, severity, kind, data}. A Fact can have several findings; "
                "most Facts have none. "
                "A successful submit_fact ends this Step; do not call more tools afterwards."
            ),
            parameters=_obj(
                {
                    "description": {
                        "type": "string",
                        "description": "The new confirmed Fact: objective, incremental result with evidence.",
                    },
                    "findings": {
                        "type": "array",
                        "description": "Optional list of valuable discoveries extracted from the Fact (zero or more, one entry per independent discovery). Omit for routine or negative results.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "description": {"type": "string"},
                                "severity": {"type": "string", "enum": ["critical", "high", "medium", "low", "info"]},
                                "kind": {"type": "string", "description": "e.g. security_vulnerability, exploit, credential, flag, data_exposure."},
                                "data": {"type": "object", "description": "Optional structured evidence/details."},
                            },
                            "required": ["title", "description"],
                            "additionalProperties": False,
                        },
                    },
                },
                ["description"],
            ),
            handler=self._submit_fact,
            parallel_safe=False,
        )

    def _submit_fact(self, args: dict[str, Any]) -> ToolResult:
        description = args.get("description")
        if not isinstance(description, str) or not description.strip():
            return _error("submit_fact.description must be a non-empty string")
        submission: dict[str, Any] = {"description": description.strip()}

        legacy = args.get("finding")
        listed = args.get("findings")
        if legacy is not None and listed is not None:
            return _error("submit_fact: provide either finding or findings, not both")
        if listed is not None:
            if not isinstance(listed, list):
                return _error("submit_fact.findings must be an array of objects")
            raw_findings = listed
            single = False
        elif legacy is not None:
            if not isinstance(legacy, dict):
                return _error("submit_fact.finding must be an object")
            raw_findings = [legacy]
            single = True
        else:
            raw_findings = []
            single = False

        validated: list[dict[str, Any]] = []
        for index, finding in enumerate(raw_findings):
            where = "submit_fact.finding" if single else f"submit_fact.findings[{index}]"
            if not isinstance(finding, dict):
                return _error(f"{where} must be an object")
            extra = set(finding) - {"title", "description", "severity", "kind", "data"}
            if extra:
                return _error(f"{where} has unexpected keys: {', '.join(sorted(extra))}")
            title = finding.get("title")
            detail = finding.get("description")
            if not isinstance(title, str) or not title.strip():
                return _error(f"{where}.title must be a non-empty string")
            if not isinstance(detail, str) or not detail.strip():
                return _error(f"{where}.description must be a non-empty string")
            severity = finding.get("severity", "info")
            if severity not in {"critical", "high", "medium", "low", "info"}:
                return _error(f"{where}.severity is invalid")
            kind = finding.get("kind", "finding")
            if not isinstance(kind, str) or not kind.strip():
                return _error(f"{where}.kind must be a non-empty string")
            data = finding.get("data", {})
            if not isinstance(data, dict):
                return _error(f"{where}.data must be an object")
            validated.append({
                "title": title.strip(),
                "description": detail.strip(),
                "severity": severity,
                "kind": kind.strip(),
                "data": data,
            })
        if validated:
            submission["findings"] = validated
        self.submission = submission
        return ToolResult(
            "Fact submitted. This Step is complete; stop calling tools and end your turn with a brief confirmation.",
            stop=True,
        )

    # ------------------------------------------------------------------ decide graph tools

    def _decide_tool_specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="add_step",
                description=(
                    "Add one new Step to the FGS graph: how to produce a new Fact from already confirmed Facts. "
                    "The Step is created unclaimed and will be executed later. Choose at most the allowed number "
                    "of high-value, non-overlapping Steps per Decide run; cite only confirmed Fact ids in `from`."
                ),
                parameters=_obj(
                    {
                        "from": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Confirmed Fact ids this Step starts from (e.g. origin, f001).",
                        },
                        "description": {
                            "type": "string",
                            "description": "One bounded, verifiable question/direction for Execute.",
                        },
                        "goal_id": {"type": "string", "description": "Optional active Goal this Step serves."},
                        "priority": {"type": "integer", "description": "Higher = more urgent (default 0)."},
                    },
                    ["from", "description"],
                ),
                handler=self._tool_add_step,
            ),
            ToolSpec(
                name="update_step",
                description=(
                    "Change an existing, unclaimed open Step: its priority and/or the active Goal it serves. "
                    "Claimed, concluded or abandoned Steps cannot be updated (the server returns 409)."
                ),
                parameters=_obj(
                    {
                        "id": {"type": "string", "description": "Step id, e.g. s003."},
                        "priority": {"type": "integer", "description": "New priority (higher = more urgent)."},
                        "goal_id": {"type": "string", "description": "New active Goal id."},
                    },
                    ["id"],
                ),
                handler=self._tool_update_step,
            ),
            ToolSpec(
                name="abandon_step",
                description=(
                    "Abandon an existing, unclaimed open Step that is no longer relevant. "
                    "A claimed Step cannot be abandoned (the server returns 409)."
                ),
                parameters=_obj({"id": {"type": "string", "description": "Step id, e.g. s005."}}, ["id"]),
                handler=self._tool_abandon_step,
            ),
            ToolSpec(
                name="add_subgoal",
                description=(
                    "Create a Sub Goal under an active Goal: a completion condition for one stage of the task. "
                    "Sub Goals help the overall task advance steadily in stages and are dynamic — add one at "
                    "any time a new stage becomes clear, not only at the start. Sub Goals do not replace the "
                    "top-level completion condition."
                ),
                parameters=_obj(
                    {
                        "description": {"type": "string", "description": "What this Sub Goal means."},
                        "parent_goal_id": {"type": "string", "description": "Existing active parent Goal id."},
                        "priority": {"type": "integer", "description": "Higher = more urgent (default 0)."},
                    },
                    ["description", "parent_goal_id"],
                ),
                handler=self._tool_add_subgoal,
            ),
            ToolSpec(
                name="delete_subgoal",
                description=(
                    "Delete an active Sub Goal that no longer fits the task (a stale or superseded stage). "
                    "Its Steps move to that Sub Goal's parent Goal. The top-level Goal cannot be deleted; a "
                    "Sub Goal with children cannot be deleted."
                ),
                parameters=_obj({"id": {"type": "string", "description": "Sub Goal id, e.g. g002."}}, ["id"]),
                handler=self._tool_delete_subgoal,
            ),
            ToolSpec(
                name="complete_goal",
                description=(
                    "Declare one active Goal satisfied by confirmed Facts. Provide the Goal id, the supporting "
                    "Fact ids in `from`, and why those Facts prove it. This ends the current Decide run; "
                    "the next Decide evaluates the updated graph in a fresh context. Its still-active Sub "
                    "Goals are canceled (kept as history) and their open Steps are abandoned."
                ),
                parameters=_obj(
                    {
                        "goal_id": {"type": "string", "description": "Active Goal id, e.g. g001."},
                        "from": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Fact ids that prove the Goal is satisfied.",
                        },
                        "description": {"type": "string", "description": "Why these Facts satisfy the Goal."},
                    },
                    ["goal_id", "from", "description"],
                ),
                handler=self._tool_complete_goal,
            ),
        ]

    def _decide_request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str | None]:
        if not self.server_url or not self.project_id or not self.worker_name:
            return None, "decide graph tools are not configured (missing server_url / project_id / worker_name)"
        url = f"{self.server_url}/projects/{self.project_id}{path}"
        try:
            status, data = _http_json(method, url, payload, {DECIDE_WORKER_HEADER: self.worker_name})
        except Exception as exc:  # network errors are reported to the model, not raised
            return None, f"request to Beebit server failed: {exc}"
        if 200 <= status < 300:
            return (data if isinstance(data, dict) else {}), None
        detail = data.get("detail") if isinstance(data, dict) else data
        if isinstance(detail, list):
            detail = "; ".join(str(item.get("msg") if isinstance(item, dict) else item) for item in detail)
        return None, f"HTTP {status}: {detail}"

    def _record_decision(self, entry: dict[str, Any]) -> None:
        self.decision_mutations.append(entry)

    @staticmethod
    def _text_arg(args: dict[str, Any], key: str) -> str | None:
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip()

    @staticmethod
    def _fact_list_arg(args: dict[str, Any], key: str = "from") -> list[str] | None:
        value = args.get(key)
        if not isinstance(value, list) or not value:
            return None
        cleaned = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        if len(cleaned) != len(value):
            return None
        return cleaned

    def _tool_add_step(self, args: dict[str, Any]) -> ToolResult:
        fact_ids = self._fact_list_arg(args)
        description = self._text_arg(args, "description")
        if fact_ids is None:
            return _error("add_step.from must be a non-empty array of Fact ids")
        if description is None:
            return _error("add_step.description must be a non-empty string")
        priority = args.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, int):
            return _error("add_step.priority must be an integer")
        payload: dict[str, Any] = {
            "from": fact_ids,
            "description": description,
            "creator": self.worker_name or "decide",
            "priority": priority,
        }
        goal_id = self._text_arg(args, "goal_id")
        if goal_id is not None:
            payload["goal_id"] = goal_id
        data, error = self._decide_request("POST", "/steps", payload)
        if error is not None:
            return _error(f"add_step failed: {error}")
        assert data is not None
        self._record_decision({"tool": "add_step", "id": data.get("id"), "description": description})
        summary = {key: data.get(key) for key in ("id", "from", "description", "goal_id", "priority")}
        return ToolResult(f"Step added: {json.dumps(summary, ensure_ascii=False)}")

    def _tool_update_step(self, args: dict[str, Any]) -> ToolResult:
        step_id = self._text_arg(args, "id")
        if step_id is None:
            return _error("update_step.id must be a non-empty string")
        payload: dict[str, Any] = {}
        if args.get("priority") is not None:
            priority = args.get("priority")
            if isinstance(priority, bool) or not isinstance(priority, int):
                return _error("update_step.priority must be an integer")
            payload["priority"] = priority
        goal_id = self._text_arg(args, "goal_id")
        if goal_id is not None:
            payload["goal_id"] = goal_id
        if not payload:
            return _error("update_step requires at least one of: priority, goal_id")
        data, error = self._decide_request("PATCH", f"/steps/{urllib.parse.quote(step_id, safe='')}", payload)
        if error is not None:
            return _error(f"update_step failed: {error}")
        assert data is not None
        self._record_decision({"tool": "update_step", "id": step_id, **payload})
        summary = {key: data.get(key) for key in ("id", "priority", "goal_id", "worker", "to", "abandoned")}
        return ToolResult(f"Step updated: {json.dumps(summary, ensure_ascii=False)}")

    def _tool_abandon_step(self, args: dict[str, Any]) -> ToolResult:
        step_id = self._text_arg(args, "id")
        if step_id is None:
            return _error("abandon_step.id must be a non-empty string")
        data, error = self._decide_request(
            "PATCH", f"/steps/{urllib.parse.quote(step_id, safe='')}", {"abandoned": True}
        )
        if error is not None:
            return _error(f"abandon_step failed: {error}")
        assert data is not None
        self._record_decision({"tool": "abandon_step", "id": step_id})
        return ToolResult(f"Step abandoned: {json.dumps({'id': data.get('id'), 'abandoned': data.get('abandoned')}, ensure_ascii=False)}")

    def _tool_add_subgoal(self, args: dict[str, Any]) -> ToolResult:
        description = self._text_arg(args, "description")
        parent_goal_id = self._text_arg(args, "parent_goal_id")
        if description is None:
            return _error("add_subgoal.description must be a non-empty string")
        if parent_goal_id is None:
            return _error("add_subgoal.parent_goal_id must be an existing active Goal id")
        priority = args.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, int):
            return _error("add_subgoal.priority must be an integer")
        payload = {
            "description": description,
            "creator": self.worker_name or "decide",
            "parent_goal_id": parent_goal_id,
            "priority": priority,
        }
        data, error = self._decide_request("POST", "/goals", payload)
        if error is not None:
            return _error(f"add_subgoal failed: {error}")
        assert data is not None
        self._record_decision({"tool": "add_subgoal", "id": data.get("id"), "description": description})
        return ToolResult(f"Sub Goal added: {json.dumps({'id': data.get('id'), 'parent_goal_id': parent_goal_id}, ensure_ascii=False)}")

    def _tool_delete_subgoal(self, args: dict[str, Any]) -> ToolResult:
        goal_id = self._text_arg(args, "id")
        if goal_id is None:
            return _error("delete_subgoal.id must be a non-empty string")
        data, error = self._decide_request("DELETE", f"/goals/{urllib.parse.quote(goal_id, safe='')}")
        if error is not None:
            return _error(f"delete_subgoal failed: {error}")
        self._record_decision({"tool": "delete_subgoal", "id": goal_id})
        return ToolResult(f"Sub Goal deleted: {goal_id}")

    def _tool_complete_goal(self, args: dict[str, Any]) -> ToolResult:
        goal_id = self._text_arg(args, "goal_id")
        fact_ids = self._fact_list_arg(args)
        description = self._text_arg(args, "description")
        if goal_id is None:
            return _error("complete_goal.goal_id must be a non-empty string")
        if fact_ids is None:
            return _error("complete_goal.from must be a non-empty array of Fact ids")
        if description is None:
            return _error("complete_goal.description must be a non-empty string")
        payload = {"from": fact_ids, "description": description, "worker": self.worker_name or "decide"}
        data, error = self._decide_request(
            "POST", f"/goals/{urllib.parse.quote(goal_id, safe='')}/complete", payload
        )
        if error is not None:
            return _error(f"complete_goal failed: {error}")
        self.completed_goals.append(goal_id)
        self._record_decision({"tool": "complete_goal", "goal_id": goal_id, "from": fact_ids})
        status = data.get("status") if isinstance(data, dict) else None
        return ToolResult(
            f"Goal {goal_id} marked completed from {fact_ids} (status={status}). "
            "This Decide run ends now; the next Decide starts from a fresh context.",
            stop=True,
        )

    def _bash_spec(self) -> ToolSpec:
        return ToolSpec(
            name="bash",
            description=(
                "Execute a shell command in the project working directory. Use it for recon, scans, "
                "exploitation, file inspection and anything else. stdout and stderr are merged. "
                f"Output is truncated to the last {MAX_OUTPUT_LINES} lines / {MAX_OUTPUT_BYTES // 1024}KB; "
                "the full output is saved to a file whose path is returned."
            ),
            parameters=_obj(
                {
                    "command": {"type": "string", "description": "Shell command to execute."},
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds (default 300, max 3600).",
                        "minimum": 1,
                        "maximum": 3600,
                    },
                },
                ["command"],
            ),
            handler=self._bash,
            parallel_safe=False,
        )

    def _bash(self, args: dict[str, Any]) -> ToolResult:
        command = str(args.get("command") or "")
        if not command.strip():
            return _error("command is required")
        timeout = _as_int(args.get("timeout"), 300, 1, 3600)
        if self.cancel_event.is_set():
            return _error("cancelled")

        run_id = f"bash-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        output_path = self.output_dir / f"{run_id}.log"
        env = dict(os.environ)
        for key in (
            "BEEBIT_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "DEEPSEEK_API_KEY",
        ):
            env.pop(key, None)

        started = time.monotonic()
        if os.name == "nt":
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command]
            popen_kwargs: dict[str, Any] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            argv = ["/bin/bash", "-lc", command]
            popen_kwargs = {"start_new_session": True}
        with output_path.open("wb") as sink:
            process = subprocess.Popen(
                argv,
                cwd=str(self.workspace),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                **popen_kwargs,
            )
            tail = bytearray()
            total_bytes = 0
            lock = threading.Lock()

            def drain() -> None:
                nonlocal total_bytes
                assert process.stdout is not None
                while True:
                    chunk = process.stdout.read(65536)
                    if not chunk:
                        break
                    sink.write(chunk)
                    sink.flush()
                    with lock:
                        total_bytes += len(chunk)
                        tail.extend(chunk)
                        if len(tail) > 300 * 1024:
                            del tail[: len(tail) - 200 * 1024]

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            timed_out = False
            cancelled = False
            deadline = started + timeout
            while True:
                try:
                    process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if self.cancel_event.is_set():
                        cancelled = True
                        self._kill_group(process)
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        self._kill_group(process)
                        break
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._kill_group(process, force=True)
                process.wait(timeout=3)
            reader.join(timeout=3)
            wal = time.monotonic() - started

        with lock:
            raw = bytes(tail).decode("utf-8", "replace")
        output, truncated = _truncate_tail(raw)
        status = "cancelled" if cancelled else "timed_out" if timed_out else ("success" if process.returncode == 0 else "failed")
        payload = {
            "status": status,
            "exit_code": process.returncode,
            "wall_time_seconds": round(wal, 2),
            "output": output,
            "truncated": truncated,
            "full_output": str(output_path),
            "output_bytes": total_bytes,
            "output_lines": raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0),
        }
        return ToolResult(json.dumps(payload, ensure_ascii=False), is_error=status in ("failed", "timed_out", "cancelled"))

    @staticmethod
    def _kill_group(process: subprocess.Popen[bytes], *, force: bool = False) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                try:
                    process.kill()
                except OSError:
                    pass
            return
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL if force else signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                process.kill()
            except ProcessLookupError:
                pass

    # ------------------------------------------------------------------ read

    def _read_spec(self) -> ToolSpec:
        return ToolSpec(
            name="read",
            description=(
                "Read a file. Text files return at most 2000 lines / 50KB per call; use offset "
                "(1-indexed) and limit for large files. Image files (png/jpg/jpeg/gif/webp/bmp) are "
                "MIME-detected from content, auto-resized/compressed, and returned as image attachments; "
                "original image max 20MB, output max 3MB. offset/limit are only for text files."
            ),
            parameters=_obj(
                {
                    "path": {"type": "string", "description": "File path, relative or absolute."},
                    "offset": {"type": "integer", "description": "1-indexed starting line.", "minimum": 1},
                    "limit": {"type": "integer", "description": "Maximum lines to read.", "minimum": 1},
                },
                ["path"],
            ),
            handler=self._read,
            parallel_safe=True,
        )

    def _read(self, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args.get("path") or "")
        if not raw_path:
            return _error("path is required")
        path = self._resolve(raw_path)
        if not path.exists():
            return _error(f"file not found: {path}")
        if not path.is_file():
            return _error(f"not a file: {path}")

        with path.open("rb") as handle:
            probe = handle.read(8192)
        mime = _detect_image_mime(probe)
        if mime:
            if args.get("offset") is not None or args.get("limit") is not None:
                return _error("image read does not support offset/limit")
            size = path.stat().st_size
            if size > MAX_IMAGE_INPUT_BYTES:
                return _error(f"image is too large ({size} bytes; max {MAX_IMAGE_INPUT_BYTES})")
            try:
                image_data = _process_image(path.read_bytes(), path, mime)
            except ValueError as exc:
                return _error(str(exc))
            content = (
                f"Image: {path} ({image_data['mime']}, "
                f"{image_data['width']}x{image_data['height']}, {image_data['bytes']} bytes; "
                f"original {mime}, {image_data['original_width']}x{image_data['original_height']}"
                f"{' resized' if image_data['resized'] else ''}). Attached as an image content block."
            )
            return ToolResult(content, images=[image_data])

        offset = _as_int(args.get("offset"), 1, 1, 10_000_000)
        limit = args.get("limit")
        limit = _as_int(limit, MAX_READ_LINES, 1, MAX_READ_LINES) if limit is not None else None

        if b"\x00" in probe:
            return _error(f"binary file ({path.stat().st_size} bytes): use bash tools to inspect it")

        lines: list[str] = []
        total = 0
        selected_bytes = 0
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle, start=1):
                total = index
                if index < offset:
                    continue
                if limit is not None and len(lines) >= limit:
                    continue
                if len(lines) >= MAX_READ_LINES or selected_bytes >= MAX_READ_BYTES:
                    continue
                selected_bytes += len(line.encode("utf-8", "replace"))
                lines.append(line)
        if offset > total and total > 0:
            return _error(f"offset {offset} is beyond end of file ({total} lines)")

        content = "".join(lines)
        truncated = offset + len(lines) - 1 < total or selected_bytes > MAX_READ_BYTES
        if selected_bytes > MAX_READ_BYTES:
            encoded = content.encode("utf-8", "replace")[:MAX_READ_BYTES]
            content = encoded.decode("utf-8", "ignore")
        if truncated:
            end = offset + max(0, len(content.splitlines()) - 1)
            content += f"\n\n[Showing lines {offset}-{end} of {total}. Use offset={end + 1} to continue.]"
        return ToolResult(content)

    # ------------------------------------------------------------------ write

    def _write_spec(self) -> ToolSpec:
        return ToolSpec(
            name="write",
            description="Create or overwrite a file. Parent directories are created automatically.",
            parameters=_obj(
                {
                    "path": {"type": "string", "description": "File path, relative or absolute."},
                    "content": {"type": "string", "description": "Complete file content."},
                },
                ["path", "content"],
            ),
            handler=self._write,
            parallel_safe=False,
        )

    def _write(self, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args.get("path") or "")
        content = args.get("content")
        if not raw_path:
            return _error("path is required")
        if not isinstance(content, str):
            return _error("content must be a string")
        if len(content.encode("utf-8", "replace")) > MAX_WRITE_BYTES:
            return _error(f"content exceeds {MAX_WRITE_BYTES // 1024 // 1024}MB limit")
        path = self._resolve(raw_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return ToolResult(f"Successfully wrote {len(content)} characters to {path}")

    # ------------------------------------------------------------------ edit

    def _edit_spec(self) -> ToolSpec:
        return ToolSpec(
            name="edit",
            description=(
                "Edit one file with exact text replacements. Each oldText must match a unique, "
                "non-overlapping region of the original file. Batch nearby changes into one call."
            ),
            parameters=_obj(
                {
                    "path": {"type": "string", "description": "File path, relative or absolute."},
                    "edits": {
                        "type": "array",
                        "description": "Targeted replacements, all matched against the original file.",
                        "items": _obj(
                            {
                                "oldText": {"type": "string", "description": "Exact text to replace."},
                                "newText": {"type": "string", "description": "Replacement text."},
                            },
                            ["oldText", "newText"],
                        ),
                    },
                },
                ["path", "edits"],
            ),
            handler=self._edit,
            parallel_safe=False,
        )

    def _edit(self, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args.get("path") or "")
        edits = args.get("edits")
        if not raw_path:
            return _error("path is required")
        if isinstance(edits, dict):
            edits = [edits]
        if not isinstance(edits, list) or not edits:
            return _error("edits must be a non-empty array")
        path = self._resolve(raw_path)
        if not path.exists():
            return _error(f"file not found: {path}")

        raw = path.read_bytes()
        bom = b""
        if raw.startswith(codecs.BOM_UTF8):
            bom, raw = codecs.BOM_UTF8, raw[len(codecs.BOM_UTF8) :]
        try:
            original = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            return _error(f"file is not valid UTF-8: {exc}")
        crlf = "\r\n" in original
        content = original.replace("\r\n", "\n").replace("\r", "\n")

        normalized: list[tuple[str, str]] = []
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict):
                return _error(f"edits[{index}] must be an object")
            old = edit.get("oldText", edit.get("old_text"))
            new = edit.get("newText", edit.get("new_text"))
            if not isinstance(old, str) or not isinstance(new, str):
                return _error(f"edits[{index}] requires oldText and newText strings")
            if not old:
                return _error(f"edits[{index}].oldText must not be empty")
            normalized.append((old, new))

        spans: list[tuple[int, int, str]] = []
        for old, new in normalized:
            count = content.count(old)
            if count == 0:
                return _error(f"oldText not found: {old[:120]!r}")
            if count > 1:
                return _error(f"oldText matches {count} times; make it unique: {old[:120]!r}")
            start = content.index(old)
            spans.append((start, start + len(old), new))
        spans.sort()
        for previous, current in zip(spans, spans[1:]):
            if current[0] < previous[1]:
                return _error("edits overlap; merge them into one edit")

        updated = content
        for start, end, new in reversed(spans):
            updated = updated[:start] + new + updated[end:]
        if crlf:
            updated = updated.replace("\n", "\r\n")
        path.write_bytes(bom + updated.encode("utf-8"))

        diff = list(
            difflib.unified_diff(
                content.splitlines(),
                updated.replace("\r\n", "\n").splitlines(),
                fromfile=str(path),
                tofile=str(path),
                lineterm="",
                n=2,
            )
        )
        diff_text = "\n".join(diff[:120])
        if len(diff) > 120:
            diff_text += "\n[... diff truncated ...]"
        return ToolResult(f"Successfully replaced {len(spans)} block(s) in {path}.\n\n{diff_text}")

    # ------------------------------------------------------------------ grep

    def _grep_spec(self) -> ToolSpec:
        return ToolSpec(
            name="grep",
            description=(
                "Search file contents with ripgrep semantics. Returns file:line matches, respects "
                ".gitignore, and truncates to 100 matches / 50KB."
            ),
            parameters=_obj(
                {
                    "pattern": {"type": "string", "description": "Regex or literal search pattern."},
                    "path": {"type": "string", "description": "Directory or file to search (default .)."},
                    "glob": {"type": "string", "description": "Glob filter, e.g. '*.py'."},
                    "ignoreCase": {"type": "boolean", "description": "Case-insensitive search."},
                    "literal": {"type": "boolean", "description": "Treat pattern as a literal string."},
                    "context": {"type": "integer", "description": "Lines of context around matches.", "minimum": 0, "maximum": 20},
                    "limit": {"type": "integer", "description": "Maximum matches (default 100).", "minimum": 1, "maximum": 1000},
                },
                ["pattern"],
            ),
            handler=self._grep,
            parallel_safe=True,
        )

    def _grep(self, args: dict[str, Any]) -> ToolResult:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return _error("pattern is required")
        search_path = self._resolve(str(args.get("path") or "."))
        if not search_path.exists():
            return _error(f"path not found: {search_path}")
        limit = _as_int(args.get("limit"), 100, 1, 1000)
        context = _as_int(args.get("context"), 0, 0, 20)

        rg = shutil.which("rg")
        if rg:
            command = [rg, "--no-config", "--line-number", "--no-heading", "--color", "never", "--hidden"]
            if args.get("ignoreCase"):
                command.append("--ignore-case")
            if args.get("literal"):
                command.append("--fixed-strings")
            if args.get("glob"):
                command += ["--glob", str(args["glob"])]
            if context:
                command += ["-C", str(context)]
            command += ["--", pattern, str(search_path)]
            try:
                completed = subprocess.run(
                    command,
                    cwd=str(self.workspace),
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
            except subprocess.TimeoutExpired:
                return _error("grep timed out after 45s")
            if completed.returncode not in (0, 1):
                return _error(f"rg failed: {completed.stderr.strip()[:1000]}")
            lines = completed.stdout.splitlines()
        else:
            lines = self._python_grep(pattern, search_path, args, context)

        limited = lines[: limit * (1 + 2 * context) if context else limit]
        output = "\n".join(line[:MAX_GREP_LINE] for line in limited)
        if len(lines) > len(limited):
            output += f"\n\n[{len(lines) - len(limited)} more lines; narrow the pattern or path]"
        return ToolResult(output or "No matches found.")

    def _python_grep(self, pattern: str, root: Path, args: dict[str, Any], context: int) -> list[str]:
        flags = re.IGNORECASE if args.get("ignoreCase") else 0
        regex = re.escape(pattern) if args.get("literal") else pattern
        try:
            compiled = re.compile(regex, flags)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
        glob = str(args.get("glob") or "*")
        results: list[str] = []
        files = [root] if root.is_file() else root.rglob("*")
        for file_path in files:
            if not file_path.is_file() or any(part in SKIP_DIRS for part in file_path.parts):
                continue
            if root.is_dir() and not fnmatch.fnmatch(file_path.name, glob):
                continue
            try:
                text = file_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if not compiled.search(line):
                    continue
                start = max(0, index - context)
                end = min(len(lines), index + context + 1)
                for current in range(start, end):
                    prefix = ":" if current == index else "-"
                    results.append(f"{self._relative(file_path)}{prefix}{current + 1}{prefix}{lines[current]}")
        return results

    # ------------------------------------------------------------------ find

    def _find_spec(self) -> ToolSpec:
        return ToolSpec(
            name="find",
            description="Find files by glob pattern (ripgrep semantics, respects .gitignore).",
            parameters=_obj(
                {
                    "pattern": {"type": "string", "description": "Glob pattern, e.g. '*.py' or '**/*.json'."},
                    "path": {"type": "string", "description": "Directory to search (default .)."},
                    "limit": {"type": "integer", "description": "Maximum results (default 1000).", "minimum": 1, "maximum": 5000},
                },
                ["pattern"],
            ),
            handler=self._find,
            parallel_safe=True,
        )

    def _find(self, args: dict[str, Any]) -> ToolResult:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return _error("pattern is required")
        search_path = self._resolve(str(args.get("path") or "."))
        if not search_path.exists():
            return _error(f"path not found: {search_path}")
        limit = _as_int(args.get("limit"), 1000, 1, 5000)
        rg = shutil.which("rg")
        paths: list[str] = []
        if rg:
            completed = subprocess.run(
                [rg, "--no-config", "--files", "--hidden", "--glob", pattern, str(search_path)],
                cwd=str(self.workspace),
                capture_output=True,
                text=True,
                timeout=45,
            )
            if completed.returncode not in (0, 1):
                return _error(f"rg failed: {completed.stderr.strip()[:1000]}")
            for line in completed.stdout.splitlines():
                path = Path(line)
                try:
                    paths.append(path.relative_to(search_path).as_posix())
                except ValueError:
                    paths.append(line.replace("\\", "/"))
        else:
            for path in search_path.rglob("*"):
                if path.is_file() and not any(part in SKIP_DIRS for part in path.parts) and fnmatch.fnmatch(path.name, pattern):
                    try:
                        paths.append(path.relative_to(search_path).as_posix())
                    except ValueError:
                        paths.append(path.as_posix())
        paths.sort()
        truncated = len(paths) > limit
        output = "\n".join(paths[:limit])
        if truncated:
            output += f"\n\n[{len(paths) - limit} more results; narrow the pattern or path]"
        return ToolResult(output or "No files found matching pattern")

    # ------------------------------------------------------------------ ls

    def _ls_spec(self) -> ToolSpec:
        return ToolSpec(
            name="ls",
            description="List a directory. Directories are shown with a trailing slash.",
            parameters=_obj(
                {
                    "path": {"type": "string", "description": "Directory to list (default .)."},
                    "limit": {"type": "integer", "description": "Maximum entries (default 500).", "minimum": 1, "maximum": 5000},
                }
            ),
            handler=self._ls,
            parallel_safe=True,
        )

    def _ls(self, args: dict[str, Any]) -> ToolResult:
        path = self._resolve(str(args.get("path") or "."))
        if not path.exists():
            return _error(f"path not found: {path}")
        if not path.is_dir():
            return _error(f"not a directory: {path}")
        limit = _as_int(args.get("limit"), 500, 1, 5000)
        entries: list[str] = []
        try:
            with os.scandir(path) as iterator:
                for entry in iterator:
                    suffix = "/" if entry.is_dir() else ""
                    entries.append(entry.name + suffix)
        except OSError as exc:
            return _error(f"cannot read directory: {exc}")
        entries.sort(key=str.lower)
        truncated = len(entries) > limit
        output = "\n".join(entries[:limit])
        if truncated:
            output += f"\n\n[{len(entries) - limit} more entries]"
        return ToolResult(output or "(empty directory)")
