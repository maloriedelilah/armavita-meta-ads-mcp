# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core.value_rule_tools import list_value_rule_sets, read_value_rule_set

_PATCH_TARGET = "armavita_meta_ads_mcp.core.value_rule_tools.make_api_request"


def _tool_error(raw: str) -> str:
    # ADS-59: tool-level errors come back as the tool's own JSON, never re-wrapped in {"data": ...}.
    return json.loads(raw)["error"]


@pytest.mark.asyncio
async def test_list_value_rule_sets_calls_account_edge_with_default_fields():
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as mock_api:
        mock_api.return_value = {"data": [{"id": "rs_1", "name": "Women 25-64"}]}

        raw = await list_value_rule_sets(ad_account_id="123", meta_access_token="token")

    assert json.loads(raw)["data"][0]["id"] == "rs_1"
    endpoint, token, params = mock_api.call_args.args
    assert endpoint == "act_123/value_rule_set"
    assert token == "token"
    assert params["fields"] == "id,name,status,product_type,is_default_setting"
    assert params["page_size"] == 25
    assert "status" not in params and "product_type" not in params


@pytest.mark.asyncio
async def test_list_value_rule_sets_passes_filters_and_cursor():
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as mock_api:
        mock_api.return_value = {"data": []}

        await list_value_rule_sets(
            ad_account_id="act_123",
            meta_access_token="token",
            status="active",
            product_type="audience",
            page_size=10,
            page_cursor="abc",
        )

    endpoint, _, params = mock_api.call_args.args
    assert endpoint == "act_123/value_rule_set"
    assert params["status"] == "ACTIVE"
    assert params["product_type"] == "AUDIENCE"
    assert params["page_size"] == 10
    assert params["page_cursor"] == "abc"


@pytest.mark.asyncio
async def test_list_value_rule_sets_rejects_bad_filters_without_calling_api():
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as mock_api:
        raw = await list_value_rule_sets(ad_account_id="act_123", meta_access_token="token", status="LIVE")

    assert "Invalid status" in _tool_error(raw)
    mock_api.assert_not_called()


@pytest.mark.asyncio
async def test_list_value_rule_sets_requires_account():
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as mock_api:
        raw = await list_value_rule_sets(ad_account_id="", meta_access_token="token")

    assert _tool_error(raw) == "ad_account_id is required"
    mock_api.assert_not_called()


@pytest.mark.asyncio
async def test_read_value_rule_set_includes_rules_by_default():
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as mock_api:
        mock_api.side_effect = [
            {"id": "rs_1", "name": "Women 25-64", "status": "ACTIVE"},
            {"data": [{"id": "rule_1"}]},
        ]

        raw = await read_value_rule_set(rule_set_id="rs_1", meta_access_token="token")

    payload = json.loads(raw)
    assert payload["name"] == "Women 25-64"
    assert payload["rules"] == {"data": [{"id": "rule_1"}]}
    assert mock_api.call_args_list[0].args[0] == "rs_1"
    assert mock_api.call_args_list[1].args[0] == "rs_1/rules"


@pytest.mark.asyncio
async def test_read_value_rule_set_can_skip_rules():
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as mock_api:
        mock_api.return_value = {"id": "rs_1"}

        raw = await read_value_rule_set(rule_set_id="rs_1", meta_access_token="token", include_rules=False)

    assert json.loads(raw) == {"id": "rs_1"}
    assert mock_api.call_count == 1


@pytest.mark.asyncio
async def test_read_value_rule_set_stops_after_an_error():
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as mock_api:
        mock_api.return_value = {"error": {"message": "Unsupported get request"}}

        raw = await read_value_rule_set(rule_set_id="rs_missing", meta_access_token="token")

    assert json.loads(raw)["error"]["message"] == "Unsupported get request"
    assert mock_api.call_count == 1


# --- manage_value_rules (ADS-290) ---------------------------------------------------------------

from armavita_meta_ads_mcp.core.value_rule_tools import manage_value_rules  # noqa: E402

RULES = [{"name": "Women 25-64", "adjust_sign": "INCREASE", "adjust_value": 20, "conditions": [{"field": "gender", "operator": "IN", "values": ["F"]}]}]


async def _manage(**kwargs):
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as api:
        api.return_value = {"id": "rs_9"}
        raw = await manage_value_rules(meta_access_token="t", **kwargs)
    return json.loads(raw), api


