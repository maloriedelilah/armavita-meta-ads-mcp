# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-316: read_ad_comments. Own ads only, no commenter identities, no Page token anywhere."""

import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_page_asset_tools import CURSORS, PAGE, PAGE_TOKEN, USER_TOKEN, FakeGraph

from armavita_meta_ads_mcp.core import ad_comment_tools as ac
from armavita_meta_ads_mcp.core import http_mode
from armavita_meta_ads_mcp.core.ad_comment_tools import read_ad_comments

AD, STORY = "555", "777_9"


def _row(n=1, author="PSID-SENTINEL-1", **over):
    return {"id": f"9_{n}", "message": f"Comment {n}", "created_time": "2026-12-22T10:00:00+0000", "like_count": 2,
            "comment_count": 1, "is_hidden": False, "permalink_url": f"https://www.facebook.com/777/posts/9?comment_id={n}",
            "from": {"id": author, "name": "NAME-SENTINEL"}, **over}


class Graph(FakeGraph):
    def __init__(self):
        super().__init__()
        self.ad = {"id": AD, "account_id": "1", "creative": {"id": "8", "effective_object_story_id": STORY}}
        self.accounts = [{"data": [{"id": PAGE, "tasks": ["MODERATE"], "access_token": PAGE_TOKEN}]}]
        self.page = {"data": [_row()], "paging": CURSORS}

    def handler(self, request):
        if request.url.path.endswith("/" + AD):
            self.calls.append((request.method, AD, dict(request.url.params), request.headers["authorization"]))
            return httpx.Response(self.status.get(AD, 200), json=self.ad)
        return super().handler(request)


