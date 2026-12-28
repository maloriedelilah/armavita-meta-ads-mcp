# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-331: one hide or one reply, planned, checked again and sent once."""

import asyncio
import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_page_asset_tools import PAGE, PAGE_TOKEN, USER_TOKEN, FakeGraph, assert_nothing_logged

from armavita_meta_ads_mcp.core import ad_comment_tools as ac
from armavita_meta_ads_mcp.core import comment_plan_tools as cp
from armavita_meta_ads_mcp.core import http_mode

AD, STORY, COMMENT = "555", "777_9", "9_42"
WORDS, OTHER = "Thank you so much! \U0001f600\nMore soon.", "EAAotheruser000000000000"


class Graph(FakeGraph):
    """One ad, its post and one comment. Every request yields, so two calls really overlap."""

    def __init__(self):
        super().__init__()
        self.ad = {"id": AD, "name": "My ad", "account_id": "1", "creative": {"effective_object_story_id": STORY}}
        self.comment = {"id": COMMENT, "message": "TEXT-SENTINEL loved it", "created_time": "2026-12-22T10:00:00+0000", "is_hidden": False,
                        "can_hide": True, "can_comment": True, "from": {"id": "PSID-SENTINEL", "name": "NAME-SENTINEL"}}
        self.answer = httpx.Response(200, json={"success": True, "id": "9_43"})
        self.posted = {"id": "9_43", "permalink_url": "https://www.facebook.com/777/posts/9?comment_id=43"}
        self.sent = []

    async def ahandler(self, request):
        await asyncio.sleep(0)
        path = request.url.path.split("/", 2)[2]
        if request.method == "POST":
            self.sent.append((path, dict(parse_qsl(request.content.decode())), request.headers["authorization"]))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        body = {AD: self.ad, COMMENT: self.comment, "9_43": self.posted}.get(path)
        if body is None:
            return super().handler(request)
        self.calls.append((request.method, path, dict(request.url.params), request.headers["authorization"]))
        return httpx.Response(self.status.get(path, 200), json=body)


