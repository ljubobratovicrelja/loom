"""HTTP API endpoints for the pipeline editor server."""

import glob as _glob
import os
import re as _re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from ruamel.yaml import YAML
from send2trash import send2trash  # type: ignore[import-untyped]

from loom.runner.url import check_url_exists, download_url, is_url

from . import state
from .graph import update_yaml_from_graph, yaml_to_graph
from .models import (
    ExecutionStatus,
    PipelineGraph,
    PipelineInfo,
    ValidationResult,
    ValidationWarning,
)
from .terminal_windows import terminate_pid
from .validation import validate_pipeline

# Matches bare ``{name}`` placeholders inside a path. These are user-defined
# wildcards interpreted by the task itself (e.g. ``outputs/{stint_id}/train``),
# not by loom — but for existence/freshness checks we treat them as glob ``*``.
# Note: ``${NAME}`` (env var) has already been expanded by the time we look at
# the resolved path, so this pattern won't match those.
_WILDCARD_PLACEHOLDER = _re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


def _has_wildcard(path: Path) -> bool:
    return bool(_WILDCARD_PLACEHOLDER.search(str(path)))


def _glob_matches(path: Path) -> list[Path]:
    """Return concrete paths matching a wildcard-bearing path.

    Substitutes ``{name}`` placeholders with ``*`` and runs ``glob.glob``.
    Returns ``[]`` if nothing matches.
    """
    pattern = _WILDCARD_PLACEHOLDER.sub("*", str(path))
    return [Path(p) for p in _glob.glob(pattern, recursive=False)]


def _path_or_wildcard_exists(path: Path) -> bool:
    """Check existence supporting ``{name}`` wildcard placeholders."""
    if _has_wildcard(path):
        return bool(_glob_matches(path))
    return path.exists()


# Create YAML instance that preserves comments
_yaml = YAML()
_yaml.preserve_quotes = True

# Create router for API endpoints
router = APIRouter()

# Frontend directory path
FRONTEND_DIR = Path(__file__).parent.parent / "frontend" / "dist"


@router.get("/api/config/validate")
def validate_config(path: str = Query(None)) -> ValidationResult:
    """Validate pipeline configuration and return warnings."""
    from loom.runner import PipelineConfig
    from loom.runner.task_schema import list_task_schemas

    config_path = Path(path) if path else state.config_path
    if not config_path or not config_path.exists():
        return ValidationResult(warnings=[])

    with open(config_path) as f:
        data = _yaml.load(f) or {}

    # Build task schema lookup
    schemas = list_task_schemas(state.tasks_dir)
    task_schemas = {schema.path: schema.to_dict() for schema in schemas}

    warnings = validate_pipeline(dict(data), task_schemas)

    # Output-containment checks: produced data must live under the owned
    # output tree so `--clean` cannot delete unrelated files.
    try:
        config = PipelineConfig.from_yaml(config_path)
    except Exception:
        config = None
    if config is not None:
        for level, message in config.containment_issues():
            warnings.append(
                ValidationWarning(
                    level=level,  # type: ignore[arg-type]
                    message=message,
                )
            )

    return ValidationResult(warnings=warnings)


@router.get("/api/config")
def get_config(path: str = Query(None)) -> PipelineGraph:
    """Load pipeline config and return as graph."""
    config_path = Path(path) if path else state.config_path
    if not config_path:
        # Return empty graph for new pipeline
        return PipelineGraph(variables={}, parameters={}, data={}, nodes=[], edges=[])

    if not config_path.exists():
        raise HTTPException(404, f"Config not found: {config_path}")

    with open(config_path) as f:
        data = _yaml.load(f) or {}

    return yaml_to_graph(dict(data))


@router.post("/api/config")
def save_config(graph: PipelineGraph, path: str = Query(None)) -> dict[str, str]:
    """Save graph as YAML config, preserving comments from original file."""
    config_path = Path(path) if path else state.config_path
    if not config_path:
        raise HTTPException(400, "No config path specified")

    # Ensure parent directory exists
    config_path.parent.mkdir(parents=True, exist_ok=True)

    # Load original file to preserve comments, or create new structure
    if config_path.exists():
        with open(config_path) as f:
            data = _yaml.load(f)
    else:
        data = {}

    # Update the data structure in-place to preserve comments
    update_yaml_from_graph(data, graph)

    with open(config_path, "w") as f:
        _yaml.dump(data, f)

    return {"status": "saved", "path": str(config_path)}


