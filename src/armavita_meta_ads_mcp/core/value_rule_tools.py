# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Value rule sets — read the account's value rules (Ads Manager "value rules")."""

import json
import re
from typing import Any, Dict, List, Optional

from . import id_validation
from .graph_client import make_api_request, meta_api_tool
from .mcp_runtime import mcp_server
from mcp.types import ToolAnnotations

_DEFAULT_FIELDS = "id,name,status,product_type,is_default_setting"
_STATUSES = {"ACTIVE", "DELETED", "DRAFT"}
_PRODUCT_TYPES = {"AUDIENCE", "LEADGEN_ADS", "OMNI_CHANNEL"}


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)


def _normalize_account(ad_account_id: str) -> str:
    value = str(ad_account_id or "").strip()
    if not value:
        return ""
    return value if value.startswith("act_") else f"act_{value}"


def _normalize_enum(value: Optional[str], allowed: set[str], name: str) -> tuple[Optional[str], Optional[str]]:
    if value is None or str(value).strip() == "":
        return None, None
    normalized = str(value).strip().upper()
    if normalized not in allowed:
        return None, f"Invalid {name} '{value}'. Use one of: {', '.join(sorted(allowed))}."
    return normalized, None


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def list_value_rule_sets(
    ad_account_id: str,
    meta_access_token: Optional[str] = None,
    status: Optional[str] = None,
    product_type: Optional[str] = None,
    page_size: int = 25,
    page_cursor: str = "",
    fields: Optional[str] = None,
) -> str:
    """List the value rule sets defined on an ad account (`act_<id>/value_rule_set`).

    Value rules are the bid adjustments set in Ads Manager (e.g. "bid more for
    women 25-64"). Use the returned `id` with `read_value_rule_set` to see the
    rules inside a set.

    Optional filters: `status` (ACTIVE, DELETED, DRAFT) and `product_type`
    (AUDIENCE, LEADGEN_ADS, OMNI_CHANNEL).
    """
    normalized = _normalize_account(ad_account_id)
    if not normalized:
        return _json({"error": "ad_account_id is required"})

    status_value, status_error = _normalize_enum(status, _STATUSES, "status")
    if status_error:
        return _json({"error": status_error})
    product_value, product_error = _normalize_enum(product_type, _PRODUCT_TYPES, "product_type")
    if product_error:
        return _json({"error": product_error})

    params: Dict[str, Any] = {
        "fields": fields or _DEFAULT_FIELDS,
        "page_size": int(page_size),
    }
    if page_cursor:
        params["page_cursor"] = page_cursor
    if status_value:
        params["status"] = status_value
    if product_value:
        params["product_type"] = product_value

    payload = await make_api_request(f"{normalized}/value_rule_set", meta_access_token, params)
    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def read_value_rule_set(
    rule_set_id: str,
    meta_access_token: Optional[str] = None,
    include_rules: bool = True,
    fields: Optional[str] = None,
) -> str:
    """Read one value rule set by ID, and by default the rules inside it.

    With `include_rules` (default True) the set's `rules` edge is fetched too and
    returned under `rules`. Meta does not publish a stable field list for that
    edge, so it is returned as Meta sends it. `fields` can pick from: id, name, status,
    product_type, is_default_setting.
    """
    rule_set_id = str(rule_set_id or "").strip()
    if not rule_set_id:
        return _json({"error": "rule_set_id is required"})
    stray = id_validation.fields_not_offered(fields, _DEFAULT_FIELDS)
    if stray:
        return _json({"error": stray})

    payload = await make_api_request(
        rule_set_id,
        meta_access_token,
        {"fields": fields or _DEFAULT_FIELDS},
    )
    if not include_rules or (isinstance(payload, dict) and "error" in payload):
        return _json(payload)

    rules = await make_api_request(f"{rule_set_id}/rules", meta_access_token, {})
    result = dict(payload) if isinstance(payload, dict) else {"rule_set": payload}
    result["rules"] = rules
    return _json(result)


# --- manage_value_rules (ADS-290, from upstream Rust's ad_automation.rs) ---------------------

_ENTRY_POINTS = {
    "ADVERTISING_SETTINGS", "L2_AUDIENCE", "L2_CONVERSION_LOCATION", "L2_GLOBAL", "L2_NCA_GOAL", "L2_PLACEMENT",
}
_MAX_RULES = 256
_ACCOUNT_ID = re.compile(r"^(act_)?(\d+)$")
_NUMERIC_ID = re.compile(r"^\d+$")


