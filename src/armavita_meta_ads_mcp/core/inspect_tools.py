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
  `comments` and `feed`, in case a Page's id is passed. This connector never reads them.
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
MAX_FIELD_LENGTH = 64
_FIELD = re.compile(r"^[A-Za-z0-9_]+$")
_ACCOUNT_ID = re.compile(r"^(act_)?(\d+)$")
_OBJECT_ID = re.compile(r"^\d+$")
# Upstream's credential_key list (bounded_json.rs), plus anything containing "token" or "secret".
_CREDENTIAL_NAMES = {
    "access_token", "token", "authorization", "app_secret", "appsecret_proof", "client_secret",
    "password", "api_key", "cookie", "credential", "credentials", "secret",
}


# Edges that return other people's personal data. Named as a plain field, Graph expands an
# edge, so these are refused by name (ADS-291, Errata): lead-form submissions, the people on
# a business or account, and a Page's conversations, comments and posts.
PERSONAL_DATA_EDGES = frozenset({
    "leads", "leadgen_forms", "field_data", "test_leads",
    "users", "assigned_users", "business_users", "system_users", "pending_users", "agencies",
    "conversations", "messages", "participants", "comments", "reactions", "likes", "sharedposts",
    "feed", "posts", "published_posts", "tagged", "visitor_posts", "ratings", "subscribers",
    "blocked", "roles", "admins",
})


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)


def _is_credential(name: str) -> bool:
    lowered = name.lower()
    return lowered in _CREDENTIAL_NAMES or "token" in lowered or "secret" in lowered or "password" in lowered


def _fields_problem(fields: List[str]) -> Optional[str]:
    if not fields:
        return "fields is required: 1 to 30 simple field names, e.g. [\"targeting\", \"attribution_spec\"]."
    if len(fields) > MAX_FIELDS:
        return f"Ask for at most {MAX_FIELDS} fields at a time."
    for field in fields:
        if not isinstance(field, str) or not field or len(field) > MAX_FIELD_LENGTH or not _FIELD.match(field):
            return (
                f"'{field}' isn't a simple field name. Use letters, digits and '_' only "
                "(no nested edges like creative{id}, no dots or commas)."
            )
        if _is_credential(field):
            return f"'{field}' names a credential. Tokens and secrets are never read."
        if field.lower() in PERSONAL_DATA_EDGES:
            return (
                f"'{field}' is an edge that returns other people's personal data (for example lead-form "
                "submissions or a business's users). This connector doesn't read it."
            )
    return None


def _path(kind: str, object_id: str) -> Union[str, Dict[str, str]]:
    """The Graph path for this kind and id, or {"error": ...}."""
    if kind == "account":
        match = _ACCOUNT_ID.match(object_id)
        if not match:
            return {"error": "For kind 'account', object_id must be an ad account id like act_1234567890 (or just the digits)."}
        return f"act_{match.group(2)}"
    if not _OBJECT_ID.match(object_id):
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
    problem = _fields_problem(field_list)
    if problem:
        return _json({"error": problem})
    # id always comes back, so the answer says which object it describes.
    wanted = sorted({"id", *field_list})

    payload = await make_api_request(path, meta_access_token, {"fields": ",".join(wanted)})
    return _json(payload)
