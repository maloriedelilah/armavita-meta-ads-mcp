# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Automated rules: read_ad_rules and manage_ad_rules (ADS-289, from upstream Rust).

Meta's automated rules watch campaigns, ad sets or ads on a schedule and act on their own,
for example "pause an ad set when its cost per click passes $0.30" or "tell me when
frequency passes 3". Ported from upstream's src/ad_automation.rs (branch rust, 32f0f80),
with tighter guards for this fork:

- A rule may only PAUSE, NOTIFY, or LOWER a budget or bid. Anything that could raise spend
  (UNPAUSE, a positive or missing budget/bid change, REBALANCE_BUDGET) or send data out of
  Meta (PING_ENDPOINT) is refused. Spending more stays Malorie's call (ADS-40).
- That allowlist is checked against the rule as it will stand: on create, on every update
  (the stored specs merged with the change), and before `execute`, which runs a rule now.
  So a rule made in Ads Manager that raises budgets can't be switched on or run from here.
- A new rule is created DISABLED unless `status` says otherwise; switch it on by update.
- Nothing is deleted: `status: DELETED` is refused, and there is no delete action.
  Switch a rule off (DISABLED) instead.
- `preview` evaluates a rule without acting, and is always allowed.
"""

import json
import re
from typing import Any, Dict, List, Optional

from mcp.types import ToolAnnotations

from .graph_client import make_api_request, meta_api_tool
from .mcp_runtime import mcp_server

READ_ACTIONS = ("list", "read", "governing", "history", "account_history")
MANAGE_ACTIONS = ("create", "update", "preview", "execute")
STATUSES = ("ENABLED", "DISABLED")
# What a rule may do from here. Budget and bid changes only when every change_spec lowers.
SAFE_EXECUTION_TYPES = frozenset({"PAUSE", "NOTIFICATION"})
LOWER_ONLY_EXECUTION_TYPES = frozenset({"CHANGE_BUDGET", "CHANGE_CAMPAIGN_BUDGET", "CHANGE_BID"})
_RULE_FIELDS = "id,name,status,evaluation_spec,execution_spec,schedule_spec,created_time,updated_time"
_ACCOUNT = re.compile(r"^(act_)?(\d+)$")
_NUMERIC = re.compile(r"^\d+$")
_HISTORY_ACTION = re.compile(r"^[A-Z_]{1,80}$")


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)


def _refuse(message: str) -> str:
    return _json({"error": message})


def _account(value: Optional[str]) -> Optional[str]:
    match = _ACCOUNT.match(str(value or "").strip())
    return f"act_{match.group(2)}" if match else None


def _numeric(value: Optional[str]) -> Optional[str]:
    text = str(value or "").strip()
    return text if _NUMERIC.match(text) else None


def execution_problem(execution_spec: Any) -> Optional[str]:
    """Why this execution_spec isn't allowed from here, or None if it is."""
    if not isinstance(execution_spec, dict) or not execution_spec:
        return "execution_spec must be a non-empty object."
    kind = str(execution_spec.get("execution_type") or "").upper()
    if kind in SAFE_EXECUTION_TYPES:
        return None
    if kind in LOWER_ONLY_EXECUTION_TYPES:
        changes = [
            option.get("value")
            for option in execution_spec.get("execution_options") or []
            if isinstance(option, dict) and option.get("field") == "change_spec"
        ]
        if not changes:
            return f"A {kind} rule needs a change_spec, and it may only lower the {_noun(kind)}."
        for change in changes:
            amount = change.get("amount") if isinstance(change, dict) else None
            if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount >= 0:
                return (
                    f"A {kind} rule may only lower the {_noun(kind)} (a negative change_spec amount). "
                    "Raising spend stays Malorie's call, in Ads Manager."
                )
        return None
    if kind == "UNPAUSE":
        return "An UNPAUSE rule turns spending back on, so it isn't allowed from here."
    if kind == "PING_ENDPOINT":
        return "A PING_ENDPOINT rule sends data to an outside address, so it isn't allowed from here."
    return (
        f"execution_type '{kind or '(missing)'}' isn't allowed from here. Rules may PAUSE, send a "
        "NOTIFICATION, or lower a budget or bid (CHANGE_BUDGET, CHANGE_CAMPAIGN_BUDGET, CHANGE_BID "
        "with a negative amount)."
    )


