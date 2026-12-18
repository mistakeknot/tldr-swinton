"""
TLDR MCP Server - Model Context Protocol interface for TLDR.

Exposes a focused 6-tool default ("core") profile for Claude Code to keep
session tool-schema overhead minimal while preserving all 26 analysis
functions in Python, CLI (`tldrs`), and the opt-in "full" MCP profile.

Usage:
    tldr-mcp --project /path/to/project [--profile core|full]
"""

import hashlib
import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Any, Callable

logger = logging.getLogger(__name__)

try:
    from pydantic import Field
    from mcp.server.fastmcp import FastMCP
    _MCP_AVAILABLE = True
except ImportError:  # pragma: no cover - optional dependency
    FastMCP = None
    _MCP_AVAILABLE = False

    def Field(**kwargs):  # noqa: N802 — stub matching pydantic.Field signature
        """No-op stand-in so Annotated[..., Field(...)] parses when pydantic is absent."""
        return kwargs


DEFAULT_MCP_PROFILE = "core"
VALID_MCP_PROFILES: tuple[str, ...] = ("core", "full")

CORE_TOOL_NAMES: tuple[str, ...] = (
    "extract",
    "structure",
    "context",
    "diff_context",
    "impact",
    "semantic",
)

DEFERRED_TOOL_ROUTING: dict[str, str] = {
    "tree": "Built-in Glob or CLI `tldrs tree`",
    "search": "Built-in Grep or CLI `tldrs search <pattern>`",
    "imports": "Built-in Read, MCP `extract`, or CLI `tldrs imports <file>`",
    "cfg": "CLI `tldrs cfg <file> <func>`",
    "dfg": "CLI `tldrs dfg <file> <func>`",
    "slice": "CLI `tldrs slice <file> <func> <line>`",
    "dead": "CLI `tldrs dead <project>`",
    "arch": "CLI `tldrs arch <project>`",
    "calls": "CLI `tldrs calls <project>` (prefer MCP `context` or `impact`)",
    "importers": "CLI `tldrs importers <module> <project>`",
    "semantic_index": "CLI `tldrs index <project>` or `tldrs semantic index <project>`",
    "semantic_info": "CLI `tldrs index --info` or `tldrs doctor`",
    "diagnostics": "CLI `tldrs diagnostics <path>`",
    "change_impact": "CLI `tldrs change-impact --git`",
    "delegate": "CLI `tldrs packet <task>` or `tldrs context <entry> --delegate <task>`",
    "verify_coherence": "CLI `tldrs diff-context` (auto-verifies multi-file diffs)",
    "structural_search": "CLI `tldrs structural '<pattern>'` or `/tldrs-structural`",
    "distill": "CLI `tldrs distill --task <task>`",
    "hotspots": "CLI `tldrs hotspots`",
    "status": "CLI `tldrs daemon status`",
}

ALL_TOOL_NAMES: tuple[str, ...] = (
    "tree",
    "structure",
    "search",
    "extract",
    "context",
    "cfg",
    "dfg",
    "slice",
    "impact",
    "dead",
    "arch",
    "calls",
    "imports",
    "importers",
    "semantic",
    "semantic_index",
    "semantic_info",
    "diagnostics",
    "change_impact",
    "delegate",
    "verify_coherence",
    "diff_context",
    "structural_search",
    "distill",
    "hotspots",
    "status",
)

_INSTRUCTIONS_CORE = (
    "tldr-code: 6 core code-reconnaissance tools — extract (file signatures), "
    "structure (directory codemap), context (call graph), diff_context (git diff symbols), "
    "impact (callers), semantic (concept search; index via `tldrs index .`). "
    "Use `tldrs` CLI for cfg/dfg/slice/arch/dead/structural/change-impact/distill/status."
)

