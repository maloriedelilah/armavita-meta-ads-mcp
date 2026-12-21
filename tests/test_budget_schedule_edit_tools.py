# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-294: read and edit budget schedules under create's guards; never delete."""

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


# --- editing ------------------------------------------------------------------------------------

def _current(start, end):
    return {"id": "555", "time_start": _iso(start), "time_end": _iso(end)}


async def test_update_an_upcoming_schedule_reads_it_then_posts_only_the_change():
    start, end = NOW + 2 * HOUR, NOW + 6 * HOUR
    raw, api = await _run(manage_budget_schedules, replies=[_current(start, end), {"success": True}],
                          action="update", schedule_id="555", budget_value=1500, budget_value_type="absolute",
                          time_start=NOW + HOUR, time_end=NOW + 5 * HOUR)
    assert json.loads(raw) == {"success": True}
    read, write = api.await_args_list
    assert read.args[0] == "555" and read.kwargs["method"] == "GET"
    assert write.args[0] == "555" and write.kwargs["method"] == "POST"
    assert write.args[2] == {"budget_value": 1500, "budget_value_type": "ABSOLUTE", "time_start": NOW + HOUR, "time_end": NOW + 5 * HOUR}


async def test_running_schedule_can_move_its_end_keeping_its_start():
    start = NOW - HOUR
    raw, api = await _run(manage_budget_schedules, replies=[_current(start, NOW + HOUR), {"success": True}],
                          action="update", schedule_id="555", time_start=start, time_end=NOW + 4 * HOUR)
    assert json.loads(raw) == {"success": True}
    assert api.await_args_list[1].args[2] == {"time_start": start, "time_end": NOW + 4 * HOUR}


async def test_running_schedule_amount_only_change_is_allowed():
    raw, api = await _run(manage_budget_schedules, replies=[_current(NOW - HOUR, NOW + HOUR), {"success": True}],
                          action="update", schedule_id="555", budget_value=150, budget_value_type="MULTIPLIER")
    assert json.loads(raw) == {"success": True}


@pytest.mark.parametrize("current, kwargs, says", [
    # An ended schedule isn't changed.
    (_current(NOW - 6 * HOUR, NOW - HOUR), {"budget_value": 100, "budget_value_type": "ABSOLUTE"}, "already ended"),
    # A running one keeps its start, and its end stays ahead and 3 hours from the start.
    (_current(NOW - HOUR, NOW + HOUR), {"time_start": NOW + HOUR, "time_end": NOW + 5 * HOUR}, "can't move"),
    (_current(NOW - HOUR, NOW + HOUR), {"time_start": NOW - HOUR, "time_end": NOW - 60}, "still be ahead"),
    (_current(NOW - 600, NOW + HOUR), {"time_start": NOW - 600, "time_end": NOW + 600}, "at least 3 hours"),
    # An upcoming one gets create's window checks.
    (_current(NOW + HOUR, NOW + 5 * HOUR), {"time_start": NOW - 3600, "time_end": NOW + 4 * HOUR}, "in the past"),
    (_current(NOW + HOUR, NOW + 5 * HOUR), {"time_start": NOW + HOUR, "time_end": NOW + 2 * HOUR}, "at least 3 hours"),
    (_current(NOW + HOUR, NOW + 5 * HOUR), {"time_start": (NOW + HOUR) * 1000, "time_end": (NOW + 5 * HOUR) * 1000}, "milliseconds"),
    # A schedule whose times can't be read isn't touched.
    ({"id": "555", "time_start": "soon", "time_end": "later"}, {"budget_value": 100, "budget_value_type": "ABSOLUTE"}, "current times"),
    ({"error": {"message": "nope"}}, {"budget_value": 100, "budget_value_type": "ABSOLUTE"}, "read the schedule first"),
])
async def test_update_refusals_after_reading_send_no_write(current, kwargs, says):
    raw, api = await _run(manage_budget_schedules, replies=[current], action="update", schedule_id="555", **kwargs)
    assert _says(_err(raw), says)
    assert api.await_count == 1  # the read only


@pytest.mark.parametrize("kwargs, says", [
    ({"action": "delete"}, "action must be one of"),
    ({"action": "stop", "budget_value": 1, "budget_value_type": "ABSOLUTE"}, "only schedule_id"),
    ({"action": "update", "schedule_id": "act_1", "budget_value": 1, "budget_value_type": "ABSOLUTE"}, BAD_ID),
    ({"action": "update"}, "Nothing to change"),
    ({"action": "update", "budget_value": 100}, "together"),
    ({"action": "update", "time_start": NOW + HOUR}, "together"),
    ({"action": "update", "budget_value": 0, "budget_value_type": "ABSOLUTE"}, "more than 0"),
    ({"action": "update", "budget_value": -5, "budget_value_type": "ABSOLUTE"}, "more than 0"),
    ({"action": "update", "budget_value": 100, "budget_value_type": "PERCENT"}, "ABSOLUTE or MULTIPLIER"),
])
async def test_update_refusals_before_any_call(kwargs, says):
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
