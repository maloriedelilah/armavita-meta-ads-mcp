# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-291: inspect_ad_object reads exactly the asked-for fields of one object, read-only."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp.shared.memory import create_connected_server_and_client_session

from armavita_meta_ads_mcp.core import graph_client, id_validation, inspect_tools
from armavita_meta_ads_mcp.core.inspect_tools import inspect_ad_object
from armavita_meta_ads_mcp.core.mcp_runtime import _import_tool_modules, mcp_server

_PATCH = "armavita_meta_ads_mcp.core.inspect_tools.make_api_request"
_RealAsyncClient = httpx.AsyncClient



pytestmark = pytest.mark.usefixtures("server_token")

async def _inspect(**kwargs):
    with patch(_PATCH, new_callable=AsyncMock) as api:
        api.return_value = {"id": "1", "targeting": {"age_min": 25}}
        raw = await inspect_ad_object(meta_access_token="t", **kwargs)
    return json.loads(raw), api


@pytest.mark.asyncio
async def test_reads_one_object_with_exactly_the_asked_fields_plus_id():
    out, api = await _inspect(kind="ad_set", object_id="120249963388430625", fields=["targeting", "attribution_spec"])
    assert out == {"id": "1", "targeting": {"age_min": 25}}
    endpoint, token, params = api.call_args.args
    assert endpoint == "120249963388430625" and token == "t"
    assert params == {"fields": "attribution_spec,id,targeting"}
    assert api.await_count == 1


@pytest.mark.asyncio
async def test_an_account_takes_act_or_digits():
    for given in ("act_899497882591196", "899497882591196"):
        _, api = await _inspect(kind="account", object_id=given, fields=["currency"])
        assert api.call_args.args[0] == "act_899497882591196"


@pytest.mark.asyncio
async def test_duplicates_are_asked_once():
    _, api = await _inspect(kind="ad", object_id="5", fields=["status", "status", "id"])
    assert api.call_args.args[2] == {"fields": "id,status"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs, says",
    [
        ({"kind": "page", "object_id": "1", "fields": ["name"]}, "kind must be one of"),
        ({"kind": "", "object_id": "1", "fields": ["name"]}, "kind must be one of"),
        ({"kind": "ad_set", "object_id": "", "fields": ["name"]}, "object_id is required"),
        # An account or "me" where an object belongs would read the account or the user instead.
        ({"kind": "ad_set", "object_id": "act_123", "fields": ["name"]}, "numeric id"),
        ({"kind": "campaign", "object_id": "me", "fields": ["name"]}, "numeric id"),
        # A path is refused by the fork's shared argument guard before the tool runs.
        ({"kind": "ad", "object_id": "12/insights", "fields": ["name"]}, "object_id must be"),
        ({"kind": "account", "object_id": "me", "fields": ["name"]}, "ad account id"),
        ({"kind": "account", "object_id": "act_12x", "fields": ["name"]}, "ad account id"),
        ({"kind": "ad_set", "object_id": "1", "fields": []}, "fields is required"),
        ({"kind": "ad_set", "object_id": "1", "fields": ["f%d" % i for i in range(31)]}, "at most 30"),
        # Nested edges, dotted paths, commas and odd characters are not simple names.
        ({"kind": "ad", "object_id": "1", "fields": ["creative{id,url_tags}"]}, "simple field name"),
        ({"kind": "ad", "object_id": "1", "fields": ["creative.url_tags"]}, "simple field name"),
        ({"kind": "ad", "object_id": "1", "fields": ["status,name"]}, "simple field name"),
        ({"kind": "ad", "object_id": "1", "fields": [""]}, "simple field name"),
        ({"kind": "ad", "object_id": "1", "fields": ["x" * 65]}, "simple field name"),
        # Credentials are never asked for, whatever they're called.
        ({"kind": "account", "object_id": "1", "fields": ["Token"]}, "credential"),
        ({"kind": "account", "object_id": "1", "fields": ["page_token"]}, "credential"),
        ({"kind": "account", "object_id": "1", "fields": ["app_secret"]}, "credential"),
        ({"kind": "account", "object_id": "1", "fields": ["password"]}, "credential"),
        ({"kind": "account", "object_id": "1", "fields": ["cookie"]}, "credential"),
        # An edge named as a plain field is expanded by Graph: personal-data edges are refused (Errata).
        ({"kind": "ad", "object_id": "1", "fields": ["status", "leads"]}, "personal data"),
        ({"kind": "ad", "object_id": "1", "fields": ["Leads"]}, "personal data"),
        ({"kind": "creative", "object_id": "1", "fields": ["field_data"]}, "personal data"),
        ({"kind": "account", "object_id": "1", "fields": ["users"]}, "personal data"),
        ({"kind": "account", "object_id": "1", "fields": ["assigned_users"]}, "personal data"),
        ({"kind": "campaign", "object_id": "1", "fields": ["conversations"]}, "personal data"),
        ({"kind": "campaign", "object_id": "1", "fields": ["comments"]}, "personal data"),
        ({"kind": "campaign", "object_id": "1", "fields": ["feed"]}, "personal data"),
    ],
)
async def test_refusals_never_reach_meta(kwargs, says):
    out, api = await _inspect(**kwargs)
    error = out["error"]
    assert says in (error["message"] if isinstance(error, dict) else error)
    api.assert_not_awaited()


