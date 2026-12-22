# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-294, ADS-318: read and stop budget schedules. Meta has no edit, so neither do we."""

import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core.budget_schedule_tools import _unix, manage_budget_schedules, read_budget_schedules

_PATCH = "armavita_meta_ads_mcp.core.budget_schedule_tools.make_api_request"
NOW = int(time.time())
HOUR = 3600


def _iso(ts):
    # Graph's format, in a non-UTC offset, to prove the parse honours it.
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=-6))).strftime("%Y-%m-%dT%H:%M:%S%z")


def _err(raw):
    error = json.loads(raw)["error"]
    return error["message"] if isinstance(error, dict) else error


# A bad id is refused by the shared argument guard (graph_client) or by the tool's own check.
BAD_ID = ("numeric id", "must be the ID of that object", "must be a plain Meta ID")


def _says(text, says):
    return any(s in text for s in says) if isinstance(says, tuple) else says in text


async def _run(tool, replies=None, **kwargs):
    with patch(_PATCH, new_callable=AsyncMock) as api:
        if replies:
            api.side_effect = list(replies)
        else:
            api.return_value = {"success": True}
        raw = await tool(meta_access_token="t", **kwargs)
    return raw, api


def test_unix_reads_graph_datetimes_and_refuses_junk():
    assert _unix(_iso(NOW)) == NOW
    assert _unix("2026-12-20T10:00:00+0000") == 1797760800
    assert _unix(1797760800) == 1797760800 and _unix("1797760800") == 1797760800
    for junk in (None, True, "soon", "2026-12-20", 1.5):
        assert _unix(junk) is None


# --- reading ------------------------------------------------------------------------------------

async def test_list_reads_a_campaigns_or_ad_sets_schedules():
    raw, api = await _run(read_budget_schedules, action="list", ad_object_id="120249692124740625", time_start=NOW, time_stop=NOW + HOUR)
    endpoint, _, params = api.await_args.args
    assert endpoint == "120249692124740625/budget_schedules"
    assert params["time_start"] == NOW and params["time_stop"] == NOW + HOUR and params["page_size"] == 25
    assert "budget_value" in params["fields"] and api.await_args.kwargs["method"] == "GET"


async def test_read_one_schedule():
    raw, api = await _run(read_budget_schedules, action="read", schedule_id="555")
    assert api.await_args.args[0] == "555"


@pytest.mark.parametrize("kwargs, says", [
    ({"action": "delete", "schedule_id": "1"}, "action must be one of"),
    ({"action": "list", "ad_object_id": "act_1"}, BAD_ID),
    ({"action": "list", "ad_object_id": "../me"}, BAD_ID),
    ({"action": "read", "schedule_id": "1/history"}, BAD_ID),
    ({"action": "list", "ad_object_id": "1", "time_start": 10, "time_stop": 5}, "after time_start"),
    ({"action": "list", "ad_object_id": "1", "time_start": NOW * 1000}, "Unix time in seconds"),
])
async def test_read_refusals_send_nothing(kwargs, says):
    raw, api = await _run(read_budget_schedules, **kwargs)
    assert _says(_err(raw), says)
    api.assert_not_awaited()


# --- no editing ------------------------------------------------------------------------------------

def _current(start, end):
    return {"id": "555", "time_start": _iso(start), "time_end": _iso(end)}


async def test_an_edit_is_refused_before_any_call_and_says_what_to_do():
    raw, api = await _run(manage_budget_schedules, action="update", schedule_id="555")
    assert "no longer lets" in _err(raw) and "create_campaign_budget_schedule" in _err(raw)
    api.assert_not_awaited()


@pytest.mark.parametrize("kwargs, says", [
    ({"action": "delete"}, 'must be "stop"'),
    ({"action": ""}, 'must be "stop"'),
    ({"action": "stop", "schedule_id": "act_1"}, BAD_ID),
])
async def test_refusals_before_any_call(kwargs, says):
    kwargs.setdefault("schedule_id", "555")
    raw, api = await _run(manage_budget_schedules, **kwargs)
    assert _says(_err(raw), says)
    api.assert_not_awaited()


# --- stopping (Malorie, Dec 21: allowed; it only removes the planned increase) ------------------

async def test_stop_reads_the_schedule_then_deletes_only_it():
    raw, api = await _run(manage_budget_schedules, replies=[{**_current(NOW + HOUR, NOW + 5 * HOUR), "budget_value_type": "ABSOLUTE"}, {"success": True}],
                          action="stop", schedule_id="555")
    assert json.loads(raw) == {"success": True}
    read, delete = api.await_args_list
    assert read.args[0] == "555" and read.kwargs["method"] == "GET" and "budget_value_type" in read.args[2]["fields"]
    assert delete.args[0] == "555" and delete.kwargs["method"] == "DELETE" and delete.args[2] == {}


async def test_stop_works_on_a_running_schedule():
    raw, api = await _run(manage_budget_schedules, replies=[{**_current(NOW - HOUR, NOW + HOUR), "budget_value_type": "MULTIPLIER"}, {"success": True}],
                          action="stop", schedule_id="555")
    assert api.await_args_list[-1].kwargs["method"] == "DELETE"


@pytest.mark.parametrize("current, says", [
    # A campaign's id: Graph refuses the schedule fields, so nothing is deleted.
    ({"error": {"message": "(#100) Tried accessing nonexisting field (budget_value_type)"}}, "couldn't be read as a budget schedule"),
    # An error alongside what looks like a schedule: still an error.
    ({**_current(NOW + HOUR, NOW + 5 * HOUR), "budget_value_type": "ABSOLUTE", "error": {"message": "partial"}}, "couldn't be read as a budget schedule"),
    # Something that answers but isn't a schedule.
    ({"id": "555", "name": "My campaign"}, "couldn't be read as a budget schedule"),
    ({"id": "555", "budget_value_type": "DAILY", "time_start": _iso(NOW), "time_end": _iso(NOW + HOUR)}, "couldn't be read as a budget schedule"),
    ({"id": "999", "budget_value_type": "ABSOLUTE", "time_start": _iso(NOW), "time_end": _iso(NOW + HOUR)}, "couldn't be read as a budget schedule"),
    ({"id": "555", "budget_value_type": "ABSOLUTE", "time_start": "soon", "time_end": _iso(NOW + HOUR)}, "couldn't be read as a budget schedule"),
    # Already over.
    ({"id": "555", "budget_value_type": "ABSOLUTE", "time_start": _iso(NOW - 6 * HOUR), "time_end": _iso(NOW - HOUR)}, "already ended"),
])
async def test_stop_never_deletes_what_isnt_a_live_schedule(current, says):
    raw, api = await _run(manage_budget_schedules, replies=[current], action="stop", schedule_id="555")
    assert says in _err(raw)
    assert api.await_count == 1 and api.await_args.kwargs["method"] == "GET"