_INSTRUCTIONS_FULL = (
    "tldr-code: full 26-tool code-analysis surface. Start with the 6 core tools: "
    "extract, structure, context, diff_context, impact, semantic. "
    "Run semantic_index() once before semantic queries; semantic_info() reports backend status."
)

_INSTRUCTIONS = _INSTRUCTIONS_CORE


class _NoMCP:
    def __init__(self, name: str, instructions: str = "", **kwargs) -> None:
        self.name = name
        self.instructions = instructions
        self._registered: dict[str, tuple[Callable[..., Any], str]] = {}

    def tool(self, description: str = "", **kwargs):
        def decorator(fn):
            self._registered[fn.__name__] = (fn, description)
            return fn
        return decorator

    def run(self, transport: str = "stdio") -> None:
        raise RuntimeError(
            "tldr-mcp requires FastMCP from 'mcp>=1.26.0,<2.0.0' "
            "(install with: uv pip install 'tldr-swinton[mcp-server]' or "
            "uv pip install 'mcp>=1.26.0,<2.0.0')"
        )


def resolve_mcp_profile(profile: str | None = None) -> str:
    """Resolve and strictly validate the MCP tool profile ('core' or 'full').

    Exact case-sensitive match only (no stripping or lowercasing):
    - Explicit `profile` argument overrides `TLDR_MCP_PROFILE`.
    - When `profile` is None and `TLDR_MCP_PROFILE` is unset, defaults to 'core'.
    - When `profile` is provided, or when `TLDR_MCP_PROFILE` is set in the
      environment (even to '' or whitespace), it must equal 'core' or 'full'
      exactly; otherwise ValueError is raised (fail closed).
    """
    if profile is not None:
        raw = profile
    elif "TLDR_MCP_PROFILE" not in os.environ:
        return DEFAULT_MCP_PROFILE
    else:
        raw = os.environ["TLDR_MCP_PROFILE"]

    if not isinstance(raw, str) or raw not in VALID_MCP_PROFILES:
        valid = ", ".join(VALID_MCP_PROFILES)
        raise ValueError(
            f"Unknown TLDR MCP profile {raw!r}; expected exact match in: {valid}"
        )
    return raw


def _get_socket_path(project: str) -> Path:
    """Compute socket path matching daemon.py logic."""
    hash_val = hashlib.md5(str(Path(project).resolve()).encode()).hexdigest()[:8]
    return Path(f"/tmp/tldr-{hash_val}.sock")


def _ensure_daemon(project: str, timeout: float = 10.0) -> None:
    """Ensure daemon is running, starting it if needed."""
    socket_path = _get_socket_path(project)

    if socket_path.exists():
        # Try to ping existing daemon
        try:
            result = _send_raw(project, {"cmd": "ping"})
            if result.get("status") == "ok":
                return  # Daemon is alive
        except Exception as e:
            # Socket exists but daemon dead, clean up
            logger.debug(f"Stale socket detected, daemon not responding: {e}")
            socket_path.unlink(missing_ok=True)

    # Start daemon
    subprocess.Popen(
        [sys.executable, "-m", "tldr_swinton.cli", "daemon", "start", "--project", project],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    # Wait for daemon to be ready
    start = time.time()
    last_error = None
    while time.time() - start < timeout:
        if socket_path.exists():
            try:
                result = _send_raw(project, {"cmd": "ping"})
                if result.get("status") == "ok":
                    return
            except Exception as e:
                last_error = e
        time.sleep(0.1)

    if last_error:
        logger.warning(f"Daemon startup timeout, last error: {last_error}")

    raise RuntimeError(f"Failed to start TLDR daemon for {project}")


def _send_raw(project: str, command: dict) -> dict:
    """Send command to daemon socket."""
    socket_path = _get_socket_path(project)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(socket_path))
        sock.sendall(json.dumps(command).encode() + b"\n")

        # Read response
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            # Check if we have complete JSON
            try:
                return json.loads(b"".join(chunks))
            except json.JSONDecodeError:
                continue

        return json.loads(b"".join(chunks))
    finally:
        sock.close()