@pytest.mark.asyncio
async def test_create_posts_to_the_account_edge():
    out, api = await _manage(action="create", ad_account_id="123", name="Women 25-64", rules=RULES, product_type="audience", entry_point="l2_audience")
    assert out == {"id": "rs_9"}
    endpoint, _, params = api.call_args.args
    assert endpoint == "act_123/value_rule_set" and api.call_args.kwargs["method"] == "POST"
    assert params == {"name": "Women 25-64", "rules": RULES, "product_type": "AUDIENCE", "entry_point": "L2_AUDIENCE"}


async def _manage_seq(replies, **kwargs):
    with patch(_PATCH_TARGET, new_callable=AsyncMock) as api:
        api.side_effect = list(replies)
        raw = await manage_value_rules(meta_access_token="t", **kwargs)
    return json.loads(raw), api


@pytest.mark.asyncio
async def test_update_reads_the_default_flag_then_posts_only_the_changes():
    out, api = await _manage_seq([{"id": "987", "is_default_setting": False}, {"success": True}],
                                 action="update", rule_set_id="987", rules=RULES, is_default_setting=False)
    read, write = api.call_args_list
    assert read.args[0] == "987" and read.args[2] == {"fields": "id,is_default_setting"} and "method" not in read.kwargs
    assert write.args[0] == "987" and write.args[2] == {"rules": RULES, "is_default_setting": "false"}
    assert write.kwargs["method"] == "POST"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"rules": RULES}, {"entry_point": "L2_AUDIENCE"}, {"rules": RULES, "name": "x"}])
async def test_the_default_sets_rules_and_entry_point_are_refused(change):
    for flag in (True, "true"):
        out, api = await _manage_seq([{"id": "987", "is_default_setting": flag}, {"success": True}],
                                     action="update", rule_set_id="987", **change)
        assert "account default" in out["error"] and api.await_count == 1  # the read, never a write


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{"error": {"message": "HTTP Error: 500"}}, {"id": "987"}, "nope"])
async def test_a_failed_default_read_refuses_the_change(reply):
    out, api = await _manage_seq([reply, {"success": True}], action="update", rule_set_id="987", rules=RULES)
    assert "nothing was changed" in out["error"] and api.await_count == 1


@pytest.mark.asyncio
async def test_renaming_or_taking_a_set_off_the_default_needs_no_read():
    for change in ({"name": "Renamed"}, {"is_default_setting": False}, {"name": "x", "is_default_setting": False}):
        out, api = await _manage(action="update", rule_set_id="987", **change)
        assert api.await_count == 1 and api.call_args.kwargs["method"] == "POST"


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs, says", [
    ({"action": "delete", "rule_set_id": "987"}, "never deleted"),
    ({"action": "update", "rule_set_id": "987", "is_default_setting": True}, "account default"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "rules": RULES, "is_default_setting": True}, "account default"),
    ({"action": "create", "ad_account_id": "me", "name": "x", "rules": RULES}, "ad_account_id must be"),
    ({"action": "create", "ad_account_id": "123", "name": "x"}, "needs name and rules"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "rules": []}, "1 to 256"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "rules": [{}] }, "non-empty object"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "rules": [{"a": 1}] * 257}, "1 to 256"),
    ({"action": "create", "ad_account_id": "123", "name": "", "rules": RULES}, "1 to 256 characters"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "rules": RULES, "product_type": "ADS"}, "Invalid product_type"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "rules": RULES, "entry_point": "ANYWHERE"}, "Invalid entry_point"),
    ({"action": "create", "ad_account_id": "123", "rule_set_id": "9", "name": "x", "rules": RULES}, "create takes"),
    ({"action": "update", "rule_set_id": "rs_9", "name": "x"}, "numeric id"),
    ({"action": "update", "rule_set_id": "987", "product_type": "AUDIENCE"}, "update takes"),
    ({"action": "update", "rule_set_id": "987"}, "at least one"),
])
async def test_manage_refusals_never_reach_meta(kwargs, says):
    out, api = await _manage(**kwargs)
    error = out["error"]
    assert says in (error["message"] if isinstance(error, dict) else error)
    api.assert_not_awaited()


def test_manage_is_not_read_only():
    from armavita_meta_ads_mcp.core.mcp_runtime import _import_tool_modules, mcp_server

    _import_tool_modules()
    annotations = mcp_server._tool_manager._tools["manage_value_rules"].annotations
    assert annotations.readOnlyHint is False and annotations.destructiveHint is False
