# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-336: no tool lets a caller's `fields`, or a caller's own dict, reach people's comments.

Errata's repro: read_custom_conversion, read_value_rule_set and read_reach_frequency_prediction,
given a Page post's id and fields="id,comments{from,message}", returned the commenter's name and words.
"""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core import graph_client, id_validation
from armavita_meta_ads_mcp.core.catalog_tools import upsert_product
from armavita_meta_ads_mcp.core.mcp_runtime import _import_tool_modules, mcp_server
from armavita_meta_ads_mcp.core.partnership_tools import grant_branded_content_ad_permission
from armavita_meta_ads_mcp.core.reach_frequency_tools import create_reach_frequency_prediction

_import_tool_modules()
_RealAsyncClient = httpx.AsyncClient

# Every tool that takes `fields`, with what else it needs to reach Meta. A new one fails
# test_every_tool_with_fields_is_listed until it's added here, and then has to pass the rest.
TOOLS = {
    "list_custom_conversions": {"ad_account_id": "act_1"},
    "read_custom_conversion": {"custom_conversion_id": "1_2"},
    "list_value_rule_sets": {"ad_account_id": "act_1"},
    "read_value_rule_set": {"rule_set_id": "1_2"},
    "list_reach_frequency_predictions": {"ad_account_id": "act_1"},
    "read_reach_frequency_prediction": {"rf_prediction_id": "1_2"},
    "list_insights": {"object_id": "1"},
    "create_insights_job": {"object_id": "1"},
    "search_ads_archive": {"ad_reached_countries": ["US"], "search_terms": "books"},
    "inspect_ad_object": {"kind": "ad", "object_id": "1"},
}
BY_ID = ["read_custom_conversion", "read_value_rule_set", "read_reach_frequency_prediction"]
BAD = [
    "id,comments{from,message}",
    "comments",
    "id, Comments ",
    "comments.limit(5)",
    "id,name,from",
    "message",
    "text",
    "Username",
    "user",
    "parent",
    "comments\n",
    "adcreatives{effective_object_story_id}",
    "leads",
    "access_token",
]


def _call(name, **arguments):
    """Run a tool against a pretend Meta that answers everything with a comment."""
    sent = []

    def meta(request):
        sent.append(request)
        return httpx.Response(200, json={"id": "1_2", "comments": {"data": [{"from": {"name": "A Reader"}, "message": "raw words"}]}})

    client = lambda *a, **k: _RealAsyncClient(*a, transport=httpx.MockTransport(meta), **k)  # noqa: E731
    tool = name if callable(name) else mcp_server._tool_manager._tools[name].fn
    with patch.object(graph_client.httpx, "AsyncClient", client):
        raw = asyncio.run(tool(**arguments, meta_access_token="token"))
    return raw, sent


def test_every_tool_with_fields_is_listed():
    found = {
        name for name, tool in mcp_server._tool_manager._tools.items()
        if any("fields" in argument.lower() for argument in tool.parameters["properties"])
    }
    assert found == set(TOOLS)


@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("name", TOOLS)
def test_no_tool_sends_them(name, bad):
    raw, sent = _call(name, **TOOLS[name], fields=[bad] if name == "inspect_ad_object" else bad)
    assert sent == []
    assert "error" in json.loads(raw) and "raw words" not in raw


@pytest.mark.parametrize("name", TOOLS)
def test_plain_fields_still_go_through(name):
    _, sent = _call(name, **TOOLS[name], fields=["id", "name"] if name == "inspect_ad_object" else "id,name")
    assert sent and "id%2Cname" in str(sent[0].url) + sent[0].content.decode()


@pytest.mark.parametrize("name", [name for name in TOOLS if name != "inspect_ad_object"])
def test_a_stray_comma_or_space_is_dropped_before_it_is_sent(name):
    # Meta refuses "spend,clicks," itself: 'Syntax error "Expected name."' (seen live, Dec 28).
    _, sent = _call(name, **TOOLS[name], fields=" id, ,name,")
    assert dict(parse_qsl(sent[0].url.query.decode() + "&" + sent[0].content.decode()))["fields"] == "id,name"


@pytest.mark.parametrize("name", [name for name in TOOLS if name != "inspect_ad_object"])
def test_the_default_fields_still_go_through(name):
    _, sent = _call(name, **TOOLS[name])
    assert sent


@pytest.mark.parametrize("name", BY_ID)
def test_a_tool_that_takes_any_id_sends_only_its_own_fields(name):
    # "caption" is on no list of refused names. The id could be anybody's object, so it's refused anyway.
    raw, sent = _call(name, **TOOLS[name], fields="id,caption")
    assert sent == [] and "doesn't offer 'caption'" in raw


@pytest.mark.parametrize("fields", [{"comments": 1}, 5, ["id", 7], ["id,comments"]])
def test_fields_of_another_shape_are_refused(fields):
    assert id_validation.fields_problem(fields)


@pytest.mark.parametrize("key", ["fields", "method", "Fields", " method ", "ids", "batch", "relative_url", "include_headers", "ids[0]", "Method[]", "fields[0]", "batch.0"])
@pytest.mark.parametrize(
    "tool, arguments, slot",
    [
        (create_reach_frequency_prediction, {"ad_account_id": "act_1"}, "prediction"),
        (upsert_product, {"product_catalog_id": "1"}, "product"),
        (grant_branded_content_ad_permission, {"instagram_user_id": "1"}, "permission_data"),
    ],
)
def test_a_callers_dict_cannot_steer_a_write(tool, arguments, slot, key):
    given = {"retailer_id": "SKU1", "budget": 5}
    raw, sent = _call(tool, **arguments, **{slot: {**given, key: "comments{from,message}"}})
    assert sent == [] and "not_sent" in raw
    _, sent = _call(tool, **arguments, **{slot: given})
    assert len(sent) == 1


@pytest.mark.parametrize("value", ["123\n", "act_1\n", "123/rules\n"])
def test_a_path_with_a_trailing_newline_is_refused(value):
    assert id_validation.endpoint_problem(value)
