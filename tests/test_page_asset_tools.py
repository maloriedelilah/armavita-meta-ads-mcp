# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-312: read_page_assets, and the rule that a Page token never leaves the call that fetched it."""

import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core import page_asset_tools as pa
from armavita_meta_ads_mcp.core.page_asset_tools import read_page_assets

PAGE, USER_TOKEN, PAGE_TOKEN = "777", "EAAuser0000000000000000", "EAApage1111111111111111"
CURSORS = {"cursors": {"after": "C2"}, "next": "https://graph.facebook.com/x?after=C2&access_token=" + USER_TOKEN}


class FakeGraph:
    """Answers by path, and records who asked: every request carries its bearer token."""

    def __init__(self):
        self.calls = []
        self.promoted = [{"data": [{"id": PAGE}]}]
        self.grant = {"id": PAGE, "access_token": PAGE_TOKEN}
        self.page = {"data": [{"id": "777_1", "message": "New book!"}], "paging": CURSORS}
        self.status = {}
        self.boom = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/", 2)[2]
        self.calls.append((request.method, path, dict(request.url.params), request.headers["authorization"]))
        assert "EAA" not in str(request.url)
        if self.boom == path:
            raise httpx.ConnectError("failed with " + PAGE_TOKEN)
        if path.endswith("/promote_pages"):
            body = self.promoted.pop(0)
        elif path == PAGE:
            assert dict(request.url.params) == {"fields": "id,access_token"}
            body = self.grant
        else:
            body = self.page
        return httpx.Response(self.status.get(path, 200), json=body)

    def paths(self):
        return [c[1] for c in self.calls]


def assert_nothing_logged(caplog, made_calls, *secrets):
    """No secret in what the test logged, for use after a fixture's yield.

    pytest empties caplog.text before clean-up, so this reads the test's own records. httpx logs a
    line per request, which proves the records are the right ones.
    """
    logged = "\n".join(f"{r.getMessage()} {r.__dict__!r}" for when in ("setup", "call") for r in caplog.get_records(when))
    assert "HTTP Request: GET" in logged or not made_calls
    for secret in secrets:
        assert secret not in logged