@pytest.fixture
def graph(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    monkeypatch.setattr(http_mode, "is_enabled", lambda: True)
    cp._PLANS.clear()
    g, real = Graph(), httpx.AsyncClient
    with patch("httpx.AsyncClient", side_effect=lambda *a, **k: real(transport=httpx.MockTransport(g.ahandler))):
        yield g
    assert PAGE_TOKEN not in repr(cp._PLANS) and USER_TOKEN not in repr(cp._PLANS) and "SENTINEL" not in repr(cp._PLANS)
    assert_nothing_logged(caplog, g.calls, PAGE_TOKEN, USER_TOKEN, "SENTINEL")


def _open(raw):
    for secret in (PAGE_TOKEN, USER_TOKEN, "SENTINEL"):
        assert secret not in raw
    return json.loads(raw)


async def _build(action="reply", token=USER_TOKEN, **kw):
    args = {"ad_id": AD, "comment_id": COMMENT, "action": action, "meta_access_token": token, **({"message": WORDS} if action == "reply" else {}), **kw}
    return _open(await cp.build_comment_plan(**args))


async def _check(plan_id, token=USER_TOKEN):
    return _open(await cp.check_comment_plan(plan_id=plan_id, meta_access_token=token))


async def _apply(plan_id, token=USER_TOKEN):
    return _open(await cp.apply_comment_plan(plan_id=plan_id, meta_access_token=token))


async def test_a_reply_is_planned_checked_and_posted_once(graph):
    plan = await _build()
    assert plan["request"] == {"endpoint": f"{COMMENT}/comments", "params": {"message": WORDS}}
    assert plan["ad"] == {"id": AD, "name": "My ad"} and plan["commented_at"] == 1797933600  # date -u -d 2026-12-22T10:00:00Z +%s
    assert plan["comment"] == ac._comment_label(COMMENT, USER_TOKEN) and plan["commenter"].startswith("commenter-")
    checked = await _check(plan["plan_id"])
    assert checked == {"plan_id": plan["plan_id"], "action": "reply", "request": plan["request"]}
    assert graph.sent == []
    done = await _apply(plan["plan_id"])
    assert graph.sent == [(f"{COMMENT}/comments", {"message": WORDS}, f"Bearer {PAGE_TOKEN}")]
    assert done == {"plan_id": plan["plan_id"], "action": "reply", "done": True, "comment": plan["comment"],
                    "link": "https://www.facebook.com/777/posts/9?comment_id=43"}
    for again in (await _apply(plan["plan_id"]), await _check(plan["plan_id"])):
        assert again["error"] == cp.MISSING
    assert len(graph.sent) == 1


async def test_a_hide_is_planned_and_done_once(graph):
    plan = await _build("hide")
    assert plan["request"] == {"endpoint": COMMENT, "params": {"is_hidden": True}}
    done = await _apply(plan["plan_id"])
    assert graph.sent == [(COMMENT, {"is_hidden": "true"}, f"Bearer {PAGE_TOKEN}")]
    assert done["done"] is True and "link" not in done


async def test_only_the_comments_own_read_and_the_write_use_the_page_token(graph):
    await _apply((await _build())["plan_id"])
    assert {p for _, p, _, auth in graph.calls if auth == f"Bearer {PAGE_TOKEN}"} == {COMMENT, "9_43"}
    assert {p for _, p, _, auth in graph.calls if auth == f"Bearer {USER_TOKEN}"} == {AD, PAGE}


async def test_a_local_install_does_nothing(graph, monkeypatch):
    plan = await _build()
    graph.calls.clear()
    monkeypatch.setattr(http_mode, "is_enabled", lambda: False)
    for out in (await _build(), await _check(plan["plan_id"]), await _apply(plan["plan_id"])):
        assert out["error"] == cp.LOCAL_REFUSAL
    assert graph.calls == graph.sent == []


async def test_the_attachment_is_asked_for_and_its_media_address_isnt_compared(graph):
    graph.comment["attachment"] = {"type": "photo", "target": {"id": "61"}, "media": {"image": {"src": "https://a.example/1"}}}
    plan = await _build()
    assert "attachment{type,target{id}}" in graph.calls[-1][2]["fields"]
    graph.comment["attachment"]["media"]["image"]["src"] = "https://a.example/2"
    assert "error" not in await _check(plan["plan_id"])


@pytest.mark.parametrize("change", [
    {"message": "TEXT-SENTINEL hated it"}, {"is_hidden": True}, {"created_time": "2026-12-22T10:00:01+0000"},
    {"from": {"id": "PSID-SENTINEL-2"}}, {"from": None},
    {"attachment": {"type": "video", "target": {"id": "61"}}}, {"attachment": {"type": "photo", "target": {"id": "62"}}}, {"attachment": None},
])
async def test_a_comment_that_changed_is_never_acted_on(graph, change):
    graph.comment["attachment"] = {"type": "photo", "target": {"id": "61"}}
    plan = await _build()
    graph.comment.update(change)
    assert (await _check(plan["plan_id"]))["error"] == cp.CHANGED
    assert (await _apply(plan["plan_id"]))["error"] == cp.CHANGED
    assert graph.sent == []
    graph.comment["message"] = "TEXT-SENTINEL loved it"
    assert (await _apply(plan["plan_id"]))["error"] == cp.MISSING  # that was its one try


async def test_an_ad_that_now_points_at_another_post_ends_the_plan(graph):
    plan = await _build()
    graph.ad["creative"]["effective_object_story_id"] = "777_10"
    assert "isn't on ad 555's post" in (await _apply(plan["plan_id"]))["error"] and graph.sent == []


REFUSED = [
    ({"id": "9_41"}, "Couldn't read comment"), ({"error": {"code": 100}}, "Couldn't read comment"),
    ({"created_time": "soon"}, "didn't say when"), ({"created_time": None}, "didn't say when"),
    ({"from": {"id": PAGE}}, "your own Page's"),
]


@pytest.mark.parametrize("action", ["hide", "reply"])
@pytest.mark.parametrize("change, says", REFUSED)
async def test_what_a_plan_cant_be_made_for(graph, action, change, says):
    graph.comment.update(change)
    assert says in (await _build(action))["error"] and cp._PLANS == {}


@pytest.mark.parametrize("action, change, says", [
    ("hide", {"is_hidden": True}, "already hidden"), ("hide", {"can_hide": False}, "can't hide"), ("hide", {"can_hide": None}, "can't hide"),
    ("hide", {"can_hide": "true"}, "can't hide"), ("reply", {"can_comment": False}, "can't reply to"), ("reply", {"can_comment": 1}, "can't reply to"),
])
async def test_meta_has_to_say_the_page_may(graph, action, change, says):
    graph.comment.update(change)
    assert says in (await _build(action))["error"]


async def test_a_page_that_lost_the_right_since_build_does_nothing(graph):
    plan = await _build("hide")
    graph.comment["can_hide"] = False
    assert "can't hide" in (await _apply(plan["plan_id"]))["error"] and graph.sent == []


@pytest.mark.parametrize("kw, says", [
    ({"ad_id": "777_9"}, "ad_id"), ({"comment_id": "42"}, "comment_id"), ({"comment_id": "9_42/likes"}, "comment_id"),
    ({"comment_id": "9_4_2"}, "comment_id"), ({"action": "delete"}, "action"), ({"action": "unhide"}, "action"),
    ({"action": "hide", "message": "x"}, "only for a reply"), ({"message": ""}, "must be the reply"), ({"message": " \n"}, "must be the reply"),
    ({"message": "x" * 2001}, "over 2000"), ({"message": "\U0001f600" * 1001}, "over 2000"), ({"message": "Hi @[123]"}, "can't tag"),
    ({"message": "a\u200bb"}, "hidden"), ({"message": "a\u202eb"}, "hidden"), ({"message": "a\rb"}, "hidden"), ({"message": "a\U000e0041"}, "hidden"),
    ({"message": "a\ud800"}, "hidden"),
])
async def test_bad_arguments_reach_nothing(graph, kw, says):
    out = await _build(**kw)
    assert says in json.dumps(out["error"], ensure_ascii=False) and graph.calls == graph.sent == []


@pytest.mark.parametrize("message", ["x" * 2000, "\U0001f600" * 1000, "line\nline", "\U0001f468\u200d\U0001f469\u200d\U0001f467", "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f"])
async def test_ordinary_replies_are_kept_exactly(graph, message):
    plan = await _build(message=message)
    await _apply(plan["plan_id"])
    assert graph.sent[0][1] == {"message": message}


async def test_a_comment_on_another_post_is_refused_before_its_read(graph):
    assert "isn't on ad 555's post" in (await _build(comment_id="8_42"))["error"]
    assert graph.paths() == [AD, PAGE]


async def test_another_token_cant_see_or_use_a_plan(graph):
    plan = await _build()
    assert (await _check(plan["plan_id"], OTHER))["error"] == cp.MISSING
    assert (await _apply(plan["plan_id"], OTHER))["error"] == cp.MISSING
    assert graph.sent == [] and (await _apply(plan["plan_id"]))["done"] is True


async def test_two_applies_at_once_send_one(graph):
    plan = await _build()
    outs = await asyncio.gather(*(_apply(plan["plan_id"]) for _ in range(5)))
    assert len(graph.sent) == 1 and sum(1 for o in outs if o.get("done")) == 1


async def test_a_plan_runs_out(graph, monkeypatch):
    plan, now = await _build(), cp.time.time()
    monkeypatch.setattr(cp.time, "time", lambda: now + cp.PLAN_SECONDS + 1)
    assert (await _apply(plan["plan_id"]))["error"] == cp.MISSING and cp._PLANS == {} and graph.sent == []


async def test_a_connection_can_only_have_so_many_waiting(graph):
    plans = [await _build() for _ in range(cp.MAX_PLANS_PER_CONNECTION)]
    assert "already waiting" in (await _build())["error"]
    assert "plan_id" in await _build(token=OTHER)
    await _apply(plans[0]["plan_id"])
    assert "plan_id" in await _build()


GRAPH_ERROR = {"error": {"message": "(#200) Permissions error", "code": 200}}


@pytest.mark.parametrize("answer, outcome", [
    (httpx.Response(403, json=GRAPH_ERROR), "not_applied"), (httpx.Response(500, json=GRAPH_ERROR), "unknown"),
    (httpx.Response(302, headers={"location": "https://www.facebook.com/"}), "unknown"),
    (httpx.ReadTimeout("no reply"), "unknown"), (httpx.ConnectError("no way"), "not_sent"),
    (httpx.Response(200, json={"success": False}), "unknown"), (httpx.Response(200, json=[]), "unknown"), (httpx.Response(200, text="ok"), "unknown"),
])
@pytest.mark.parametrize("action", ["hide", "reply"])
async def test_a_write_that_isnt_confirmed_says_what_became_of_it(graph, action, answer, outcome):
    plan = await _build(action)
    graph.answer = answer
    out = await _apply(plan["plan_id"])
    assert out["error"]["write_outcome"] == outcome and "done" not in out and len(graph.sent) == 1
    assert ("before trying again" in out["error"]["note"]) == (outcome == "unknown")
    assert (await _apply(plan["plan_id"]))["error"] == cp.MISSING and len(graph.sent) == 1


async def test_an_error_that_echoes_the_page_token_is_withheld(graph):
    plan = await _build()
    graph.answer = httpx.Response(400, json={"error": {"message": "bad " + PAGE_TOKEN, "code": 1}})
    assert "withheld" in (await _apply(plan["plan_id"]))["error"]


@pytest.mark.parametrize("posted", [{"id": "9_43"}, {"id": "9_43", "permalink_url": "https://evil.example/"}, {"error": {"code": 1}}, []])
async def test_a_posted_reply_without_a_usable_link_is_still_done(graph, posted):
    graph.posted = posted
    out = await _apply((await _build())["plan_id"])
    assert out["done"] is True and out["link"] is None
