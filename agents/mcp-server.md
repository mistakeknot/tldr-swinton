---
name: tldrs-mcp-server
description: Reference the tldr-swinton MCP surface when changing tools, schemas, costs, or server behavior.
---

# MCP Server (`tldr-code`)

The Claude-facing MCP server defaults to the **`core` profile (6 tools)** to minimize upfront tool-schema overhead (~1,228 est. tokens vs ~4,506 for all 26 tools — a 72.7% reduction). Pass `--profile full` or set `TLDR_MCP_PROFILE=full` to expose all 26 tools over MCP; every deferred capability remains available via CLI (`tldrs`) and direct Python imports. Requires the FastMCP v1 API (`mcp>=1.26.0,<2.0.0`, installed via `uv pip install "tldr-swinton[mcp-server]"` or `uv pip install "mcp>=1.26.0,<2.0.0"`).

## Exposed Core Profile (`--profile core`, default — 6 tools)

**Cost ladder** (cheapest first):
1. `extract(file, compact=True)` ~200 tok -- file map (use instead of Read for overview)
2. `structure(project)` ~500 tok -- directory symbols (use instead of Glob + Reads)
3. `context(entry)` ~400 tok -- call graph around symbol (use instead of reading caller files)
4. `diff_context(project)` ~800 tok -- changed-code context (use instead of git diff + Read)
5. `impact(function)` ~300 tok -- reverse call graph (use before refactoring)
6. `semantic(query)` ~300 tok -- meaning-based search (use instead of Grep for concepts)

## Deferred / CLI-Routed Tools (20 tools — available via `tldrs` CLI or `--profile full`)

| Category | Tool | Default Route |
|----------|------|---------------|
| **Built-in Overlap** | `tree` | Built-in `Glob` or `tldrs tree` |
| | `search` | Built-in `Grep` or `tldrs search <pattern>` |
| | `imports` | Built-in `Read`, MCP `extract`, or `tldrs imports <file>` |
| **Flow Analysis** | `cfg` | `tldrs cfg <file> <func>` |
| | `dfg` | `tldrs dfg <file> <func>` |
| | `slice` | `tldrs slice <file> <func> <line>` |
| **Codebase Analysis** | `dead` | `tldrs dead <project>` (expensive whole-project scan) |
| | `arch` | `tldrs arch <project>` (expensive whole-project scan) |
| | `calls` | `tldrs calls <project>` (prefer MCP `context`/`impact`) |
| | `importers` | `tldrs importers <module> <project>` |
| | `structural_search` | `tldrs structural '<pattern>'` or `/tldrs-structural` |
| | `change_impact` | `tldrs change-impact --git` |
| **Context / Quality** | `distill` | `tldrs distill --task <task>` |
| | `delegate` | `tldrs packet <task>` or `tldrs context <entry> --delegate <task>` |
| | `diagnostics` | `tldrs diagnostics <path>` |
| | `verify_coherence` | `tldrs diff-context` (auto-verifies multi-file diffs) |
| **Semantic / Admin** | `semantic_index` | `tldrs index <project>` or `tldrs semantic index <project>` |
| | `semantic_info` | `tldrs index --info` or `tldrs doctor` |
| | `hotspots` | `tldrs hotspots` |
| | `status` | `tldrs daemon status` |

**Semantic index**: Run `tldrs index .` (or `tldrs semantic index .`) once before `semantic()`, `tldrs index --info` for index metadata, and `tldrs semantic search <query>` for CLI semantic search. Backends: `faiss` (lighter, Ollama) or `colbert` (better retrieval, heavier).
