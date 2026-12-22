# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Write plans: build, get, apply and discard a reviewed change (ADS-292, from upstream Rust).

An agent builds a plan for one change, shows the author the before-and-after, and applies it
once. Based on upstream's src/mutation_plan.rs (branch rust, 32f0f80), shaped by Errata's
review on ADS-292:

- A plan wraps a call to one of this fork's own update tools (update_campaign,
  update_ad_set, update_ad), so it has exactly that tool's guards. At build, the tool runs
  with its write sent as Meta's dry run (execution_options=["validate_only"]): its own checks
  and reads run, Meta validates the request, and nothing changes. The exact Graph request it
  would send is frozen in the plan.
- get shows that request field by field, next to the object's current values.
- apply runs the tool's checks again over the live state: it refuses if the object's
  updated_time moved since build, or if the tool would now send a different request. Then it
  runs the tool once for real. It's never retried; a lost reply is write_outcome "unknown",
  and the plan can't be applied again.
- Plans live in this process's memory for 15 minutes, at most 32 per connection, bound to an
  HMAC of the Meta token under a random per-process key, so another connection's plan reads
  as missing. A restart (or a second server) loses pending plans; build again.
- The confirmation token from build proves build came first. It doesn't prove a person
  approved: the same agent can build and apply. Plans are a review aid, not a human gate.
- Plans never create or delete (creates come later, with a parent staleness check).
"""

import hashlib
import hmac
import inspect
import json
import re
import secrets
import time
from typing import Any, Callable, Dict, List, Optional

from mcp.types import ToolAnnotations

from .ad_tools import update_ad
from .adset_tools import update_ad_set
from .campaign_tools import update_campaign
from .graph_client import make_api_request, meta_api_tool, start_plan_capture, stop_plan_capture
from .mcp_runtime import mcp_server

PLAN_SECONDS = 15 * 60
MAX_PLANS_PER_CONNECTION = 32
MAX_ARGUMENT_CHARS = 20_000
PLANNABLE: Dict[str, Callable[..., Any]] = {
    "update_campaign": update_campaign,
    "update_ad_set": update_ad_set,
    "update_ad": update_ad,
}
_NUMERIC = re.compile(r"^\d+$")
_FIELD = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SECRET_FIELDS = re.compile(r"token|secret|password", re.IGNORECASE)
_MISSING = (
    "No such plan for this connection. It may have expired (plans last 15 minutes), been "
    "applied or discarded, or been built on another server instance. Build it again."
)

# Per-process: a memory dump of the plan store holds nothing usable as a token.
_KEY = secrets.token_bytes(32)
_PLANS: Dict[str, Dict[str, Any]] = {}


def _refuse(message: str, **extra: Any) -> str:
    return json.dumps({"error": {"message": message, **extra}}, indent=2)


def _owner(token: str) -> str:
    return hmac.new(_KEY, token.encode(), hashlib.sha256).hexdigest()


def _digest(value: str) -> str:
    return hmac.new(_KEY, value.encode(), hashlib.sha256).hexdigest()


def _purge(now: float) -> None:
    for plan_id in [k for k, p in _PLANS.items() if p["expires"] <= now]:
        del _PLANS[plan_id]


def _find(plan_id: Any, token: str, now: float) -> Optional[Dict[str, Any]]:
    _purge(now)
    plan = _PLANS.get(str(plan_id or ""))
    if plan is None or not hmac.compare_digest(plan["owner"], _owner(token)):
        return None
    return plan


def _argument_problem(tool: str, arguments: Dict[str, Any]) -> Optional[str]:
    """Which arguments the tool doesn't take or still needs, or None (ADS-86)."""
    parameters = inspect.signature(PLANNABLE[tool]).parameters
    takes = [name for name in parameters if name != "meta_access_token"]
    # Quoted and cut short: these names come from the caller.
    unknown = [repr(str(name)[:64]) for name in arguments if name not in takes][:10]
    if unknown:
        return f"{tool} doesn't take {', '.join(unknown)}. It takes: {', '.join(takes)}."
    missing = [name for name in takes if parameters[name].default is inspect.Parameter.empty and name not in arguments]
    return f"{tool} needs {', '.join(missing)}." if missing else None


def _change_limited(error: Dict[str, Any]) -> bool:
    """Meta's #613: one change to an object every 30 seconds. A recent dry run can trip it."""
    details = error.get("details")
    graph = details.get("error") if isinstance(details, dict) else None
    return isinstance(graph, dict) and graph.get("code") == 613


