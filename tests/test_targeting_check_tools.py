# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-297: query_targeting's validate, describe and minimum_budgets, read-only and bounded."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp.shared.memory import create_connected_server_and_client_session

from armavita_meta_ads_mcp.core import graph_client
from armavita_meta_ads_mcp.core.mcp_runtime import _import_tool_modules, mcp_server
from armavita_meta_ads_mcp.core.targeting_check_tools import query_targeting

_PATCH = "armavita_meta_ads_mcp.core.targeting_check_tools.make_api_request"
_RealAsyncClient = httpx.AsyncClient



pytestmark = pytest.mark.usefixtures("server_token")

async def _q(**kwargs):
    with patch(_PATCH, new_callable=AsyncMock) as api:
        api.return_value = {"data": []}
        raw = await query_targeting(meta_access_token="t", **kwargs)
    return json.loads(raw), api


@pytest.mark.asyncio
async def test_validate_by_ids_names_and_list():
    _, api = await _q(ad_account_id="123", operation="validate", id_list=["6003139266461"], name_list=["Science fiction"],
                      targeting_list=[{"type": "interests", "id": "6003139266461"}], is_exclusion=False)
    endpoint, token, params = api.call_args.args
    assert endpoint == "act_123/targetingvalidation" and token == "t"
    assert params == {"id_list": ["6003139266461"], "name_list": ["Science fiction"],
                      "targeting_list": [{"type": "interests", "id": "6003139266461"}], "is_exclusion": "false"}


@pytest.mark.asyncio
async def test_describe_sends_the_spec():
    spec = {"geo_locations": {"countries": ["US"]}, "age_min": 25}
    _, api = await _q(ad_account_id="act_123", operation="Describe", targeting_spec=spec, discard_placements=True)
    endpoint, _, params = api.call_args.args
    assert endpoint == "act_123/targetingsentencelines"
    assert params == {"targeting_spec": spec, "discard_placements": "true"}


@pytest.mark.asyncio
async def test_minimum_budgets_with_and_without_bid():
    _, api = await _q(ad_account_id="123", operation="minimum_budgets")
    assert api.call_args.args[0] == "act_123/minimum_budgets" and api.call_args.args[2] == {}
    _, api = await _q(ad_account_id="123", operation="minimum_budgets", bid_amount=150)
    assert api.call_args.args[2] == {"bid_amount": 150}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs, says",
    [
        ({"ad_account_id": "123", "operation": "browse"}, "operation must be one of"),
        ({"ad_account_id": "123", "operation": "delete"}, "operation must be one of"),
        ({"ad_account_id": "me", "operation": "minimum_budgets"}, "ad_account_id must be"),
        ({"ad_account_id": "123", "operation": "validate"}, "validate needs"),
        ({"ad_account_id": "123", "operation": "validate", "id_list": ["abc"]}, "numeric ids"),
        ({"ad_account_id": "123", "operation": "validate", "id_list": ["1"] * 51}, "at most 50"),
        ({"ad_account_id": "123", "operation": "validate", "name_list": [" "]}, "non-empty names"),
        ({"ad_account_id": "123", "operation": "validate", "targeting_list": [{"type": "interests"}]}, "targeting_list takes"),
        ({"ad_account_id": "123", "operation": "describe"}, "describe needs"),
        ({"ad_account_id": "123", "operation": "describe", "targeting_spec": {}}, "describe needs"),
        ({"ad_account_id": "123", "operation": "minimum_budgets", "bid_amount": 0}, "positive whole number"),
        ({"ad_account_id": "123", "operation": "minimum_budgets", "bid_amount": True}, "positive whole number"),
        # Parameters belong to one operation each.
        ({"ad_account_id": "123", "operation": "minimum_budgets", "targeting_spec": {"age_min": 18}}, "doesn't apply"),
        ({"ad_account_id": "123", "operation": "describe", "targeting_spec": {"age_min": 18}, "id_list": ["1"]}, "doesn't apply"),
        ({"ad_account_id": "123", "operation": "validate", "id_list": ["1"], "bid_amount": 5}, "doesn't apply"),
    ],
)
async def test_refusals_never_reach_meta(kwargs, says):
    out, api = await _q(**kwargs)
    error = out["error"]
    assert says in (error["message"] if isinstance(error, dict) else error)
    api.assert_not_awaited()


def test_through_mcp_it_is_one_get_with_json_encoded_lists():
    _import_tool_modules()
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [{"id": "6003139266461", "valid": True}]})

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return _RealAsyncClient(*args, transport=httpx.MockTransport(handler), **kwargs)

    async def run():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            with patch.object(graph_client.httpx, "AsyncClient", side_effect=factory), patch.object(
                graph_client.asyncio, "sleep", new_callable=AsyncMock
            ):
                return await client.call_tool(
                    "query_targeting",
                    {"ad_account_id": "123", "operation": "validate", "id_list": ["6003139266461"]},
                )

    result = asyncio.run(run())
    assert result.isError is False
    assert [c.method for c in calls] == ["GET"]
    assert calls[0].url.path.endswith("/act_123/targetingvalidation")
    assert json.loads(calls[0].url.params["id_list"]) == ["6003139266461"]


def test_the_tool_is_marked_read_only():
    _import_tool_modules()
    assert mcp_server._tool_manager._tools["query_targeting"].annotations.readOnlyHint is True
