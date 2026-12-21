# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Ad labels: manage_ad_label and change_ad_labels (ADS-296, from upstream Rust).

A label is an account-level tag ("Book 3", "Series test") that can be put on campaigns, ad
sets and ads, so authors can filter by it in Ads Manager and agents can find related ads.
Ported from upstream's src/ad_library_mutations.rs (branch rust, 32f0f80), with this fork's
choices:

- Labels are created and renamed, never deleted (upstream's delete isn't ported).
- Before a label is renamed or put on (or taken off) an object, the label and the object are
  read and must belong to the named ad account, so a label can't be pinned on another
  account's ads by a mistyped id.
- Taking labels off an object removes only those labels; its others stay. That is Meta's
  DELETE on the object's adlabels edge, which unassigns the labels and deletes nothing else.
- Objects are campaigns, ad sets and ads (upstream's creatives are left out).
"""

import json
import re
from typing import Any, Dict, List, Optional

from mcp.types import ToolAnnotations

from .graph_client import make_api_request, meta_api_tool
from .mcp_runtime import mcp_server

LABEL_ACTIONS = ("create", "rename")
ASSIGN_ACTIONS = ("add", "remove")
# What the object is: a field only that kind has, read along with its account.
OBJECT_KINDS = {"campaign": "objective", "ad_set": "campaign_id", "ad": "adset_id"}
_A_KIND = {"campaign": "a campaign", "ad_set": "an ad set", "ad": "an ad"}
MAX_LABELS = 10
MAX_NAME = 255
_ACCOUNT = re.compile(r"^(act_)?(\d+)$")
_NUMERIC = re.compile(r"^\d+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")


def _refuse(message: str) -> str:
    return json.dumps({"error": message}, indent=2)


def _account(value: Any) -> Optional[str]:
    match = _ACCOUNT.match(str(value or "").strip())
    return f"act_{match.group(2)}" if match else None


def _numeric(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text if _NUMERIC.match(text) else None


def _name_problem(name: Any) -> Optional[str]:
    if not isinstance(name, str) or not name.strip():
        return "name must be the label's name (1 to 255 characters)."
    if len(name) > MAX_NAME:
        return f"name is {len(name)} characters; Meta allows {MAX_NAME}."
    if _CONTROL.search(name):
        return "name can't contain line breaks or control characters."
    return None


def _owner(payload: Any) -> Optional[str]:
    """The ad account a Graph object belongs to, as act_<id>, from account_id or account{id}."""
    if not isinstance(payload, dict) or "error" in payload:
        return None
    raw = payload.get("account_id")
    if raw is None and isinstance(payload.get("account"), dict):
        raw = payload["account"].get("id")
    return _account(raw)


async def _label_problem(label_id: str, account: str, token: Optional[str]) -> Optional[str]:
    payload = await make_api_request(label_id, token, {"fields": "id,name,account"}, method="GET")
    if _owner(payload) != account:
        return f"Label {label_id} couldn't be read as a label of {account}, so nothing was changed."
    return None


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def manage_ad_label(
    action: str,
    ad_account_id: str,
    name: str,
    meta_access_token: Optional[str] = None,
    label_id: Optional[str] = None,
) -> str:
    """Create or rename an ad label on an ad account. Labels are never deleted from here.

    `action`:
    - "create": a new label called `name` on `ad_account_id`. The reply has its id.
    - "rename": give label `label_id` the new `name`. The label must belong to the account.

    Put labels on campaigns, ad sets and ads with change_ad_labels.
    """
    op = str(action or "").strip().lower()
    if op not in LABEL_ACTIONS:
        return _refuse(f"action must be one of: {', '.join(LABEL_ACTIONS)}. Labels aren't deleted from here.")
    account = _account(ad_account_id)
    if not account:
        return _refuse("ad_account_id must be an ad account id like act_1234567890 (or just the digits).")
    problem = _name_problem(name)
    if problem:
        return _refuse(problem)
    if op == "create":
        endpoint = f"{account}/adlabels"
    else:
        label = _numeric(label_id)
        if not label:
            return _refuse("label_id must be the label's numeric id.")
        problem = await _label_problem(label, account, meta_access_token)
        if problem:
            return _refuse(problem)
        endpoint = label
    result = await make_api_request(endpoint, meta_access_token, {"name": name.strip()}, method="POST")
    return json.dumps(result, indent=2)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
@meta_api_tool
async def change_ad_labels(
    action: str,
    ad_account_id: str,
    object_kind: str,
    object_id: str,
    label_ids: List[str],
    meta_access_token: Optional[str] = None,
) -> str:
    """Put labels on a campaign, ad set or ad, or take them off. Its other labels are kept.

    `action`: "add" or "remove". `object_kind`: "campaign", "ad_set" or "ad".
    `label_ids`: 1 to 10 label ids from manage_ad_label (or Ads Manager).

    The object and every label are read first and must belong to `ad_account_id`, and the
    object must be the kind named. "remove" takes off only the labels given; it unassigns
    them and deletes nothing.
    """
    op = str(action or "").strip().lower()
    if op not in ASSIGN_ACTIONS:
        return _refuse(f"action must be one of: {', '.join(ASSIGN_ACTIONS)}.")
    account = _account(ad_account_id)
    if not account:
        return _refuse("ad_account_id must be an ad account id like act_1234567890 (or just the digits).")
    kind = str(object_kind or "").strip().lower()
    if kind not in OBJECT_KINDS:
        return _refuse(f"object_kind must be one of: {', '.join(OBJECT_KINDS)}.")
    target = _numeric(object_id)
    if not target:
        return _refuse("object_id must be the campaign's, ad set's or ad's numeric id.")
    if not isinstance(label_ids, list) or not 1 <= len(label_ids) <= MAX_LABELS:
        return _refuse(f"label_ids must list 1 to {MAX_LABELS} label ids.")
    labels = [_numeric(x) for x in label_ids]
    if any(x is None for x in labels):
        return _refuse("Every label id must be a numeric id.")
    if len(set(labels)) != len(labels):
        return _refuse("label_ids has a duplicate.")

    marker = OBJECT_KINDS[kind]
    payload = await make_api_request(target, meta_access_token, {"fields": f"id,account_id,{marker}"}, method="GET")
    if _owner(payload) != account or marker not in payload:
        return _refuse(f"{target} couldn't be read as {_A_KIND[kind]} of {account}, so nothing was changed.")
    for label in labels:
        problem = await _label_problem(label, account, meta_access_token)
        if problem:
            return _refuse(problem)

    params: Dict[str, Any] = {"adlabels": [{"id": label} for label in labels]}
    method = "POST" if op == "add" else "DELETE"
    result = await make_api_request(f"{target}/adlabels", meta_access_token, params, method=method)
    return json.dumps(result, indent=2)
