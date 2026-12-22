# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-292: write plans run the real tool as a dry run, show before and after, apply once."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core import mutation_plan_tools as mp
from armavita_meta_ads_mcp.core.mutation_plan_tools import (
    apply_mutation_plan,
    build_mutation_plan,
    discard_mutation_plan,
    get_mutation_plan,
)

ADSET = "120249692124740625"


class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code, self.headers, self.text = body, status, {}, json.dumps(body)

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class FakeGraph:
    """One ad set. Dry runs validate without changing it; a real POST changes it and its updated_time."""

    def __init__(self):
        self.obj = {"id": ADSET, "name": "LCS-AP-F", "status": "ACTIVE", "daily_budget": "1000", "updated_time": "2026-12-21T10:00:00+0000"}
        self.posts, self.real_posts, self.gets = [], [], []
        self.lose_reply = False

    def client(self):
        graph = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def get(self, url, params, headers):
                graph.gets.append((url, dict(params)))
                await asyncio.sleep(0)  # a real network wait, so concurrent applies interleave
                if not url.endswith("/" + ADSET):
                    return _Resp({"error": {"message": "Unsupported get request", "code": 100}})
                fields = str(dict(params).get("fields", "id")).split(",")
                return _Resp({k: v for k, v in graph.obj.items() if k in fields})

            async def post(self, url, data, headers):
                body = dict(data)
                graph.posts.append((url, body))
                await asyncio.sleep(0)
                if "validate_only" in str(body.get("execution_options", "")):
                    return _Resp({"success": True})
                graph.real_posts.append((url, body))
                for k, v in body.items():
                    graph.obj[k] = v
                graph.obj["updated_time"] = "2026-12-21T11:00:00+0000"
                if graph.lose_reply:
                    import httpx
                    raise httpx.ReadTimeout("lost")
                return _Resp({"success": True})

            async def delete(self, url, params, headers):
                raise AssertionError("a plan must never DELETE")

        return _Client()


@pytest.fixture
def graph():
    mp._PLANS.clear()
    g = FakeGraph()
    with patch("armavita_meta_ads_mcp.core.graph_client.httpx.AsyncClient", side_effect=lambda *a, **k: g.client()):
        yield g


def _j(raw):
    return json.loads(raw)


def _err(raw):
    e = _j(raw)["error"]
    return e["message"] if isinstance(e, dict) else e


async def _build(token="tok-A", **args):
    args = args or {"ad_set_id": ADSET, "status": "PAUSED"}
    return _j(await build_mutation_plan(tool="update_ad_set", arguments=args, meta_access_token=token))


async def test_build_is_a_dry_run_and_shows_before_and_after(graph):
    plan = await _build()
    assert graph.real_posts == [] and graph.obj["status"] == "ACTIVE"
    assert all("validate_only" in str(b.get("execution_options")) for _, b in graph.posts)
    assert plan["object_id"] == ADSET and plan["confirmation_token"]
    assert {"field": "status", "current": "ACTIVE", "new": "PAUSED"} in plan["changes"]


async def test_apply_makes_the_change_once(graph):
    plan = await _build()
    out = _j(await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A"))
    assert out["state"] == "applied" and graph.obj["status"] == "PAUSED"
    assert len(graph.real_posts) == 1 and "execution_options" not in graph.real_posts[0][1]
    again = await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A")
    assert "already used" in _err(again) and len(graph.real_posts) == 1


async def test_get_shows_the_plan_but_never_the_token(graph):
    plan = await _build()
    got = _j(await get_mutation_plan(plan_id=plan["plan_id"], meta_access_token="tok-A"))
    assert got["state"] == "ready" and got["changes"] == plan["changes"]
    assert plan["confirmation_token"] not in json.dumps(got) and "confirm" not in got


async def test_a_stale_plan_is_refused_and_nothing_sent(graph):
    plan = await _build()
    graph.obj["updated_time"] = "2026-12-21T10:30:00+0000"  # someone changed it in Ads Manager
    out = await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A")
    assert "changed" in _err(out) and _j(out)["error"]["write_outcome"] == "not_sent"
    assert graph.real_posts == []


async def test_another_connection_sees_no_plan(graph):
    plan = await _build(token="tok-A")
    for call in (get_mutation_plan(plan_id=plan["plan_id"], meta_access_token="tok-B"),
                 apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-B"),
                 discard_mutation_plan(plan_id=plan["plan_id"], meta_access_token="tok-B")):
        assert "No such plan" in _err(await call)
    assert graph.real_posts == [] and plan["plan_id"] in mp._PLANS


async def test_wrong_confirmation_token_is_refused(graph):
    plan = await _build()
    out = await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token="guess", meta_access_token="tok-A")
    assert "doesn't match" in _err(out) and graph.real_posts == []