@pytest.fixture
def graph(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(http_mode, "is_enabled", lambda: True)
    g, real = Graph(), httpx.AsyncClient
    with patch("httpx.AsyncClient", side_effect=lambda *a, **k: real(transport=httpx.MockTransport(g.handler))):
        yield g
    for secret in (PAGE_TOKEN, USER_TOKEN, "SENTINEL", "Comment 1"):
        assert secret not in caplog.text


async def _read(token=USER_TOKEN, **kw):
    raw = await read_ad_comments(**{"ad_id": AD, "meta_access_token": token, **kw})
    for secret in (PAGE_TOKEN, USER_TOKEN, "SENTINEL"):
        assert secret not in raw
    return json.loads(raw)


def _err(out):
    e = out["error"]
    return e if isinstance(e, str) else json.dumps(e)


async def test_reads_the_ads_own_post_with_the_page_token_only_there(graph):
    out = await _read(page_size=10, page_cursor="C1")
    assert graph.paths() == [AD, "act_1/promote_pages", "me/accounts", f"{STORY}/comments"]
    assert {c[0] for c in graph.calls} == {"GET"}
    assert [c[3] for c in graph.calls] == [f"Bearer {USER_TOKEN}"] * 3 + [f"Bearer {PAGE_TOKEN}"]
    params = graph.calls[3][2]
    assert params == {"fields": ac.COMMENT_FIELDS, "filter": "stream", "order": "reverse_chronological", "limit": "10", "after": "C1"}
    (c,) = out["comments"]
    assert c.pop("commenter").startswith("commenter-")
    assert c == {"id": "9_1", "text": "Comment 1", "created_time": "2026-12-22T10:00:00+0000", "likes": 2, "replies": 1,
                 "hidden": False, "reply_to": None, "link": "https://www.facebook.com/777/posts/9?comment_id=1"}
    assert out["next_cursor"] == "C2" and out["notice"] == ac.NOTICE and out["ad_id"] == AD


async def test_a_local_install_reads_nothing(graph, monkeypatch):
    monkeypatch.setattr(http_mode, "is_enabled", lambda: False)
    assert "local install" in _err(await _read()) and graph.calls == []


async def _labels(graph, *authors, token=USER_TOKEN, ad=AD):
    graph.promoted, graph.accounts = [{"data": [{"id": PAGE}]}], [{"data": [{"id": PAGE, "tasks": ["MODERATE"], "access_token": PAGE_TOKEN}]}]
    graph.page = {"data": [_row(i, a) for i, a in enumerate(authors)]}
    return [c["commenter"] for c in (await _read(token=token))["comments"]]


async def test_a_person_keeps_one_label_within_an_ad_and_not_beyond_it(graph):
    a, b, again = await _labels(graph, "PSID-SENTINEL-1", "PSID-SENTINEL-2", "PSID-SENTINEL-1")
    assert a == again != b
    assert (await _labels(graph, "PSID-SENTINEL-1", token="EAAotheruser000000000000"))[0] != a
    row = {"from": {"id": "PSID-SENTINEL-1"}}
    assert ac._commenter(row, PAGE, "556", USER_TOKEN) != ac._commenter(row, PAGE, AD, USER_TOKEN) == a


async def test_the_page_itself_and_an_unnamed_author_are_said_plainly(graph):
    graph.page = {"data": [_row(1, PAGE), {**_row(2), "from": None}]}
    assert [c["commenter"] for c in (await _read())["comments"]] == ["your Page", "commenter-unknown"]


@pytest.mark.parametrize("url", [
    "https://evil.example/facebook.com", "http://www.facebook.com/x", "https://facebook.com.evil.example/x",
    "https://notfacebook.com/x", "javascript:alert(1)", "https://[bad", 7, None,
])
async def test_only_facebooks_own_https_links_are_passed_on(graph, url):
    graph.page = {"data": [_row(permalink_url=url)]}
    assert (await _read())["comments"][0]["link"] is None


async def test_nothing_meta_adds_to_a_row_comes_through(graph):
    graph.page = {"data": [_row(message_tags=[{"name": "NAME-SENTINEL"}], parent={"id": "9_7", "from": {"name": "NAME-SENTINEL"}},
                                like_count="NAME-SENTINEL", message=["NAME-SENTINEL"]),
                           {"id": "PSID-SENTINEL", "message": "no usable id"}]}
    (c,) = (await _read())["comments"]
    assert c["reply_to"] == "9_7" and c["likes"] == 0 and c["text"] == ""


@pytest.mark.parametrize("kw, says", [
    ({"ad_id": "777_9"}, "ad_id"), ({"ad_id": "555/comments"}, "ad_id"), ({"ad_id": "me"}, "ad_id"),
    ({"page_size": 0}, "from 1 to 50"), ({"page_size": 51}, "from 1 to 50"),
])
async def test_bad_arguments_reach_nothing(graph, kw, says):
    assert says in _err(await _read(**kw)) and graph.calls == []


@pytest.mark.parametrize("ad", [
    {"id": "556", "account_id": "1", "creative": {"effective_object_story_id": STORY}},
    {"id": AD, "creative": {"effective_object_story_id": STORY}},
    {"id": AD, "account_id": "1/x", "creative": {"effective_object_story_id": STORY}},
    {"error": {"message": "no", "code": 100}},
])
async def test_an_ad_meta_doesnt_confirm_stops_there(graph, ad):
    graph.ad = ad
    assert "Couldn't read ad 555" in _err(await _read()) and graph.paths() == [AD]


@pytest.mark.parametrize("creative", [None, {}, {"effective_object_story_id": "9"}, {"effective_object_story_id": "777_9/likes"}])
async def test_an_ad_without_a_facebook_post_says_so(graph, creative):
    graph.ad["creative"] = creative
    assert "no Facebook post" in _err(await _read()) and graph.paths() == [AD]


async def test_a_page_the_account_doesnt_promote_or_the_member_cant_moderate_is_refused(graph):
    graph.promoted = [{"data": []}]
    assert "doesn't promote" in _err(await _read())
    graph.promoted, graph.accounts = [{"data": [{"id": PAGE}]}], [{"data": [{"id": PAGE, "tasks": ["CREATE_CONTENT", "MANAGE"], "access_token": PAGE_TOKEN}]}]
    assert "permission to moderate" in _err(await _read())
    assert f"{STORY}/comments" not in graph.paths()


async def test_metas_refusal_is_passed_on(graph):
    graph.status[f"{STORY}/comments"] = 403
    graph.page = {"error": {"message": "needs pages_read_user_content", "code": 283}}
    assert "pages_read_user_content" in _err(await _read())


@pytest.mark.parametrize("page", [{"data": [_row(message="x " + PAGE_TOKEN)]}, {"error": {"message": PAGE_TOKEN, "code": 1}}])
async def test_a_reply_that_echoes_the_page_token_is_withheld(graph, page):
    graph.page = page
    graph.status[f"{STORY}/comments"] = 400 if "error" in page else 200
    assert "withheld" in _err(await _read())


@pytest.mark.parametrize("parent", ["PSID-SENTINEL", "9_7/likes", ""])
async def test_a_parent_that_isnt_a_comment_id_is_dropped(graph, parent):
    graph.page = {"data": [_row(parent={"id": parent})]}
    assert (await _read())["comments"][0]["reply_to"] is None


async def test_never_more_comments_than_the_screen_takes(graph):
    graph.page = {"data": [_row(n) for n in range(ac.MAX_COMMENTS + 5)]}
    assert len((await _read())["comments"]) == ac.MAX_COMMENTS


async def test_a_page_lookup_that_fails_is_a_plain_refusal(graph):
    graph.status["me/accounts"] = 500
    refusal = ac._refuse("Couldn't read your Pages from Meta, so nothing was read from the Page.")
    assert await _read() == json.loads(refusal) and f"{STORY}/comments" not in graph.paths()