async def _dry_run(tool: Callable[..., Any], arguments: Dict[str, Any], token: str) -> Dict[str, Any]:
    """Run a tool with its writes sent as Meta's dry run; return its reply and the writes."""
    capture = start_plan_capture()
    try:
        raw = await tool(**arguments, meta_access_token=token)
    finally:
        writes = stop_plan_capture(capture)
    try:
        reply = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        reply = {"data": raw}
    return {"reply": reply, "writes": writes}


def _single_update(writes: List[Dict[str, Any]]) -> Optional[str]:
    """Why these recorded writes aren't one update of one object, or None."""
    if len(writes) != 1:
        return f"A plan holds exactly one write; this call made {len(writes)}."
    if not _NUMERIC.match(str(writes[0]["endpoint"])):
        return "A plan holds an update of one object, not a create or an edge write."
    return None


async def _current(target: str, fields: List[str], token: str) -> Dict[str, Any]:
    wanted = [f for f in fields if _FIELD.match(f) and not _SECRET_FIELDS.search(f)]
    read = await make_api_request(target, token, {"fields": ",".join(["id", "updated_time", *wanted])}, method="GET")
    return read if isinstance(read, dict) else {"error": {"message": "unreadable"}}


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def build_mutation_plan(
    tool: str,
    arguments: Dict[str, Any],
    meta_access_token: Optional[str] = None,
) -> str:
    """Stage one change for review without making it. Nothing in Meta changes.

    `tool` is one of update_campaign, update_ad_set or update_ad. `arguments` are that tool's
    arguments, exactly as you'd call it (without any token). The tool's own checks run, and
    Meta validates the request as a dry run.

    The reply has `plan_id`, `confirmation_token` (shown only here), the object, and each field
    that would change with its current and new value. Show that to the author. Then
    apply_mutation_plan applies it once, within 15 minutes, if nothing changed meanwhile.
    """
    name = str(tool or "").strip()
    if name not in PLANNABLE:
        return _refuse(f"tool must be one of: {', '.join(PLANNABLE)}.")
    if not isinstance(arguments, dict) or not arguments:
        return _refuse("arguments must be the tool's arguments, as an object.")
    if "meta_access_token" in arguments:
        return _refuse("Leave the token out of arguments.")
    try:
        frozen = json.loads(json.dumps(arguments))
    except (TypeError, ValueError):
        return _refuse("arguments must be plain JSON.")
    if len(json.dumps(frozen)) > MAX_ARGUMENT_CHARS:
        return _refuse(f"arguments are over {MAX_ARGUMENT_CHARS} characters as JSON.")

    problem = _argument_problem(name, frozen)
    if problem:
        return _refuse(problem, planned=False)

    now = time.time()
    _purge(now)
    owner = _owner(meta_access_token)
    if sum(1 for p in _PLANS.values() if p["owner"] == owner) >= MAX_PLANS_PER_CONNECTION:
        return _refuse(f"This connection already holds {MAX_PLANS_PER_CONNECTION} plans; apply or discard some first.")

    run = await _dry_run(PLANNABLE[name], frozen, meta_access_token)
    reply = run["reply"]
    if isinstance(reply, dict) and "error" in reply:
        # The tool (or Meta's dry run) refused: a plan can't do what the tool won't.
        return json.dumps({"error": reply["error"], "planned": False}, indent=2)
    problem = _single_update(run["writes"])
    if problem:
        return _refuse(problem, planned=False)
    write = run["writes"][0]
    target, payload = str(write["endpoint"]), write["params"]

    current = await _current(target, list(payload), meta_access_token)
    if "error" in current or not current.get("updated_time"):
        return _refuse(f"Couldn't read {target}'s current values, so no plan was made.", planned=False)

    plan_id = "plan_" + secrets.token_hex(12)  # the shared id guard takes letters, digits and _ only
    confirmation = secrets.token_urlsafe(24)
    changes = [{"field": k, "current": current.get(k), "new": v} for k, v in payload.items()]
    _PLANS[plan_id] = {
        "owner": owner,
        "confirm": _digest(confirmation),
        "tool": name,
        "arguments": frozen,
        "target": target,
        "payload": payload,
        "changes": changes,
        "updated_time": current["updated_time"],
        "built": now,
        "expires": now + PLAN_SECONDS,
        "state": "ready",
    }
    return json.dumps(
        {
            "plan_id": plan_id,
            "confirmation_token": confirmation,
            "tool": name,
            "object_id": target,
            "changes": changes,
            "expires_in_seconds": PLAN_SECONDS,
            "note": "Nothing has changed yet. Show the changes; apply_mutation_plan makes them once.",
        },
        indent=2,
    )


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@meta_api_tool
async def get_mutation_plan(plan_id: str, meta_access_token: Optional[str] = None) -> str:
    """Read a plan back: its tool, object, each change (current and new value) and its state.

    State is ready, applied, failed (Meta refused; nothing changed) or unknown (the reply was
    lost, so check the object before building again). The confirmation token isn't shown.
    """
    now = time.time()
    plan = _find(plan_id, meta_access_token, now)
    if plan is None:
        return _refuse(_MISSING)
    return json.dumps(
        {
            "plan_id": plan_id,
            "tool": plan["tool"],
            "arguments": plan["arguments"],
            "object_id": plan["target"],
            "changes": plan["changes"],
            "state": plan["state"],
            "expires_in_seconds": max(0, int(plan["expires"] - now)),
            **({"result": plan["result"]} if "result" in plan else {}),
        },
        indent=2,
    )


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def apply_mutation_plan(plan_id: str, confirmation_token: str, meta_access_token: Optional[str] = None) -> str:
    """Make a plan's change, once. Refused if the object or the request changed since build.

    Needs `plan_id` and the `confirmation_token` build returned. The tool's checks run again
    over the live state; if the object's updated_time moved, or the tool would now send a
    different request, nothing is sent and the plan should be built again. A plan is applied
    at most once: never retried, and a lost reply is reported as write_outcome "unknown".
    """
    now = time.time()
    plan = _find(plan_id, meta_access_token, now)
    if plan is None:
        return _refuse(_MISSING)
    if not isinstance(confirmation_token, str) or not hmac.compare_digest(plan["confirm"], _digest(confirmation_token)):
        return _refuse("confirmation_token doesn't match this plan.")
    if plan["state"] != "ready":
        return _refuse(f"This plan was already used (state: {plan['state']}); it can't be applied again.")
    # Claimed before any network call, so a second apply of the same plan can't slip in while
    # this one waits on Meta. A refusal below hands it back as ready.
    plan["state"] = "applying"

    current = await _current(plan["target"], [], meta_access_token)
    if "error" in current or current.get("updated_time") != plan["updated_time"]:
        plan["state"] = "ready"
        return _refuse("The object changed (or couldn't be read) since the plan was built, so nothing was sent. Build the plan again.", write_outcome="not_sent")

    check = await _dry_run(PLANNABLE[plan["tool"]], plan["arguments"], meta_access_token)
    reply = check["reply"]
    if isinstance(reply, dict) and "error" in reply:
        plan["state"] = "ready"
        # A tool's own refusal can be plain text; Meta's is an object.
        error = reply["error"] if isinstance(reply["error"], dict) else {"message": str(reply["error"])}
        note = (
            "Meta allows one change to an object every 30 seconds, and a recent plan build can count. Nothing "
            "was sent and this plan is still good: wait 30 seconds and apply it again."
            if _change_limited(error)
            else "The tool now refuses this change; nothing was sent."
        )
        return json.dumps({"error": {**error, "write_outcome": "not_sent", "note": note}}, indent=2)
    if _single_update(check["writes"]) or check["writes"][0]["endpoint"] != plan["target"] or check["writes"][0]["params"] != plan["payload"]:
        plan["state"] = "ready"
        return _refuse("The tool would now send a different request than the plan shows, so nothing was sent. Build the plan again.", write_outcome="not_sent")

    plan["expires"] = time.time() + PLAN_SECONDS
    raw = await PLANNABLE[plan["tool"]](**plan["arguments"], meta_access_token=meta_access_token)
    try:
        result = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        result = {"data": raw}
    error = result.get("error") if isinstance(result, dict) else None
    if error is None:
        plan["state"] = "applied"
    else:
        outcome = error.get("write_outcome") if isinstance(error, dict) else None
        plan["state"] = "failed" if outcome in ("not_applied", "not_sent") else "unknown"
    plan["result"] = result
    return json.dumps({"plan_id": plan_id, "state": plan["state"], "result": result}, indent=2)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
@meta_api_tool
async def discard_mutation_plan(plan_id: str, meta_access_token: Optional[str] = None) -> str:
    """Throw a plan away without applying it. Nothing in Meta changes."""
    plan = _find(plan_id, meta_access_token, time.time())
    if plan is None:
        return _refuse(_MISSING)
    if plan["state"] == "applying":
        return _refuse("This plan is being applied right now; it can't be discarded.")
    del _PLANS[str(plan_id)]
    return json.dumps({"plan_id": plan_id, "discarded": True}, indent=2)
