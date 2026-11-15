"""Shared helpers for command modules.

Command authors should use these instead of reimplementing token handling or
client construction.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import click

from autodl_cli.client import AutoDLClient
from autodl_cli.config import DEFAULT_PROFILE, current_profile, get_app_version, get_base_url, get_timeout

if TYPE_CHECKING:
    from collections.abc import Mapping

#: Environment variable the MCP server sets on every child invocation.
MCP_ENV_VAR = "AUTODL_MCP"


def is_mcp_invocation() -> bool:
    """Report whether this process was started by the MCP server.

    The server sets :data:`MCP_ENV_VAR` to ``"1"`` for typed tools and
    ``autodl_run`` alike, so commands that would otherwise take over the
    terminal can degrade to printing their result instead.

    :returns: ``True`` when running inside an MCP child invocation.
    """
    return os.environ.get(MCP_ENV_VAR) == "1"


def build_client(token: str | None, config: Mapping[str, object]) -> AutoDLClient:
    """Create a client configured from the local settings.

    :param token: API token, or ``None`` for an unauthenticated client.
    :param config: Parsed local config.
    :returns: A client using the configured base URL, timeout, and AppVersion.
    """
    return AutoDLClient(
        token,
        base_url=get_base_url(config),
        timeout=get_timeout(config),
        app_version=get_app_version(config),
    )


def require_token(config: dict[str, object]) -> str:
    """Return the API token, or fail with a clean CLI error.

    :param config: Parsed local config.
    :returns: The API token.
    :raises click.ClickException: When no token is configured.
    """
    token = config.get("token")
    if isinstance(token, str) and token:
        return token
    try:
        profile_name = current_profile()[0]
    except ValueError:
        profile_name = DEFAULT_PROFILE
    raise click.ClickException(
        f"Not authenticated for profile '{profile_name}'. Run `autodl auth paste` first, "
        "or choose another account with `--profile NAME`."
    )
