# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Hide one comment on the member's own ad, or reply to one, from a plan (ADS-331, for ADS-308).

build freezes the exact request; check says whether it still holds; apply sends it once. The
author's say-so isn't here: the hosted connector's bridge asks Flight Deck between check and apply,
and Flight Deck takes an Approve only from the signed-in author. So these refuse on a local
install, which has no such step, and check_comment_plan is for the bridge, not for agents.

- The comment must be on the ad's own post, and not written by the Page itself.
- All of it is read from Meta again at check and at apply. If the comment was edited, hidden or
  removed since build, the plan is refused: an approved "Thank you!" mustn't land under new words
  or a new picture. (Its attachment's type and target are compared, not its media address, which
  may change by itself. A swapped link shows only if Meta gives its target an id.)
- Meta must say this Page may hide the comment (can_hide) or reply to it (can_comment). That
  stands in for looking up the MODERATE task: me/accounts, where tasks are listed, can leave out
  a Page the member runs ads from (ADS-327).
- `comment` and `commented_at`, which the Approve page shows, come from the comment in the frozen
  request, never from the caller (Errata, ADS-308).
- Hide only: nothing here deletes, edits or unhides.
- Plans live in this process for 15 minutes, tied to the member's token by HMAC, and hold no
  token and no comment text. A lost reply is write_outcome "unknown" and is never sent again.
