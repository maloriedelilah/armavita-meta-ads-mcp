# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""query_targeting: check targeting before building (ADS-297, from upstream Rust).

Three read-only operations from upstream's query_targeting, the ones the fork didn't have:
- validate        act_<id>/targetingvalidation: are these interest/behaviour ids or names
                  still valid? Meta retires interests, and a retired one in an ad set's
                  targeting is dropped without an error.
- describe        act_<id>/targetingsentencelines: a targeting spec as the plain sentences
                  Ads Manager shows, to check a spec says what was meant.
- minimum_budgets act_<id>/minimum_budgets: the account's smallest allowed daily budgets.

Upstream's other operations overlap tools the fork already has (search_interests,
suggest_interests, search_behaviors, search_demographics, estimate_audience_size), so
they aren't repeated here. Each operation takes only its own documented parameters;
anything else is refused before any call.
"""

import json
import re
from typing import Any, Dict, List, Optional

from mcp.types import ToolAnnotations

from .graph_client import make_api_request, meta_api_tool
from .mcp_runtime import mcp_server

OPERATIONS = {
    "validate": "targetingvalidation",
    "describe": "targetingsentencelines",
    "minimum_budgets": "minimum_budgets",
}
MAX_LIST = 50
_ACCOUNT = re.compile(r"^(act_)?(\d+)$")
_NUMERIC = re.compile(r"^\d+$")


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)


def _refuse(message: str) -> str:
    return _json({"error": message})


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def query_targeting(
    ad_account_id: str,
    operation: str,
    meta_access_token: Optional[str] = None,
    id_list: Optional[List[str]] = None,
    name_list: Optional[List[str]] = None,
    targeting_list: Optional[List[Dict[str, Any]]] = None,
    is_exclusion: Optional[bool] = None,
    targeting_spec: Optional[Dict[str, Any]] = None,
    discard_ages: Optional[bool] = None,
    discard_placements: Optional[bool] = None,
    bid_amount: Optional[int] = None,
) -> str:
    """Check targeting before building an ad set. Read-only.

    `operation`:
    - "validate": are interest or behaviour ids/names still valid? Give `id_list`
      (Meta ids), `name_list` (names), or `targeting_list` ([{"type": "interests",
      "id": "6003139266461"}, ...]); optional `is_exclusion`. Retired interests come back
      as not valid. A retired interest left in an ad set is dropped silently.
    - "describe": `targeting_spec` (the same dict update_ad_set takes) as the plain
      sentences Ads Manager shows. Optional `discard_ages`, `discard_placements`.
    - "minimum_budgets": the account's smallest allowed daily budgets, by currency.
      Optional `bid_amount` (in the account's minor units, e.g. cents) for bid-cap budgets.

    To search for interests, behaviours or demographics, or to estimate audience size, use
    search_interests, suggest_interests, search_behaviors, search_demographics and
    estimate_audience_size.
    """
    op = str(operation or "").strip().lower()
    if op not in OPERATIONS:
        return _refuse(f"operation must be one of: {', '.join(OPERATIONS)}.")
    match = _ACCOUNT.match(str(ad_account_id or "").strip())
    if not match:
        return _refuse("ad_account_id must be an ad account id like act_1234567890 (or just the digits).")
    path = f"act_{match.group(2)}/{OPERATIONS[op]}"

    given = {
        "id_list": id_list,
        "name_list": name_list,
        "targeting_list": targeting_list,
        "is_exclusion": is_exclusion,
        "targeting_spec": targeting_spec,
        "discard_ages": discard_ages,
        "discard_placements": discard_placements,
        "bid_amount": bid_amount,
    }
    allowed = {
        "validate": {"id_list", "name_list", "targeting_list", "is_exclusion"},
        "describe": {"targeting_spec", "discard_ages", "discard_placements"},
        "minimum_budgets": {"bid_amount"},
    }[op]
    stray = sorted(k for k, v in given.items() if v is not None and k not in allowed)
    if stray:
        return _refuse(f"{', '.join(stray)} doesn't apply to operation '{op}'. It takes: {', '.join(sorted(allowed))}.")

    params: Dict[str, Any] = {}
    if op == "validate":
        if not (id_list or name_list or targeting_list):
            return _refuse("validate needs id_list, name_list or targeting_list.")
        for name, items in (("id_list", id_list), ("name_list", name_list), ("targeting_list", targeting_list)):
            if items is not None and (not isinstance(items, list) or len(items) > MAX_LIST):
                return _refuse(f"{name} must be a list of at most {MAX_LIST} items.")
        if id_list:
            if not all(isinstance(i, str) and _NUMERIC.match(i.strip()) for i in id_list):
                return _refuse("id_list takes Meta's numeric ids, as strings.")
            params["id_list"] = [i.strip() for i in id_list]
        if name_list:
            names = [str(n).strip() for n in name_list]
            if not all(names) or any(len(n) > 200 for n in names):
                return _refuse("name_list takes non-empty names of at most 200 characters.")
            params["name_list"] = names
        if targeting_list:
            for item in targeting_list:
                if not isinstance(item, dict) or not item.get("type") or not item.get("id"):
                    return _refuse('targeting_list takes items like {"type": "interests", "id": "6003139266461"}.')
            params["targeting_list"] = targeting_list
        if is_exclusion is not None:
            params["is_exclusion"] = "true" if is_exclusion else "false"
    elif op == "describe":
        if not isinstance(targeting_spec, dict) or not targeting_spec:
            return _refuse("describe needs targeting_spec, the same targeting dict update_ad_set takes.")
        params["targeting_spec"] = targeting_spec
        for name, flag in (("discard_ages", discard_ages), ("discard_placements", discard_placements)):
            if flag is not None:
                params[name] = "true" if flag else "false"
    else:  # minimum_budgets
        if bid_amount is not None:
            if isinstance(bid_amount, bool) or not isinstance(bid_amount, int) or bid_amount <= 0:
                return _refuse("bid_amount must be a positive whole number in the account's minor units (e.g. cents).")
            params["bid_amount"] = bid_amount

    payload = await make_api_request(path, meta_access_token, params)
    return _json(payload)