@router.get("/api/tasks")
def list_tasks() -> list[dict[str, Any]]:
    """List available tasks with their schemas.

    Returns task schemas parsed from YAML frontmatter in task docstrings.
    Each schema includes:
    - name: Task name (filename without .py)
    - path: Full path to task file
    - description: Short description from docstring
    - inputs: Named input files (positional arguments)
    - outputs: Output file flags (typically -o)
    - args: Additional arguments with type, default, description
    """
    from loom.runner.task_schema import list_task_schemas

    schemas = list_task_schemas(state.tasks_dir)
    return [schema.to_dict() for schema in schemas]


@router.get("/api/state")
def get_state() -> dict[str, Any]:
    """Get current editor state."""
    return {
        "configPath": str(state.config_path) if state.config_path else None,
        "tasksDir": str(state.tasks_dir),
        "workspaceDir": str(state.workspace_dir) if state.workspace_dir else None,
        "isWorkspaceMode": state.workspace_dir is not None,
    }


@router.get("/api/pipelines")
def list_pipelines() -> list[PipelineInfo]:
    """List all pipelines in the workspace directory.

    Returns an empty list if not in workspace mode.
    Recursively scans for pipeline.yml files and returns them sorted by path.
    """
    if not state.workspace_dir:
        return []

    pipelines: list[PipelineInfo] = []
    workspace = state.workspace_dir

    # Recursively find all pipeline.yml files
    for pipeline_path in workspace.rglob("pipeline.yml"):
        # Skip hidden directories and common non-pipeline locations
        rel_path = pipeline_path.relative_to(workspace)
        parts = rel_path.parts
        if any(part.startswith(".") for part in parts):
            continue
        if any(part in ("node_modules", "__pycache__", "dist", "build") for part in parts):
            continue

        # Use parent directory name as display name
        name = pipeline_path.parent.name if pipeline_path.parent != workspace else "root"

        pipelines.append(
            PipelineInfo(
                name=name,
                path=str(pipeline_path.resolve()),
                relative_path=str(rel_path.parent) if rel_path.parent != Path(".") else "",
            )
        )

    # Sort alphabetically by relative path
    pipelines.sort(key=lambda p: p.relative_path.lower())
    return pipelines


@router.post("/api/pipelines/open")
def open_pipeline(path: str = Query(..., description="Path to pipeline.yml")) -> dict[str, str]:
    """Switch to a different pipeline.

    Updates the config_path and tasks_dir to the new pipeline.
    The frontend should reload state after calling this endpoint.
    """
    pipeline_path = Path(path)

    if not pipeline_path.exists():
        raise HTTPException(status_code=404, detail=f"Pipeline not found: {path}")

    if not pipeline_path.name == "pipeline.yml":
        raise HTTPException(status_code=400, detail="Path must point to a pipeline.yml file")

    # Security check: ensure path is within workspace if in workspace mode
    if state.workspace_dir:
        try:
            pipeline_path.resolve().relative_to(state.workspace_dir.resolve())
        except ValueError:
            raise HTTPException(
                status_code=403, detail="Pipeline must be within workspace directory"
            )

    # Update global state
    state.config_path = pipeline_path.resolve()
    state.tasks_dir = pipeline_path.parent / "tasks"

    return {
        "status": "ok",
        "configPath": str(state.config_path),
        "tasksDir": str(state.tasks_dir),
    }


@router.get("/api/data/status")
def get_data_status() -> dict[str, bool]:
    """Check which data node paths exist on disk or are reachable URLs.

    Returns a map of name -> exists (bool).
    Paths are resolved relative to the pipeline file's directory.
    URLs are checked for reachability via HEAD request.
    """
    from loom.runner import PipelineConfig

    if not state.config_path or not state.config_path.exists():
        return {}

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception:
        return {}

    result = {}

    # Check all data node paths (stored internally as variables for path resolution)
    for name in config.variables:
        try:
            raw_path = config.get_raw_path(f"${name}")

            # Check if it's a URL
            if is_url(raw_path):
                # For URLs, check reachability
                result[name] = check_url_exists(raw_path)
            else:
                # For local paths, check existence — supports {placeholder}
                # wildcards used by loop / multi_pass tasks.
                path = config.resolve_path(f"${name}")
                result[name] = _path_or_wildcard_exists(path)
        except (ValueError, OSError):
            result[name] = False

    return result