"""

import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime
from typing import Any, Dict, NamedTuple, Optional

from mcp.types import ToolAnnotations

from . import http_mode
from .ad_comment_tools import _COMMENT, _NUMERIC, _ad_post, _comment_label, _commenter, _link
from .graph_client import make_api_request, meta_api_tool
from .mcp_runtime import mcp_server
from .page_asset_tools import _LookupFailed, _refuse

PLAN_SECONDS = 15 * 60
MAX_PLANS_PER_CONNECTION = 20  # what Flight Deck lets one member have waiting
MAX_REPLY = 2000  # in UTF-16 units, as Flight Deck counts them
STATE_FIELDS = "id,message,created_time,is_hidden,can_hide,can_comment,from{id},attachment{type,target{id}}"
LOCAL_REFUSAL = (
    "Hiding and replying work only through the hosted connector, where the author approves each one. "
    "This is a local install, so nothing was done."
)
MISSING = (
    "No such plan for this connection. It may have run out (plans last 15 minutes), been used already, or been "
    "made before the connector restarted or your Meta token changed. Build it again."
)
CHANGED = "The comment changed since the plan was built, so nothing was sent. Read it again, and build a new plan if it still fits."
# What Flight Deck's Approve page refuses, because it could show something other than what's posted
# (authortools-ads worker/plans.js, HIDDEN and FLAGS). Said here so the agent learns why.
_HIDDEN = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b\u200e\u200f\u2028-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]")
_FLAGS = re.compile("\U0001f3f4[\U000e0061-\U000e007a]{4,6}\U000e007f")

# Per process, so a copy of the plans is no use on its own.
_KEY = secrets.token_bytes(32)
_PLANS: Dict[str, Dict[str, Any]] = {}


def _mac(*parts: Any) -> str:
    return hmac.new(_KEY, json.dumps(parts).encode(), hashlib.sha256).hexdigest()


def _find(plan_id: Any, token: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    for key in [k for k, p in _PLANS.items() if p["expires"] <= now]:
        del _PLANS[key]
    plan = _PLANS.get(str(plan_id or ""))
    return plan if plan is not None and hmac.compare_digest(plan["owner"], _mac("owner", token)) else None


def _reply_problem(message: Any) -> Optional[str]:
    if not isinstance(message, str) or not message.strip():
        return "message must be the reply to post."
    if len(message.encode("utf-16-le", "surrogatepass")) // 2 > MAX_REPLY:
        return f"message is over {MAX_REPLY} characters."
    if "@[" in message:
        return "message can't tag people or Pages. Write the reply without @[...]."
    if _HIDDEN.search(_FLAGS.sub("", message)) or any("\ud800" <= c <= "\udfff" for c in message):
        return "message has hidden or control characters. Send plain text; line breaks and emoji are fine."
    return None


class _Seen(NamedTuple):
    """The comment as Meta gives it now. page_token never leaves the call that asked for it."""

    state: str  # an HMAC of everything a plan depends on
    ad_name: str
    commenter: str
    commented_at: int
    page_token: str


async def _look(ad: str, comment_id: str, action: str, token: str) -> _Seen:
    """Read the ad's post and the comment, and refuse (_LookupFailed) if this action can't be taken."""
    post = await _ad_post(ad, token)
    if comment_id.split("_")[0] != post.story.split("_")[1]:
        raise _LookupFailed(f"Comment {comment_id} isn't on ad {ad}'s post, so nothing was done.")
    row = await make_api_request(comment_id, post.page_token, {"fields": STATE_FIELDS}, method="GET")
    if not isinstance(row, dict) or row.get("error") or str(row.get("id")) != comment_id:
        raise _LookupFailed(f"Couldn't read comment {comment_id}. It may have been removed. Nothing was done.")
    try:
        commented_at = int(datetime.strptime(str(row.get("created_time")), "%Y-%m-%dT%H:%M:%S%z").timestamp())
    except ValueError:
        raise _LookupFailed(f"Meta didn't say when comment {comment_id} was written, so nothing was done.") from None
    commenter = _commenter(row, post.page, ad, token)
    if commenter == "your Page":
        raise _LookupFailed("That comment is your own Page's, so it isn't hidden or replied to here.")
    if action == "hide" and row.get("is_hidden") is True:
        raise _LookupFailed(f"Comment {comment_id} is already hidden.")
    if row.get("can_hide" if action == "hide" else "can_comment") is not True:
        raise _LookupFailed(
            f"Meta says your Page can't {'hide' if action == 'hide' else 'reply to'} comment {comment_id} with this connection. "
            "It needs the pages_manage_engagement permission, and a role on the Page that can moderate it."
        )
    author = row.get("from")
    attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
    target = attachment.get("target") if isinstance(attachment.get("target"), dict) else {}
    state = _mac(
        "state", post.story, comment_id, row.get("message"), row.get("created_time"), row.get("is_hidden") is True,
        author.get("id") if isinstance(author, dict) else None, attachment.get("type"), target.get("id"),
    )
    return _Seen(state, post.ad_name, commenter, commented_at, post.page_token)


def _request(action: str, comment_id: str, message: str) -> Dict[str, Any]:
    if action == "hide":
        return {"endpoint": comment_id, "params": {"is_hidden": True}}
    return {"endpoint": f"{comment_id}/comments", "params": {"message": message}}


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def build_comment_plan(
    ad_id: str,
    comment_id: str,
    action: str,
    message: str = "",
    meta_access_token: Optional[str] = None,
) -> str:
    """Prepare to hide one comment on your ad, or to reply to one. Nothing is hidden or posted yet.

    `action` is "hide" or "reply". `comment_id` is a comment's `id` from read_ad_comments, and
    `message` is the reply, exactly as it should be posted (replies only). One comment per plan.

    Show the author the comment, its `comment` label and what the plan would do. When they've
    approved it, apply_comment_plan does it once, within 15 minutes. If the comment changes in the
    meantime, the plan is refused.
    """
    if not http_mode.is_enabled():
        return _refuse(LOCAL_REFUSAL)
    ad, comment, kind = str(ad_id or "").strip(), str(comment_id or "").strip(), str(action or "").strip().lower()
    if not _NUMERIC.fullmatch(ad):
        return _refuse("ad_id must be the ad's numeric id.")
    if not _COMMENT.fullmatch(comment) or "_" not in comment:
        return _refuse("comment_id must be a comment's id from read_ad_comments, like 123_456.")
    if kind not in ("hide", "reply"):
        return _refuse('action must be "hide" or "reply".')
    if kind == "hide" and message:
        return _refuse("message is only for a reply.")
    problem = _reply_problem(message) if kind == "reply" else None
    if problem:
        return _refuse(problem)

    owner = _mac("owner", meta_access_token)
    _find("", meta_access_token)  # clears what has run out
    if sum(1 for p in _PLANS.values() if p["owner"] == owner and p["state"] == "ready") >= MAX_PLANS_PER_CONNECTION:
        return _refuse(f"{MAX_PLANS_PER_CONNECTION} plans are already waiting. Apply some, or let them run out.")
    try:
        seen = await _look(ad, comment, kind, meta_access_token)
    except _LookupFailed as exc:
        return _refuse(str(exc))

    plan_id = "plan_" + secrets.token_hex(12)
    plan = {
        "owner": owner, "ad": ad, "comment_id": comment, "action": kind, "request": _request(kind, comment, message),
        "seen": seen.state, "expires": time.time() + PLAN_SECONDS, "state": "ready",
    }
    _PLANS[plan_id] = plan
    return json.dumps(
        {
            "plan_id": plan_id,
            "action": kind,
            "ad": {"id": ad, "name": seen.ad_name},
            "commenter": seen.commenter,
            "comment": _comment_label(comment, meta_access_token),
            "commented_at": seen.commented_at,
            "request": plan["request"],
            "expires_in_seconds": PLAN_SECONDS,
            "note": "Nothing has been done yet.",
        },
        indent=2,
    )


async def _still_holds(plan: Dict[str, Any], token: str) -> _Seen:
    seen = await _look(plan["ad"], plan["comment_id"], plan["action"], token)
    if not hmac.compare_digest(seen.state, plan["seen"]):
        raise _LookupFailed(CHANGED)
    return seen


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def check_comment_plan(plan_id: str, meta_access_token: Optional[str] = None) -> str:
    """For the hosted connector itself: whether a comment plan still holds, and the request it would send."""
    if not http_mode.is_enabled():
        return _refuse(LOCAL_REFUSAL)
    plan = _find(plan_id, meta_access_token)
    if plan is None or plan["state"] != "ready":
        return _refuse(MISSING)
    try:
        await _still_holds(plan, meta_access_token)
    except _LookupFailed as exc:
        return _refuse(str(exc))
    return json.dumps({"plan_id": plan_id, "action": plan["action"], "request": plan["request"]}, indent=2)


def _failure(result: Any) -> Dict[str, Any]:
    """Meta's refusal in a few words, and whether the write may have landed."""
    error = result.get("error") if isinstance(result, dict) else None
    error = error if isinstance(error, dict) else {}
    details, reply = error.get("details"), error.get("full_response")
    graph = details.get("error") if isinstance(details, dict) else None
    graph = graph if isinstance(graph, dict) else {}
    status = reply.get("status_code") if isinstance(reply, dict) else None
    refused = isinstance(status, int) and 400 <= status < 500
    outcome = error.get("write_outcome") or ("not_applied" if refused else "unknown")
    said = graph.get("message") if isinstance(graph.get("message"), str) else "Meta didn't confirm it."
    note = "Look at the comment on Facebook before trying again." if outcome == "unknown" else "Nothing was changed."
    return {"message": said[:300], "code": graph.get("code"), "write_outcome": outcome, "note": note}


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def apply_comment_plan(plan_id: str, meta_access_token: Optional[str] = None) -> str:
    """Hide the comment, or post the reply, that a plan from build_comment_plan describes. Once.

    A reply always needs the author's own Approve first, and so does a hide unless they chose to
    hide automatically. A plan can't be used twice. If the reply says write_outcome "unknown", it
    may have gone through: look before building another.
    """
    if not http_mode.is_enabled():
        return _refuse(LOCAL_REFUSAL)
    plan = _find(plan_id, meta_access_token)
    if plan is None or plan["state"] != "ready":
        return _refuse(MISSING)
    # Used up before the first await, whatever happens next: two applies can't both send it, and
    # the author's approval was for one try.
    plan["state"] = "used"
    try:
        seen = await _still_holds(plan, meta_access_token)
    except _LookupFailed as exc:
        return _refuse(str(exc))

    request = plan["request"]
    result = await make_api_request(request["endpoint"], seen.page_token, request["params"], method="POST")
    new_id = str(result.get("id") or "") if isinstance(result, dict) else ""
    done = isinstance(result, dict) and not result.get("error") and (
        result.get("success") is True if plan["action"] == "hide" else bool(_COMMENT.fullmatch(new_id))
    )
    if not done:
        reply = json.dumps({"error": _failure(result)}, indent=2)
        return _refuse("Meta's reply carried a credential, so it was withheld.") if seen.page_token in reply else reply
    out: Dict[str, Any] = {"plan_id": plan_id, "action": plan["action"], "done": True, "comment": _comment_label(plan["comment_id"], meta_access_token)}
    if plan["action"] == "reply":
        posted = await make_api_request(new_id, seen.page_token, {"fields": "id,permalink_url"}, method="GET")
        out["link"] = _link(posted.get("permalink_url")) if isinstance(posted, dict) else None
    return json.dumps(out, indent=2)