def _send_command(project: str, command: dict) -> dict:
    """Send command to daemon, auto-starting if needed."""
    _ensure_daemon(project)
    response = _send_raw(project, command)
    if (
        isinstance(response, dict)
        and response.get("status") == "ok"
        and "result" in response
    ):
        return response["result"]
    return response


def _format_context_result(result: dict | str, fmt: str) -> str:
    if isinstance(result, dict) and result.get("status") not in (None, "ok"):
        return str(result)
    if isinstance(result, dict) and result.get("status") == "ok":
        ctx = result.get("result", {})
    else:
        ctx = result
    if isinstance(ctx, str):
        return ctx
    if fmt in ("ultracompact", "json", "json-pretty"):
        from .output_formats import format_context_pack
        return format_context_pack(ctx, fmt=fmt)
    return str(ctx)


# === NAVIGATION TOOLS ===


def tree(
    project: Annotated[str, Field(description="Project root directory")] = ".",
    extensions: Annotated[list[str] | None, Field(description="Filter by extensions (e.g. [\".py\", \".ts\"])")] = None,
) -> dict:
    """Get file tree structure for a project."""
    return _send_command(
        project,
        {
            "cmd": "tree",
            "extensions": tuple(extensions) if extensions else None,
            "exclude_hidden": True,
        },
    )


def structure(
    project: Annotated[str, Field(description="Project root")] = ".",
    language: Annotated[str, Field(description="Language (python, typescript, go, rust, etc.)")] = "python",
    max_results: Annotated[int, Field(description="Max files")] = 100,
) -> dict:
    """Get code structure (codemaps) - functions, classes, imports per file."""
    return _send_command(
        project,
        {"cmd": "structure", "language": language, "max_results": max_results},
    )


def search(
    project: Annotated[str, Field(description="Project root directory")],
    pattern: Annotated[str, Field(description="Regex pattern to search for")],
    max_results: Annotated[int, Field(description="Maximum matches to return")] = 100,
) -> dict:
    """Search files for a regex pattern."""
    return _send_command(
        project, {"cmd": "search", "pattern": pattern, "max_results": max_results}
    )


def extract(
    file: Annotated[str, Field(description="Source file path")],
    compact: Annotated[bool, Field(description="Signatures + line numbers only (~87% smaller)")] = False,
) -> dict:
    """Extract code structure from a file."""
    if compact:
        from .api import compact_extract
        return compact_extract(file)
    project = str(Path(file).parent)
    return _send_command(project, {"cmd": "extract", "file": file})


# === CONTEXT TOOLS (Key differentiator - 93%+ token savings) ===


def context(
    project: Annotated[str, Field(description="Project root")],
    entry: Annotated[str, Field(description="Symbol (func, Class.method, or file.py:func)")],
    preset: Annotated[str | None, Field(description="compact, minimal, agent, or multi-turn")] = None,
    depth: Annotated[int, Field(description="Call depth")] = 2,
    language: Annotated[str, Field(description="Language")] = "python",
    format: Annotated[str, Field(description="ultracompact, text, or json")] = "ultracompact",
    budget: Annotated[int | None, Field(description="Token budget")] = 4000,
    with_docs: Annotated[bool, Field(description="Include docstrings")] = False,
    session_id: Annotated[str | None, Field(description="Delta cache session ID")] = None,
    delta: Annotated[bool, Field(description="Mark unchanged symbols")] = False,
) -> str:
    """Get token-efficient LLM context starting from an entry point."""
    # Apply preset defaults (explicit params take precedence)
    if preset is not None:
        from ...presets import PRESETS, resolve_auto_session_id
        preset_config = PRESETS.get(preset, PRESETS["compact"])
        if format == "ultracompact":  # only override if still at default
            format = preset_config.get("format", format)
        if budget == 4000:  # only override if still at default
            budget = preset_config.get("budget", budget)
        if not delta and preset_config.get("delta"):
            delta = True
        if session_id is None and preset_config.get("session_id") == "auto":
            session_id = resolve_auto_session_id(project)

    result = _send_command(
        project,
        {
            "cmd": "context",
            "entry": entry,
            "depth": depth,
            "language": language,
            "format": format,
            "budget": budget,
            "with_docs": with_docs,
            "session_id": session_id,
            "delta": delta,
        },
    )
    return _format_context_result(result, format)