def _noun(kind: str) -> str:
    return "bid" if kind == "CHANGE_BID" else "budget"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def read_ad_rules(
    action: str,
    meta_access_token: Optional[str] = None,
    ad_account_id: Optional[str] = None,
    rule_id: Optional[str] = None,
    object_id: Optional[str] = None,
    action_filter: Optional[str] = None,
    hide_no_changes: Optional[bool] = None,
    evaluation_type: Optional[str] = None,
    page_size: int = 25,
    page_cursor: str = "",
) -> str:
    """Read Meta automated rules and what they did. Read-only.

    `action`:
    - "list": an ad account's rules (`ad_account_id`).
    - "read": one rule in full, with its evaluation, execution and schedule specs (`rule_id`).
    - "governing": the rules that apply to a campaign, ad set or ad (`object_id`).
    - "history": one rule's runs (`rule_id`; optional `action_filter` like PAUSED or
      CHANGED_BUDGET, `object_id`, `hide_no_changes`).
    - "account_history": every rule's runs on an account (`ad_account_id`; optional
      `action_filter`, `object_id`, `hide_no_changes`, `evaluation_type` SCHEDULE or TRIGGER).
    """
    op = str(action or "").strip().lower()
    if op not in READ_ACTIONS:
        return _refuse(f"action must be one of: {', '.join(READ_ACTIONS)}.")
    params: Dict[str, Any] = {"page_size": int(page_size)}
    if page_cursor:
        params["page_cursor"] = page_cursor

    if op in ("list", "account_history"):
        account = _account(ad_account_id)
        if not account:
            return _refuse("ad_account_id must be an ad account id like act_1234567890 (or just the digits).")
        endpoint = f"{account}/adrules_library" if op == "list" else f"{account}/adrules_history"
        params["fields"] = "id,name,status,updated_time" if op == "list" else "rule_id,timestamp,is_manual,exception_code,results"
    elif op in ("read", "history"):
        rule = _numeric(rule_id)
        if not rule:
            return _refuse("rule_id must be the rule's numeric id.")
        endpoint = rule if op == "read" else f"{rule}/history"
        params["fields"] = _RULE_FIELDS if op == "read" else "timestamp,is_manual,exception_code,results"
        if op == "read":
            params.pop("page_size")
    else:  # governing
        target = _numeric(object_id)
        if not target:
            return _refuse("object_id must be a campaign, ad set or ad's numeric id.")
        endpoint = f"{target}/adrules_governed"
        params["fields"] = "id,name,status"

    if op in ("history", "account_history"):
        if action_filter is not None:
            if not _HISTORY_ACTION.match(str(action_filter)):
                return _refuse("action_filter must be a Meta history action in capitals, like PAUSED or CHANGED_BUDGET.")
            params["action"] = action_filter
        if hide_no_changes is not None:
            params["hide_no_changes"] = "true" if hide_no_changes else "false"
        if object_id is not None:
            target = _numeric(object_id)
            if not target:
                return _refuse("object_id must be a campaign, ad set or ad's numeric id.")
            params["object_id"] = target
    if evaluation_type is not None:
        if op != "account_history" or str(evaluation_type).upper() not in ("SCHEDULE", "TRIGGER"):
            return _refuse("evaluation_type is SCHEDULE or TRIGGER, for account_history only.")
        params["evaluation_type"] = str(evaluation_type).upper()

    payload = await make_api_request(endpoint, meta_access_token, params)
    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def manage_ad_rules(
    action: str,
    meta_access_token: Optional[str] = None,
    ad_account_id: Optional[str] = None,
    rule_id: Optional[str] = None,
    name: Optional[str] = None,
    evaluation_spec: Optional[Dict[str, Any]] = None,
    execution_spec: Optional[Dict[str, Any]] = None,
    schedule_spec: Optional[Dict[str, Any]] = None,
    status: Optional[str] = None,
) -> str:
    """Create, change, preview or run a Meta automated rule. Never raises spend, never deletes.

    `action`:
    - "create": a new rule on `ad_account_id`, with `name`, `evaluation_spec` (what to
      watch: filters such as cost per click over a value, and when) and `execution_spec`
      (what to do). Optional `schedule_spec`. It's created DISABLED unless `status` is
      ENABLED.
    - "update": change a rule's name, specs or status (ENABLED or DISABLED) (`rule_id`).
    - "preview": evaluate a rule now without acting, to see what it would touch (`rule_id`).
    - "execute": run a rule now (`rule_id`). Its actions really happen.

    A rule may only PAUSE, send a NOTIFICATION, or lower a budget or bid: CHANGE_BUDGET,
    CHANGE_CAMPAIGN_BUDGET or CHANGE_BID whose change_spec amounts are all negative, e.g.
    {"execution_type": "CHANGE_BUDGET", "execution_options": [{"field": "change_spec",
    "value": {"amount": -20, "unit": "PERCENTAGE"}}]}. UNPAUSE, raising changes,
    REBALANCE_BUDGET and PING_ENDPOINT are refused. This is checked on create, on every
    update and before execute, against the rule as it stands, so a spend-raising rule made
    in Ads Manager can't be switched on, edited or run from here. Setting any rule DISABLED is
    always allowed, which is how to stop one; rules are never deleted from here.
    """
    op = str(action or "").strip().lower()
    if op not in MANAGE_ACTIONS:
        return _refuse(f"action must be one of: {', '.join(MANAGE_ACTIONS)}. Rules are never deleted from here; set status DISABLED instead.")
    status_value = None
    if status is not None:
        status_value = str(status).strip().upper()
        if status_value not in STATUSES:
            return _refuse("status must be ENABLED or DISABLED. Rules are never deleted from here.")
    if name is not None and (not str(name).strip() or len(str(name)) > 256):
        return _refuse("name must be 1 to 256 characters.")
    for label, spec in (("evaluation_spec", evaluation_spec), ("schedule_spec", schedule_spec)):
        if spec is not None and (not isinstance(spec, dict) or not spec):
            return _refuse(f"{label} must be a non-empty object.")

    if op == "create":
        account = _account(ad_account_id)
        if not account:
            return _refuse("ad_account_id must be an ad account id like act_1234567890 (or just the digits).")
        if rule_id is not None:
            return _refuse("create takes ad_account_id, not rule_id.")
        if not name or evaluation_spec is None or execution_spec is None:
            return _refuse("create needs name, evaluation_spec and execution_spec.")
        problem = execution_problem(execution_spec)
        if problem:
            return _refuse(problem)
        params: Dict[str, Any] = {
            "name": str(name).strip(),
            "evaluation_spec": evaluation_spec,
            "execution_spec": execution_spec,
            "status": status_value or "DISABLED",
        }
        if schedule_spec is not None:
            params["schedule_spec"] = schedule_spec
        payload = await make_api_request(f"{account}/adrules_library", meta_access_token, params, method="POST")
        return _json(payload)

    rule = _numeric(rule_id)
    if not rule:
        return _refuse("rule_id must be the rule's numeric id.")
    if ad_account_id is not None:
        return _refuse(f"{op} takes rule_id, not ad_account_id.")
    changes = {
        "name": name, "evaluation_spec": evaluation_spec, "execution_spec": execution_spec,
        "schedule_spec": schedule_spec, "status": status_value,
    }
    given = {k: v for k, v in changes.items() if v is not None}
    if op in ("preview", "execute") and given:
        return _refuse(f"{op} takes only rule_id. Use update to change the rule first.")
    if op == "update" and not given:
        return _refuse("update needs at least one of name, evaluation_spec, execution_spec, schedule_spec or status.")

    if op == "preview":
        payload = await make_api_request(f"{rule}/preview", meta_access_token, {}, method="POST")
        return _json(payload)

    # Switching a rule off is always allowed, whatever it does: that's the safe direction, and
    # the way to stop a spend-raising rule made in Ads Manager.
    if op == "update" and given == {"status": "DISABLED"}:
        payload = await make_api_request(rule, meta_access_token, {"status": "DISABLED"}, method="POST")
        return _json(payload)

    # Otherwise (update and execute): check what the rule will do, as it will stand, first.
    current = await make_api_request(rule, meta_access_token, {"fields": "id,status,execution_spec"})
    if not isinstance(current, dict) or "error" in current:
        return _json(current if isinstance(current, dict) else {"error": "Couldn't read the rule before changing it."})
    problem = execution_problem(given.get("execution_spec", current.get("execution_spec")))
    if problem:
        return _refuse(f"Rule {rule}: {problem}")

    if op == "execute":
        payload = await make_api_request(f"{rule}/execute", meta_access_token, {}, method="POST")
        return _json(payload)
    payload = await make_api_request(rule, meta_access_token, dict(given), method="POST")
    return _json(payload)
