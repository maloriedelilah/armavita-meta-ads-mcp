# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-296: labels are created, renamed and put on or taken off objects of one account; never deleted."""

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core.label_tools import change_ad_labels, manage_ad_label

_PATCH = "armavita_meta_ads_mcp.core.label_tools.make_api_request"
ACCT = "act_899497882591196"
LABEL = {"id": "111", "name": "Book 3", "account": {"id": "act_899497882591196"}}
LABEL2 = {"id": "222", "name": "Series", "account": {"id": "899497882591196"}}
ADSET = {"id": "555", "account_id": "899497882591196", "campaign_id": "444"}
BAD_ID = ("numeric id", "must be the ID of that object", "must be a plain Meta ID", "act_1234567890")


def _err(raw):
    error = json.loads(raw)["error"]
    return error["message"] if isinstance(error, dict) else error


def _says(text, says):
    return any(s in text for s in says) if isinstance(says, tuple) else says in text


async def _run(tool, replies=None, **kwargs):
    with patch(_PATCH, new_callable=AsyncMock) as api:
        if replies:
            api.side_effect = list(replies)
        else:
            api.return_value = {"id": "999"}
        raw = await tool(meta_access_token="t", **kwargs)
    return raw, api


# --- manage_ad_label ---------------------------------------------------------------------------

async def test_create_posts_to_the_accounts_adlabels():
    raw, api = await _run(manage_ad_label, action="create", ad_account_id="899497882591196", name="  Book 3  ")
    endpoint, _, params = api.await_args.args
    assert endpoint == f"{ACCT}/adlabels" and params == {"name": "Book 3"} and api.await_args.kwargs["method"] == "POST"


async def test_rename_reads_the_label_first_then_posts_the_name():
    raw, api = await _run(manage_ad_label, replies=[LABEL, {"success": True}], action="rename", ad_account_id=ACCT, label_id="111", name="Book 3 (2027)")
    read, write = api.await_args_list
    assert read.args[0] == "111" and read.kwargs["method"] == "GET"
    assert write.args[0] == "111" and write.args[2] == {"name": "Book 3 (2027)"}


async def test_rename_refuses_another_accounts_label_without_writing():
    other = {"id": "111", "account": {"id": "act_42"}}
    raw, api = await _run(manage_ad_label, replies=[other], action="rename", ad_account_id=ACCT, label_id="111", name="x")
    assert "couldn't be read as a label of act_899497882591196" in _err(raw)
    assert api.await_count == 1


@pytest.mark.parametrize("kwargs, says", [
    ({"action": "delete", "name": "x"}, "aren't deleted"),
    ({"action": "create", "name": ""}, "1 to 255"),
    ({"action": "create", "name": "x" * 256}, "allows 255"),
    ({"action": "create", "name": "Book\n# heading"}, "line breaks"),
    ({"action": "create", "name": "x", "ad_account_id": "me"}, BAD_ID),
    ({"action": "rename", "name": "x"}, "label_id must be"),
    ({"action": "rename", "name": "x", "label_id": "1/edge"}, BAD_ID),
])
async def test_manage_refusals_send_nothing(kwargs, says):
    kwargs.setdefault("ad_account_id", ACCT)
    raw, api = await _run(manage_ad_label, **kwargs)
    assert _says(_err(raw), says)
    api.assert_not_awaited()


# --- change_ad_labels --------------------------------------------------------------------------

async def test_add_checks_object_and_every_label_then_posts():
    raw, api = await _run(change_ad_labels, replies=[ADSET, LABEL, LABEL2, {"success": True}], action="add",
                          ad_account_id=ACCT, object_kind="ad_set", object_id="555", label_ids=["111", "222"])
    calls = api.await_args_list
    assert calls[0].args[0] == "555" and "campaign_id" in calls[0].args[2]["fields"]
    assert [c.args[0] for c in calls[1:3]] == ["111", "222"]
    assert calls[3].args[0] == "555/adlabels" and calls[3].kwargs["method"] == "POST"
    assert calls[3].args[2] == {"adlabels": [{"id": "111"}, {"id": "222"}]}


async def test_remove_unassigns_only_the_given_labels():
    raw, api = await _run(change_ad_labels, replies=[ADSET, LABEL, {"success": True}], action="remove",
                          ad_account_id=ACCT, object_kind="ad_set", object_id="555", label_ids=["111"])
    last = api.await_args_list[-1]
    assert last.args[0] == "555/adlabels" and last.kwargs["method"] == "DELETE"
    assert last.args[2] == {"adlabels": [{"id": "111"}]}


@pytest.mark.parametrize("obj, labels, says", [
    # The object belongs to another account.
    ({"id": "555", "account_id": "42", "campaign_id": "444"}, [LABEL], "couldn't be read as an ad set"),
    # The id is a campaign, not an ad set: Graph answers an error for campaign_id.
    ({"error": {"message": "(#100) Tried accessing nonexisting field (campaign_id)"}}, [], "couldn't be read as an ad set"),
    # The object read fine but isn't the kind named.
    ({"id": "555", "account_id": "899497882591196", "objective": "OUTCOME_TRAFFIC"}, [], "couldn't be read as an ad set"),
    # One label belongs elsewhere.
    (ADSET, [LABEL, {"id": "222", "account": {"id": "act_42"}}], "Label 222"),
])
async def test_change_refusals_after_reading_send_no_write(obj, labels, says):
    replies = [obj] + labels
    raw, api = await _run(change_ad_labels, replies=replies, action="add", ad_account_id=ACCT,
                          object_kind="ad_set", object_id="555", label_ids=["111", "222"])
    assert says in _err(raw)
    assert all(c.kwargs["method"] == "GET" for c in api.await_args_list)


@pytest.mark.parametrize("kwargs, says", [
    ({"action": "replace"}, "add, remove"),
    ({"object_kind": "creative"}, "campaign, ad_set, ad"),
    ({"object_id": "act_1"}, BAD_ID),
    ({"label_ids": []}, "1 to 10"),
    ({"label_ids": [str(i) for i in range(11)]}, "1 to 10"),
    ({"label_ids": ["111", "111"]}, "duplicate"),
    ({"label_ids": ["111", "abc"]}, "numeric id"),
    ({"ad_account_id": "me"}, BAD_ID),
])
async def test_change_refusals_before_any_call(kwargs, says):
    base = {"action": "add", "ad_account_id": ACCT, "object_kind": "ad_set", "object_id": "555", "label_ids": ["111"]}
    base.update(kwargs)
    raw, api = await _run(change_ad_labels, **base)
    assert _says(_err(raw), says)
    api.assert_not_awaited()