@router.get("/api/data/files")
def list_data_files(
    name: str | None = Query(None, description="Data node key to list"),
    path: str | None = Query(None, description="Raw directory path to list"),
    nested_in: str | None = Query(None, description="Parent data node key for a nested path"),
    key: str | None = Query(None, description="Data node key; lists inside its resolved directory"),
    rel: str | None = Query(
        None, description="Subdirectory relative to the keyed node's directory"
    ),
    limit: int = Query(500, ge=1, le=5000),
) -> dict[str, Any]:
    """List files inside a directory data node.

    Backs the editor's "drill into a directory" picker: dragging from a
    directory data node's output plug lets you pick one of its files, which is
    added as a nested file data node. Paths are returned relative to the
    directory root, skipping hidden entries.

    ``key`` + ``rel`` is the canonical form: it resolves through ``$key`` so
    ``nested_in`` containers and drill-down subdirectories both work. ``name``
    and ``path``/``nested_in`` are kept for older callers.
    """
    from loom.runner import PipelineConfig

    empty: dict[str, Any] = {"files": [], "resolved_path": None, "truncated": False}
    if not state.config_path or not state.config_path.exists():
        return empty

    try:
        config = PipelineConfig.from_yaml(state.config_path)
        if key:
            resolved = _resolve_preview_path(config, "", key=key, rel=rel)
        elif name and name in config.variables:
            resolved = config.resolve_path(f"${name}")
        elif path is not None:
            parent_key = nested_in.lstrip("$") if nested_in else ""
            if parent_key and parent_key in config.variables:
                parent_path = config.resolve_path(f"${parent_key}")
                raw = Path(path)
                resolved = raw if raw.is_absolute() else parent_path / raw
            else:
                resolved = config.resolve_path(path)
        else:
            return empty
    except Exception:
        return empty

    if not resolved.exists() or not resolved.is_dir():
        return {"files": [], "resolved_path": str(resolved), "truncated": False}

    files: list[dict[str, Any]] = []
    truncated = False
    for entry in sorted(resolved.rglob("*")):
        if not entry.is_file():
            continue
        if any(part.startswith(".") for part in entry.relative_to(resolved).parts):
            continue
        if len(files) >= limit:
            truncated = True
            break
        try:
            size = entry.stat().st_size
        except OSError:
            size = 0
        files.append(
            {
                "name": entry.name,
                "path": entry.relative_to(resolved).as_posix(),
                "size": size,
            }
        )

    return {"files": files, "resolved_path": str(resolved), "truncated": truncated}


@router.get("/api/logic/status")
def get_logic_status() -> dict[str, Any]:
    """Evaluate condition/switch nodes against the current filesystem state.

    Returns the boolean result of each condition node and the branch taken by
    each switch node, so the editor can preview/fade non-taken branches. Errors
    from custom condition scripts are reported per node rather than failing the
    request.
    """
    from loom.runner import PipelineConfig
    from loom.runner.config import KIND_CONDITION, KIND_SWITCH
    from loom.runner.executor import PipelineExecutor

    empty: dict[str, Any] = {"conditions": {}, "branches": {}, "errors": {}}
    if not state.config_path or not state.config_path.exists():
        return empty

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception:
        return empty

    executor = PipelineExecutor(config, dry_run=True)
    errors: dict[str, str] = {}
    for step in config.steps:
        try:
            if step.kind == KIND_CONDITION:
                executor.run_condition(step)
            elif step.kind == KIND_SWITCH:
                executor.run_switch(step)
        except Exception as e:  # noqa: BLE001 - report per-node errors
            errors[step.name] = str(e)

    # Note: whether a branch is *applied* is decided by the client, which already
    # tracks data-node existence (`exists`, from /api/data/status) for node and
    # handle coloring. We return the raw evaluation so there is a single source
    # of truth for "is this data present".
    return {
        "conditions": config.condition_results,
        "branches": config.active_branches,
        "errors": errors,
    }