@pytest.fixture
def graph(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")  # mcp_runtime quiets it
    g = FakeGraph()
    real = httpx.AsyncClient
    with patch("httpx.AsyncClient", side_effect=lambda *a, **k: real(transport=httpx.MockTransport(g.handler))):
        yield g
    # Whatever the test did, no token reached a log line.
    assert_nothing_logged(caplog, g.calls and g.boom is None, PAGE_TOKEN, USER_TOKEN)


async def _read(**kw):
    args = {"target": "posts", "page_id": PAGE, "ad_account_id": "act_1", "meta_access_token": USER_TOKEN, **kw}
    raw = await read_page_assets(**args)
    assert PAGE_TOKEN not in raw and USER_TOKEN not in raw
    return json.loads(raw)


def _err(out):
    e = out["error"]
    return e if isinstance(e, str) else json.dumps(e)


@pytest.mark.parametrize("target, edge", [("posts", "posts"), ("photos", "photos"), ("videos", "videos")])
async def test_reads_with_the_page_token_and_only_there(graph, target, edge):
    out = await _read(target=target, page_size=10, page_cursor="C1")
    assert out["data"][0]["id"] == "777_1" and out["next_cursor"] == "C2" and "paging" not in out
    assert graph.paths() == ["act_1/promote_pages", "777", f"777/{edge}"]
    assert [c[3] for c in graph.calls] == [f"Bearer {USER_TOKEN}", f"Bearer {USER_TOKEN}", f"Bearer {PAGE_TOKEN}"]
    assert {c[0] for c in graph.calls} == {"GET"}
    params = graph.calls[2][2]
    assert params["fields"] == pa.PAGE_READS[target][1] and params["limit"] == "10" and params["after"] == "C1"
    assert params.get("type") == (None if target == "posts" else "uploaded")


@pytest.mark.parametrize("kw, says", [
    ({"target": "comments"}, "target must be one of"),
    ({"target": "posts/../feed"}, "target must be one of"),
    ({"target": "777/feed"}, "target must be one of"),
    ({"page_id": "777/feed"}, "page_id"),
    ({"page_id": "me"}, "page_id"),
    ({"page_id": "७७७"}, "page_id"),
    ({"ad_account_id": "me"}, "ad"),
    ({"page_size": 0}, "from 1 to 100"),
    ({"page_size": 101}, "from 1 to 100"),
])
async def test_bad_arguments_reach_nothing(graph, kw, says):
    assert says in _err(await _read(**kw)) and graph.calls == []


async def test_a_page_the_account_doesnt_promote_never_gets_a_token(graph):
    graph.promoted = [{"data": [{"id": "778"}, {"id": "7777"}]}]
    assert "doesn't promote" in _err(await _read())
    assert graph.paths() == ["act_1/promote_pages"]


@pytest.mark.parametrize("grant", [
    {"id": PAGE},  # Meta leaves the field out for someone without a role
    {"id": PAGE, "access_token": ""},
    {"id": PAGE, "access_token": None},
    {"id": PAGE, "access_token": [PAGE_TOKEN]},
    {"id": "778", "access_token": PAGE_TOKEN},  # another Page's token is never used
    {"access_token": PAGE_TOKEN},
])
async def test_no_token_for_this_page_means_no_read(graph, grant):
    graph.grant = grant
    assert "didn't give this connection access to Page 777" in _err(await _read())
    assert "777/posts" not in graph.paths()


async def test_both_checks_run_again_on_every_call(graph):
    await _read()
    graph.promoted, graph.grant = [{"data": [{"id": PAGE}]}], {"id": PAGE}  # the role was removed
    assert "didn't give this connection access" in _err(await _read())
    assert graph.paths().count("777/posts") == 1 and graph.paths().count("777") == 2


async def test_the_promoted_list_is_followed_past_its_first_page(graph):
    graph.promoted = [{"data": [{"id": "1"}], "paging": CURSORS}, *graph.promoted]
    assert "data" in await _read()
    assert [c[2].get("after") for c in graph.calls[:2]] == [None, "C2"]


async def test_an_endless_list_stops_and_refuses(graph):
    graph.promoted = [{"data": [{"id": "1"}], "paging": CURSORS} for _ in range(50)]
    assert "too many" in _err(await _read()) and "777" not in graph.paths()


async def test_a_failed_promote_check_refuses_and_repeats_nothing_from_meta(graph):
    graph.status["act_1/promote_pages"] = 400
    graph.promoted = [{"error": {"message": "bad " + PAGE_TOKEN, "code": 200}, "data": [{"id": PAGE}]}]
    assert "nothing was read" in _err(await _read()) and "777" not in graph.paths()


@pytest.mark.parametrize("status, grant, says", [
    (400, {"error": {"message": "bad " + PAGE_TOKEN, "code": 200}}, "(error code 200)"),
    (400, {"error": {"message": "x", "code": PAGE_TOKEN}}, "Couldn't ask Meta"),
    (400, {"error": {"message": "x", "code": True}}, "Couldn't ask Meta"),
    (400, {"error": PAGE_TOKEN}, "Couldn't ask Meta"),
    (400, {"id": PAGE, "access_token": PAGE_TOKEN}, "Couldn't ask Meta"),
    (500, [PAGE_TOKEN], "Couldn't ask Meta"),
    (200, {"id": PAGE, "access_token": PAGE_TOKEN, "error": {"code": 10}}, "(error code 10)"),
    (200, [PAGE_TOKEN], "Couldn't ask Meta"),
])
async def test_when_the_page_wont_give_its_token_only_metas_code_is_repeated(graph, status, grant, says):
    graph.status[PAGE], graph.grant = status, grant
    assert says in _err(await _read()) and "777/posts" not in graph.paths()


async def test_a_dropped_connection_while_fetching_the_token_says_nothing_about_it(graph):
    graph.boom = PAGE
    assert "Couldn't ask Meta" in _err(await _read())


async def test_an_error_from_the_page_read_is_passed_on_without_the_token(graph):
    graph.status["777/posts"] = 403
    graph.page = {"error": {"message": "(#10) needs pages_read_engagement", "code": 10}}
    assert "pages_read_engagement" in _err(await _read())


async def test_a_reply_that_echoes_the_token_is_withheld(graph):
    graph.page = {"data": [{"id": "1", "message": "token " + PAGE_TOKEN}]}
    assert "withheld" in _err(await _read())


def test_the_table_is_reads_of_the_pages_own_things():
    assert set(pa.PAGE_READS) == {"posts", "photos", "videos"}
    for edge, fields, extra in pa.PAGE_READS.values():
        assert edge.isalpha() and not {"from", "comments", "access_token", "to", "message_tags"} & set(fields.split(","))
        assert set(extra) <= {"type"}
