# SPDX-License-Identifier: AGPL-3.0-only

"""Keep caller-supplied IDs and field names from steering Graph requests (ADS-53, ADS-336).

Every tool builds its Graph path from IDs it is given (``f"{ad_id}/copies"``),
and httpx turns ``?``, ``#``, ``&`` and ``..`` in that path into a different
request: ``update_ad(ad_id="321?status=ACTIVE", bid_amount=50)`` would POST
``/321?status=ACTIVE``, and ``custom_audience_id="77#"`` would DELETE the whole
audience instead of its users. An agent can be talked into passing such a value
by text it reads (ad copy, research results, page content).

Two layers, in both stdio and HTTP mode:
- ``argument_problem`` checks a tool's ID arguments before the tool runs
  (applied by ``meta_api_tool``);
- ``endpoint_problem`` checks every Graph path ``make_api_request`` is about to
  call, so an ID that reaches a path some other way is still stopped.

``fields`` steers a request just as well (Errata, ADS-336): ``comments{from,message}`` on any id
walks to a post's comments, names included, around the author's switch and the comment screen. So
``argument_problem`` also checks the ``fields`` of every tool that takes them (``fields_problem``),
and ``write_params_problem`` stops a caller's own dict from carrying Graph's request controls.
"""

import re
from typing import Any, Mapping, Optional

# One Graph path segment: a node ID, act_<id>, "me", or an edge name such as "adsets".
# Matched whole: "$" would also let a trailing newline through.
_SEGMENT = re.compile(r"[A-Za-z0-9_]+")
_ACCOUNT_ID = re.compile(r"(act_)?[0-9]+")
_USER_ID = re.compile(r"me|[0-9]+")
_FIELD = re.compile(r"[A-Za-z0-9_]{1,64}")

# Arguments that legitimately name an ad account: the account itself, and the
# insights/recommendations object, which may be an account, campaign, ad set or ad.
_ACCOUNT_OR_OBJECT = {"ad_account_id", "object_id"}

# The literal "keep" means "leave the current value rule set" on update_ad_set (ADS-38).
_ID_KEYWORDS = {"value_rule_set_id": {"keep"}}

SMUGGLED_TOKEN = (
    "A tool argument contains 'access_token'. Tokens are never accepted inside arguments, "
    "and token fields are not returned. Remove it and call the tool again."
)


# Upstream's credential_key list (bounded_json.rs), plus anything containing "token" or "secret".
_CREDENTIAL_NAMES = frozenset({
    "access_token", "token", "authorization", "app_secret", "appsecret_proof", "client_secret",
    "password", "api_key", "cookie", "credential", "credentials", "secret",
})

# Edges that return other people's personal data. Named as a plain field, Graph expands an
# edge, so these are refused by name (ADS-291, Errata): lead-form submissions, the people on
# a business or account, and a Page's conversations, comments and posts.
PERSONAL_DATA_EDGES = frozenset({
    "leads", "leadgen_forms", "field_data", "test_leads",
    "users", "assigned_users", "business_users", "system_users", "pending_users", "agencies",
    "conversations", "messages", "participants", "comments", "reactions", "likes", "sharedposts",
    "feed", "posts", "published_posts", "tagged", "visitor_posts", "ratings", "subscribers",
    "blocked", "roles", "admins", "replies", "private_replies", "private_reply_conversation",
})

# Plain fields that say who wrote something, and what. No ad object has them. They're a comment's,
# and read_ad_comments gives out comment ids, those of withheld comments included (ADS-336).
PERSONAL_CONTENT_FIELDS = frozenset({
    "from", "to", "message", "message_tags", "with_tags", "admin_creator", "story", "story_tags",
    "parent", "attachment", "attachments", "text", "username", "user",  # the last three: an Instagram comment's
})

# Keys Graph reads as instructions about the request, not as data. No tool sends one in a write.
# "fields" is another, but create_insights_job does send it, so its names are checked instead.
_REQUEST_CONTROLS = frozenset({"method", "ids", "batch", "relative_url", "include_headers"})


def tidy_fields(fields: str) -> str:
    """``fields`` without spaces round the commas or empty names. Meta refuses "spend,clicks,"."""
    return ",".join(name.strip() for name in fields.split(",") if name.strip())


def fields_problem(fields: Any) -> Optional[str]:
    """Why a caller's ``fields`` (a list, or names with commas between) can't be sent, or None."""
    if isinstance(fields, str):
        names = [name.strip() for name in fields.split(",")]
    elif isinstance(fields, (list, tuple)):
        names = list(fields)
    else:
        return "fields must be simple Graph field names."
    for name in names:
        if not isinstance(name, str) or not _FIELD.fullmatch(name):
            return (
                f"{str(name)[:64]!r} isn't a simple field name. Use letters, digits and '_' only "
                "(no nested edges like creative{id}, no dots)."
            )
        lowered = name.lower()
        if lowered in _CREDENTIAL_NAMES or "token" in lowered or "secret" in lowered or "password" in lowered:
            return f"'{name}' names a credential. Tokens and secrets are never read."
        if lowered in PERSONAL_DATA_EDGES or lowered in PERSONAL_CONTENT_FIELDS:
            return (
                f"'{name}' returns other people's personal data (for example lead-form submissions, a business's "
                "users, or who wrote a comment). This tool doesn't read it."
            )
    return None