@router.get("/api/steps/freshness")
def get_steps_freshness() -> dict[str, dict[str, dict[str, str]]]:
    """Check freshness status of each step based on file timestamps.

    Compares input file modification times vs output file modification times.
    A step is:
    - "fresh": All outputs exist and are newer than all inputs
    - "stale": Outputs exist but at least one input is newer
    - "missing": One or more outputs don't exist
    - "no_outputs": Step has no outputs defined

    Returns a map of step_name -> {"status": status, "reason": reason}.
    """
    from loom.runner import PipelineConfig

    if not state.config_path or not state.config_path.exists():
        return {"freshness": {}}

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception:
        return {"freshness": {}}

    freshness: dict[str, dict[str, str]] = {}

    for step in config.steps:
        step_name = step.name

        # Loop steps reference $loop_item / $loop_output which are only bound
        # per iteration. For freshness, treat loop.into as the output and
        # loop.over as the input — they point to the actual aggregate folders.
        if step.loop is not None:
            output_refs = [step.loop.into]
            input_refs = [step.loop.over]
        else:
            output_refs = list(step.outputs.values())
            input_refs = list(step.inputs.values())

        # Skip steps with no outputs
        if not output_refs:
            freshness[step_name] = {"status": "no_outputs", "reason": "No outputs defined"}
            continue

        # Get output file paths and their mtimes
        output_paths = []
        output_mtimes = []
        missing_outputs = []

        for var_ref in output_refs:
            try:
                output_path = config.resolve_path(var_ref)
                output_paths.append(output_path)

                if _has_wildcard(output_path):
                    matches = _glob_matches(output_path)
                    if matches:
                        # Use the oldest match as the conservative "output mtime"
                        output_mtimes.append(min(m.stat().st_mtime for m in matches))
                    else:
                        missing_outputs.append(str(output_path))
                elif output_path.exists():
                    output_mtimes.append(output_path.stat().st_mtime)
                else:
                    missing_outputs.append(str(output_path))
            except Exception:
                missing_outputs.append(var_ref)

        # If any output is missing, step needs to run
        if missing_outputs:
            freshness[step_name] = {
                "status": "missing",
                "reason": f"Missing: {', '.join(missing_outputs[:2])}{'...' if len(missing_outputs) > 2 else ''}",
            }
            continue

        # Get input file paths and their mtimes
        input_mtimes = []
        newest_input = None
        newest_input_path = None

        for var_ref in input_refs:
            try:
                input_path = config.resolve_path(var_ref)

                candidate_mtimes: list[tuple[float, Path]] = []
                if _has_wildcard(input_path):
                    for m in _glob_matches(input_path):
                        candidate_mtimes.append((m.stat().st_mtime, m))
                elif input_path.exists():
                    candidate_mtimes.append((input_path.stat().st_mtime, input_path))

                for mtime, p in candidate_mtimes:
                    input_mtimes.append(mtime)
                    if newest_input is None or mtime > newest_input:
                        newest_input = mtime
                        newest_input_path = p
            except Exception:
                pass  # Non-file inputs (parameters) are ignored

        # Compare timestamps
        if not output_mtimes:
            freshness[step_name] = {"status": "missing", "reason": "No output files found"}
            continue

        oldest_output = min(output_mtimes)

        # If any input is newer than the oldest output, step is stale
        if newest_input is not None and newest_input > oldest_output:
            freshness[step_name] = {
                "status": "stale",
                "reason": f"Input newer: {newest_input_path.name if newest_input_path else 'unknown'}",
            }
        else:
            freshness[step_name] = {"status": "fresh", "reason": "All outputs up to date"}

    return {"freshness": freshness}


@router.post("/api/check-path")
async def check_path(path: str = Query(..., description="Path to check")) -> dict[str, Any]:
    """Check if a path exists, resolving $references.

    Used for real-time validation when editing data node paths in the UI.
    """
    from loom.runner import EnvVarError, PipelineConfig

    if not state.config_path or not state.config_path.exists():
        return {"exists": False, "resolved_path": None}

    try:
        config = PipelineConfig.from_yaml(state.config_path)
        # Resolve $variable references and parameter references in path
        resolved = config.resolve_path(path)
        return {"exists": _path_or_wildcard_exists(resolved), "resolved_path": str(resolved)}
    except EnvVarError as e:
        return {"exists": False, "resolved_path": None, "error": str(e)}
    except Exception:
        return {"exists": False, "resolved_path": None}


@router.get("/api/thumbnail/by-path")
def get_thumbnail_by_path(
    path: str = Query(..., description="Path to the file"),
    type: str = Query(..., description="Data type (image or video)"),
) -> Response:
    """Generate thumbnail for a given path and type.

    Unlike /api/thumbnail/{data_key}, this doesn't require the path to be saved
    in the config. Used for real-time preview when editing data node paths.
    Supports both local paths and URLs.
    """
    from loom.runner import PipelineConfig

    from .thumbnails import ThumbnailGenerator

    if not state.config_path or not state.config_path.exists():
        return Response(status_code=204)

    if type not in ("image", "video"):
        return Response(status_code=204)

    try:
        config = PipelineConfig.from_yaml(state.config_path)
        raw_path = config.get_raw_path(path)

        # Handle URL paths by downloading first
        if is_url(raw_path):
            cache_dir = config.get_url_cache_dir()
            result = download_url(raw_path, cache_dir)
            if not result.success or result.local_path is None:
                return Response(status_code=204)
            resolved = result.local_path
        else:
            resolved = config.resolve_path(path)
    except Exception:
        return Response(status_code=204)

    if not resolved.exists():
        return Response(status_code=204)

    # Generate thumbnail
    generator = ThumbnailGenerator(state.config_path.parent)
    thumbnail_bytes = generator.get_thumbnail(resolved, type)

    if thumbnail_bytes is None:
        return Response(status_code=204)

    return Response(content=thumbnail_bytes, media_type="image/png")


