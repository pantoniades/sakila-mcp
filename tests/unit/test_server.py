import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from mcp.client import Client

from sakila_mcp import __version__
from sakila_mcp.config import Config
from sakila_mcp.pool import Database
from sakila_mcp.server import (
    CAPABILITIES_URI,
    SERVER_NAME,
    SERVER_TITLE,
    build_server,
    utc_offset,
)


@pytest.mark.parametrize(
    ("diff", "expected"),
    [
        (timedelta(0), "+00:00"),
        (timedelta(hours=1), "+01:00"),
        (timedelta(hours=-5, minutes=-30), "-05:30"),
        (timedelta(hours=13, minutes=45), "+13:45"),
        (None, None),
        ("01:00:00", None),
    ],
)
def test_utc_offset(diff: object, expected: str | None) -> None:
    assert utc_offset(diff) == expected


def _format_keywords(node: object) -> list[str]:
    """Every JSON Schema ``format`` keyword in a schema (a string value; a property that
    happens to be named "format" has a schema, i.e. a dict, as its value)."""
    found: list[str] = []
    if isinstance(node, dict):
        if isinstance(node.get("format"), str):
            found.append(node["format"])
        for child in node.values():
            found += _format_keywords(child)
    elif isinstance(node, list):
        for child in node:
            found += _format_keywords(child)
    return found


@pytest.mark.anyio
async def test_tools_registered_read_only() -> None:
    config = Config(user="mcp")
    server = build_server(config, Database(config))
    assert server.name == SERVER_NAME
    tools = await server.list_tools()
    assert [t.name for t in tools] == [
        "server_info",
        "list_databases",
        "list_tables",
        "describe_table",
        "run_query",
        "explain_query",
        "list_procedures",
        "call_procedure",
    ]
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.description
        assert tool.output_schema is not None
        # Clients that validate results against the schema enforce "format" strictly
        # (a "date-time" without a UTC offset is rejected, and MySQL's values have
        # none), so temporal values are plain strings in every output model.
        assert _format_keywords(tool.output_schema) == []


@pytest.mark.anyio
async def test_initialize_advertises_name_and_version() -> None:
    config = Config(user="mcp")
    async with Client(build_server(config, Database(config))) as client:
        info = client.server_info
        tools = await client.list_tools()
    assert info is not None
    assert info.name == SERVER_NAME == "sakila-mcp"
    assert info.title == SERVER_TITLE
    assert info.version == __version__
    for tool in tools.tools:
        assert tool.annotations is not None
        wire = tool.annotations.model_dump(by_alias=True, exclude_none=True)
        assert wire == {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}


@pytest.mark.anyio
async def test_capabilities_resource_registered() -> None:
    config = Config(user="mcp")
    server = build_server(config, Database(config))
    resources = await server.list_resources()
    assert [str(r.uri) for r in resources] == [CAPABILITIES_URI]


def test_help_runs() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "sakila_mcp", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "--config" in result.stdout


def test_bad_config_never_echoes_input(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text('user = "u"\npasword = "leaky-value"\n', encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "sakila_mcp", "--config", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "pasword" in result.stderr
    assert "leaky-value" not in result.stderr