def fields_not_offered(fields: Any, offered: str) -> Optional[str]:
    """Why these ``fields`` aren't all among the ones a tool offers, or None.

    For tools that read one object by an id the caller gives. The id can be any object's, so a
    list of refused names isn't enough: only the names the tool itself knows are sent.
    """
    names = [name.strip() for name in str(fields or "").split(",")] if fields else []
    known = offered.split(",")
    stray = sorted({name for name in names if name not in known})
    if stray:
        return f"This tool doesn't offer {', '.join(repr(name[:64]) for name in stray)}. It offers: {', '.join(known)}."
    return None


def write_params_problem(params: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Why a write's parameters can't be sent, or None. Some tools pass on a caller's own dict."""
    for key, value in (params or {}).items():
        lowered = re.split(r"[\[.]", str(key))[0].strip().lower()  # "ids[0]" is "ids" to Graph
        if lowered in _REQUEST_CONTROLS:
            return f"{str(key)[:64]!r} tells Meta how to run the request, so it can't be sent as data. Nothing was sent."
        if lowered == "fields":
            problem = fields_problem(value)
            if problem:
                return problem
    return None


def _id_problem(name: str, value: str) -> Optional[str]:
    lowered = name.lower()
    if value in _ID_KEYWORDS.get(lowered, set()):
        return None
    if lowered == "ad_account_id" or lowered.endswith("_ad_account_id"):
        if not _ACCOUNT_ID.fullmatch(value):
            return f"{name} must be an ad account ID like act_1234567890 (or just the digits)."
        return None
    if lowered == "meta_user_id":
        if not _USER_ID.fullmatch(value):
            return f"{name} must be 'me' or a numeric user ID."
        return None
    if not _SEGMENT.fullmatch(value):
        return (
            f"{name} must be a plain Meta ID (letters, digits and '_' only). "
            "IDs are used as one URL path segment, so '/', '?', '#', '&', '.' and spaces are refused."
        )
    if lowered not in _ACCOUNT_OR_OBJECT and (value.lower().startswith("act_") or value.lower() == "me"):
        # ADS-64: an account or "me" in, say, campaign_id would point the call at
        # the ad account or the user (update_campaign(campaign_id="act_1",
        # spend_cap=...) would set the account's spend cap).
        return f"{name} must be the ID of that object, not an ad account (act_...) or 'me'."
    return None


def _contains_token_text(value: Any) -> bool:
    if isinstance(value, str):
        return "access_token" in value.lower()
    if isinstance(value, Mapping):
        return any(_contains_token_text(k) or _contains_token_text(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_token_text(item) for item in value)
    return False


def argument_problem(arguments: Mapping[str, Any]) -> Optional[str]:
    """Return a refusal message for unsafe tool arguments, or None if they're fine.

    - ``*_id`` arguments: one plain path segment (``ad_account_id``: act_<digits>
      or digits; ``meta_user_id``: me or digits).
    - ``*_ids`` arguments: every item follows the same rule.
    - Any argument other than ``meta_access_token`` itself that mentions
      ``access_token`` (for example ``fields="name,access_token"``, which would
      return Page tokens) is refused.
    - ``fields``: simple names only, and none that returns a credential or
      other people's personal data (``fields_problem``).
    Empty and missing values are left to the tool's own checks.
    """
    for name, value in arguments.items():
        if name == "meta_access_token" or value is None:
            continue
        if _contains_token_text(value):
            return SMUGGLED_TOKEN
        lowered = name.lower()
        if lowered == "fields" and value:
            problem = fields_problem(value)
            if problem:
                return problem
        elif lowered.endswith("_id"):
            text = str(value).strip()
            if text:
                problem = _id_problem(name, text)
                if problem:
                    return problem
        elif lowered.endswith("_ids") and isinstance(value, (list, tuple)):
            for item in value:
                text = str(item).strip() if item is not None else ""
                if text:
                    problem = _id_problem(name[:-1], text)
                    if problem:
                        return problem
    return None


def endpoint_problem(endpoint: Any) -> Optional[str]:
    """Return a refusal message if a Graph path isn't plain segments joined by '/'."""
    if not isinstance(endpoint, str) or not endpoint:
        return "The Graph path is empty."
    for segment in endpoint.split("/"):
        if not _SEGMENT.fullmatch(segment):
            return (
                "Refused to call Meta: the Graph path contains characters an ID can't have "
                "('/', '?', '#', '&', '.', spaces or an empty segment)."
            )
    return None