def _graph(handler):
    calls = []

    def counted(request):
        calls.append(request)
        return handler(request)

    def client_factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return _RealAsyncClient(*args, transport=httpx.MockTransport(counted), **kwargs)

    return calls, client_factory


def _call_tool(arguments, handler):
    """Through a real MCP session and graph_client, against a fake Graph."""
    _import_tool_modules()
    calls, factory = _graph(handler)

    async def run():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            with patch.object(graph_client.httpx, "AsyncClient", side_effect=factory), patch.object(
                graph_client.asyncio, "sleep", new_callable=AsyncMock
            ):
                return await client.call_tool("inspect_ad_object", {**arguments})

    return asyncio.run(run()), calls


def test_it_is_one_get_and_a_token_in_the_answer_is_redacted():
    reply = {"id": "7", "url_tags": "a=1", "page": {"access_token": "EAAsecret"}, "next": "https://graph.facebook.com/x?access_token=EAAsecret"}
    result, calls = _call_tool({"kind": "creative", "object_id": "7", "fields": ["url_tags"]}, lambda r: httpx.Response(200, json=reply))
    assert result.isError is False
    assert [c.method for c in calls] == ["GET"]
    assert calls[0].url.path.endswith("/7") and calls[0].url.params["fields"] == "id,url_tags"
    text = result.content[0].text
    assert "EAAsecret" not in text and json.loads(text)["url_tags"] == "a=1"


def test_a_field_naming_access_token_is_refused_before_any_call():
    result, calls = _call_tool({"kind": "account", "object_id": "1", "fields": ["access_token"]}, lambda r: httpx.Response(200, json={}))
    assert result.isError is True and calls == []


def test_metas_error_comes_back_as_iserror():
    body = {"error": {"code": 100, "message": "(#100) Tried accessing nonexisting field (nope)"}}
    result, calls = _call_tool({"kind": "ad_set", "object_id": "1", "fields": ["nope"]}, lambda r: httpx.Response(400, json=body))
    assert result.isError is True and len(calls) == 1
    assert "nonexisting field" in result.content[0].text


def test_the_tool_is_marked_read_only():
    _import_tool_modules()
    tool = mcp_server._tool_manager._tools["inspect_ad_object"]
    assert tool.annotations.readOnlyHint is True


def test_kinds_match_upstream():
    assert set(inspect_tools.KINDS) == {
        "account", "campaign", "ad_set", "ad", "creative", "custom_audience", "saved_audience", "video", "label",
    }


def test_every_personal_data_edge_is_refused_before_any_call():
    for edge in sorted(id_validation.PERSONAL_DATA_EDGES | id_validation.PERSONAL_CONTENT_FIELDS):
        out, api = asyncio.run(_inspect(kind="ad", object_id="1", fields=[edge]))
        assert "personal data" in out["error"]["message"], edge
        api.assert_not_awaited()


def test_ordinary_edges_and_fields_still_work():
    out, api = asyncio.run(_inspect(kind="ad", object_id="1", fields=["adcreatives", "ad_review_feedback", "issues_info"]))
    assert "error" not in out and api.await_count == 1
