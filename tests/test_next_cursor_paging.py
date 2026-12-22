# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-299: list replies carry a plain next_cursor, never Meta's paging URLs."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core import graph_client
from armavita_meta_ads_mcp.core.graph_client import _normalize_paging, _normalize_request_params

BASE = "https://graph.facebook.com/v27.0/act_1/campaigns?fields=id%2Cname&limit=2"


@pytest.mark.parametrize("paging, expected", [
    ({"cursors": {"before": "B", "after": "A"}, "next": BASE + "&after=A", "previous": BASE + "&before=B"}, "A"),
    ({"cursors": {"before": "B", "after": "A"}}, None),  # last page: Meta keeps cursors but drops next
    ({"next": BASE + "&after=FROMURL"}, "FROMURL"),  # no cursors block: read it from the URL
    ({"next": "https://graph.facebook.com/v27.0/search?type=adinterest&q=x&limit=25&offset=25"}, "offset:25"),
    ({"next": BASE + "&offset=abc"}, None),  # not a number: no cursor rather than a guess
    ({"cursors": {"after": "x" * 2049}, "next": BASE}, None),  # oversized
    ({}, None),
])
def test_next_cursor_is_lifted_and_urls_dropped(paging, expected):
    out = _normalize_paging({"data": [{"id": "1"}], "paging": paging})
    assert "paging" not in out and out["data"] == [{"id": "1"}]
    assert out.get("next_cursor") == expected
    assert "graph.facebook.com" not in json.dumps(out)


def test_nested_edges_lose_their_urls_but_keep_cursors():
    out = _normalize_paging({"id": "1", "adsets": {"data": [], "paging": {"cursors": {"after": "N"}, "next": BASE + "&after=N"}}})
    assert out["adsets"]["paging"] == {"cursors": {"after": "N"}}
    assert "graph.facebook.com" not in json.dumps(out)


def test_non_list_replies_pass_through():
    assert _normalize_paging({"id": "1", "name": "x"}) == {"id": "1", "name": "x"}
    assert _normalize_paging([1, 2]) == [1, 2]


def test_an_offset_cursor_goes_back_as_offset():
    assert _normalize_request_params({"page_cursor": "offset:25", "page_size": 25}) == {"offset": 25, "limit": 25}
    assert _normalize_request_params({"page_cursor": "QVFIabc"}) == {"after": "QVFIabc"}
    assert _normalize_request_params({"page_cursor": "offset:x"}) == {"after": "offset:x"}  # not a number: left alone


class _Resp:
    status_code, headers, text = 200, {}, ""

    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


async def test_two_pages_through_a_list_tool():
    """list_campaigns end to end: page one hands out a cursor, page two takes it and ends."""
    from armavita_meta_ads_mcp.core.campaign_tools import list_campaigns

    sent = []
    pages = {
        None: {"data": [{"id": "11"}, {"id": "12"}], "paging": {"cursors": {"after": "P2"}, "next": BASE + "&after=P2&access_token=t"}},
        "P2": {"data": [{"id": "13"}], "paging": {"cursors": {"before": "P2", "after": "P3"}, "previous": BASE + "&before=P2"}},
    }

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def get(self, url, params, headers):
            sent.append(dict(params))
            return _Resp(pages[params.get("after")])

    with patch("armavita_meta_ads_mcp.core.graph_client.httpx.AsyncClient", side_effect=lambda *a, **k: _Client()):
        first = json.loads(await list_campaigns(ad_account_id="act_1", page_size=2, meta_access_token="tok"))
        second = json.loads(await list_campaigns(ad_account_id="act_1", page_size=2, page_cursor=first["next_cursor"], meta_access_token="tok"))

    assert [c["id"] for c in first["data"]] == ["11", "12"] and first["next_cursor"] == "P2"
    assert [c["id"] for c in second["data"]] == ["13"] and "next_cursor" not in second
    assert "paging" not in first and "paging" not in second
    assert sent[1]["after"] == "P2"
