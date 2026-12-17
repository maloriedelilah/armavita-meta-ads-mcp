# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-289: automated rules may pause, notify or lower spend; never raise it, never delete."""

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core.ad_rule_tools import execution_problem, manage_ad_rules, read_ad_rules
from armavita_meta_ads_mcp.core.mcp_runtime import _import_tool_modules, mcp_server

_PATCH = "armavita_meta_ads_mcp.core.ad_rule_tools.make_api_request"
EVAL = {"evaluation_type": "SCHEDULE", "filters": [{"field": "cost_per_link_click", "value": 30, "operator": "GREATER_THAN"}]}
PAUSE = {"execution_type": "PAUSE"}
NOTIFY = {"execution_type": "NOTIFICATION"}


def _change(kind, *amounts):
    return {"execution_type": kind, "execution_options": [{"field": "change_spec", "value": {"amount": a, "unit": "PERCENTAGE"}} for a in amounts]}


def _err(raw):
    error = json.loads(raw)["error"]
    return error["message"] if isinstance(error, dict) else error


async def _run(tool, replies=None, **kwargs):
    with patch(_PATCH, new_callable=AsyncMock) as api:
        api.side_effect = list(replies) if replies else None
        if not replies:
            api.return_value = {"success": True}
        raw = await tool(meta_access_token="t", **kwargs)
    return raw, api


# --- what a rule may do ------------------------------------------------------------------------

@pytest.mark.parametrize("spec", [PAUSE, NOTIFY, {"execution_type": "pause"}, _change("CHANGE_BUDGET", -20),
                                  _change("CHANGE_CAMPAIGN_BUDGET", -5.5), _change("CHANGE_BID", -1, -2)])
def test_allowed_execution_specs(spec):
    assert execution_problem(spec) is None


@pytest.mark.parametrize("spec, says", [
    (_change("CHANGE_BUDGET", 20), "only lower"),
    (_change("CHANGE_BUDGET", 0), "only lower"),
    (_change("CHANGE_BID", -1, 5), "only lower"),
    (_change("CHANGE_CAMPAIGN_BUDGET", True), "only lower"),
    ({"execution_type": "CHANGE_BUDGET", "execution_options": [{"field": "change_spec", "value": {"unit": "PERCENTAGE"}}]}, "only lower"),
    ({"execution_type": "CHANGE_BUDGET"}, "needs a change_spec"),
    ({"execution_type": "UNPAUSE"}, "turns spending back on"),
    ({"execution_type": "PING_ENDPOINT"}, "outside address"),
    ({"execution_type": "REBALANCE_BUDGET"}, "isn't allowed"),
    ({"execution_type": "ROTATE"}, "isn't allowed"),
    ({}, "non-empty"),
    (None, "non-empty"),
])
def test_refused_execution_specs(spec, says):
    assert says in execution_problem(spec)


# --- manage_ad_rules ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_is_disabled_by_default_and_posts_to_the_library():
    raw, api = await _run(manage_ad_rules, action="create", ad_account_id="123", name="CPC guard",
                          evaluation_spec=EVAL, execution_spec=PAUSE)
    endpoint, _, params = api.call_args.args
    assert endpoint == "act_123/adrules_library" and api.call_args.kwargs["method"] == "POST"
    assert params == {"name": "CPC guard", "evaluation_spec": EVAL, "execution_spec": PAUSE, "status": "DISABLED"}


@pytest.mark.asyncio
async def test_create_enabled_with_a_lowering_budget_change():
    spec = _change("CHANGE_BUDGET", -20)
    _, api = await _run(manage_ad_rules, action="create", ad_account_id="act_123", name="Trim", evaluation_spec=EVAL,
                        execution_spec=spec, status="enabled", schedule_spec={"schedule_type": "DAILY"})
    assert api.call_args.args[2]["status"] == "ENABLED" and api.call_args.args[2]["schedule_spec"] == {"schedule_type": "DAILY"}


@pytest.mark.asyncio
async def test_update_reads_the_rule_first_and_checks_it_as_it_will_stand():
    replies = [{"id": "9", "status": "DISABLED", "execution_spec": PAUSE}, {"success": True}]
    _, api = await _run(manage_ad_rules, replies, action="update", rule_id="9", status="ENABLED")
    read, write = api.call_args_list
    assert read.args[0] == "9" and read.args[2] == {"fields": "id,status,execution_spec"}
    assert write.args[0] == "9" and write.args[2] == {"status": "ENABLED"} and write.kwargs["method"] == "POST"


@pytest.mark.asyncio
async def test_a_spend_raising_rule_made_elsewhere_cant_be_switched_on_or_run():
    raising = {"id": "9", "status": "DISABLED", "execution_spec": _change("CHANGE_BUDGET", 50)}
    for kwargs in ({"action": "update", "rule_id": "9", "status": "ENABLED"},
                   {"action": "update", "rule_id": "9", "name": "renamed"},
                   {"action": "execute", "rule_id": "9"}):
        raw, api = await _run(manage_ad_rules, [raising, {"success": True}], **kwargs)
        assert "only lower" in _err(raw) and api.await_count == 1  # the read only, never a write


@pytest.mark.asyncio
async def test_an_update_cant_swap_in_a_raising_spec():
    replies = [{"id": "9", "status": "ENABLED", "execution_spec": PAUSE}, {"success": True}]
    raw, api = await _run(manage_ad_rules, replies, action="update", rule_id="9", execution_spec={"execution_type": "UNPAUSE"})
    assert "turns spending back on" in _err(raw) and api.await_count == 1


