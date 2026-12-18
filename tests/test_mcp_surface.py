from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tldr_swinton import cli as tldr_cli
from tldr_swinton import mcp_server


EXPECTED_CORE_TOOLS = (
    "extract",
    "structure",
    "context",
    "diff_context",
    "impact",
    "semantic",
)

INVALID_PROFILES = ("", " ", "FULL ", " full", "CORE", "Full", "minimal", "core,full", "nonexistent")


def _require_fastmcp_or_skip() -> None:
    """Fail loudly if `mcp` is installed without FastMCP (e.g. broken MCP 2.x)
    or when TLDR_REQUIRE_MCP=1; skip cleanly only when `mcp` is genuinely absent."""
    if mcp_server._MCP_AVAILABLE:
        return
    if importlib.util.find_spec("mcp") is not None:
        try:
            ver = importlib.metadata.version("mcp")
        except importlib.metadata.PackageNotFoundError:
            ver = "unknown"
        pytest.fail(
            f"Installed mcp=={ver} does not provide mcp.server.fastmcp.FastMCP "
            "(tldr-swinton requires 'mcp>=1.26.0,<2.0.0')."
        )
    if os.environ.get("TLDR_REQUIRE_MCP") == "1":
        pytest.fail(
            "TLDR_REQUIRE_MCP=1 is set, but FastMCP is unavailable "
            "(install 'mcp>=1.26.0,<2.0.0' or 'tldr-swinton[mcp-server]')."
        )
    pytest.skip("optional mcp package not installed")


def _list_tools(server) -> list:
    if hasattr(server, "list_tools"):
        return asyncio.run(server.list_tools())
    # Fallback when optional `mcp` package is not installed
    return [
        type("_StubTool", (), {"name": name, "description": desc, "inputSchema": {}})()
        for name, (_, desc) in server._registered.items()
    ]