@router.get("/api/preview/by-path", response_model=None)
def get_preview_by_path(
    path: str = Query(..., description="Path to the file"),
    type: str = Query(..., description="Data type (txt, csv, or json)"),
) -> dict[str, Any] | Response:
    """Generate text preview for a given path and type.

    Unlike /api/preview/{data_key}, this doesn't require the path to be saved
    in the config. Used for real-time preview when editing data node paths.
    Supports both local paths and URLs.
    """
    from loom.runner import PipelineConfig

    from .thumbnails import ThumbnailGenerator

    if not state.config_path or not state.config_path.exists():
        return Response(status_code=204)

    if type not in ("txt", "csv", "json"):
        return Response(status_code=204)

    try:
        config = PipelineConfig.from_yaml(state.config_path)
        raw_path = config.get_raw_path(path)

        # Handle URL paths by downloading first
        if is_url(raw_path):
            cache_dir = config.get_url_cache_dir()
            result = download_url(raw_path, cache_dir)
            if not result.success or result.local_path is None:
                return Response(status_code=204)
            resolved = result.local_path
        else:
            resolved = config.resolve_path(path)
    except Exception:
        return Response(status_code=204)

    if not resolved.exists():
        return Response(status_code=204)

    # Generate preview
    generator = ThumbnailGenerator(state.config_path.parent)
    preview = generator.get_preview(resolved, type)

    if preview is None:
        return Response(status_code=204)

    return dict(preview)


_CONTENT_CHUNK_SIZE = 1024 * 1024


def _resolve_preview_path(
    config: Any,
    path: str,
    key: str | None = None,
    rel: str | None = None,
) -> Path:
    """Resolve a preview target to an absolute local path.

    ``key`` names a data node. Resolving through ``$key`` keeps nodes declared
    with ``nested_in`` inside their container directory, which a raw relative
    ``path`` cannot express. ``rel`` is an optional path relative to that
    node's directory (drill-down inside a directory node). Without a usable
    key the plain ``path`` is resolved exactly as before.
    """
    if key:
        clean_key = key.lstrip("$")
        if clean_key in config.variables:
            base: Path = config.resolve_path(f"${clean_key}")
            if not rel:
                return base
            root = base if base.is_dir() else base.parent
            child = Path(rel)
            return child if child.is_absolute() else root / child
    resolved: Path = config.resolve_path(path)
    return resolved


def _content_media_type(suffix: str) -> str:
    """Map a file suffix to a media type for the content endpoint."""
    import mimetypes

    media_type, _ = mimetypes.guess_type(f"file{suffix}")
    return media_type or "application/octet-stream"


