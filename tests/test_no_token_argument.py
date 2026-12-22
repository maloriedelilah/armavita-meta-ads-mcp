# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-301: no tool takes the Meta token as an argument, in any mode."""

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp.exceptions import ToolError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core import http_mode, mcp_runtime
from armavita_meta_ads_mcp.core.mcp_runtime import _import_tool_modules, mcp_server

_import_tool_modules()


async def test_no_tool_schema_shows_the_token():
    tools = await mcp_server.list_tools()
    assert len(tools) > 70
    for tool in tools:
        assert "meta_access_token" not in json.dumps(tool.inputSchema), tool.name
    # The Python signatures keep it, for tool-to-tool calls inside the server.
    assert "meta_access_token" in mcp_server._tool_manager.get_tool("list_campaigns").parameters["properties"]


@pytest.mark.parametrize("http", [False, True])
async def test_a_token_argument_is_refused_before_anything_runs(monkeypatch, http):
    monkeypatch.setattr(http_mode, "is_enabled", lambda: http)
    with patch("armavita_meta_ads_mcp.core.campaign_tools.make_api_request", new_callable=AsyncMock) as api:
        with pytest.raises(ToolError) as refused:
            await mcp_server.call_tool("list_campaigns", {"ad_account_id": "act_1", "meta_access_token": "EAAsecret0123456789abc"})
    api.assert_not_called()
    message = str(refused.value)
    assert "meta_access_token is not accepted" in message and "EAAsecret" not in message
    assert ("Authorization" in message) if http else ("--login" in message and "META_ACCESS_TOKEN" in message)


@pytest.mark.parametrize("empty", ["", None, "   "])
async def test_an_empty_token_argument_means_not_given(server_token, empty):
    with patch("armavita_meta_ads_mcp.core.campaign_tools.make_api_request", new_callable=AsyncMock, return_value={"data": []}) as api:
        await mcp_server.call_tool("list_campaigns", {"ad_account_id": "act_1", "meta_access_token": empty})
    assert api.await_args.args[1] == "token"  # the server's own token, not the argument


async def test_the_server_supplies_the_token(server_token):
    with patch("armavita_meta_ads_mcp.core.campaign_tools.make_api_request", new_callable=AsyncMock, return_value={"data": []}) as api:
        await mcp_server.call_tool("list_campaigns", {"ad_account_id": "act_1"})
    assert api.await_args.args[1] == "token"


def test_the_local_message_says_where_the_token_goes():
    assert "--login" in mcp_runtime.TOKEN_ARGUMENT_REFUSED_LOCAL
    assert "META_ACCESS_TOKEN" in mcp_runtime.TOKEN_ARGUMENT_REFUSED_LOCAL
