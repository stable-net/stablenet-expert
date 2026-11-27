#!/usr/bin/env python3
"""Regenerate the chainbench provider in agent-mcp.schema.json from the server itself.

The chainbench MCP server owns its tool names; this repo only records them so that
lint-tool-names.sh can catch a prompt that names a tool the server does not have. A list
kept by hand drifts the moment chainbench renames a tool (it did: chainbench_init and
chainbench_test_run are gone), so this script asks the running server for `tools/list`
and rewrites only the chainbench "tools" block, leaving the rest of the file byte for byte.

    python3 scripts/contract/sync-chainbench-tools.py            # verify; exit 1 on drift
    python3 scripts/contract/sync-chainbench-tools.py --apply    # rewrite, then verify

Requires the `chainbench-mcp` command on PATH (the same one plugins/core-dev/.mcp.json runs)
and CHAINBENCH_DIR in the environment. It talks to that local process over stdin/stdout only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SCHEMA = HERE / "agent-mcp.schema.json"
SERVER_CMD = "chainbench-mcp"
PROVIDER_KEY = '"chainbench": {'
TOOLS_KEY = '"tools": {'
# The server answers tools/list in well under a second; 30 s only guards a hung start.
TIMEOUT_SECONDS = 30
LIST_ID = 2


def fetch_tools(env: dict[str, str]) -> list[dict[str, Any]]:
    """Return the server's tools/list result.

    Raises:
        RuntimeError: when the server is missing, fails, or never answers tools/list.
    """
    if shutil.which(SERVER_CMD) is None:
        raise RuntimeError(f"{SERVER_CMD} not found on PATH")
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "sync-chainbench-tools", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": LIST_ID, "method": "tools/list"},
    ]
    stdin = "".join(json.dumps(m) + "\n" for m in messages)
    try:
        proc = subprocess.run(  # noqa: S603 - fixed command, no shell
            [SERVER_CMD], input=stdin, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, env=env, check=False
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise RuntimeError(f"{SERVER_CMD} failed to run: {err}") from err
    for line in proc.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("id") == LIST_ID and "result" in msg:
            return list(msg["result"]["tools"])
    raise RuntimeError(f"{SERVER_CMD} gave no tools/list answer; stderr: {proc.stderr[-400:]}")


def _inline(obj: dict[str, Any]) -> str:
    """Render a small object on one line in the schema's existing `{ "k": v }` style."""
    if not obj:
        return "{}"
    return (
        "{ "
        + ", ".join(f"{json.dumps(k)}: {_inline(v) if isinstance(v, dict) else json.dumps(v)}" for k, v in obj.items())
        + " }"
    )


def render_entries(tools: list[dict[str, Any]]) -> str:
    """Render the tools block body. Dotted server names become underscores, as Claude Code exposes them."""
    rows = []
    for tool in sorted(tools, key=lambda t: str(t["name"]).replace(".", "_")):
        name = str(tool["name"]).replace(".", "_")
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        typed = {k: ({"type": v["type"]} if isinstance(v.get("type"), str) else {}) for k, v in props.items()}
        summary = str(tool.get("description", "")).split(". ")[0].rstrip(".") + "."
        rows.append(
            f"        {json.dumps(name)}: {{\n"
            f'          "owner": "chainbench",\n'
            f'          "description": {json.dumps(summary, ensure_ascii=False)},\n'
            f'          "input": {{ "properties": {_inline(typed)} }}\n'
            f"        }}"
        )
    return "\n" + ",\n".join(rows) + "\n      "


def tools_block_span(text: str) -> tuple[int, int]:
    """Return the [start, end) span of the chainbench tools object body."""
    start = text.index(TOOLS_KEY, text.index(PROVIDER_KEY)) + len(TOOLS_KEY)
    depth, i = 1, start
    while depth:
        ch = text[i]
        if ch == '"':
            i += 1
            while text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return start, i - 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="rewrite the schema instead of only checking it")
    args = parser.parse_args(argv)

    env = dict(os.environ)
    if not env.get("CHAINBENCH_DIR"):
        sys.stderr.write("sync-chainbench-tools: CHAINBENCH_DIR is not set\n")
        return 2
    try:
        tools = fetch_tools(env)
    except RuntimeError as err:
        sys.stderr.write(f"sync-chainbench-tools: {err}\n")
        return 2

    text = SCHEMA.read_text(encoding="utf-8")
    start, end = tools_block_span(text)
    wanted = text[:start] + render_entries(tools) + text[end:]
    json.loads(wanted)
    if wanted == text:
        sys.stdout.write(f"chainbench tools OK ({len(tools)} tools)\n")
        return 0
    if args.apply:
        SCHEMA.write_text(wanted, encoding="utf-8")
        sys.stdout.write(f"chainbench tools rewritten ({len(tools)} tools)\n")
        return 0
    sys.stdout.write("chainbench tools drift: run with --apply\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
