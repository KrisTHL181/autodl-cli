"""Tests for the AutoDL-specific MCP configuration."""

from __future__ import annotations

import pytest

pytest.importorskip("click2mcp")

from autodl_cli.mcp.generate import EXCLUDED_PATHS  # noqa: E402


def test_only_auth_paste_is_excluded() -> None:
    """``instance ssh`` now prints under MCP, so it stays a typed tool."""
    assert ("instance", "ssh") not in EXCLUDED_PATHS
    assert ("auth", "paste") in EXCLUDED_PATHS


def test_server_marks_children_as_mcp_invocations() -> None:
    """Every child invocation receives ``AUTODL_MCP=1``."""
    pytest.importorskip("mcp")

    from autodl_cli.mcp import server

    assert server._bridge._env["AUTODL_MCP"] == "1"
