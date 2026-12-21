# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Budget schedules (Meta's "high-demand periods"): create, read and edit.

A budget schedule raises a campaign's or ad set's daily budget for a window, then drops it
back. read_budget_schedules and manage_budget_schedules come from upstream's
src/budget_schedules.rs (branch rust, 32f0f80; ADS-294), with this fork's guards:

- An edit passes the same checks as create_campaign_budget_schedule: a positive amount, a
  window of at least 3 hours, and no start in the past.
- An edit reads the schedule first and fails closed if it can't. A schedule that has ended
  isn't changed. A running one keeps its start, and its new end must still be ahead.
- "stop" cancels a schedule with Meta's DELETE on it (Malorie, Dec 21: it only removes the
  planned increase). The id is read first and must be a budget schedule, so a campaign's or
  ad's id can never reach the DELETE. Nothing else is deleted from here.
"""


import json
import re
import time
from datetime import datetime
from typing import Any, Dict, Optional

from . import money
from .graph_client import make_api_request, meta_api_tool
from .mcp_runtime import mcp_server
from mcp.types import ToolAnnotations

_ALLOWED_BUDGET_VALUE_TYPES = {"ABSOLUTE", "MULTIPLIER"}
# Meta: a high-demand period lasts at least 3 hours.
_MIN_WINDOW_SECONDS = 3 * 3600
# A start a little in the past is clock skew; more than this would raise the budget at once.
_START_GRACE_SECONDS = 300
# Unix seconds stay below this until the year 5138; a millisecond timestamp is far above it.
_MAX_UNIX_SECONDS = 10**11
_FIELDS = "id,budget_value,budget_value_type,time_start,time_end,recurrence_type"
_NUMERIC = re.compile(r"^\d+$")
READ_ACTIONS = ("list", "read")
MANAGE_ACTIONS = ("update", "stop")


def _refuse(message: str) -> str:
    return json.dumps({"error": message}, indent=2)


def _numeric(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text if _NUMERIC.match(text) else None


def _unix(value: Any) -> Optional[int]:
    """A Graph time as Unix seconds. Graph returns datetimes like 2026-12-20T10:00:00-0800."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        try:
            return int(datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z").timestamp())
        except ValueError:
            return None
    return None


def _window_problem(time_start, time_end, now: float) -> Optional[str]:
    for name, value in (("time_start", time_start), ("time_end", time_end)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return f"{name} must be a Unix time in seconds (a whole number)."
        if value >= _MAX_UNIX_SECONDS:
            return f"{name}={value} looks like milliseconds; pass Unix seconds."
    if time_end <= time_start:
        return "time_end must be after time_start. Nothing was created."
    if time_end - time_start < _MIN_WINDOW_SECONDS:
        return "A budget schedule must last at least 3 hours (Meta's minimum). Nothing was created."
    if time_start < now - _START_GRACE_SECONDS:
        return (
            "time_start is in the past. A schedule starting in the past would raise the budget the "
            "moment it's created. Pass a future time_start. Nothing was created."
        )
    return None


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def create_campaign_budget_schedule(
    campaign_id: str,
    budget_value: int,
    budget_value_type: str,
    time_start: int,
    time_end: int,
    meta_access_token: Optional[str] = None,
) -> str:
    """Create a high-demand budget schedule for a campaign (only for daily budgets).

    The schedule is live as soon as it's created: there is no paused state, so the budget
    rises automatically at `time_start` and returns at `time_end`, whatever the campaign's
    other settings. `time_start` and `time_end` are Unix times in seconds; the window must be
    at least 3 hours and start in the future.

    `budget_value_type`:
    - ABSOLUTE: `budget_value` is the increase, in the ad account's minor currency units
      (cents for USD, EUR, GBP, CAD, AUD, so 2000 = 20.00; whole units for JPY, KRW and other
      currencies without cents). read_ad_account shows the account's currency.
    - MULTIPLIER: `budget_value` is the increase as a percentage of the daily budget.
    Either way it must be more than 0, and Meta caps the total at 8x the daily budget.
    """
    if not campaign_id:
        return json.dumps({"error": "A campaign ID must be provided"}, indent=2)
    if budget_value is None:
        return json.dumps({"error": "No budget_value was provided"}, indent=2)
    if time_start is None or time_end is None:
        return json.dumps({"error": "time_start and time_end are required"}, indent=2)
    value_error = money.amount_problem("budget_value", budget_value)
    if value_error:
        return json.dumps({"error": value_error}, indent=2)
    window_error = _window_problem(time_start, time_end, time.time())
    if window_error:
        return json.dumps({"error": window_error}, indent=2)

    normalized_type = str(budget_value_type or "").upper().strip()
    if normalized_type not in _ALLOWED_BUDGET_VALUE_TYPES:
        return json.dumps(
            {
                "error": "Invalid budget_value_type",
                "details": "budget_value_type must be ABSOLUTE or MULTIPLIER",
            },
            indent=2,
        )

    payload = {
        "budget_value": budget_value,
        "budget_value_type": normalized_type,
        "time_start": time_start,
        "time_end": time_end,
    }

    result = await make_api_request(f"{campaign_id}/budget_schedules", meta_access_token, payload, method="POST")
    return json.dumps(result, indent=2)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def read_budget_schedules(
    action: str,
    meta_access_token: Optional[str] = None,
    ad_object_id: Optional[str] = None,
    schedule_id: Optional[str] = None,
    time_start: Optional[int] = None,
    time_stop: Optional[int] = None,
    page_size: int = 25,
    page_cursor: str = "",
) -> str:
    """Read budget schedules (scheduled budget increases). Read-only.

    `action`:
    - "list": a campaign's or ad set's schedules (`ad_object_id`). Optional `time_start` and
      `time_stop` (Unix seconds) keep only schedules in that range.
    - "read": one schedule (`schedule_id`).

    Each schedule has budget_value, budget_value_type (ABSOLUTE in the account's minor units,
    or MULTIPLIER as a percentage), time_start and time_end.
    """
    op = str(action or "").strip().lower()
    if op not in READ_ACTIONS:
        return _refuse(f"action must be one of: {', '.join(READ_ACTIONS)}.")
    params: Dict[str, Any] = {"fields": _FIELDS}
    if op == "list":
        target = _numeric(ad_object_id)
        if not target:
            return _refuse("ad_object_id must be a campaign's or ad set's numeric id.")
        for name, value in (("time_start", time_start), ("time_stop", time_stop)):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value >= _MAX_UNIX_SECONDS:
                return _refuse(f"{name} must be a Unix time in seconds.")
            params[name] = value
        if time_start is not None and time_stop is not None and time_stop <= time_start:
            return _refuse("time_stop must be after time_start.")
        params["page_size"] = int(page_size)
        if page_cursor:
            params["page_cursor"] = page_cursor
        endpoint = f"{target}/budget_schedules"
    else:
        schedule = _numeric(schedule_id)
        if not schedule:
            return _refuse("schedule_id must be the schedule's numeric id.")
        endpoint = schedule
    result = await make_api_request(endpoint, meta_access_token, params, method="GET")
    return json.dumps(result, indent=2)


def _edit_problem(current: Dict[str, Any], time_start, time_end, now: float) -> Optional[str]:
    """Why these new times can't go on the schedule as it stands, or None."""
    cur_start, cur_end = _unix(current.get("time_start")), _unix(current.get("time_end"))
    if cur_start is None or cur_end is None:
        return "Couldn't read the schedule's current times, so nothing was changed."
    if cur_end <= now:
        return "This schedule has already ended, so it isn't changed. Create a new one instead."
    if time_start is None:
        return None
    if cur_start <= now:
        # Running: its start is history. Only the end can move, and it must stay ahead.
        if time_start != cur_start:
            return (
                "This schedule is already running, so its time_start can't move. Pass its current "
                f"time_start ({cur_start}) with the new time_end. Nothing was changed."
            )
        if isinstance(time_end, bool) or not isinstance(time_end, int) or time_end <= 0 or time_end >= _MAX_UNIX_SECONDS:
            return "time_end must be a Unix time in seconds (a whole number)."
        if time_end <= now:
            return "time_end is in the past. A running schedule's new end must still be ahead. Nothing was changed."
        if time_end - time_start < _MIN_WINDOW_SECONDS:
            return "A budget schedule must last at least 3 hours (Meta's minimum). Nothing was changed."
        return None
    problem = _window_problem(time_start, time_end, now)
    return problem.replace("Nothing was created.", "Nothing was changed.") if problem else None


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def manage_budget_schedules(
    action: str,
    schedule_id: str,
    meta_access_token: Optional[str] = None,
    budget_value: Optional[int] = None,
    budget_value_type: Optional[str] = None,
    time_start: Optional[int] = None,
    time_end: Optional[int] = None,
) -> str:
    """Change or stop a budget schedule (a scheduled budget increase).

    `action`:
    - "stop": cancel a schedule (`schedule_id`), upcoming or running. Meta deletes the
      schedule, so the campaign or ad set goes back to its normal budget; nothing else changes.
    - "update": change a schedule's amount and/or its window (`schedule_id`). Give
      `budget_value` with `budget_value_type` (ABSOLUTE in the account's minor units, e.g.
      cents; or MULTIPLIER as a percentage of the daily budget), and/or `time_start` with
      `time_end` (Unix seconds).

    The same checks as create_campaign_budget_schedule apply: the amount is more than 0, the
    window lasts at least 3 hours, and it doesn't start in the past. The schedule is read
    first: one that has ended isn't changed, and a running one keeps its time_start (only
    its end moves, and the end must still be ahead). Meta caps the total at 8x the daily
    budget. To make one, use create_campaign_budget_schedule.
    """
    op = str(action or "").strip().lower()
    if op not in MANAGE_ACTIONS:
        return _refuse(f"action must be one of: {', '.join(MANAGE_ACTIONS)}.")
    schedule = _numeric(schedule_id)
    if not schedule:
        return _refuse("schedule_id must be the schedule's numeric id.")

    if op == "stop":
        if any(v is not None for v in (budget_value, budget_value_type, time_start, time_end)):
            return _refuse("stop takes only schedule_id.")
        current = await make_api_request(schedule, meta_access_token, {"fields": "id,budget_value_type,time_start,time_end"}, method="GET")
        # Only a budget schedule has these fields; a campaign, ad set or ad id fails this read.
        if (
            not isinstance(current, dict)
            or "error" in current
            or str(current.get("id", "")) != schedule
            or str(current.get("budget_value_type", "")).upper() not in _ALLOWED_BUDGET_VALUE_TYPES
            or _unix(current.get("time_start")) is None
            or _unix(current.get("time_end")) is None
        ):
            return _refuse(f"{schedule} couldn't be read as a budget schedule, so nothing was stopped.")
        if _unix(current.get("time_end")) <= time.time():
            return _refuse("This schedule has already ended; there's nothing to stop.")
        result = await make_api_request(schedule, meta_access_token, {}, method="DELETE")
        return json.dumps(result, indent=2)

    payload: Dict[str, Any] = {}
    if (budget_value is None) != (budget_value_type is None):
        return _refuse("Give budget_value and budget_value_type together.")
    if budget_value is not None:
        value_error = money.amount_problem("budget_value", budget_value)
        if value_error:
            return _refuse(value_error)
        kind = str(budget_value_type).upper().strip()
        if kind not in _ALLOWED_BUDGET_VALUE_TYPES:
            return _refuse("budget_value_type must be ABSOLUTE or MULTIPLIER.")
        payload.update({"budget_value": budget_value, "budget_value_type": kind})
    if (time_start is None) != (time_end is None):
        return _refuse("Give time_start and time_end together (Unix seconds).")
    if time_start is not None:
        payload.update({"time_start": time_start, "time_end": time_end})
    if not payload:
        return _refuse("Nothing to change: give a budget (budget_value and budget_value_type) or a window (time_start and time_end).")

    current = await make_api_request(schedule, meta_access_token, {"fields": "id,time_start,time_end"}, method="GET")
    if not isinstance(current, dict) or "error" in current:
        return _refuse("Couldn't read the schedule first, so nothing was changed.")
    problem = _edit_problem(current, time_start, time_end, time.time())
    if problem:
        return _refuse(problem)

    result = await make_api_request(schedule, meta_access_token, payload, method="POST")
    return json.dumps(result, indent=2)