@pytest.mark.asyncio
async def test_switching_any_rule_off_is_always_allowed():
    _, api = await _run(manage_ad_rules, action="update", rule_id="9", status="disabled")
    assert api.await_count == 1 and api.call_args.args[2] == {"status": "DISABLED"}


@pytest.mark.asyncio
async def test_execute_checks_then_runs():
    replies = [{"id": "9", "status": "ENABLED", "execution_spec": NOTIFY}, {"success": True}]
    _, api = await _run(manage_ad_rules, replies, action="execute", rule_id="9")
    assert api.call_args_list[1].args[0] == "9/execute"


@pytest.mark.asyncio
async def test_preview_never_reads_or_acts():
    _, api = await _run(manage_ad_rules, action="preview", rule_id="9")
    assert api.await_count == 1 and api.call_args.args[0] == "9/preview"


@pytest.mark.asyncio
async def test_a_failed_read_stops_the_write():
    raw, api = await _run(manage_ad_rules, [{"error": {"message": "HTTP Error: 400"}}], action="execute", rule_id="9")
    assert "error" in json.loads(raw) and api.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs, says", [
    ({"action": "delete", "rule_id": "9"}, "never deleted"),
    ({"action": "update", "rule_id": "9", "status": "DELETED"}, "never deleted"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "evaluation_spec": EVAL, "execution_spec": PAUSE, "status": "DELETED"}, "never deleted"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "evaluation_spec": EVAL, "execution_spec": _change("CHANGE_BUDGET", 10)}, "only lower"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "evaluation_spec": EVAL, "execution_spec": {"execution_type": "PING_ENDPOINT"}}, "outside address"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "evaluation_spec": EVAL}, "needs name"),
    ({"action": "create", "ad_account_id": "me", "name": "x", "evaluation_spec": EVAL, "execution_spec": PAUSE}, "ad_account_id must be"),
    ({"action": "create", "ad_account_id": "123", "rule_id": "9", "name": "x", "evaluation_spec": EVAL, "execution_spec": PAUSE}, "not rule_id"),
    ({"action": "create", "ad_account_id": "123", "name": "x" * 257, "evaluation_spec": EVAL, "execution_spec": PAUSE}, "1 to 256"),
    ({"action": "create", "ad_account_id": "123", "name": "x", "evaluation_spec": {}, "execution_spec": PAUSE}, "non-empty"),
    ({"action": "update", "rule_id": "9"}, "at least one"),
    ({"action": "update", "rule_id": "act_9", "status": "ENABLED"}, "not an ad account"),  # the shared argument guard
    ({"action": "update", "rule_id": "9a", "status": "ENABLED"}, "numeric id"),
    ({"action": "update", "rule_id": "9", "ad_account_id": "1", "status": "ENABLED"}, "not ad_account_id"),
    ({"action": "execute", "rule_id": "9", "status": "ENABLED"}, "only rule_id"),
    ({"action": "preview", "rule_id": "9", "name": "x"}, "only rule_id"),
])
async def test_manage_refusals_never_reach_meta(kwargs, says):
    raw, api = await _run(manage_ad_rules, **kwargs)
    assert says in _err(raw)
    api.assert_not_awaited()


# --- read_ad_rules ----------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs, endpoint", [
    ({"action": "list", "ad_account_id": "123"}, "act_123/adrules_library"),
    ({"action": "read", "rule_id": "9"}, "9"),
    ({"action": "governing", "object_id": "55"}, "55/adrules_governed"),
    ({"action": "history", "rule_id": "9", "action_filter": "PAUSED", "hide_no_changes": True, "object_id": "55"}, "9/history"),
    ({"action": "account_history", "ad_account_id": "123", "evaluation_type": "trigger"}, "act_123/adrules_history"),
])
async def test_reads(kwargs, endpoint):
    _, api = await _run(read_ad_rules, **kwargs)
    assert api.call_args.args[0] == endpoint and "method" not in api.call_args.kwargs


@pytest.mark.asyncio
async def test_history_filters_are_passed():
    _, api = await _run(read_ad_rules, action="history", rule_id="9", action_filter="CHANGED_BUDGET", hide_no_changes=False, object_id="55")
    params = api.call_args.args[2]
    assert params["action"] == "CHANGED_BUDGET" and params["hide_no_changes"] == "false" and params["object_id"] == "55"


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs, says", [
    ({"action": "delete"}, "action must be one of"),
    ({"action": "list", "ad_account_id": "me"}, "ad_account_id must be"),
    ({"action": "read", "rule_id": "act_1"}, "not an ad account"),  # the shared argument guard
    ({"action": "read", "rule_id": "1x"}, "numeric id"),
    ({"action": "governing", "object_id": "act_1"}, "numeric id"),
    ({"action": "history", "rule_id": "9", "action_filter": "paused; DROP"}, "history action"),
    ({"action": "list", "ad_account_id": "1", "evaluation_type": "SCHEDULE"}, "account_history only"),
    ({"action": "account_history", "ad_account_id": "1", "evaluation_type": "NOW"}, "SCHEDULE or TRIGGER"),
])
async def test_read_refusals_never_reach_meta(kwargs, says):
    raw, api = await _run(read_ad_rules, **kwargs)
    assert says in _err(raw)
    api.assert_not_awaited()


def test_annotations():
    _import_tool_modules()
    tools = mcp_server._tool_manager._tools
    assert tools["read_ad_rules"].annotations.readOnlyHint is True
    assert tools["manage_ad_rules"].annotations.readOnlyHint is False
    assert tools["manage_ad_rules"].annotations.destructiveHint is False
