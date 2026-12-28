# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""inspect_ad_object: read chosen fields of any one ad object (ADS-291, from upstream Rust).

The read tools each return a fixed field list. This one lets an agent ask for exactly the
fields it needs on one object, for example an ad set's `targeting` and `attribution_spec`,
an ad's `ad_review_feedback` and `issues_info`, or a creative's `url_tags` and
`object_story_spec`, to check a change landed as intended.

Safety:
- Read-only: one GET, nothing else.
- `kind` sets the shape the id must have: `account` takes act_<digits> or digits; every
  other kind takes a plain object id, never an account or "me".
- `fields` are 1-30 simple names (letters, digits, "_"). Nested edges (`creative{...}`),
  dotted paths and anything that names a credential are refused, as upstream does.
- An edge named as a plain field still counts: Graph expands it. So the edges that carry
  other people's personal data are refused by name, whatever the kind (Errata on ADS-291):
  `leads` (lead-form submissions: names, emails, phone numbers) and its relatives, a
  business's `users`/`assigned_users`, and Page edges like `conversations`, `messages`,
  `comments` and `feed`, in case a Page's id is passed. The list is id_validation's, which checks
  the `fields` of every other tool too (ADS-336).
- Meta's own permissions decide what the token can read. Any token-bearing value in the
  answer is redacted by graph_client, as for every tool.
"""

import json
import re
from typing import Any, Dict, List, Optional, Union

from mcp.types import ToolAnnotations

from .graph_client import make_api_request, meta_api_tool
from .mcp_runtime import mcp_server

KINDS = (
    "account",
    "campaign",
    "ad_set",
    "ad",
    "creative",
    "custom_audience",
    "saved_audience",
    "video",
    "label",
)
MAX_FIELDS = 30
_ACCOUNT_ID = re.compile(r"(act_)?([0-9]+)")
_OBJECT_ID = re.compile(r"[0-9]+")


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)


def _count_problem(fields: List[str]) -> Optional[str]:
    """How many. Which names are allowed is id_validation.fields_problem, run on every tool call."""
    if not fields:
        return "fields is required: 1 to 30 simple field names, e.g. [\"targeting\", \"attribution_spec\"]."
    if len(fields) > MAX_FIELDS:
        return f"Ask for at most {MAX_FIELDS} fields at a time."
    return None


def _path(kind: str, object_id: str) -> Union[str, Dict[str, str]]:
    """The Graph path for this kind and id, or {"error": ...}."""
    if kind == "account":
        match = _ACCOUNT_ID.fullmatch(object_id)
        if not match:
            return {"error": "For kind 'account', object_id must be an ad account id like act_1234567890 (or just the digits)."}
        return f"act_{match.group(2)}"
    if not _OBJECT_ID.fullmatch(object_id):
        return {
            "error": f"For kind '{kind}', object_id must be that object's numeric id "
            "(not an ad account act_..., not 'me')."
        }
    return object_id


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def inspect_ad_object(
    kind: str,
    object_id: str,
    fields: List[str],
    meta_access_token: Optional[str] = None,
) -> str:
    """Read chosen fields of one ad object, to check exactly what Meta has stored.

    `kind` is one of: account, campaign, ad_set, ad, creative, custom_audience,
    saved_audience, video, label. `object_id` is that object's id (act_<id> for an account).
    `fields` is a list of 1-30 simple Graph field names, for example:
    - ad_set: ["targeting", "attribution_spec", "promoted_object", "issues_info"]
    - ad: ["status", "effective_status", "ad_review_feedback", "tracking_specs"]
    - creative: ["url_tags", "object_story_spec", "asset_feed_spec"]

    Read-only. Nested edges (creative{...}) and credential fields are refused; ask for the
    nested object's id and inspect it separately. An edge named as a plain field is expanded
    by Meta, so edges that return other people's personal data (leads, a business's users,
    a Page's conversations, comments or posts) are refused.
    """
    kind_value = str(kind or "").strip().lower()
    if kind_value not in KINDS:
        return _json({"error": f"kind must be one of: {', '.join(KINDS)}."})
    object_value = str(object_id or "").strip()
    if not object_value:
        return _json({"error": "object_id is required."})
    path = _path(kind_value, object_value)
    if isinstance(path, dict):
        return _json(path)

    field_list = list(fields) if isinstance(fields, (list, tuple)) else []
    problem = _count_problem(field_list)
    if problem:
        return _json({"error": problem})
    # id always comes back, so the answer says which object it describes.
    wanted = sorted({"id", *field_list})

    payload = await make_api_request(path, meta_access_token, {"fields": ",".join(wanted)})
    return _json(payload)