# === FLOW ANALYSIS TOOLS ===


def cfg(
    file: Annotated[str, Field(description="Path to source file")],
    function: Annotated[str, Field(description="Function name to analyze")],
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Get control flow graph for a function."""
    project = str(Path(file).parent)
    return _send_command(
        project,
        {"cmd": "cfg", "file": file, "function": function, "language": language},
    )


def dfg(
    file: Annotated[str, Field(description="Path to source file")],
    function: Annotated[str, Field(description="Function name to analyze")],
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Get data flow graph for a function."""
    project = str(Path(file).parent)
    return _send_command(
        project,
        {"cmd": "dfg", "file": file, "function": function, "language": language},
    )


def slice(
    file: Annotated[str, Field(description="Path to source file")],
    function: Annotated[str, Field(description="Function name")],
    line: Annotated[int, Field(description="Line number to slice from")],
    direction: Annotated[str, Field(description="'backward' (what affects this line) or 'forward' (what it affects)")] = "backward",
    variable: Annotated[str | None, Field(description="Specific variable to trace")] = None,
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Get program slice - lines affecting or affected by a given line."""
    project = str(Path(file).parent)
    return _send_command(
        project,
        {
            "cmd": "slice",
            "file": file,
            "function": function,
            "line": line,
            "direction": direction,
            "variable": variable or "",
            "language": language,
        },
    )


# === CODEBASE ANALYSIS TOOLS ===


def _strip_impact_noise(node: dict) -> dict:
    """Remove redundant fields from impact tree nodes."""
    cleaned = {"function": node["function"], "file": node["file"]}
    if node.get("truncated"):
        cleaned["truncated"] = True
    if node.get("callers"):
        cleaned["callers"] = [_strip_impact_noise(c) for c in node["callers"]]
    return cleaned


def impact(
    project: Annotated[str, Field(description="Project root")],
    function: Annotated[str, Field(description="Function name")],
) -> dict:
    """Find all callers of a function (reverse call graph)."""
    result = _send_command(project, {"cmd": "impact", "func": function})
    if isinstance(result, dict) and "targets" in result:
        result["targets"] = {
            k: _strip_impact_noise(v) for k, v in result["targets"].items()
        }
    return result


def dead(
    project: Annotated[str, Field(description="Project root directory")],
    entry_points: Annotated[list[str] | None, Field(description="Entry point patterns (default: main, test_, cli)")] = None,
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Find unreachable (dead) code not called from entry points."""
    return _send_command(
        project,
        {"cmd": "dead", "entry_points": entry_points, "language": language},
    )


def arch(
    project: Annotated[str, Field(description="Project root directory")],
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Detect architectural layers from call patterns."""
    return _send_command(project, {"cmd": "arch", "language": language})


def calls(
    project: Annotated[str, Field(description="Project root directory")],
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Build cross-file call graph for the project."""
    return _send_command(project, {"cmd": "calls", "language": language})


# === IMPORT ANALYSIS ===


def imports(
    file: Annotated[str, Field(description="Path to source file")],
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Parse imports from a source file."""
    project = str(Path(file).parent)
    return _send_command(
        project, {"cmd": "imports", "file": file, "language": language}
    )


def importers(
    project: Annotated[str, Field(description="Project root directory")],
    module: Annotated[str, Field(description="Module name to search for")],
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Find all files that import a given module."""
    return _send_command(
        project, {"cmd": "importers", "module": module, "language": language}
    )


# === SEMANTIC SEARCH ===


def semantic(
    project: Annotated[str, Field(description="Project root")],
    query: Annotated[str, Field(description="Natural-language concept query")],
    k: Annotated[int, Field(description="Result count")] = 10,
) -> dict:
    """Semantic code search using embeddings."""
    return _send_command(
        project, {"cmd": "semantic", "action": "search", "query": query, "k": k}
    )


def semantic_index(
    project: Annotated[str, Field(description="Project root directory")],
    backend: Annotated[str, Field(description="Backend: 'auto' (detect/prefer colbert), 'faiss', or 'colbert'")] = "auto",
    rebuild: Annotated[bool, Field(description="Force full rebuild (ignore incremental)")] = False,
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Build or update the semantic search index."""
    return _send_command(
        project,
        {"cmd": "semantic", "action": "index", "backend": backend,
         "rebuild": rebuild, "language": language},
    )


def semantic_info(
    project: Annotated[str, Field(description="Project root directory")] = ".",
) -> dict:
    """Get semantic index info (backend, model, count)."""
    from ..semantic.backend import get_backend

    try:
        backend = get_backend(project)
        if not backend.load():
            return {"status": "no_index", "message": "No semantic index found. Run semantic_index() first."}
        bi = backend.info()
        return {
            "backend": bi.backend_name,
            "model": bi.model,
            "dimension": bi.dimension,
            "count": bi.count,
            "index_path": bi.index_path,
            **bi.extra,
        }
    except RuntimeError as e:
        return {"status": "no_backend", "message": str(e)}


# === QUALITY TOOLS ===


def diagnostics(
    path: Annotated[str, Field(description="File or directory path")],
    language: Annotated[str, Field(description="Programming language")] = "python",
) -> dict:
    """Get type and lint diagnostics."""
    project = str(Path(path).parent) if Path(path).is_file() else path
    return _send_command(
        project, {"cmd": "diagnostics", "file": path, "language": language}
    )


def change_impact(
    project: Annotated[str, Field(description="Project root directory")],
    files: Annotated[list[str] | None, Field(description="Changed files (auto-detects from git if None)")] = None,
) -> dict:
    """Find tests affected by changed files."""
    return _send_command(project, {"cmd": "change_impact", "files": files})


# === CONTEXT DELEGATION ===


def delegate(
    project: Annotated[str, Field(description="Project root directory")],
    task: Annotated[str, Field(description="What you're trying to accomplish")],
    current_context: Annotated[list[str] | None, Field(description="Symbols already retrieved (avoids re-retrieval)")] = None,
    budget: Annotated[int, Field(description="Maximum tokens for context")] = 8000,
    focus: Annotated[list[str] | None, Field(description="Specific files/modules to focus on")] = None,
) -> str:
    """Get an incremental context retrieval plan instead of raw context."""
    from .context_delegation import ContextDelegator, create_delegation_plan

    delegator = ContextDelegator(Path(project))
    plan = delegator.create_plan(
        task_description=task,
        current_context=current_context,
        budget_tokens=budget,
        focus_areas=focus,
    )

    # If entry points were found, resolve them via ProjectIndex
    if plan.entry_points:
        try:
            from .project_index import ProjectIndex
            idx = ProjectIndex.build(project, include_sources=False)
            candidates = delegator.plan_to_candidates(plan, idx)
            if candidates:
                plan_dict = plan.to_dict()
                plan_dict["resolved_candidates"] = [
                    {"symbol_id": c.symbol_id, "signature": c.signature}
                    for c in candidates
                ]
        except Exception:
            pass

    return plan.format_for_agent()


# === COHERENCE VERIFICATION ===


def verify_coherence(
    project: Annotated[str, Field(description="Project root directory")],
    files: Annotated[list[str] | None, Field(description="Files to check (auto-detects from git if None)")] = None,
) -> str:
    """Verify cross-file coherence of recent edits."""
    from .coherence_verify import verify_from_context_pack, format_coherence_report_for_agent

    # Build a minimal pack from the files list
    pack = {"slices": [{"id": f"{f}:_"} for f in (files or [])]}
    report = verify_from_context_pack(project, pack)
    return format_coherence_report_for_agent(report)


# === DIRECT-CALL TOOLS (bypass daemon, call Python APIs directly) ===
# These tools wrap tldrs's unique capabilities that have no daemon handler yet.
# Because the MCP server is a persistent process, direct calls incur no startup cost.


def diff_context(
    project: Annotated[str, Field(description="Project root")] = ".",
    preset: Annotated[str, Field(description="compact, minimal, or multi-turn")] = "compact",
    base: Annotated[str | None, Field(description="Git base ref")] = None,
    head: Annotated[str | None, Field(description="Git head ref")] = None,
    budget: Annotated[int | None, Field(description="Token budget override")] = None,
    language: Annotated[str, Field(description="Language")] = "python",
    session_id: Annotated[str | None, Field(description="Delta cache session ID")] = None,
    delta: Annotated[bool, Field(description="Mark unchanged symbols")] = False,
    max_lines: Annotated[int | None, Field(description="Line cap")] = None,
    max_bytes: Annotated[int | None, Field(description="Byte cap")] = None,
) -> str:
    """Get git-aware diff context with symbol mapping and adaptive windowing."""
    from ...presets import PRESETS, resolve_auto_session_id
    from .engines.difflens import get_diff_context as _get_diff_context
    from .output_formats import format_context_pack

    # Apply preset defaults
    preset_config = PRESETS.get(preset, PRESETS["compact"])
    fmt = preset_config.get("format", "ultracompact")
    effective_budget = budget if budget is not None else preset_config.get("budget")
    compress = preset_config.get("compress")
    strip_comments = preset_config.get("strip_comments", False)
    compress_imports = preset_config.get("compress_imports", False)
    type_prune = preset_config.get("type_prune", False)

    # Handle session_id / delta from preset or explicit args
    effective_session_id = session_id
    effective_delta = delta
    if preset_config.get("delta") and not delta:
        effective_delta = True
    if preset_config.get("session_id") == "auto" and effective_session_id is None:
        effective_session_id = resolve_auto_session_id(project)

    if effective_delta and effective_session_id:
        from .engines.delta import get_diff_context_with_delta
        result = get_diff_context_with_delta(
            project,
            effective_session_id,
            base=base,
            head=head,
            budget_tokens=effective_budget,
            language=language,
            compress=compress,
            strip_comments=strip_comments,
            compress_imports=compress_imports,
            type_prune=type_prune,
        )
    else:
        result = _get_diff_context(
            project,
            base=base,
            head=head,
            budget_tokens=effective_budget,
            language=language,
            compress=compress,
            strip_comments=strip_comments,
            compress_imports=compress_imports,
            type_prune=type_prune,
        )

    result_text = format_context_pack(result, fmt=fmt)

    if max_lines is not None or max_bytes is not None:
        from .output_formats import truncate_output
        result_text = truncate_output(result_text, max_lines=max_lines, max_bytes=max_bytes)

    return result_text


def structural_search(
    project: Annotated[str, Field(description="Project root directory")],
    pattern: Annotated[str, Field(description="ast-grep pattern with meta-variables ($VAR, $$$ARGS)")],
    language: Annotated[str | None, Field(description="Language (auto-detected if None)")] = None,
    max_results: Annotated[int, Field(description="Maximum matches to return")] = 50,
) -> dict:
    """Search for structural code patterns using ast-grep (tree-sitter CSTs)."""
    from .engines.astgrep import get_structural_search

    result = get_structural_search(
        project_path=project,
        pattern=pattern,
        language=language,
        max_results=max_results,
    )

    return {
        "pattern": result.pattern,
        "language": result.language,
        "matches": [
            {
                "file": m.file,
                "line": m.line,
                "end_line": m.end_line,
                "text": m.text,
                "meta_vars": m.meta_vars,
            }
            for m in result.matches
        ],
    }


def distill(
    project: Annotated[str, Field(description="Project root directory")],
    task: Annotated[str, Field(description="What you're trying to accomplish")],
    budget: Annotated[int, Field(description="Token budget for output")] = 1500,
    session_id: Annotated[str | None, Field(description="Session ID for delta tracking")] = None,
    language: Annotated[str | None, Field(description="Programming language")] = None,
) -> str:
    """Get compressed, prescriptive context for a task."""
    from .context_delegation import ContextDelegator
    from .distill_formatter import format_distilled

    delegator = ContextDelegator(Path(project))
    distilled = delegator.distill(
        project_root=project,
        task=task,
        budget=budget,
        session_id=session_id,
        language=language,
    )

    return format_distilled(distilled, budget=budget)


def hotspots(
    project: Annotated[str, Field(description="Project root directory")] = ".",
    top_n: Annotated[int, Field(description="Number of top symbols to return")] = 20,
    since_days: Annotated[int | None, Field(description="Only symbols accessed within N days")] = None,
) -> list[dict]:
    """Show frequently accessed symbols across sessions (attention hotspots)."""
    from .attention_pruning import AttentionTracker

    tracker = AttentionTracker(Path(project))
    return tracker.get_hotspots(top_n=top_n, since_days=since_days)


# === DAEMON MANAGEMENT ===


def status(
    project: Annotated[str, Field(description="Project root directory")] = ".",
) -> dict:
    """Get daemon status including uptime and cache statistics."""
    return _send_command(project, {"cmd": "status"})


_TOOL_SPECS: dict[str, tuple[Callable[..., Any], str]] = {
    "extract": (
        extract,
        "Function/class signatures and line numbers from a file (~200 tok with compact=True).",
    ),
    "structure": (
        structure,
        "Directory symbol codemap (functions, classes, imports; ~500 tok).",
    ),
    "context": (
        context,
        "Call-graph signatures around a symbol at depth (~400 tok).",
    ),
    "diff_context": (
        diff_context,
        "Git-aware symbol context for recent changes and callers (~800 tok).",
    ),
    "impact": (
        impact,
        "Reverse call graph — find callers of a function before refactoring (~300 tok).",
    ),
    "semantic": (
        semantic,
        "Concept/meaning code search via embeddings (~300 tok; index via `tldrs index .`).",
    ),
    "tree": (
        tree,
        "File tree listing — paths only, no symbols. Use for initial orientation in unfamiliar projects.",
    ),
    "search": (
        search,
        "Regex search across project files. Built-in Grep is usually sufficient; use this only when the daemon is already running.",
    ),
    "cfg": (
        cfg,
        "Control flow graph for a function — basic blocks, edges, cyclomatic complexity. Use for understanding complex branching logic.",
    ),
    "dfg": (
        dfg,
        "Data flow graph for a function — variable references and def-use chains. Use for tracking how data propagates.",
    ),
    "slice": (
        slice,
        "Program slice — lines affecting or affected by a given line. Use for understanding data dependencies within a function.",
    ),
    "dead": (
        dead,
        "Find unreachable (dead) code not called from entry points. Expensive — scans entire project call graph.",
    ),
    "arch": (
        arch,
        "Detect architectural layers (entry/middle/leaf) and circular dependencies from call patterns. Expensive — scans entire project.",
    ),
    "calls": (
        calls,
        "Build full cross-file call graph. Expensive — prefer impact() or context() for targeted queries.",
    ),
    "imports": (
        imports,
        "Parse imports from a source file. Built-in Read is usually sufficient; use this for structured import data.",
    ),
    "importers": (
        importers,
        "Find all files that import a given module. Use BEFORE renaming or moving a module to know what breaks.",
    ),
    "semantic_index": (
        semantic_index,
        "Build or rebuild the semantic search index. Run once per project before using semantic().",
    ),
    "semantic_info": (
        semantic_info,
        "Get semantic index metadata — backend type, model, unit count, index path.",
    ),
    "diagnostics": (
        diagnostics,
        "Run type checker + linter (pyright + ruff for Python). Validate changes before committing.",
    ),
    "change_impact": (
        change_impact,
        "Find tests affected by changed files via call graph.",
    ),
    "delegate": (
        delegate,
        "Get a prioritized retrieval plan for a complex task instead of fetching all context upfront.",
    ),
    "verify_coherence": (
        verify_coherence,
        "Check cross-file consistency after multi-file edits — signature mismatches, missing imports.",
    ),
    "structural_search": (
        structural_search,
        "Search for AST patterns using tree-sitter. Meta-variables: $VAR=any node, $$$ARGS=variadic.",
    ),
    "distill": (
        distill,
        "Compressed prescriptive context for a task — files to edit, key signatures, risks.",
    ),
    "hotspots": (
        hotspots,
        "Show most-accessed symbols across sessions. Requires .tldrs/attention.db. Admin/debugging tool.",
    ),
    "status": (
        status,
        "Daemon status — uptime and cache statistics. Admin/debugging tool.",
    ),
}


def get_tool_names_for_profile(profile: str | None = None) -> tuple[str, ...]:
    """Return the ordered tuple of MCP tool names exposed by a profile."""
    resolved = resolve_mcp_profile(profile)
    return CORE_TOOL_NAMES if resolved == "core" else ALL_TOOL_NAMES


def create_mcp_server(profile: str | None = None):
    """Create a FastMCP server configured for the requested tool profile.

    Defaults to the 6-tool Claude-facing 'core' profile (or TLDR_MCP_PROFILE).
    Pass profile='full' to expose all 26 legacy tools.
    """
    resolved = resolve_mcp_profile(profile)
    instructions = _INSTRUCTIONS_CORE if resolved == "core" else _INSTRUCTIONS_FULL
    server = (
        FastMCP("tldr-code", instructions=instructions)
        if _MCP_AVAILABLE
        else _NoMCP("tldr-code", instructions=instructions)
    )
    for name in get_tool_names_for_profile(resolved):
        fn, description = _TOOL_SPECS[name]
        server.tool(description=description)(fn)
    return server


_MCP_SERVERS: dict[str, Any] = {}


def get_mcp_server(profile: str | None = None):
    """Lazily obtain a cached FastMCP server for the resolved profile."""
    resolved = resolve_mcp_profile(profile)
    server = _MCP_SERVERS.get(resolved)
    if server is None:
        server = create_mcp_server(profile=resolved)
        _MCP_SERVERS[resolved] = server
    return server


def __getattr__(name: str) -> Any:
    """Lazily resolve backward-compatible `mcp` attribute without import-time env validation."""
    if name == "mcp":
        return get_mcp_server()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | {"mcp"})


def main(argv: list[str] | None = None):
    """Entry point for tldr-mcp command."""
    import argparse

    parser = argparse.ArgumentParser(description="TLDR MCP Server")
    parser.add_argument("--project", default=".", help="Project root directory")
    parser.add_argument(
        "--profile",
        choices=VALID_MCP_PROFILES,
        default=None,
        help="MCP tool surface profile ('core' = 6 Claude-facing tools, default; 'full' = all 26 tools)",
    )
    args = parser.parse_args(argv)

    # Set default project for tools that need it
    os.environ["TLDR_PROJECT"] = str(Path(args.project).resolve())

    server = create_mcp_server(profile=args.profile)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