async def test_discard_drops_it(graph):
    plan = await _build()
    assert _j(await discard_mutation_plan(plan_id=plan["plan_id"], meta_access_token="tok-A"))["discarded"] is True
    assert "No such plan" in _err(await get_mutation_plan(plan_id=plan["plan_id"], meta_access_token="tok-A"))


async def test_expired_plans_are_gone(graph):
    plan = await _build()
    mp._PLANS[plan["plan_id"]]["expires"] = 0
    out = await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A")
    assert "No such plan" in _err(out) and graph.real_posts == []


async def test_a_lost_reply_is_unknown_and_never_retried(graph):
    plan = await _build()
    graph.lose_reply = True
    out = _j(await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A"))
    assert out["state"] == "unknown" and len(graph.real_posts) == 1
    assert "already used" in _err(await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A"))


async def test_two_applies_at_once_send_one_write(graph):
    plan = await _build()
    a, b = await asyncio.gather(
        apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A"),
        apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A"),
    )
    assert len(graph.real_posts) == 1
    assert sorted(["state" in _j(a), "state" in _j(b)]) == [False, True]


async def test_the_tools_own_refusal_makes_no_plan(graph):
    # update_ad_set refuses DELETED (the fork never deletes): no plan, no write.
    out = await build_mutation_plan(tool="update_ad_set", arguments={"ad_set_id": ADSET, "status": "DELETED"}, meta_access_token="tok-A")
    assert "error" in _j(out) and mp._PLANS == {} and graph.real_posts == []


@pytest.mark.parametrize("kwargs, says", [
    ({"tool": "create_campaign", "arguments": {"name": "x"}}, "tool must be one of"),
    ({"tool": "update_ad_set", "arguments": {}}, "tool's arguments"),
    ({"tool": "update_ad_set", "arguments": {"ad_set_id": ADSET, "name": "x" * 20_001}}, "over 20000"),
])
async def test_build_refusals(graph, kwargs, says):
    out = await build_mutation_plan(meta_access_token="tok-A", **kwargs)
    assert says in _err(out) and graph.posts == []


async def test_a_connection_holds_at_most_32_plans(graph):
    for _ in range(32):
        assert "plan_id" in await _build()
    assert "already holds 32" in _err(json.dumps(await _build()))


async def test_plan_ids_always_pass_the_shared_id_guard(graph):
    # token_urlsafe ids carry '-' about half the time, which the guard refuses: plans must use hex.
    for _ in range(20):
        plan = await _build()
        assert plan["plan_id"].replace("_", "").isalnum()
        assert "state" in _j(await get_mutation_plan(plan_id=plan["plan_id"], meta_access_token="tok-A"))
        mp._PLANS.clear()


async def test_a_request_that_differs_from_the_plan_is_refused(graph):
    plan = await _build()
    mp._PLANS[plan["plan_id"]]["payload"] = {"status": "ACTIVE"}  # the tool would now send something else
    out = await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A")
    assert "different request" in _err(out) and _j(out)["error"]["write_outcome"] == "not_sent"
    assert graph.real_posts == [] and mp._PLANS[plan["plan_id"]]["state"] == "ready"


async def test_a_plan_being_applied_cant_be_discarded(graph):
    plan = await _build()
    mp._PLANS[plan["plan_id"]]["state"] = "applying"
    assert "being applied" in _err(await discard_mutation_plan(plan_id=plan["plan_id"], meta_access_token="tok-A"))
    assert plan["plan_id"] in mp._PLANS


@pytest.mark.parametrize("method, files", [("DELETE", None), ("POST", {"source": ("a.png", b"x", "image/png")})])
async def test_capture_never_sends_a_delete_or_an_upload(graph, method, files):
    from armavita_meta_ads_mcp.core import graph_client
    token = graph_client.start_plan_capture()
    try:
        out = await graph_client.make_api_request(ADSET, "tok-A", {}, method=method, **({"files": files} if files else {}))
    finally:
        captured = graph_client.stop_plan_capture(token)
    assert "plans don't delete or upload" in json.dumps(out) and captured == [] and graph.posts == []


async def test_outside_a_plan_writes_go_through_unchanged(graph):
    from armavita_meta_ads_mcp.core import graph_client
    await graph_client.make_api_request(ADSET, "tok-A", {"status": "PAUSED"}, method="POST")
    assert graph.real_posts and "execution_options" not in graph.real_posts[0][1]


@pytest.mark.parametrize("tool, arguments, says", [
    # Seen live Dec 22 (ADS-86): this reached the tool and logged a traceback.
    ("update_ad_set", {"ad_set_id": ADSET, "name": "x"}, ["update_ad_set doesn't take 'name'", "daily_budget"]),
    ("update_ad", {"status": "PAUSED"}, ["update_ad needs ad_id"]),
    ("update_campaign", {"status": "PAUSED"}, ["update_campaign needs campaign_id"]),
])
async def test_wrong_arguments_are_named_before_any_call(graph, caplog, tool, arguments, says):
    out = _j(await build_mutation_plan(tool=tool, arguments=arguments, meta_access_token="tok-A"))
    assert all(s in out["error"]["message"] for s in says) and out["error"]["planned"] is False
    assert "meta_access_token" not in out["error"]["message"] and "unhandled" not in caplog.text.lower()
    assert graph.posts == [] and graph.gets == [] and mp._PLANS == {}


async def test_unknown_argument_names_are_cut_short(graph):
    out = await build_mutation_plan(tool="update_ad", arguments={"z" * 500: 1, **{f"n{i}": 1 for i in range(50)}}, meta_access_token="tok-A")
    assert "z" * 65 not in _err(out) and "'n8'" in _err(out) and "'n9'" not in _err(out)


async def _apply_when_the_tool_answers(graph, monkeypatch, error):
    plan = await _build()

    async def dry_run(*a, **k):
        return {"reply": {"error": error}, "writes": []}

    with monkeypatch.context() as m:
        m.setattr(mp, "_dry_run", dry_run)
        out = _j(await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A"))
    assert out["error"]["write_outcome"] == "not_sent" and graph.real_posts == []
    return plan, out["error"]


async def test_metas_30_second_limit_leaves_the_plan_good_and_says_so(graph, monkeypatch):
    error = {"message": "HTTP Error: 400", "details": {"error": {"code": 613, "message": "limit"}}}
    plan, refused = await _apply_when_the_tool_answers(graph, monkeypatch, error)
    assert "still good" in refused["note"] and "30 seconds" in refused["note"]
    again = _j(await apply_mutation_plan(plan_id=plan["plan_id"], confirmation_token=plan["confirmation_token"], meta_access_token="tok-A"))
    assert again["state"] == "applied" and len(graph.real_posts) == 1


@pytest.mark.parametrize("error, message", [
    ("Budget must be more than 0", "Budget must be more than 0"),  # a tool's own refusal is plain text
    ({"message": "no", "details": "text"}, "no"),
    ({"message": "no", "details": {"error": {"code": 100}}}, "no"),
])
async def test_any_other_refusal_at_apply_says_the_tool_refuses(graph, monkeypatch, error, message):
    _, refused = await _apply_when_the_tool_answers(graph, monkeypatch, error)
    assert refused["message"] == message and "now refuses" in refused["note"]