def _rules_problem(rules: Any) -> Optional[str]:
    if not isinstance(rules, list) or not rules or len(rules) > _MAX_RULES:
        return f"rules must be a list of 1 to {_MAX_RULES} rule objects."
    if not all(isinstance(rule, dict) and rule for rule in rules):
        return "Each rule must be a non-empty object, as read_value_rule_set returns them."
    return None


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def manage_value_rules(
    action: str,
    meta_access_token: Optional[str] = None,
    ad_account_id: Optional[str] = None,
    rule_set_id: Optional[str] = None,
    name: Optional[str] = None,
    rules: Optional[List[Dict[str, Any]]] = None,
    product_type: Optional[str] = None,
    entry_point: Optional[str] = None,
    is_default_setting: Optional[bool] = None,
) -> str:
    """Create or edit a value rule set (bid more or less for some audiences). Never deletes.

    `action`:
    - "create": a new rule set on `ad_account_id`, with `name` and `rules` (a list of rule
      objects, shaped as read_value_rule_set returns them). Optional `product_type`
      (AUDIENCE, LEADGEN_ADS, OMNI_CHANNEL) and `entry_point`.
    - "update": change a set's `name`, `rules` or `entry_point` (`rule_set_id`), or take it
      off the account default with `is_default_setting: false`. A set that is already the
      account default can only be renamed or taken off the default here; its rules and entry
      point are changed in Ads Manager.

    Value rules change bids, not budgets, so they don't raise total spend. Making a set the
    account default (it then applies to every new ad set) stays Malorie's call in Ads Manager,
    so `is_default_setting: true` is refused, and so is deleting a set (the method says only
    the author deletes rule sets, in the UI).
    """
    op = str(action or "").strip().lower()
    if op not in ("create", "update"):
        return _json({"error": "action must be create or update. Rule sets are never deleted from here; the author deletes them in Ads Manager."})
    if name is not None and (not str(name).strip() or len(str(name)) > 256):
        return _json({"error": "name must be 1 to 256 characters."})
    if rules is not None:
        problem = _rules_problem(rules)
        if problem:
            return _json({"error": problem})
    entry_value, entry_error = _normalize_enum(entry_point, _ENTRY_POINTS, "entry_point")
    if entry_error:
        return _json({"error": entry_error})
    if is_default_setting is True:
        return _json({"error": "Making a rule set the account default applies it to every new ad set, so it stays Malorie's call in Ads Manager. is_default_setting: false (taking a set off the default) is allowed."})

    if op == "create":
        match = _ACCOUNT_ID.match(str(ad_account_id or "").strip())
        if not match:
            return _json({"error": "ad_account_id must be an ad account id like act_1234567890 (or just the digits)."})
        if rule_set_id is not None or is_default_setting is not None:
            return _json({"error": "create takes ad_account_id, name, rules, product_type and entry_point only."})
        if not name or rules is None:
            return _json({"error": "create needs name and rules."})
        product_value, product_error = _normalize_enum(product_type, _PRODUCT_TYPES, "product_type")
        if product_error:
            return _json({"error": product_error})
        params: Dict[str, Any] = {"name": str(name).strip(), "rules": rules}
        if product_value:
            params["product_type"] = product_value
        if entry_value:
            params["entry_point"] = entry_value
        payload = await make_api_request(f"act_{match.group(2)}/value_rule_set", meta_access_token, params, method="POST")
        return _json(payload)

    rule_set = str(rule_set_id or "").strip()
    if not _NUMERIC_ID.match(rule_set):
        return _json({"error": "rule_set_id must be the rule set's numeric id."})
    if ad_account_id is not None or product_type is not None:
        return _json({"error": "update takes rule_set_id, name, rules, entry_point and is_default_setting only."})
    params = {}
    if name is not None:
        params["name"] = str(name).strip()
    if rules is not None:
        params["rules"] = rules
    if entry_value:
        params["entry_point"] = entry_value
    if is_default_setting is False:
        params["is_default_setting"] = "false"
    if not params:
        return _json({"error": "update needs at least one of name, rules, entry_point or is_default_setting: false."})

    # A set that's already the account default applies to every new ad set, so changing its
    # rules or entry point is the same call as making it the default: Malorie's, in Ads Manager
    # (Errata on ADS-290). Read the flag first, and fail closed if the read doesn't answer.
    if "rules" in params or "entry_point" in params:
        current = await make_api_request(rule_set, meta_access_token, {"fields": "id,is_default_setting"})
        if not isinstance(current, dict) or "error" in current or "is_default_setting" not in current:
            return _json({"error": f"Couldn't read rule set {rule_set}'s default setting, so nothing was changed. Try again."})
        if current.get("is_default_setting") is True or str(current.get("is_default_setting")).lower() == "true":
            return _json({"error": (
                f"Rule set {rule_set} is the account default, so changing its rules or entry point reaches every "
                "new ad set. Change it in Ads Manager, or take it off the default first "
                "(update with is_default_setting: false, which needs Malorie's say-so), then edit it."
            )})

    payload = await make_api_request(rule_set, meta_access_token, params, method="POST")
    return _json(payload)