@router.get("/api/content/by-path", response_model=None)
def get_content_by_path(
    request: Request,
    path: str = Query(
        "", description="Path to the file (absolute, or relative to the pipeline directory)"
    ),
    key: str | None = Query(
        None, description="Data node key; resolves $key so nested_in nodes work"
    ),
    rel: str | None = Query(None, description="Path relative to the keyed node's directory"),
    download: bool = Query(False, description="Send as attachment instead of inline"),
) -> Response:
    """Stream raw file content for the in-graph preview window.

    Unlike ``/api/thumbnail/by-path`` and ``/api/preview/by-path`` this returns
    the full file, so images render at full resolution and videos play. Supports
    HTTP Range requests (206 + ``Content-Range``) so browsers can seek in video
    without downloading the whole file first.

    A ``key`` resolves through ``$key`` and is the preferred form: it is the
    only way to reach a data node declared with ``nested_in``. ``path`` remains
    supported for ad-hoc files (step scripts, config files).
    """
    from fastapi.responses import RedirectResponse

    from loom.runner import PipelineConfig

    if not state.config_path or not state.config_path.exists():
        raise HTTPException(status_code=404, detail="No pipeline loaded")

    if not path and not key:
        raise HTTPException(status_code=400, detail="Either 'key' or 'path' is required")

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not load pipeline config: {e}")

    # Raw, unresolved value first: remote assets are handed straight to the
    # browser, and a $key may itself point at a URL.
    raw = path
    if key:
        try:
            raw = config.get_raw_path(f"${key.lstrip('$')}")
        except Exception:
            raw = path
    if is_url(raw):
        return RedirectResponse(raw, status_code=302)

    try:
        resolved = _resolve_preview_path(config, path, key=key, rel=rel)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not resolve path: {e}")

    if not resolved.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {raw}")

    try:
        file_size = resolved.stat().st_size
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not stat file: {e}")

    media_type = _content_media_type(resolved.suffix)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Disposition": ("attachment" if download else "inline")
        + f'; filename="{resolved.name}"',
    }

    range_header = request.headers.get("range")
    if range_header:
        match = _re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
        if match:
            start_s, end_s = match.group(1), match.group(2)
            if start_s:
                start = int(start_s)
                end = int(end_s) if end_s else file_size - 1
            elif end_s:
                # Suffix range: last N bytes.
                start = max(file_size - int(end_s), 0)
                end = file_size - 1
            else:
                start, end = 0, file_size - 1

            end = min(end, file_size - 1)
            if start > end or start >= file_size:
                return Response(
                    status_code=416,
                    headers={"Content-Range": f"bytes */{file_size}"},
                )

            length = end - start + 1

            def _iter_range() -> Any:
                with open(resolved, "rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(_CONTENT_CHUNK_SIZE, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(length)
            return StreamingResponse(
                _iter_range(), status_code=206, media_type=media_type, headers=headers
            )

    headers["Content-Length"] = str(file_size)
    return FileResponse(resolved, media_type=media_type, headers=headers)


@router.delete("/api/data/{name}")
def trash_data(
    name: str, force: bool = Query(False, description="Force deletion of source data")
) -> dict[str, str]:
    """Move data node data to trash.

    Resolves the data node path and moves it to system trash.
    Paths are resolved relative to the pipeline file's directory.

    Source data (input files not produced by any step) is protected by default.
    Use force=true to override this protection.
    """
    from loom.runner import PipelineConfig

    if not state.config_path or not state.config_path.exists():
        raise HTTPException(status_code=400, detail="No config loaded")

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to load config: {e}")

    # Check if this is a known data node
    if name not in config.variables:
        raise HTTPException(status_code=404, detail=f"Data node '{name}' not found")

    # Protect source data unless force is specified
    if config.is_source_data(name) and not force:
        raise HTTPException(
            status_code=403,
            detail=f"Cannot delete source data '{name}'. Use force=true to override.",
        )

    # Get the raw path value and resolve any embedded parameter references
    resolved = config.variables[name]
    for param_name, param_value in config.parameters.items():
        resolved = resolved.replace(f"${param_name}", str(param_value))

    # Make relative paths absolute relative to pipeline directory
    path = Path(resolved)
    if not path.is_absolute():
        path = config.base_dir / path

    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Path does not exist: {path}")

    try:
        send2trash(str(path))
        return {"status": "ok", "message": f"Moved to trash: {path}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to trash: {e}")


@router.get("/api/clean/preview")
def preview_clean(
    include_source: bool = Query(False, description="Include source data in clean preview"),
) -> dict[str, Any]:
    """Preview what files would be cleaned.

    Returns a list of data node paths that would be affected by a clean operation.
    Source data (input files not produced by any step) is excluded by default
    and shown separately in the skipped_source list.
    """
    from loom.runner import PipelineConfig, describe_path, get_cleanable_paths, get_output_root

    if not state.config_path or not state.config_path.exists():
        raise HTTPException(status_code=400, detail="No config loaded")

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to load config: {e}")

    paths = get_cleanable_paths(config, include_source=include_source)
    base_dir = config.base_dir

    # Also collect the source data that would be skipped
    skipped_source: list[dict[str, Any]] = []
    if not include_source:
        for name in config.variables:
            if config.is_source_data(name):
                try:
                    path = config.resolve_path(f"${name}")
                    skipped_source.append(
                        {
                            "name": name,
                            "path": str(path),
                            "exists": path.exists(),
                            **describe_path(path, base_dir),
                        }
                    )
                except (ValueError, OSError):
                    pass

    output_root = get_output_root(config)
    return {
        "paths": [
            {"name": name, "path": str(path), "exists": exists, **describe_path(path, base_dir)}
            for name, path, exists in paths
        ],
        "skipped_source": skipped_source,
        "output_root": (
            {
                "name": config.output_dir,
                "path": str(output_root),
                "exists": True,
                **describe_path(output_root, base_dir),
            }
            if output_root is not None
            else None
        ),
    }


@router.post("/api/clean")
def clean_all_data(
    mode: str = Query("trash", description="Clean mode: 'trash' or 'permanent'"),
    include_thumbnails: bool = Query(True, description="Include thumbnail cache"),
    include_source: bool = Query(False, description="Include source data (dangerous!)"),
) -> dict[str, Any]:
    """Clean all data node files.

    Removes all data node files, either by moving to trash or permanent deletion.
    Source data (input files not produced by any step) is protected by default.
    Use include_source=true to include source data in the clean operation.
    """
    from loom.runner import PipelineConfig, clean_pipeline_data

    if not state.config_path or not state.config_path.exists():
        raise HTTPException(status_code=400, detail="No config loaded")

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to load config: {e}")

    permanent = mode == "permanent"
    results = clean_pipeline_data(
        config,
        permanent=permanent,
        include_thumbnails=include_thumbnails,
        include_source=include_source,
    )

    return {
        "results": [
            {
                "path": str(r.path),
                "success": r.success,
                "action": r.action,
                "error": r.error,
            }
            for r in results
        ],
        "cleaned_count": sum(1 for r in results if r.action in ("trashed", "deleted")),
        "failed_count": sum(1 for r in results if not r.success),
    }


@router.post("/api/open-path")
def open_path(
    path: str = Query("", description="Absolute path, or relative to the pipeline directory"),
    key: str | None = Query(None, description="Data node key; resolves $key (nested_in aware)"),
    rel: str | None = Query(None, description="Path relative to the keyed node's directory"),
) -> dict[str, str]:
    """Open a file or folder with the system's default application.

    A ``key`` resolves through ``$key`` so nodes declared with ``nested_in``
    open at their container path; ``rel`` addresses a file inside a directory
    node. A plain ``path`` is resolved relative to the pipeline directory.
    """
    from loom.runner import PipelineConfig

    if not path and not key:
        raise HTTPException(status_code=400, detail="Either 'key' or 'path' is required")

    if state.config_path and state.config_path.exists():
        try:
            config = PipelineConfig.from_yaml(state.config_path)
            resolved_path = _resolve_preview_path(config, path, key=key, rel=rel)
        except Exception:
            resolved_path = Path(path)
    else:
        resolved_path = Path(path)

    if not resolved_path.exists():
        raise HTTPException(status_code=404, detail=f"Path not found: {path}")

    try:
        if sys.platform == "darwin":
            subprocess.run(["open", str(resolved_path)], check=True)
        elif sys.platform == "win32":
            os.startfile(str(resolved_path))  # type: ignore[attr-defined]
        else:  # Linux
            subprocess.run(["xdg-open", str(resolved_path)], check=True)
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to open: {e}")


@router.get("/api/thumbnail/{data_key}")
def get_thumbnail(data_key: str) -> Response:
    """Get thumbnail image for a data node.

    Returns a PNG thumbnail for image/video data types.
    Returns 404 if data node doesn't exist or isn't image/video type.
    Returns 204 if thumbnail generation fails.
    Supports both local paths and URLs.
    """
    from loom.runner import PipelineConfig

    from .thumbnails import ThumbnailGenerator

    if not state.config_path or not state.config_path.exists():
        raise HTTPException(status_code=400, detail="No config loaded")

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to load config: {e}")

    # Security: Validate data_key exists in pipeline config
    if data_key not in config.variables:
        raise HTTPException(status_code=404, detail=f"Data node '{data_key}' not found")

    data_type = config.data_types.get(data_key, "")
    if data_type not in ("image", "video"):
        raise HTTPException(
            status_code=404, detail=f"Data type '{data_type}' doesn't support thumbnails"
        )

    # Resolve path (handle URLs by downloading first)
    try:
        raw_path = config.get_raw_path(f"${data_key}")

        if is_url(raw_path):
            cache_dir = config.get_url_cache_dir()
            result = download_url(raw_path, cache_dir)
            if not result.success or result.local_path is None:
                return Response(status_code=204)
            file_path = result.local_path
        else:
            file_path = config.resolve_path(f"${data_key}")
    except (ValueError, OSError) as e:
        raise HTTPException(status_code=400, detail=f"Failed to resolve path: {e}")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File does not exist")

    # Generate thumbnail
    generator = ThumbnailGenerator(state.config_path.parent)
    thumbnail_bytes = generator.get_thumbnail(file_path, data_type)

    if thumbnail_bytes is None:
        return Response(status_code=204)

    return Response(content=thumbnail_bytes, media_type="image/png")


@router.get("/api/preview/{data_key}")
def get_preview(data_key: str) -> dict[str, Any]:
    """Get text preview for a data node.

    Returns first few lines for txt/csv/json data types.
    Returns 404 if data node doesn't exist or isn't a text type.
    Supports both local paths and URLs.
    """
    from loom.runner import PipelineConfig

    from .thumbnails import ThumbnailGenerator

    if not state.config_path or not state.config_path.exists():
        raise HTTPException(status_code=400, detail="No config loaded")

    try:
        config = PipelineConfig.from_yaml(state.config_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to load config: {e}")

    # Security: Validate data_key exists in pipeline config
    if data_key not in config.variables:
        raise HTTPException(status_code=404, detail=f"Data node '{data_key}' not found")

    data_type = config.data_types.get(data_key, "")
    if data_type not in ("txt", "csv", "json"):
        raise HTTPException(
            status_code=404, detail=f"Data type '{data_type}' doesn't support preview"
        )

    # Resolve path (handle URLs by downloading first)
    try:
        raw_path = config.get_raw_path(f"${data_key}")

        if is_url(raw_path):
            cache_dir = config.get_url_cache_dir()
            result = download_url(raw_path, cache_dir)
            if not result.success or result.local_path is None:
                raise HTTPException(status_code=500, detail="Failed to download URL")
            file_path = result.local_path
        else:
            file_path = config.resolve_path(f"${data_key}")
    except (ValueError, OSError) as e:
        raise HTTPException(status_code=400, detail=f"Failed to resolve path: {e}")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File does not exist")

    # Generate preview
    generator = ThumbnailGenerator(state.config_path.parent)
    preview = generator.get_preview(file_path, data_type)

    if preview is None:
        raise HTTPException(status_code=500, detail="Failed to generate preview")

    return dict(preview)


@router.get("/api/run/status")
def get_run_status() -> ExecutionStatus:
    """Get current execution status."""
    return ExecutionStatus(
        status=state.execution_state["status"],
        current_step=state.execution_state["current_step"],
    )


@router.post("/api/run/cancel")
def cancel_run() -> dict[str, str]:
    """Cancel running execution."""
    if state.execution_state["pid"] and state.execution_state["status"] == "running":
        if sys.platform == "win32":
            if not terminate_pid(state.execution_state["pid"]):
                return {"status": "not_found"}
            state.execution_state["status"] = "cancelled"
            return {"status": "cancelled"}
        try:
            os.killpg(os.getpgid(state.execution_state["pid"]), signal.SIGTERM)
            state.execution_state["status"] = "cancelled"
            return {"status": "cancelled"}
        except ProcessLookupError:
            return {"status": "not_found"}
    return {"status": "not_running"}


@router.post("/api/run/cancel-all")
def cancel_all_runs() -> dict[str, Any]:
    """Cancel every execution the server knows about.

    The UI sends per-socket ``__CANCEL__`` messages for live runs, but those
    only reach processes whose WebSocket is still open. This endpoint is the
    backstop: it terminates independent step runs and the sequential pipeline
    run by pid, so a reloaded or closed tab cannot leave executions running.
    """
    stopped = state.stop_all_processes()
    return {
        "status": "cancelled" if stopped else "not_running",
        "stopped": stopped,
    }


# Frontend serving endpoints


@router.get("/")
def serve_index() -> HTMLResponse:
    """Serve the frontend."""
    index_path = FRONTEND_DIR / "index.html"
    if index_path.exists():
        return HTMLResponse(content=index_path.read_text())
    return HTMLResponse(
        content="""
<!DOCTYPE html>
<html>
<head>
    <title>Loom - Setup Required</title>
    <style>
        body {
            font-family: system-ui, sans-serif; padding: 40px;
            max-width: 700px; margin: 0 auto;
            background: #0f172a; color: #e2e8f0;
        }
        h1 { color: #60a5fa; }
        pre { background: #1e293b; padding: 16px; border-radius: 8px; }
        code { color: #34d399; }
        .note { background: #1e3a5f; padding: 12px 16px; border-radius: 8px; }
    </style>
</head>
<body>
    <h1>Loom Pipeline Editor</h1>
    <p>The frontend needs to be built first. This requires <strong>Node.js 18+</strong>.</p>

    <h3>Build Instructions</h3>
    <pre><code>cd src/loom/ui/frontend
npm install
npm run build</code></pre>

    <p>Then restart the editor:</p>
    <pre><code>loom-ui pipeline.yml</code></pre>

    <div class="note">
        <strong>Note:</strong> The API is already running. You can test it at
        <a href="/api/state" style="color: #60a5fa;">/api/state</a> and
        <a href="/api/tasks" style="color: #60a5fa;">/api/tasks</a>.
    </div>
</body>
</html>
        """
    )


@router.get("/favicon.svg")
def serve_favicon() -> FileResponse:
    """Serve the favicon."""
    favicon_path = FRONTEND_DIR / "favicon.svg"
    if favicon_path.exists():
        return FileResponse(favicon_path, media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="Favicon not found")