def _mcp_stdio_list_tools(args: list[str], env: dict[str, str]) -> list[str]:
    """Spawn the real MCP server over stdio, perform MCP initialize + tools/list, and return tool names."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "tldr_swinton.modules.core.mcp_server", *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest-stdio", "version": "1.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()
        init_line = proc.stdout.readline()
        assert init_line, f"MCP server exited before initialize response: {proc.stderr.read()}"
        init_resp = json.loads(init_line)
        assert "result" in init_resp, f"Unexpected initialize response: {init_resp}"

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.flush()
        list_line = proc.stdout.readline()
        assert list_line, f"MCP server exited before tools/list response: {proc.stderr.read()}"
        list_resp = json.loads(list_line)
        assert "result" in list_resp, f"Unexpected tools/list response: {list_resp}"
        return [t["name"] for t in list_resp["result"]["tools"]]
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_default_mcp_surface_exposes_exact_six_core_tools(monkeypatch) -> None:
    monkeypatch.delenv("TLDR_MCP_PROFILE", raising=False)
    server = mcp_server.create_mcp_server()
    tools = _list_tools(server)
    names = tuple(t.name for t in tools)

    assert len(names) == 6
    assert names == EXPECTED_CORE_TOOLS
    assert tuple(t.name for t in _list_tools(mcp_server.mcp)) == EXPECTED_CORE_TOOLS


def test_full_profile_exposes_all_26_tools_and_partitions_cleanly(monkeypatch) -> None:
    monkeypatch.setenv("TLDR_MCP_PROFILE", "full")
    env_server = mcp_server.create_mcp_server()
    full_tools = _list_tools(env_server)
    full_names = tuple(t.name for t in full_tools)

    assert len(full_names) == 26
    assert full_names == mcp_server.ALL_TOOL_NAMES

    core_set = set(mcp_server.CORE_TOOL_NAMES)
    deferred_set = set(mcp_server.DEFERRED_TOOL_ROUTING)
    assert core_set.isdisjoint(deferred_set)
    assert core_set | deferred_set == set(mcp_server.ALL_TOOL_NAMES)

    # Backwards-compatible Python module functions remain directly importable.
    for name in mcp_server.ALL_TOOL_NAMES:
        fn = getattr(mcp_server, name, None)
        assert callable(fn), f"Expected module-level callable mcp_server.{name}"


@pytest.mark.parametrize("bad_profile", INVALID_PROFILES)
def test_ts1_strict_fail_closed_profile_validation(monkeypatch, bad_profile: str) -> None:
    """TS-1: exact case-sensitive match only ('core' or 'full'); no strip/lower, empty/bad env fails closed."""
    monkeypatch.delenv("TLDR_MCP_PROFILE", raising=False)
    with pytest.raises(ValueError, match="Unknown TLDR MCP profile"):
        mcp_server.resolve_mcp_profile(bad_profile)
    with pytest.raises(ValueError, match="Unknown TLDR MCP profile"):
        mcp_server.create_mcp_server(bad_profile)

    monkeypatch.setenv("TLDR_MCP_PROFILE", bad_profile)
    with pytest.raises(ValueError, match="Unknown TLDR MCP profile"):
        mcp_server.resolve_mcp_profile()
    with pytest.raises(ValueError, match="Unknown TLDR MCP profile"):
        mcp_server.create_mcp_server()

    # Explicit valid CLI/profile arg overrides an invalid env value.
    assert mcp_server.resolve_mcp_profile("core") == "core"
    assert mcp_server.resolve_mcp_profile("full") == "full"


@pytest.mark.parametrize("bad_cli_profile", ["", " ", "FULL ", "CORE", "minimal", "core,full"])
def test_ts1_invalid_cli_profile_exits_2(tmp_path: Path, bad_cli_profile: str) -> None:
    """TS-1: invalid CLI --profile values fail closed with argparse exit code 2."""
    env = os.environ.copy()
    env.pop("TLDR_MCP_PROFILE", None)
    proc = subprocess.run(
        [sys.executable, "-m", "tldr_swinton.modules.core.mcp_server", "--project", str(tmp_path), "--profile", bad_cli_profile],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2, f"Expected exit 2 for --profile {bad_cli_profile!r}, got {proc.returncode}: {proc.stderr}"


@pytest.mark.parametrize("bad_env_profile", ["", " ", "FULL ", "CORE", "minimal", "core,full"])
def test_ts1_invalid_env_profile_without_cli_override_exits_1(tmp_path: Path, bad_env_profile: str) -> None:
    """TS-1: invalid TLDR_MCP_PROFILE without --profile fails closed with ValueError (exit 1)."""
    env = os.environ.copy()
    env["TLDR_MCP_PROFILE"] = bad_env_profile
    proc = subprocess.run(
        [sys.executable, "-m", "tldr_swinton.modules.core.mcp_server", "--project", str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1, f"Expected exit 1 for env={bad_env_profile!r}, got {proc.returncode}: {proc.stderr}"
    assert "ValueError" in proc.stderr and "Unknown TLDR MCP profile" in proc.stderr


def test_ts2_no_import_time_validation_when_env_is_invalid(tmp_path: Path) -> None:
    """TS-2: importing mcp_server, importing all 20 hidden tools, and running tldrs packet all succeed under TLDR_MCP_PROFILE=minimal."""
    env = os.environ.copy()
    env["TLDR_MCP_PROFILE"] = "minimal"

    # 1. Import tldr_swinton.mcp_server and all 20 deferred tool functions cleanly.
    deferred_names = sorted(mcp_server.DEFERRED_TOOL_ROUTING)
    code = (
        "import tldr_swinton.mcp_server as m\n"
        f"names = {deferred_names!r}\n"
        "assert all(callable(getattr(m, n)) for n in names)\n"
        "print(len(names))\n"
    )
    imp_proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert imp_proc.returncode == 0, imp_proc.stderr
    assert imp_proc.stdout.strip() == "20"

    # 2. `tldrs packet --harness-profile codex` succeeds identically to unset env.
    sample_proj = tmp_path / "proj"
    sample_proj.mkdir()
    (sample_proj / "app.py").write_text("def greet(name: str) -> str:\n    return f'hello {name}'\n")
    env_clean = os.environ.copy()
    env_clean.pop("TLDR_MCP_PROFILE", None)

    pkt_bad_env = subprocess.run(
        [sys.executable, "-m", "tldr_swinton.cli", "packet", "Update greet function", "--project", str(sample_proj), "--harness-profile", "codex"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    pkt_clean = subprocess.run(
        [sys.executable, "-m", "tldr_swinton.cli", "packet", "Update greet function", "--project", str(sample_proj), "--harness-profile", "codex"],
        env=env_clean,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pkt_bad_env.returncode == 0, pkt_bad_env.stderr
    assert pkt_clean.returncode == 0, pkt_clean.stderr
    assert pkt_bad_env.stdout == pkt_clean.stdout


def test_ts1_ts2_real_mcp_stdio_profile_matrix(tmp_path: Path) -> None:
    """End-to-end stdio MCP handshake across unset, core, full, and CLI-override-over-invalid-env."""
    _require_fastmcp_or_skip()
    base_env = os.environ.copy()
    base_env.pop("TLDR_MCP_PROFILE", None)

    # Default (unset) -> 6 core tools
    unset_tools = _mcp_stdio_list_tools(["--project", str(tmp_path)], base_env)
    assert tuple(unset_tools) == EXPECTED_CORE_TOOLS

    # Explicit env TLDR_MCP_PROFILE=core -> 6 core tools
    env_core = {**base_env, "TLDR_MCP_PROFILE": "core"}
    assert tuple(_mcp_stdio_list_tools(["--project", str(tmp_path)], env_core)) == EXPECTED_CORE_TOOLS

    # Explicit env TLDR_MCP_PROFILE=full -> 26 full tools
    env_full = {**base_env, "TLDR_MCP_PROFILE": "full"}
    assert tuple(_mcp_stdio_list_tools(["--project", str(tmp_path)], env_full)) == mcp_server.ALL_TOOL_NAMES

    # Explicit CLI --profile core overrides invalid TLDR_MCP_PROFILE=minimal -> 6 core tools!
    env_invalid = {**base_env, "TLDR_MCP_PROFILE": "minimal"}
    override_tools = _mcp_stdio_list_tools(["--project", str(tmp_path), "--profile", "core"], env_invalid)
    assert tuple(override_tools) == EXPECTED_CORE_TOOLS

    # Explicit CLI --profile full overrides invalid TLDR_MCP_PROFILE=minimal -> 26 full tools!
    override_full = _mcp_stdio_list_tools(["--project", str(tmp_path), "--profile", "full"], env_invalid)
    assert tuple(override_full) == mcp_server.ALL_TOOL_NAMES


def test_core_and_full_tool_schemas_are_valid_and_core_cuts_overhead() -> None:
    _require_fastmcp_or_skip()
    core_server = mcp_server.create_mcp_server("core")
    full_server = mcp_server.create_mcp_server("full")

    core_tools = asyncio.run(core_server.list_tools())
    full_tools = asyncio.run(full_server.list_tools())

    for label, tools in (("core", core_tools), ("full", full_tools)):
        for tool in tools:
            assert tool.name, f"{label}: tool missing name"
            assert tool.description and tool.description.strip(), f"{label}:{tool.name} missing description"
            schema = tool.inputSchema
            assert isinstance(schema, dict), f"{label}:{tool.name} inputSchema must be a dict"
            assert schema.get("type") == "object", f"{label}:{tool.name} schema type must be object"
            props = schema.get("properties", {})
            assert isinstance(props, dict) and props, f"{label}:{tool.name} must define properties"
            required = set(schema.get("required", []))
            assert required <= set(props), f"{label}:{tool.name} required fields missing from properties"
            for pname, pspec in props.items():
                assert pspec.get("description"), f"{label}:{tool.name}.{pname} missing description"
                assert (
                    "type" in pspec or "anyOf" in pspec
                ), f"{label}:{tool.name}.{pname} missing JSON Schema type/anyOf"

    core_bytes = len(
        json.dumps(
            {"tools": [t.model_dump(by_alias=True, exclude_none=True) for t in core_tools]},
            separators=(",", ":"),
        ).encode()
    )
    full_bytes = len(
        json.dumps(
            {"tools": [t.model_dump(by_alias=True, exclude_none=True) for t in full_tools]},
            separators=(",", ":"),
        ).encode()
    )

    savings_ratio = 1.0 - (core_bytes / full_bytes)
    assert core_bytes < 5500, f"core schema unexpectedly large: {core_bytes}B"
    assert savings_ratio >= 0.65, f"expected >=65% schema byte reduction, got {savings_ratio:.1%}"


def test_core_tools_extract_and_diff_context_execute_end_to_end(tmp_path: Path) -> None:
    src = tmp_path / "sample.py"
    src.write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n")

    extracted = mcp_server.extract(str(src), compact=True)
    assert isinstance(extracted, dict)
    assert "greet" in json.dumps(extracted)

    # Create a real single-commit + working-tree edit git repo to exercise diff_context.
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    target = repo / "app.py"
    target.write_text("def compute(x: int) -> int:\n    return x + 1\n")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    target.write_text("def compute(x: int) -> int:\n    return x + 2\n")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "update"], cwd=repo, check=True)

    diff_out = mcp_server.diff_context(str(repo), base="HEAD~1", head="HEAD", preset="compact")
    assert isinstance(diff_out, str)
    assert "compute" in diff_out


def test_core_daemon_backed_tools_dispatch_and_transform_results() -> None:
    calls: list[tuple[str, dict]] = []

    def fake_send(project: str, command: dict) -> dict:
        calls.append((project, command))
        cmd = command["cmd"]
        if cmd == "structure":
            return {"files": {"a.py": {"functions": ["f"]}}}
        if cmd == "context":
            return {
                "status": "ok",
                "result": {
                    "slices": [{"id": "a.py:f", "signature": "def f()", "code": None}]
                },
            }
        if cmd == "impact":
            return {
                "targets": {
                    "a.py:f": {
                        "function": "f",
                        "file": "a.py",
                        "extra_noise": "drop-me",
                        "callers": [{"function": "g", "file": "b.py", "extra_noise": 123}],
                    }
                }
            }
        if cmd == "semantic":
            return {"results": [{"file": "a.py", "symbol": "f", "score": 0.91}]}
        raise AssertionError(f"unexpected cmd {cmd}")

    with patch.object(mcp_server, "_send_command", side_effect=fake_send):
        s_out = mcp_server.structure("/proj", language="python", max_results=20)
        assert "files" in s_out

        c_out = mcp_server.context("/proj", "f", format="json")
        parsed = json.loads(c_out)
        assert parsed["slices"][0]["id"] == "a.py:f"

        i_out = mcp_server.impact("/proj", "f")
        target = i_out["targets"]["a.py:f"]
        assert "extra_noise" not in target
        assert target["callers"] == [{"function": "g", "file": "b.py"}]

        sem_out = mcp_server.semantic("/proj", "greeting logic", k=5)
        assert sem_out["results"][0]["symbol"] == "f"

    assert [c[1]["cmd"] for c in calls] == ["structure", "context", "impact", "semantic"]


def test_mcp_call_tool_invokes_core_and_rejects_deferred(tmp_path: Path) -> None:
    _require_fastmcp_or_skip()
    src = tmp_path / "mod.py"
    src.write_text("def alpha() -> int:\n    return 42\n")

    core_server = mcp_server.create_mcp_server("core")
    result = asyncio.run(core_server.call_tool("extract", {"file": str(src), "compact": True}))
    assert "alpha" in str(result)

    with pytest.raises(Exception):
        asyncio.run(core_server.call_tool("status", {"project": str(tmp_path)}))


def test_main_passes_profile_flag_and_defaults_to_core(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("TLDR_MCP_PROFILE", raising=False)
    seen_profiles: list[str | None] = []

    class _FakeServer:
        def run(self, transport: str = "stdio") -> None:
            assert transport == "stdio"

    def fake_create(profile: str | None = None):
        seen_profiles.append(mcp_server.resolve_mcp_profile(profile))
        return _FakeServer()

    with patch.object(mcp_server, "create_mcp_server", side_effect=fake_create):
        mcp_server.main(["--project", str(tmp_path)])
        mcp_server.main(["--project", str(tmp_path), "--profile", "full"])

    assert seen_profiles == ["core", "full"]


def test_mcp_server_doc_lists_all_core_and_deferred_tools() -> None:
    doc = Path("agents/mcp-server.md").read_text()
    for name in mcp_server.CORE_TOOL_NAMES:
        assert f"`{name}" in doc, f"core tool {name} missing from agents/mcp-server.md"
    for name in mcp_server.DEFERRED_TOOL_ROUTING:
        assert f"`{name}`" in doc, f"deferred tool {name} missing from agents/mcp-server.md"
    assert "tldrs semantic info" not in doc
    assert all("tldrs semantic info" not in route for route in mcp_server.DEFERRED_TOOL_ROUTING.values())


def test_ts_r2_1_mcp_dependency_pinned_to_v1_and_fastmcp_importable(monkeypatch) -> None:
    """TS-R2-1 + TS-R3-1: pyproject.toml, uv.lock, and docs pin verified FastMCP range mcp>=1.26.0,<2.0.0; broken/old MCP fails loudly."""
    pyproject_text = Path("pyproject.toml").read_text()
    try:
        import tomllib

        pyproject = tomllib.loads(pyproject_text)
        mcp_deps = pyproject["project"]["optional-dependencies"]["mcp-server"]
        assert "mcp>=1.26.0,<2.0.0" in mcp_deps
        assert all("<2" in dep for dep in mcp_deps if dep.startswith("mcp"))
    except ModuleNotFoundError:
        assert '"mcp>=1.26.0,<2.0.0"' in pyproject_text

    readme = Path("README.md").read_text()
    agent_doc = Path("agents/mcp-server.md").read_text()
    uv_lock = Path("uv.lock").read_text()
    mcp_source = Path("src/tldr_swinton/modules/core/mcp_server.py").read_text()

    assert "mcp>=1.26.0,<2.0.0" in readme
    assert "mcp>=1.26.0,<2.0.0" in agent_doc
    assert 'specifier = ">=1.26.0,<2.0.0"' in uv_lock
    assert "uv pip install mcp\n" not in readme
    for label, content in (
        ("pyproject.toml", pyproject_text),
        ("uv.lock", uv_lock),
        ("README.md", readme),
        ("agents/mcp-server.md", agent_doc),
        ("mcp_server.py", mcp_source),
    ):
        assert ">=1.0.0,<2.0.0" not in content, f"{label} still permits mcp==1.0.0 lacking FastMCP"

    with pytest.raises(RuntimeError, match="mcp>=1.26.0,<2.0.0"):
        mcp_server._NoMCP("tldr-code").run()

    # In an environment where the `mcp` package is installed (e.g. mcp-server extra),
    # FastMCP MUST import cleanly and satisfy the verified >=1.26.0,<2.0.0 range.
    if importlib.util.find_spec("mcp") is not None:
        assert mcp_server._MCP_AVAILABLE is True, "mcp is installed but FastMCP failed to import"
        assert mcp_server.FastMCP is not None
        ver = importlib.metadata.version("mcp")
        parts = tuple(int(p) for p in re.findall(r"\d+", ver)[:3])
        assert (1, 26, 0) <= parts < (2, 0, 0), (
            f"Expected verified FastMCP-compatible mcp>=1.26.0,<2.0.0, got {ver}"
        )

    # Verify _require_fastmcp_or_skip() FAILS clearly (never silently skips) when
    # `mcp` is installed without FastMCP (simulated MCP 1.0.0 or 2.x breakage) or TLDR_REQUIRE_MCP=1.
    monkeypatch.setattr(mcp_server, "_MCP_AVAILABLE", False)
    with patch.object(importlib.util, "find_spec", return_value=object()):
        with pytest.raises(pytest.fail.Exception, match="mcp>=1.26.0,<2.0.0"):
            _require_fastmcp_or_skip()

    monkeypatch.setenv("TLDR_REQUIRE_MCP", "1")
    with patch.object(importlib.util, "find_spec", return_value=None):
        with pytest.raises(pytest.fail.Exception, match="TLDR_REQUIRE_MCP=1"):
            _require_fastmcp_or_skip()


def _substitute_doc_placeholders(raw_args: str) -> list[str]:
    replacements = {
        "<file>": "sample.py",
        "<func>": "main",
        "<line>": "1",
        "<project>": ".",
        "<module>": "os",
        "<pattern>": "def $F()",
        "<path>": ".",
        "<entry>": "main",
        "<task>": "trace auth flow",
        "<query>": "authentication logic",
        "...": "sample",
    }
    tokens = shlex.split(raw_args)
    out: list[str] = []
    for tok in tokens:
        if tok in replacements:
            out.append(replacements[tok])
        else:
            replaced = tok
            for placeholder, value in replacements.items():
                if placeholder in replaced:
                    replaced = replaced.replace(placeholder, value)
            out.append(replaced)
    return out


def _parse_tldrs_cli_args(argv: list[str]) -> argparse.Namespace:
    """Parse `argv` using the real tldr_swinton.cli ArgumentParser without executing commands."""

    class _ParsedOK(Exception):
        def __init__(self, ns: argparse.Namespace) -> None:
            self.ns = ns

    orig_parse_args = argparse.ArgumentParser.parse_args

    def intercept_parse_args(self, args=None, namespace=None):
        ns = orig_parse_args(self, argv, namespace)
        raise _ParsedOK(ns)

    with patch.object(argparse.ArgumentParser, "parse_args", intercept_parse_args):
        try:
            tldr_cli.main()
        except _ParsedOK as ok:
            return ok.ns
    raise AssertionError(f"CLI parser did not invoke parse_args for {argv!r}")


def test_ts3_all_documented_tldrs_cli_commands_exist_and_help_exits_0() -> None:
    """TS-3 + TS-R2-2: EVERY complete documented `tldrs ...` invocation parses cleanly and exits 0 on `--help`."""
    doc = Path("agents/mcp-server.md").read_text()
    assert "tldrs context <entry> --delegate <task>" in doc
    assert "tldrs context <entry> --delegate <task>" in mcp_server.DEFERRED_TOOL_ROUTING["delegate"]
    assert "`tldrs context --delegate`" not in doc
    assert "`tldrs context --delegate`" not in mcp_server.DEFERRED_TOOL_ROUTING["delegate"]

    sources = [
        doc,
        *mcp_server.DEFERRED_TOOL_ROUTING.values(),
        mcp_server._INSTRUCTIONS_CORE,
        *(desc for _, desc in mcp_server._TOOL_SPECS.values()),
    ]
    documented_forms: set[str] = set()
    for text in sources:
        for match in re.finditer(r"`tldrs\s+([^`]+)`", text):
            form = match.group(1).strip()
            if form:
                documented_forms.add(form)

    assert len(documented_forms) == 26, (
        f"Expected 26 documented `tldrs ...` forms, found {len(documented_forms)}: {sorted(documented_forms)}"
    )
    assert "index --info" in documented_forms
    assert "semantic index <project>" in documented_forms
    assert "semantic search <query>" in documented_forms
    assert "doctor" in documented_forms
    assert "context <entry> --delegate <task>" in documented_forms
    assert "packet <task>" in documented_forms
    assert "search <pattern>" in documented_forms
    assert "imports <file>" in documented_forms
    assert "semantic info" not in documented_forms

    for form in sorted(documented_forms):
        argv = _substitute_doc_placeholders(form)
        # 1. Execute the COMPLETE documented argument form against `--help` (without discarding arguments).
        proc = subprocess.run(
            [sys.executable, "-m", "tldr_swinton.cli", *argv, "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            f"`tldrs {form}` -> {argv + ['--help']!r} failed (rc={proc.returncode}): {proc.stderr}"
        )
        if form == "index --info":
            assert "--info" in proc.stdout, "Expected `tldrs index --info --help` to advertise `--info`"

        # 2. Verify full argparse validation (catches missing required positionals/flags like <entry> or <task>).
        parsed = _parse_tldrs_cli_args(argv)
        assert parsed.command == argv[0], f"Unexpected command parsed for `tldrs {form}`: {parsed}"
